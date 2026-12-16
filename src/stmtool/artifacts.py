"""Firmware artifact manifests and publication helpers."""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from stmtool.config import Selection

MANIFEST_FORMAT = "stmtool-artifact-v1"
FIRMWARE_KIND = "firmware"
QEMU_KIND = "qemu"
LEGACY_LOAD_ADDRESS = "0x08000000"


class ArtifactError(ValueError):
    """Raised when an artifact set is missing, ambiguous or incompatible."""


@dataclass(frozen=True)
class PublishSet:
    """Published firmware files and the manifest that describes them."""

    directory: Path
    manifest_path: Path
    manifest: dict[str, Any]


def sha256_file(path: Path) -> str:
    """Return the hex SHA-256 of a file."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def publish_dir(root: Path, selection: Selection) -> Path:
    """Return the firmware publication directory for a selection."""
    suffix = Path("firmware")
    if selection.group is not None and selection.group_project is not None:
        return root / "out" / selection.group_project / (selection.app_name or "app") / suffix
    return root / "out" / (selection.app_name or "legacy") / suffix


def manifest_path_for(root: Path, selection: Selection) -> Path:
    """Return the manifest path expected for a selection."""
    return publish_dir(root, selection) / "manifest.json"


def _copy_if_exists(source: Path, destination: Path, canonical: str) -> dict[str, object] | None:
    if not source.is_file():
        return None
    target = destination / canonical
    shutil.copy2(source, target)
    return {"path": canonical, "sha256": sha256_file(target), "size": target.stat().st_size}


def _find_artifact(build_dir: Path, extension: str) -> Path | None:
    preferred = build_dir / f"firmware{extension}"
    if preferred.is_file():
        return preferred
    candidates = sorted(
        candidate
        for candidate in build_dir.glob(f"*{extension}")
        if candidate.is_file() and "CMakeFiles" not in candidate.parts
    )
    return candidates[0] if candidates else None


@dataclass(frozen=True)
class ArtifactIdentity:
    """Project and build identity written into ``manifest.json``."""

    project: str | None
    app: str | None
    chip: str
    board: str | None
    sdk_version: str
    sdk_sha: str | None
    build_type: str


@dataclass(frozen=True)
class SdkIdentity:
    """SDK checkout identity recorded in artifacts and manifests."""

    root: Path
    version: str
    sha: str | None
    docker_image: str = ""


def docker_prefix(
    workspace: Path, sdk_root: Path, docker_image: str, workdir: str = "/workspace"
) -> list[str]:
    """Return the common ``docker run`` prefix mounting workspace and SDK."""
    return [
        "docker",
        "run",
        "--rm",
        "-v",
        f"{workspace}:/workspace",
        "-v",
        f"{sdk_root}:/sdk-repo:ro",
        "-w",
        workdir,
        docker_image,
    ]


def _collect_artifacts(build_dir: Path, staging: Path) -> dict[str, dict[str, object]]:
    sources = {
        "elf": (_find_artifact(build_dir, ".elf"), "firmware.elf"),
        "bin": (_find_artifact(build_dir, ".bin"), "firmware.bin"),
        "map": (_find_artifact(build_dir, ".map"), "firmware.map"),
    }
    if sources["elf"][0] is None or sources["bin"][0] is None:
        raise ArtifactError(f"build produced no ELF/BIN in {build_dir}")
    artifacts: dict[str, dict[str, object]] = {}
    for name, (source, canonical) in sources.items():
        if source is None:
            continue
        info = _copy_if_exists(source, staging, canonical)
        if info is not None:
            artifacts[name] = info
    return artifacts


def publish_firmware(
    build_dir: Path,
    destination: Path,
    identity: ArtifactIdentity,
    load_address: str = LEGACY_LOAD_ADDRESS,
    boot_sha: str | None = None,
) -> PublishSet:
    """Publish ELF/BIN/MAP from ``build_dir`` and write ``manifest.json``.

    Publication goes to a temporary sibling directory first and replaces the
    previous set only after all files were copied, so a failed build never
    damages the last successful artifact set.
    """
    staging = destination.with_name(destination.name + ".staging")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    artifacts = _collect_artifacts(build_dir, staging)
    manifest: dict[str, Any] = {
        "format": MANIFEST_FORMAT,
        "kind": FIRMWARE_KIND,
        "project": identity.project,
        "app": identity.app,
        "board": identity.board,
        "chip": identity.chip,
        "sdk_version": identity.sdk_version,
        "sdk_sha": identity.sdk_sha,
        "build_type": identity.build_type,
        "load_address": load_address,
        "artifacts": artifacts,
    }
    if boot_sha is not None:
        manifest["boot_sha256"] = boot_sha
    (staging / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    backup = destination.with_name(destination.name + ".old")
    shutil.rmtree(backup, ignore_errors=True)
    if destination.exists():
        destination.rename(backup)
    staging.rename(destination)
    shutil.rmtree(backup, ignore_errors=True)
    return PublishSet(
        directory=destination,
        manifest_path=destination / "manifest.json",
        manifest=manifest,
    )


def load_manifest(path: Path) -> dict[str, Any]:
    """Load and lightly validate an artifact manifest."""
    if not path.is_file():
        raise ArtifactError(f"artifact manifest not found: {path}")
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ArtifactError(f"invalid artifact manifest {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ArtifactError(f"invalid artifact manifest {path}: not an object")
    if data.get("format") != MANIFEST_FORMAT:
        raise ArtifactError(f"unsupported artifact manifest format in {path}")
    return cast(dict[str, Any], data)


@dataclass(frozen=True)
class FlashImage:
    """Resolved image ready to be handed to a flash programmer."""

    bin_path: Path
    address: str
    manifest: dict[str, Any] | None
    legacy: bool


def _validate_identity(manifest: dict[str, Any], selection: Selection) -> None:
    if selection.app_name and manifest.get("app") not in (None, selection.app_name):
        raise ArtifactError(
            f"manifest app '{manifest.get('app')}' does not match '{selection.app_name}'"
        )
    if selection.project.name and manifest.get("project") not in (None, selection.project.name):
        raise ArtifactError(
            f"manifest project '{manifest.get('project')}' does not match "
            f"'{selection.project.name}'"
        )
    if manifest.get("chip") != selection.project.chip:
        raise ArtifactError(
            f"manifest chip '{manifest.get('chip')}' does not match '{selection.project.chip}'"
        )
    board = selection.project.board
    if board is not None and manifest.get("board") not in (None, board):
        raise ArtifactError(f"manifest board '{manifest.get('board')}' does not match '{board}'")


def _resolve_bin(manifest: dict[str, Any], manifest_path: Path) -> tuple[Path, str]:
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict) or "bin" not in artifacts:
        raise ArtifactError(f"manifest {manifest_path} has no binary artifact")
    bin_info = artifacts["bin"]
    if not isinstance(bin_info, dict):
        raise ArtifactError(f"manifest {manifest_path} has invalid bin entry")
    bin_name = bin_info.get("path")
    if not isinstance(bin_name, str):
        raise ArtifactError(f"manifest {manifest_path} has invalid bin path")
    bin_path = manifest_path.parent / bin_name
    if not bin_path.is_file():
        raise ArtifactError(f"manifest binary is missing: {bin_path}")
    expected_sha = bin_info.get("sha256")
    if isinstance(expected_sha, str) and sha256_file(bin_path) != expected_sha:
        raise ArtifactError(f"binary checksum mismatch: {bin_path}")
    address = manifest.get("load_address")
    if not isinstance(address, str) or not address.startswith("0x"):
        raise ArtifactError(f"manifest {manifest_path} has invalid load_address")
    return bin_path, address


def resolve_flash_image(root: Path, selection: Selection) -> FlashImage:
    """Resolve the hardware image for a selection from its manifest."""
    manifest_path = manifest_path_for(root, selection)
    if not manifest_path.is_file():
        qemu_dir = publish_dir(root, selection).parent / "qemu"
        if qemu_dir.exists():
            raise ArtifactError("only QEMU artifacts found; flash requires a hardware firmware set")
        raise ArtifactError(f"no firmware manifest at {manifest_path}; run 'stmtool build' first")
    manifest = load_manifest(manifest_path)
    kind = manifest.get("kind")
    if kind != FIRMWARE_KIND:
        raise ArtifactError(f"manifest kind '{kind}' is not a flashable firmware image")
    _validate_identity(manifest, selection)
    bin_path, address = _resolve_bin(manifest, manifest_path)
    return FlashImage(bin_path=bin_path, address=address, manifest=manifest, legacy=False)


def resolve_legacy_bin(root: Path) -> FlashImage:
    """Resolve the legacy ``out/*.bin`` image (single-target projects)."""
    bins = sorted((root / "out").glob("*.bin"))
    if not bins:
        raise ArtifactError("no .bin file found in out/. Run 'stmtool build' first.")
    if len(bins) > 1:
        names = ", ".join(path.name for path in bins)
        raise ArtifactError(
            f"several .bin files found in out/: {names}; use a project/app manifest"
        )
    return FlashImage(
        bin_path=bins[0],
        address=LEGACY_LOAD_ADDRESS,
        manifest=None,
        legacy=True,
    )
