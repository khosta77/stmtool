"""Shared read/build service consumed by the CLI and the MCP server."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from stmtool.artifacts import (
    ArtifactError,
    BuildTimeoutError,
    SdkIdentity,
    resolve_flash_image,
    resolve_legacy_bin,
    run_logged,
    sha256_file,
)
from stmtool.builder import (
    BuildMode,
    BuildOptions,
    SelectionOptions,
    plan_build,
    run_build,
)
from stmtool.config import (
    ManifestError,
    Selection,
    load_group,
    load_project,
    merged_config_text,
    parse_dotconfig_text,
    select_target,
)
from stmtool.project import (
    load_board_catalog,
    load_chip_catalog,
    resolve_sdk_checkout,
    sdk_revision,
    validate_chip_supported,
    validate_sdk_compat,
)
from stmtool.qemu import QemuError, QemuRunOptions, QemuSdk, QemuSelection, run_qemu


@dataclass(frozen=True)
class BuildRequest:
    """Structured build request coming from the MCP layer."""

    project: str | None = None
    app_name: str | None = None
    model: str | None = None
    timeout_s: int | None = None


@dataclass(frozen=True)
class ServiceContext:
    """Roots and SDK/tool configuration for one service instance."""

    root: Path
    sdk_root: Path | None
    docker_image: str
    allow_write: bool = False


def _sdk_identity(context: ServiceContext, sdk_version: str) -> tuple[Path, str | None]:
    if context.sdk_root is not None:
        return context.sdk_root, sdk_revision(context.sdk_root)
    checkout = resolve_sdk_checkout(sdk_version)
    return checkout.path, checkout.sha


def ensure_inside(root: Path, candidate: Path) -> Path:
    """Resolve ``candidate`` and reject paths outside ``root``."""
    resolved = candidate.resolve()
    if resolved != root.resolve() and root.resolve() not in resolved.parents:
        raise ValueError(f"path '{candidate}' escapes root '{root}'")
    return resolved


def list_boards(sdk_root: Path) -> dict[str, Any]:
    """Return the SDK board catalog."""
    return {"boards": load_board_catalog(sdk_root), "chips": load_chip_catalog(sdk_root)}


def list_projects(root: Path) -> dict[str, Any]:
    """List group projects or the standalone project at ``root``."""
    group_file = root / "stmgroup.toml"
    if group_file.is_file():
        group = load_group(group_file)
        result = []
        for name in group.projects:
            project_root = root / "src" / "projects" / name
            project = load_project(project_root, group=group)
            result.append(
                {
                    "name": name,
                    "path": str(project_root),
                    "chip": project.chip,
                    "board": project.board,
                    "apps": list(project.apps),
                    "default_app": project.default_app,
                }
            )
        return {"kind": "group", "name": group.name, "projects": result}
    project = load_project(root / "stmproject.toml")
    return {
        "kind": "project",
        "name": project.name,
        "projects": [
            {
                "name": project.name,
                "path": str(root),
                "chip": project.chip,
                "board": project.board,
                "apps": list(project.apps),
                "default_app": project.default_app,
            }
        ],
    }


def describe(cwd: Path, project: str | None, app_name: str | None) -> dict[str, Any]:
    """Return the resolved project/app selection, config values and sources."""
    selection = select_target(cwd, project_name=project, app_name=app_name)
    rendered, layers = merged_config_text(selection)
    apps: list[str] = []
    app_dir = selection.project_root / "app"
    if app_dir.is_dir():
        for child in sorted(app_dir.iterdir()):
            if child.is_dir() and (
                (child / "app.toml").is_file() or (child / "main.cpp").is_file()
            ):
                apps.append(child.name)
    return {
        "selection": {
            "root": str(selection.root),
            "project": selection.project.name,
            "project_root": str(selection.project_root),
            "app": selection.app_name,
            "apps": list(selection.project.apps) or apps,
            "chip": selection.project.chip,
            "board": selection.project.board,
            "legacy": selection.legacy,
        },
        "config": parse_dotconfig_text(rendered),
        "config_sources": [str(path) for path in layers],
    }


def validate(
    root: Path,
    project: str | None,
    app_name: str | None,
    *,
    sdk_root: Path | None = None,
) -> dict[str, Any]:
    """Validate manifests, configuration and the selected SDK revision."""
    try:
        info = describe(root, project, app_name)
        selection = select_target(root, project_name=project, app_name=app_name)
        merged_config_text(selection)
        if sdk_root is None:
            checkout = resolve_sdk_checkout(selection.project.sdk_version)
            actual_root = checkout.path
            revision = checkout.sha
        else:
            actual_root = sdk_root
            revision = sdk_revision(sdk_root)
        validate_sdk_compat(actual_root)
        validate_chip_supported(actual_root, selection.project.chip)
        boards = load_board_catalog(actual_root)
        if boards and selection.project.board is not None and selection.project.board not in boards:
            raise ManifestError(
                f"board '{selection.project.board}' is not in the SDK board catalog"
            )
        if (
            selection.project.boot_enabled
            and not (selection.project_root / "boot" / "CMakeLists.txt").is_file()
        ):
            raise ManifestError(
                f"boot is enabled but no boot/CMakeLists.txt exists in {selection.project_root}"
            )
        info["sdk"] = {
            "version": selection.project.sdk_version,
            "root": str(actual_root),
            "revision": revision,
        }
        return {"valid": True, "errors": [], "info": info}
    except (ManifestError, ValueError, OSError, RuntimeError) as exc:
        return {"valid": False, "errors": [str(exc)], "info": None}


def doctor(sdk_root: Path) -> dict[str, Any]:
    """Return versions/availability of host build tools and SDK catalogs."""
    tools = ("docker", "arm-none-eabi-gcc", "cmake", "qemu-system-arm", "poetry")
    result: dict[str, Any] = {}
    for tool in tools:
        path = shutil.which(tool)
        version = ""
        if path is not None:
            completed = subprocess.run(
                [tool, "--version"], capture_output=True, text=True, check=False
            )
            text = (completed.stdout or completed.stderr or "").strip()
            version = text.splitlines()[0] if text else ""
        result[tool] = {"found": path is not None, "version": version}
    result["sdk"] = {
        "root": str(sdk_root),
        "revision": sdk_revision(sdk_root),
        "chips": load_chip_catalog(sdk_root),
        "boards": sorted(load_board_catalog(sdk_root)),
    }
    return result


def _qemu_result(
    context: ServiceContext,
    cwd: Path,
    request: BuildRequest,
    selection: Selection,
) -> dict[str, Any]:
    try:
        sdk_root, sdk_sha = _sdk_identity(context, selection.project.sdk_version)
    except RuntimeError as exc:
        return {"status": "error", "model": request.model, "error": str(exc)}
    options = QemuRunOptions(
        sdk=QemuSdk(
            root=sdk_root,
            version=selection.project.sdk_version,
            sha=sdk_sha,
            docker_image=context.docker_image,
        ),
        selection=QemuSelection(
            project=request.project, app_name=request.app_name, model=request.model
        ),
    )
    try:
        qemu_result = run_qemu(cwd, options)
    except (QemuError, ManifestError) as exc:
        return {"status": "error", "model": request.model, "error": str(exc)}
    return {
        "status": qemu_result.status,
        "model": request.model,
        "manifest": str(qemu_result.output_dir / "manifest.json"),
        "result": str(qemu_result.result_json),
    }


def _firmware_result(plan: Any, context: ServiceContext, timeout_s: int | None) -> dict[str, Any]:
    try:
        code = run_build(plan, context.docker_image, timeout_s=timeout_s)
    except BuildTimeoutError as exc:
        return {"status": "timeout", "error": str(exc)}
    except ArtifactError as exc:
        return {"status": "error", "error": str(exc)}
    result: dict[str, Any] = {"status": "ok" if code == 0 else "error", "returncode": code}
    if plan.publish_dir is not None:
        manifest = plan.publish_dir / "manifest.json"
        result["manifest"] = str(manifest)
        if manifest.is_file():
            result["artifacts"] = json.loads(manifest.read_text())
    return result


def build(context: ServiceContext, cwd: Path, request: BuildRequest) -> dict[str, Any]:
    """Run the shared build pipeline and return a structured result."""
    if not context.allow_write:
        return {"status": "read_only", "error": "server started read-only"}
    try:
        selection = select_target(cwd, project_name=request.project, app_name=request.app_name)
    except ManifestError as exc:
        return {"status": "error", "error": str(exc)}
    if request.model is not None:
        return _qemu_result(context, cwd, request, selection)
    options = BuildOptions(
        selection=SelectionOptions(project=request.project, app=request.app_name),
        mode=BuildMode(),
        sdk_version=selection.project.sdk_version,
    )
    try:
        sdk_root, sdk_sha = _sdk_identity(context, selection.project.sdk_version)
    except RuntimeError as exc:
        return {"status": "error", "error": str(exc)}
    sdk = SdkIdentity(
        root=sdk_root,
        version=selection.project.sdk_version,
        sha=sdk_sha,
        docker_image=context.docker_image,
    )
    try:
        plan = plan_build(cwd, options, sdk)
    except (ManifestError, ValueError) as exc:
        return {"status": "error", "error": str(exc)}
    return _firmware_result(plan, context, request.timeout_s)


_PROBE_RE = re.compile(r"^[0-9A-Za-z_.:-]+$")
_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]+$")


def _resolve_flash_target(
    root: Path,
    project: str | None,
    app_name: str | None,
    tool: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    selection: Selection | None = None
    try:
        selection = select_target(root, project_name=project, app_name=app_name)
    except ManifestError as exc:
        if project is not None or app_name is not None:
            return None, str(exc)
    if selection is None or selection.legacy:
        selected_tool = tool or (
            selection.project.flash_tool if selection is not None else "stlink"
        )
        try:
            image = resolve_legacy_bin(root)
        except ArtifactError as exc:
            return None, str(exc)
        target = {
            "project": selection.project.name if selection is not None else None,
            "app": None,
            "chip": selection.project.chip if selection is not None else None,
            "board": selection.project.board if selection is not None else None,
            "legacy": image.legacy,
        }
    else:
        selected_tool = tool or selection.project.flash_tool
        try:
            image = resolve_flash_image(selection.root, selection)
        except ArtifactError as exc:
            return None, str(exc)
        target = {
            "project": selection.project.name,
            "app": selection.app_name,
            "chip": selection.project.chip,
            "board": selection.project.board,
            "legacy": image.legacy,
        }
    if selected_tool != "stlink":
        return None, f"programmer '{selected_tool}' is not supported or ambiguous"
    target.update(
        {
            "programmer": selected_tool,
            "bin": str(image.bin_path),
            "address": image.address,
            "bin_sha256": sha256_file(image.bin_path),
        }
    )
    return target, None


def flash_plan(
    root: Path,
    project: str | None,
    app_name: str | None,
    tool: str | None,
    probe: str | None = None,
) -> dict[str, Any]:
    """Validate and describe a flash operation without touching a device."""
    target, error = _resolve_flash_target(root, project, app_name, tool)
    if target is None:
        return {"ok": False, "error": error or "flash target is invalid"}
    if not isinstance(probe, str) or not probe:
        return {"ok": False, "error": "explicit physical probe serial is required for flash"}
    if not _PROBE_RE.fullmatch(probe):
        return {"ok": False, "error": f"invalid probe serial: {probe!r}"}
    return {"ok": True, **target, "probe": probe}


def _flash_plan_bin_error(plan: dict[str, Any]) -> str | None:
    bin_raw = plan.get("bin")
    bin_path = Path(str(bin_raw)) if bin_raw is not None else None
    if bin_path is None or not bin_path.is_file():
        return f"flash plan binary is missing: {bin_raw}"
    expected_sha = plan.get("bin_sha256")
    if not isinstance(expected_sha, str) or len(expected_sha) != 64:
        return "flash plan has no selected BIN checksum"
    if sha256_file(bin_path) != expected_sha:
        return "selected BIN checksum mismatch"
    return None


def _flash_plan_probe_error(plan: dict[str, Any]) -> str | None:
    probe = plan.get("probe")
    if not isinstance(probe, str) or not _PROBE_RE.fullmatch(probe):
        return "flash plan has no valid explicit probe"
    address = plan.get("address")
    if not isinstance(address, str) or not _ADDRESS_RE.fullmatch(address):
        return "flash plan has invalid address"
    return None


def flash_execute(
    plan: dict[str, Any],
    confirm: object,
    *,
    erase: bool = False,
    verify: bool = False,
) -> dict[str, Any]:
    """Execute a previously planned st-flash operation when confirmed."""
    if not plan.get("ok"):
        return {"ok": False, "error": plan.get("error", "invalid flash plan")}
    if confirm is not True:
        return {"ok": False, "error": "flash requires explicit confirm=true"}
    error = _flash_plan_probe_error(plan) or _flash_plan_bin_error(plan)
    if error is not None:
        return {"ok": False, "error": error}
    probe = str(plan["probe"])
    if erase:
        erased = run_logged(["st-flash", "--serial", probe, "erase"])
        if int(getattr(erased, "returncode", 1)) != 0:
            code = int(getattr(erased, "returncode", 1))
            return {"ok": False, "returncode": code, "error": "erase failed"}
    bin_path = str(plan["bin"])
    address = str(plan["address"])
    expected_sha = str(plan["bin_sha256"])
    cmd = ["st-flash", "--serial", probe, "--reset", "write", bin_path, address]
    completed = run_logged(cmd)
    code = int(getattr(completed, "returncode", 1))
    return {
        "ok": code == 0,
        "returncode": code,
        "command": cmd,
        "probe": probe,
        "bin_sha256": expected_sha,
        "verify": bool(verify),
    }
