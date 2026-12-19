"""QEMU profile handling, isolated QEMU builds and artifact publication."""

from __future__ import annotations

import json
import shutil
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from stmtool.artifacts import (
    MANIFEST_FORMAT,
    QEMU_KIND,
    atomic_publish_directory,
    cmake_build_command,
    cmake_configure_options,
    docker_prefix,
    run_logged,
    sha256_file,
    verify_manifest,
)
from stmtool.config import Selection, select_target, write_merged_config

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_TIMEOUT = 2
EXIT_INFRA = 3


class QemuError(ValueError):
    """Raised for a missing profile or QEMU build failure."""


@dataclass(frozen=True)
class QemuSdk:
    """SDK identity used for a QEMU build."""

    root: Path
    version: str
    sha: str | None
    docker_image: str


@dataclass(frozen=True)
class QemuSelection:
    """Project/app/model selection passed on the command line."""

    project: str | None = None
    app_name: str | None = None
    model: str | None = None


@dataclass(frozen=True)
class QemuBuildRequest:
    """All inputs of one isolated QEMU build."""

    selection: Selection
    model: str
    sdk: QemuSdk
    verbose: bool = False


@dataclass(frozen=True)
class QemuRunOptions:
    """Inputs of the combined build/run command."""

    sdk: QemuSdk
    selection: QemuSelection
    no_build: bool = False
    verbose: bool = False


@dataclass(frozen=True)
class QemuRunResult:
    """Published QEMU artifacts and structured run status."""

    status: str
    output_dir: Path
    elf: Path
    result_json: Path


def qemu_output_dir(root: Path, selection: Selection, model: str) -> Path:
    """Return ``out/<project>/<app>/qemu/<model>`` or the standalone form."""
    if selection.group is not None and selection.group_project is not None:
        base = root / "out" / selection.group_project / (selection.app_name or "app")
    else:
        base = root / "out" / (selection.app_name or "app")
    return base / "qemu" / model


def profile_path(selection: Selection, model: str) -> Path:
    """Return the project's QEMU profile path for ``model``."""
    return selection.project_root / "qemu" / f"{model}.toml"


def resolve_model(selection: Selection, model: str | None) -> str:
    """Pick the explicit model or the project default, failing clearly."""
    chosen = model or selection.project.qemu_model
    if chosen is None:
        available = sorted(p.stem for p in (selection.project_root / "qemu").glob("*.toml"))
        raise QemuError(
            "no QEMU profile selected; pass --model <name>, set [qemu].model "
            f"in stmproject.toml (available: {', '.join(available) or 'none'})"
        )
    path = profile_path(selection, chosen)
    if not path.is_file():
        raise QemuError(f"QEMU profile '{chosen}' not found: {path}")
    return chosen


def _qemu_build_command(
    request: QemuBuildRequest,
    config_path: Path,
    build_dir: Path,
    workdir_rel: str,
) -> list[str]:
    selection = request.selection
    build_rel = build_dir.resolve().relative_to(selection.project_root.resolve()).as_posix()
    config_rel = config_path.resolve().relative_to(selection.root.resolve()).as_posix()
    workdir = "/workspace" if workdir_rel == "." else f"/workspace/{workdir_rel}"
    cmake_args = [
        *cmake_configure_options(build_rel, "."),
        f"-DSTM32_CHIP={selection.project.chip}",
        "-DSTM32_SDK=/sdk-repo/sdk",
        f"-DSTM32_DOTCONFIG=/workspace/{config_rel}",
        f"-DSTM32_QEMU_PROFILE={request.model}",
        f"-DSTM32_APP={selection.app_name or 'app'}",
        "-DCMAKE_BUILD_TYPE=Debug",
    ]
    prefix = docker_prefix(selection.root, request.sdk.root, request.sdk.docker_image, workdir)
    return cmake_build_command(
        prefix,
        build_rel,
        cmake_args,
        verbose=request.verbose,
    )


def _publish_qemu_elf(request: QemuBuildRequest, elf: Path) -> Path:
    selection = request.selection
    output_dir = qemu_output_dir(selection.root, selection, request.model)
    manifest: dict[str, Any] = {}
    with atomic_publish_directory(output_dir) as staging:
        target = staging / "firmware.elf"
        shutil.copy2(elf, target)
        manifest = {
            "format": MANIFEST_FORMAT,
            "kind": QEMU_KIND,
            "platform": "qemu",
            "model": request.model,
            "project": selection.group_project if selection.group is not None else None,
            "app": selection.app_name,
            "board": selection.project.board,
            "chip": selection.project.chip,
            "sdk_version": request.sdk.version,
            "sdk_sha": request.sdk.sha,
            "artifacts": {
                "elf": {
                    "path": "firmware.elf",
                    "sha256": sha256_file(target),
                    "size": target.stat().st_size,
                }
            },
        }
        (staging / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        )
        verify_manifest(manifest, staging / "manifest.json", expected_kind=QEMU_KIND)
    return output_dir / "firmware.elf"


def build_qemu_elf(request: QemuBuildRequest) -> Path:
    """Build the selected app for the QEMU profile and publish its ELF."""
    selection = request.selection
    root = selection.root
    workdir_rel = selection.project_root.resolve().relative_to(root.resolve()).as_posix()
    project = selection.group_project or selection.project.name
    base = selection.project_root / ".stmtool" / "build" / project
    base = base / (selection.app_name or "app") / "qemu" / request.model / uuid.uuid4().hex
    config_path = write_merged_config(selection, base)
    build_dir = base / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    cmd = _qemu_build_command(request, config_path, build_dir, workdir_rel)
    completed = run_logged(cmd)
    if int(getattr(completed, "returncode", 1)) != 0:
        raise QemuError("QEMU CMake build failed")
    candidates = sorted(p for p in build_dir.glob("*.elf") if "CMakeFiles" not in p.parts)
    if not candidates:
        raise QemuError(f"QEMU build produced no ELF in {build_dir}")
    return _publish_qemu_elf(request, candidates[0])


def _status_to_exit(status: str) -> int:
    if status == "pass":
        return EXIT_PASS
    if status == "fail":
        return EXIT_FAIL
    if status == "timeout":
        return EXIT_TIMEOUT
    return EXIT_INFRA


_RESULT_STATUSES = frozenset({"pass", "fail", "timeout", "infra_error"})


def _status_for_code(code: int) -> str:
    if code == EXIT_PASS:
        return "pass"
    if code == EXIT_FAIL:
        return "fail"
    if code == EXIT_TIMEOUT:
        return "timeout"
    return "infra_error"


def _normalise_result(
    report_path: Path,
    canonical_path: Path,
    model: str,
    code: int,
    elf: Path,
) -> str:
    status = _status_for_code(code)
    payload: dict[str, Any] = {}
    if report_path.is_file():
        try:
            loaded = json.loads(report_path.read_text())
        except (OSError, json.JSONDecodeError):
            loaded = {}
        if isinstance(loaded, dict):
            payload = dict(loaded)
    if payload:
        reported = payload.get("status")
        if isinstance(reported, str) and reported in _RESULT_STATUSES:
            status = reported
        elf_field = payload.get("elf")
        if elf_field is not None and Path(str(elf_field)).resolve() != elf.resolve():
            status = "infra_error"
            payload["error"] = "result report belongs to another ELF"
        sha_field = payload.get("elf_sha256")
        if sha_field is not None:
            actual_sha = sha256_file(elf) if elf.is_file() else None
            if not isinstance(sha_field, str) or sha_field != actual_sha:
                status = "infra_error"
                payload["error"] = "result report ELF checksum mismatch"
    else:
        payload = {
            "status": status,
            "error": "QEMU launcher produced no result report",
        }
    if code != EXIT_PASS and status == "pass":
        status = _status_for_code(code)
        payload["error"] = f"QEMU launcher exited with code {code}"
    payload["status"] = status
    payload["profile"] = model
    payload["result"] = status
    canonical_path.write_text(json.dumps(payload, indent=2) + "\n")
    return status


def run_qemu_profile(selection: Selection, model: str, sdk_root: Path, elf: Path) -> int:
    """Run the published ELF under QEMU and normalise the structured result."""
    result_path = elf.parent / "result.json"
    report_path = elf.parent / f".result-{uuid.uuid4().hex}.json"
    result_path.unlink(missing_ok=True)
    script = sdk_root / "sdk" / "scripts" / "qemu" / "run_smoke.py"
    cmd = [
        sys.executable,
        str(script),
        "--elf",
        str(elf),
        "--profile",
        str(profile_path(selection, model)),
        "--result-json",
        str(report_path),
    ]
    try:
        completed = run_logged(cmd)
        code = int(getattr(completed, "returncode", 1))
    except OSError:
        code = 2
    try:
        status = _normalise_result(report_path, result_path, model, code, elf)
    finally:
        report_path.unlink(missing_ok=True)
    return _status_to_exit(status)


def run_qemu(cwd: Path, options: QemuRunOptions) -> QemuRunResult:
    """Build (unless disabled) and run a project/app QEMU profile."""
    selection = select_target(
        cwd, project_name=options.selection.project, app_name=options.selection.app_name
    )
    chosen = resolve_model(selection, options.selection.model)
    output_dir = qemu_output_dir(selection.root, selection, chosen)
    elf = output_dir / "firmware.elf"
    if not options.no_build or not elf.is_file():
        request = QemuBuildRequest(
            selection=selection,
            model=chosen,
            sdk=options.sdk,
            verbose=options.verbose,
        )
        elf = build_qemu_elf(request)
    if not elf.is_file():
        raise QemuError(f"QEMU ELF not found: {elf}")
    code = run_qemu_profile(selection, chosen, options.sdk.root, elf)
    status = {0: "pass", 1: "fail", 2: "timeout"}.get(code, "infra_error")
    return QemuRunResult(
        status=status,
        output_dir=output_dir,
        elf=elf,
        result_json=output_dir / "result.json",
    )
