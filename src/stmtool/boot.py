"""Shared project bootloader build, caching and compatibility checks."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from stmtool.artifacts import (
    MANIFEST_FORMAT,
    ArtifactError,
    SdkIdentity,
    docker_prefix,
    load_manifest,
    sha256_file,
)
from stmtool.config import Selection, write_merged_config

BOOT_KIND = "boot"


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


def _inputs_digest(selection: Selection, sdk: SdkIdentity) -> str:
    digest = hashlib.sha256()
    digest.update(selection.project.chip.encode())
    digest.update((sdk.sha or sdk.version).encode())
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


def _publish_boot(
    selection: Selection,
    build_dir: Path,
    output_dir: Path,
    sdk: SdkIdentity,
    inputs_sha: str,
) -> BootArtifact:
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "format": MANIFEST_FORMAT,
        "kind": BOOT_KIND,
        "project": selection.group_project if selection.group is not None else None,
        "board": selection.project.board,
        "chip": selection.project.chip,
        "sdk_version": sdk.version,
        "sdk_sha": sdk.sha,
        "inputs_sha256": inputs_sha,
        "artifacts": {},
    }
    artifacts: dict[str, dict[str, object]] = {}
    for ext, name in (("elf", "boot.elf"), ("bin", "boot.bin"), ("map", "boot.map")):
        candidates = sorted(p for p in build_dir.glob(f"*.{ext}") if "CMakeFiles" not in p.parts)
        if not candidates:
            continue
        target = output_dir / name
        shutil.copy2(candidates[0], target)
        artifacts[ext] = {
            "path": name,
            "sha256": sha256_file(target),
            "size": target.stat().st_size,
        }
    if "elf" not in artifacts or "bin" not in artifacts:
        raise ArtifactError(f"boot build produced no ELF/BIN in {build_dir}")
    manifest["artifacts"] = artifacts
    (output_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return BootArtifact(directory=output_dir, manifest=manifest)


def _run_boot_build(
    selection: Selection,
    sdk: SdkIdentity,
    build_dir: Path,
    config_path: Path,
    workdir_rel: str,
) -> None:
    root = selection.root
    build_rel = build_dir.resolve().relative_to(selection.project_root.resolve()).as_posix()
    config_rel = config_path.resolve().relative_to(root.resolve()).as_posix()
    workdir = "/workspace" if workdir_rel == "." else f"/workspace/{workdir_rel}"
    script = (
        f"cmake -G Ninja -B {build_rel} -S boot -DSTM32_CHIP={selection.project.chip}"
        " -DSTM32_SDK=/sdk-repo/sdk"
        f" -DSTM32_DOTCONFIG=/workspace/{config_rel} -DCMAKE_BUILD_TYPE=Release"
        f" && cmake --build {build_rel}"
    )
    cmd = docker_prefix(root, sdk.root, sdk.docker_image, workdir)
    cmd.extend(["bash", "-c", script])
    completed = subprocess.run(cmd, check=False)
    if int(getattr(completed, "returncode", 1)) != 0:
        raise ArtifactError("boot CMake build failed")


def ensure_boot(selection: Selection, sdk: SdkIdentity) -> BootArtifact:
    """Build or reuse the single shared bootloader for all project apps."""
    output_dir = boot_output_dir(selection.root, selection)
    manifest_path = output_dir / "manifest.json"
    inputs_sha = _inputs_digest(selection, sdk)
    if manifest_path.is_file():
        existing = load_manifest(manifest_path)
        if existing.get("kind") != BOOT_KIND:
            raise ArtifactError(f"manifest {manifest_path} is not a boot artifact")
        _check_compatible(existing, selection)
        if existing.get("inputs_sha256") == inputs_sha:
            elf = existing.get("artifacts", {}).get("elf", {}).get("path")
            if isinstance(elf, str) and (output_dir / elf).is_file():
                return BootArtifact(directory=output_dir, manifest=existing)
    boot_source = selection.project_root / "boot"
    if not (boot_source / "CMakeLists.txt").is_file():
        raise ArtifactError(
            f"boot is enabled but no boot/CMakeLists.txt exists in {selection.project_root}"
        )
    base = selection.project_root / ".stmtool" / "build" / "boot"
    config_path = write_merged_config(selection, base)
    build_dir = base / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    workdir_rel = selection.project_root.resolve().relative_to(selection.root.resolve()).as_posix()
    _run_boot_build(selection, sdk, build_dir, config_path, workdir_rel)
    return _publish_boot(selection, build_dir, output_dir, sdk, inputs_sha)
