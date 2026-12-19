"""Firmware artifact manifests and publication helpers."""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from stmtool.config import Selection

MANIFEST_FORMAT = "stmtool-artifact-v1"
FIRMWARE_KIND = "firmware"
QEMU_KIND = "qemu"
BOOT_KIND = "boot"
LEGACY_LOAD_ADDRESS = "0x08000000"
G0B1CC_FLASH_BASE = 0x08000000
G0B1CC_APP_A_OFFSET = 0x00008000
_HEX_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


@contextmanager
def resource_lock(lock_path: Path) -> Iterator[None]:
    """Serialize access to a shared path across threads and processes."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    key = str(lock_path.resolve())
    with _THREAD_LOCKS_GUARD:
        thread_lock = _THREAD_LOCKS.setdefault(key, threading.Lock())
    with thread_lock, open(lock_path, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def atomic_publish_directory(destination: Path) -> Iterator[Path]:
    """Yield a unique staging directory and replace ``destination`` atomically.

    If the caller raises before leaving the context, or the final rename fails,
    the previous ``destination`` is restored and the staging tree is removed.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    lock_path = destination.parent / f".{destination.name}.lock"
    with resource_lock(lock_path):
        staging = Path(
            tempfile.mkdtemp(prefix=f".{destination.name}.staging.", dir=destination.parent)
        )
        backup: Path | None = None
        committed = False
        try:
            yield staging
            if not staging.is_dir():
                raise ArtifactError(f"publication staging directory missing: {staging}")
            if destination.exists():
                backup = destination.parent / f".{destination.name}.old.{uuid.uuid4().hex}"
                destination.rename(backup)
            try:
                staging.rename(destination)
            except OSError as exc:
                if backup is not None and backup.exists() and not destination.exists():
                    backup.rename(destination)
                    backup = None
                raise ArtifactError(f"failed to replace {destination}: {exc}") from exc
            committed = True
        finally:
            if not committed:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
                if backup is not None and backup.exists():
                    if not destination.exists():
                        backup.rename(destination)
                    else:
                        shutil.rmtree(backup, ignore_errors=True)
            elif backup is not None and backup.exists():
                shutil.rmtree(backup, ignore_errors=True)


class ArtifactError(ValueError):
    """Raised when an artifact set is missing, ambiguous or incompatible."""


class BuildTimeoutError(TimeoutError):
    """Raised when a build or boot subprocess exceeds its deadline."""


def run_logged(cmd: list[str], *, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    """Run a child process, copying its output to stderr instead of stdout."""
    completed = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    for stream in (getattr(completed, "stdout", ""), getattr(completed, "stderr", "")):
        if stream:
            sys.stderr.write(stream)
            if not stream.endswith("\n"):
                sys.stderr.write("\n")
    sys.stderr.flush()
    return completed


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
    if len(candidates) > 1:
        names = ", ".join(candidate.name for candidate in candidates)
        raise ArtifactError(f"ambiguous {extension} artifacts in {build_dir}: {names}")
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


def cmake_configure_options(build_rel: str, source: str | None = None) -> list[str]:
    """Return base CMake configure options for an isolated in-container build."""
    options = ["-G", "Ninja", "-B", build_rel]
    if source is not None:
        options.extend(["-S", source])
    return options


_CMAKE_BUILD_SCRIPT = """set -eu
build_dir="$1"
shift
verbose="$1"
shift
cmake "$@"
if [ "$verbose" = "1" ]; then
  cmake --build "$build_dir" --verbose
else
  cmake --build "$build_dir"
fi
"""


def cmake_build_command(
    docker_cmd: list[str],
    build_rel: str,
    cmake_args: list[str],
    *,
    verbose: bool = False,
) -> list[str]:
    """Extend a ``docker run`` prefix with CMake configure and build positional arguments."""
    cmd = list(docker_cmd)
    cmd.extend(
        [
            "bash",
            "-c",
            _CMAKE_BUILD_SCRIPT,
            "stmtool-cmake",
            build_rel,
            "1" if verbose else "0",
            *cmake_args,
        ]
    )
    return cmd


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

    Publication goes to a unique sibling staging directory and replaces the
    previous set only after all files were copied and verified, so a failed
    build or replacement error never damages the last successful set.
    """
    if not isinstance(load_address, str) or not _HEX_ADDRESS_RE.match(load_address):
        raise ArtifactError(f"invalid load_address '{load_address}'")
    manifest: dict[str, Any] = {}
    with atomic_publish_directory(destination) as staging:
        artifacts = _collect_artifacts(build_dir, staging)
        manifest = {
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
        (staging / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        )
        verify_manifest(manifest, staging / "manifest.json", expected_kind=FIRMWARE_KIND)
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


def _expected_artifact_names(kind: str) -> frozenset[str]:
    if kind == FIRMWARE_KIND:
        return frozenset({"elf", "bin"})
    if kind == QEMU_KIND:
        return frozenset({"elf"})
    if kind == BOOT_KIND:
        return frozenset({"elf", "bin"})
    return frozenset()


def _verify_artifact_entry(base: Path, manifest_path: Path, name: str, entry: object) -> Path:
    if not isinstance(name, str) or not isinstance(entry, dict):
        raise ArtifactError(f"manifest {manifest_path} has invalid artifact entry '{name}'")
    relative = entry.get("path")
    if not isinstance(relative, str) or not relative:
        raise ArtifactError(f"manifest {manifest_path} has invalid path for '{name}'")
    candidate_ref = Path(relative)
    if candidate_ref.is_absolute() or any(part in ("", ".", "..") for part in candidate_ref.parts):
        raise ArtifactError(
            f"artifact '{name}' path '{relative}' escapes artifact directory {base}"
        )
    candidate = (base / candidate_ref).resolve()
    if candidate == base or base not in candidate.parents:
        raise ArtifactError(f"artifact '{name}' path '{relative}' does not belong to {base}")
    if not candidate.is_file():
        raise ArtifactError(f"manifest artifact '{name}' is missing: {candidate}")
    expected_sha = entry.get("sha256")
    if not isinstance(expected_sha, str) or not _SHA256_RE.match(expected_sha):
        raise ArtifactError(f"manifest {manifest_path} has invalid sha256 for '{name}'")
    if sha256_file(candidate) != expected_sha:
        raise ArtifactError(f"artifact '{name}' checksum mismatch: {candidate}")
    expected_size = entry.get("size")
    if expected_size is not None:
        if (
            not isinstance(expected_size, int)
            or isinstance(expected_size, bool)
            or expected_size < 0
        ):
            raise ArtifactError(f"manifest {manifest_path} has invalid size for '{name}'")
        if candidate.stat().st_size != expected_size:
            raise ArtifactError(f"artifact '{name}' size mismatch: {candidate}")
    return candidate


def verify_manifest(
    manifest: dict[str, Any],
    manifest_path: Path,
    *,
    expected_kind: str | None = None,
) -> dict[str, Path]:
    """Verify artifact ownership, checksums and sizes; return resolved paths."""
    kind = manifest.get("kind")
    if not isinstance(kind, str) or not kind:
        raise ArtifactError(f"manifest {manifest_path} has no kind")
    if expected_kind is not None and kind != expected_kind:
        raise ArtifactError(
            f"manifest {manifest_path} kind '{kind}' is not a {expected_kind} artifact"
        )
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict) or not artifacts:
        raise ArtifactError(f"manifest {manifest_path} has no artifacts table")
    missing = _expected_artifact_names(kind) - set(artifacts)
    if missing:
        raise ArtifactError(
            f"manifest {manifest_path} is missing required artifacts: {', '.join(sorted(missing))}"
        )
    base = manifest_path.parent.resolve()
    return {
        name: _verify_artifact_entry(base, manifest_path, name, entry)
        for name, entry in artifacts.items()
    }


def slot_layout(selection: Selection) -> dict[str, int | str]:
    """Return the boot/app flash slot layout for the selection's chip."""
    chip = selection.project.chip.upper()
    if selection.project.boot_enabled and chip == "STM32G0B1CC":
        return {
            "boot_offset": 0,
            "boot_size": 32 * 1024,
            "app_offset": G0B1CC_APP_A_OFFSET,
            "app_size": 96 * 1024,
            "slot": "app-a",
        }
    return {
        "boot_offset": 0,
        "boot_size": 0,
        "app_offset": 0,
        "app_size": 0,
        "slot": "direct",
    }


def expected_load_address(selection: Selection) -> str:
    """Return the flash load address for the selection's memory map."""
    offset = slot_layout(selection)["app_offset"]
    if isinstance(offset, int) and offset:
        return f"0x{G0B1CC_FLASH_BASE + offset:08x}"
    return LEGACY_LOAD_ADDRESS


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
    paths = verify_manifest(manifest, manifest_path, expected_kind=FIRMWARE_KIND)
    bin_path = paths.get("bin")
    if bin_path is None:
        raise ArtifactError(f"manifest {manifest_path} has no binary artifact")
    address = manifest.get("load_address")
    if not isinstance(address, str) or not _HEX_ADDRESS_RE.match(address):
        raise ArtifactError(f"manifest {manifest_path} has invalid load_address")
    return bin_path, address


def _scan_manifests(root: Path) -> tuple[list[Path], list[Path]]:
    firmware: list[Path] = []
    qemu: list[Path] = []
    out = root / "out"
    if not out.is_dir():
        return firmware, qemu
    for path in sorted(out.glob("**/manifest.json")):
        try:
            data = load_manifest(path)
        except ArtifactError:
            continue
        kind = data.get("kind")
        if kind == FIRMWARE_KIND:
            firmware.append(path)
        elif kind == QEMU_KIND:
            qemu.append(path)
    return firmware, qemu


def _missing_manifest_error(root: Path, selection: Selection, manifest_path: Path) -> ArtifactError:
    firmware, qemu = _scan_manifests(root)
    if len(firmware) > 1:
        dirs = ", ".join(str(path.parent) for path in firmware)
        return ArtifactError(
            f"ambiguous hardware firmware sets found in out/: {dirs}; "
            "select one project/app and run 'stmtool build'"
        )
    if len(firmware) == 1:
        return ArtifactError(
            f"no firmware manifest at {manifest_path}; found hardware firmware set at "
            f"{firmware[0].parent}; select the matching project/app or rebuild"
        )
    if qemu:
        return ArtifactError("only QEMU artifacts found; flash requires a hardware firmware set")
    qemu_dir = publish_dir(root, selection).parent / "qemu"
    if qemu_dir.exists():
        return ArtifactError("only QEMU artifacts found; flash requires a hardware firmware set")
    return ArtifactError(f"no firmware manifest at {manifest_path}; run 'stmtool build' first")


def resolve_flash_image(root: Path, selection: Selection) -> FlashImage:
    """Resolve the hardware image for a selection from its manifest."""
    manifest_path = manifest_path_for(root, selection)
    if not manifest_path.is_file():
        raise _missing_manifest_error(root, selection, manifest_path)
    manifest = load_manifest(manifest_path)
    kind = manifest.get("kind")
    if kind == QEMU_KIND:
        raise ArtifactError(
            f"manifest {manifest_path} describes a QEMU image, not a hardware firmware set"
        )
    if kind != FIRMWARE_KIND:
        raise ArtifactError(f"manifest kind '{kind}' is not a flashable firmware image")
    _validate_identity(manifest, selection)
    bin_path, address = _resolve_bin(manifest, manifest_path)
    expected = expected_load_address(selection)
    if int(address, 16) != int(expected, 16):
        raise ArtifactError(
            f"manifest load_address '{address}' does not match memory map '{expected}' "
            f"for {selection.project.chip}"
        )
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
