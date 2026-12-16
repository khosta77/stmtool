"""Shared read/build service consumed by the CLI and the MCP server."""

from __future__ import annotations

import json
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from stmtool.artifacts import (
    ArtifactError,
    SdkIdentity,
    resolve_flash_image,
    resolve_legacy_bin,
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
from stmtool.project import load_board_catalog, load_chip_catalog, sdk_revision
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
    sdk_root: Path
    docker_image: str
    allow_write: bool = False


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


def validate(root: Path, project: str | None, app_name: str | None) -> dict[str, Any]:
    """Validate manifests and configuration for a selection."""
    try:
        info = describe(root, project, app_name)
        return {"valid": True, "errors": [], "info": info}
    except (ManifestError, ValueError, OSError) as exc:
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
    options = QemuRunOptions(
        sdk=QemuSdk(
            root=context.sdk_root,
            version=selection.project.sdk_version,
            sha=sdk_revision(context.sdk_root),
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
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(run_build, plan, context.docker_image)
            code = future.result(timeout=timeout_s) if timeout_s is not None else future.result()
    except FuturesTimeout:
        return {"status": "timeout", "error": f"build exceeded {timeout_s}s"}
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
    sdk = SdkIdentity(
        root=context.sdk_root,
        version=selection.project.sdk_version,
        sha=sdk_revision(context.sdk_root),
        docker_image=context.docker_image,
    )
    try:
        plan = plan_build(cwd, options, sdk)
    except (ManifestError, ValueError) as exc:
        return {"status": "error", "error": str(exc)}
    return _firmware_result(plan, context, request.timeout_s)


def flash_plan(
    root: Path,
    project: str | None,
    app_name: str | None,
    tool: str | None,
) -> dict[str, Any]:
    """Validate and describe a flash operation without touching a device."""
    try:
        selection = select_target(root, project_name=project, app_name=app_name)
    except ManifestError as exc:
        return {"ok": False, "error": str(exc)}
    if selection.legacy:
        selected_tool = tool or selection.project.flash_tool
        try:
            image = resolve_legacy_bin(root)
        except ArtifactError as exc:
            return {"ok": False, "error": str(exc)}
    else:
        selected_tool = tool or selection.project.flash_tool
        try:
            image = resolve_flash_image(selection.root, selection)
        except ArtifactError as exc:
            return {"ok": False, "error": str(exc)}
    if selected_tool != "stlink":
        return {
            "ok": False,
            "error": f"programmer '{selected_tool}' is not supported or ambiguous",
        }
    return {
        "ok": True,
        "project": selection.project.name,
        "app": selection.app_name,
        "chip": selection.project.chip,
        "board": selection.project.board,
        "bin": str(image.bin_path),
        "address": image.address,
        "programmer": selected_tool,
        "legacy": image.legacy,
    }


def flash_execute(plan: dict[str, Any], confirm: bool) -> dict[str, Any]:
    """Execute a previously planned st-flash operation when confirmed."""
    if not plan.get("ok"):
        return {"ok": False, "error": plan.get("error", "invalid flash plan")}
    if confirm is not True:
        return {"ok": False, "error": "flash requires explicit confirm=true"}
    cmd = ["st-flash", "--reset", "write", str(plan["bin"]), str(plan["address"])]
    completed = subprocess.run(cmd, check=False)
    return {"ok": completed.returncode == 0, "returncode": completed.returncode, "command": cmd}
