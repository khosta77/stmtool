"""Shared project bootloader build, caching and compatibility checks."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from stmtool.artifacts import (
    BOOT_KIND,
    MANIFEST_FORMAT,
    ArtifactError,
    BuildTimeoutError,
    SdkIdentity,
    atomic_publish_directory,
    cmake_build_command,
    cmake_configure_options,
    docker_prefix,
    load_manifest,
    resource_lock,
    run_logged,
    sha256_file,
    slot_layout,
    verify_manifest,
)
from stmtool.config import Selection


@dataclass(frozen=True)
class BootArtifact:
    """Published shared bootloader manifest and compatibility identity."""

    directory: Path
    manifest: dict[str, Any]

    @property
    def sha256(self) -> str:
        """Return the ELF checksum identifying this bootloader build."""
        artifacts = self.manifest.get("artifacts", {})
        elf = artifacts.get("elf", {}) if isinstance(artifacts, dict) else {}
        value = elf.get("sha256", "") if isinstance(elf, dict) else ""
        return str(value)


def boot_output_dir(root: Path, selection: Selection) -> Path:
    """Return ``out/<project>/boot`` or standalone ``out/boot``."""
    if selection.group is not None and selection.group_project is not None:
        return root / "out" / selection.group_project / "boot"
    return root / "out" / "boot"


def _project_config_text(selection: Selection) -> str:
    path = selection.project_root / ".config"
    return path.read_text() if path.is_file() else ""


def _inputs_digest(selection: Selection, sdk: SdkIdentity) -> str:
    digest = hashlib.sha256()
    digest.update(selection.project.chip.encode())
    if selection.project.board:
        digest.update(selection.project.board.encode())
    digest.update((sdk.sha or sdk.version).encode())
    layout = slot_layout(selection)
    for key in sorted(layout):
        digest.update(f"layout:{key}={layout[key]}\n".encode())
    digest.update(b"project-config:")
    digest.update(_project_config_text(selection).encode())
    boot_dir = selection.project_root / "boot"
    for path in sorted(p for p in boot_dir.rglob("*") if p.is_file()):
        digest.update(path.relative_to(boot_dir).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _check_compatible(manifest: dict[str, Any], selection: Selection) -> None:
    if manifest.get("chip") != selection.project.chip:
        raise ArtifactError(
            f"boot artifact chip '{manifest.get('chip')}' does not match '{selection.project.chip}'"
        )
    board = selection.project.board
    if board is not None and manifest.get("board") not in (None, board):
        raise ArtifactError(
            f"boot artifact board '{manifest.get('board')}' does not match '{board}'"
        )
    expected_layout = slot_layout(selection)
    if manifest.get("layout") != expected_layout:
        raise ArtifactError(
            f"boot artifact layout {manifest.get('layout')} does not match {expected_layout}"
        )


def _publish_boot(
    selection: Selection,
    build_dir: Path,
    output_dir: Path,
    sdk: SdkIdentity,
    inputs_sha: str,
) -> BootArtifact:
    manifest: dict[str, Any] = {
        "format": MANIFEST_FORMAT,
        "kind": BOOT_KIND,
        "project": selection.group_project if selection.group is not None else None,
        "board": selection.project.board,
        "chip": selection.project.chip,
        "sdk_version": sdk.version,
        "sdk_sha": sdk.sha,
        "inputs_sha256": inputs_sha,
        "layout": slot_layout(selection),
        "artifacts": {},
    }
    with atomic_publish_directory(output_dir) as staging:
        artifacts: dict[str, dict[str, object]] = {}
        for ext, name in (("elf", "boot.elf"), ("bin", "boot.bin"), ("map", "boot.map")):
            candidates = sorted(
                p for p in build_dir.glob(f"*.{ext}") if "CMakeFiles" not in p.parts
            )
            if not candidates:
                continue
            target = staging / name
            shutil.copy2(candidates[0], target)
            artifacts[ext] = {
                "path": name,
                "sha256": sha256_file(target),
                "size": target.stat().st_size,
            }
        if "elf" not in artifacts or "bin" not in artifacts:
            raise ArtifactError(f"boot build produced no ELF/BIN in {build_dir}")
        manifest["artifacts"] = artifacts
        (staging / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        )
        verify_manifest(manifest, staging / "manifest.json", expected_kind=BOOT_KIND)
    return BootArtifact(directory=output_dir, manifest=manifest)


def _boot_cmake_options(selection: Selection, build_rel: str, config_rel: str) -> list[str]:
    options = [
        *cmake_configure_options(build_rel, "boot"),
        f"-DSTM32_CHIP={selection.project.chip}",
        "-DSTM32_SDK=/sdk-repo/sdk",
        f"-DSTM32_DOTCONFIG=/workspace/{config_rel}",
        "-DCMAKE_BUILD_TYPE=Release",
    ]
    layout = slot_layout(selection)
    if layout["boot_size"]:
        options.append(f"-DSTM32_APP_OFFSET={layout['boot_offset']}")
        options.append(f"-DSTM32_APP_SIZE={layout['boot_size']}")
    return options


def _run_boot_build(
    selection: Selection,
    sdk: SdkIdentity,
    build_dir: Path,
    config_path: Path,
    *,
    timeout_s: float | None = None,
) -> None:
    root = selection.root
    build_rel = build_dir.resolve().relative_to(selection.project_root.resolve()).as_posix()
    config_rel = config_path.resolve().relative_to(root.resolve()).as_posix()
    workdir_rel = selection.project_root.resolve().relative_to(root.resolve()).as_posix()
    workdir = "/workspace" if workdir_rel == "." else f"/workspace/{workdir_rel}"
    cmake_options = _boot_cmake_options(selection, build_rel, config_rel)
    prefix = docker_prefix(root, sdk.root, sdk.docker_image, workdir)
    cmd = cmake_build_command(prefix, build_rel, cmake_options)
    try:
        completed = run_logged(cmd, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise BuildTimeoutError(f"boot build exceeded {timeout_s}s") from exc
    if int(getattr(completed, "returncode", 1)) != 0:
        raise ArtifactError("boot CMake build failed")


def ensure_boot(
    selection: Selection, sdk: SdkIdentity, *, timeout_s: float | None = None
) -> BootArtifact:
    """Build or reuse the single shared bootloader for all project apps."""
    output_dir = boot_output_dir(selection.root, selection)
    manifest_path = output_dir / "manifest.json"
    inputs_sha = _inputs_digest(selection, sdk)
    project_name = selection.group_project or selection.project.name
    lock_path = selection.root / ".stmtool" / "locks" / f"boot-{project_name}.lock"
    with resource_lock(lock_path):
        if manifest_path.is_file():
            existing = load_manifest(manifest_path)
            if existing.get("kind") != BOOT_KIND:
                raise ArtifactError(f"manifest {manifest_path} is not a boot artifact")
            _check_compatible(existing, selection)
            if existing.get("inputs_sha256") == inputs_sha:
                verify_manifest(existing, manifest_path, expected_kind=BOOT_KIND)
                return BootArtifact(directory=output_dir, manifest=existing)
        boot_source = selection.project_root / "boot"
        if not (boot_source / "CMakeLists.txt").is_file():
            raise ArtifactError(
                f"boot is enabled but no boot/CMakeLists.txt exists in {selection.project_root}"
            )
        base = selection.project_root / ".stmtool" / "build" / "boot" / uuid.uuid4().hex
        config_path = base / "config" / ".config"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(_project_config_text(selection))
        build_dir = base / "build"
        build_dir.mkdir(parents=True, exist_ok=True)
        _run_boot_build(selection, sdk, build_dir, config_path, timeout_s=timeout_s)
        return _publish_boot(selection, build_dir, output_dir, sdk, inputs_sha)
