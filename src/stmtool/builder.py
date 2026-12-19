"""Isolated build planning and artifact publication."""

from __future__ import annotations

import shlex
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from stmtool.artifacts import (
    ArtifactIdentity,
    BuildTimeoutError,
    SdkIdentity,
    cmake_build_command,
    cmake_configure_options,
    docker_prefix,
    expected_load_address,
    publish_dir,
    publish_firmware,
    resource_lock,
    run_logged,
    slot_layout,
)
from stmtool.boot import ensure_boot
from stmtool.config import (
    ManifestError,
    Selection,
    merged_config_text,
    select_target,
)


class BuildPlanError(ValueError):
    """Raised when a build cannot be planned from the current project."""


@dataclass(frozen=True)
class SelectionOptions:
    """Project/app/configuration selection passed on the command line."""

    project: str | None = None
    app: str | None = None
    explicit_config: Path | None = None


@dataclass(frozen=True)
class BuildMode:
    """Chip and mode toggles of a build invocation."""

    chip_override: str | None = None
    build_type: str = "Debug"
    verbose: bool = False
    clean: bool = False


@dataclass(frozen=True)
class BuildOptions:
    """Command-line options that influence one isolated build."""

    selection: SelectionOptions = SelectionOptions()
    mode: BuildMode = BuildMode()
    sdk_version: str = "develop"
    sdk_sha: str | None = None


@dataclass(frozen=True)
class BuildPaths:
    """Filesystem locations of one planned build."""

    project_dir: Path
    workdir_rel: str
    build_dir: Path
    build_rel: str
    publish_dir: Path | None
    config_path: Path | None


@dataclass(frozen=True)
class BuildFlags:
    """Chip and mode flags of a planned build."""

    chip: str
    build_type: str
    verbose: bool
    legacy: bool


@dataclass(frozen=True)
class BuildPlan:
    """Everything needed to execute one isolated project/app build."""

    root: Path
    selection: Selection | None
    paths: BuildPaths
    flags: BuildFlags
    sdk: SdkIdentity
    config_sources: tuple[Path, ...]

    @property
    def chip(self) -> str:
        """Return the target chip of the plan."""
        return self.flags.chip

    @property
    def build_type(self) -> str:
        """Return the CMake build type of the plan."""
        return self.flags.build_type

    @property
    def verbose(self) -> bool:
        """Return whether verbose build output was requested."""
        return self.flags.verbose

    @property
    def legacy(self) -> bool:
        """Return true for the legacy single-target build route."""
        return self.flags.legacy

    @property
    def build_dir(self) -> Path:
        """Return the host build directory."""
        return self.paths.build_dir

    @property
    def build_rel(self) -> str:
        """Return the build directory relative to the workspace root."""
        return self.paths.build_rel

    @property
    def publish_dir(self) -> Path | None:
        """Return the publication directory, if the build publishes."""
        return self.paths.publish_dir

    @property
    def config_path(self) -> Path | None:
        """Return the effective config file passed to CMake."""
        return self.paths.config_path

    @property
    def workdir_rel(self) -> str:
        """Return the project workdir relative to the workspace root."""
        return self.paths.workdir_rel


def _rel(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _app_build_root(root: Path, project: str, app: str) -> Path:
    return root / ".stmtool" / "build" / project / app


def _plan_chip_override(cwd: Path, options: BuildOptions, sdk: SdkIdentity) -> BuildPlan:
    out = cwd / "out"
    if options.mode.clean:
        shutil.rmtree(out, ignore_errors=True)
    paths = BuildPaths(
        project_dir=cwd,
        workdir_rel=".",
        build_dir=out,
        build_rel="out",
        publish_dir=None,
        config_path=None,
    )
    flags = BuildFlags(
        chip=(options.mode.chip_override or "").upper(),
        build_type=options.mode.build_type,
        verbose=options.mode.verbose,
        legacy=True,
    )
    return BuildPlan(root=cwd, selection=None, paths=paths, flags=flags, sdk=sdk, config_sources=())


def _plan_legacy(selection: Selection, options: BuildOptions, sdk: SdkIdentity) -> BuildPlan:
    out = selection.root / "out"
    if options.mode.clean:
        shutil.rmtree(out, ignore_errors=True)
    config_path: Path | None = None
    sources: tuple[Path, ...] = ()
    if options.selection.explicit_config is not None:
        text, layers = merged_config_text(selection, options.selection.explicit_config)
        sources = tuple(layers)
        config_dir = selection.root / ".stmtool" / "config" / uuid.uuid4().hex
        config_dir.mkdir(parents=True, exist_ok=True)
        config_path = config_dir / "legacy.config"
        config_path.write_text(text)
    paths = BuildPaths(
        project_dir=selection.project_root,
        workdir_rel=_rel(selection.project_root, selection.root),
        build_dir=out,
        build_rel="out",
        publish_dir=None,
        config_path=config_path,
    )
    flags = BuildFlags(
        chip=(options.mode.chip_override or selection.project.chip).upper(),
        build_type=options.mode.build_type,
        verbose=options.mode.verbose,
        legacy=True,
    )
    return BuildPlan(
        root=selection.root,
        selection=selection,
        paths=paths,
        flags=flags,
        sdk=sdk,
        config_sources=sources,
    )


def _plan_app(selection: Selection, options: BuildOptions, sdk: SdkIdentity) -> BuildPlan:
    project_name = options.selection.project
    if project_name is None:
        project_name = selection.group_project or selection.project.name
    app_name = selection.app_name or options.selection.app or "app"
    text, layers = merged_config_text(selection, options.selection.explicit_config)
    root_base = _app_build_root(selection.project_root, project_name, app_name)
    if options.mode.clean:
        shutil.rmtree(root_base, ignore_errors=True)
    base = root_base / uuid.uuid4().hex
    config_path = base / "config" / ".config"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(text)
    build_dir = base / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    paths = BuildPaths(
        project_dir=selection.project_root,
        workdir_rel=_rel(selection.project_root, selection.root),
        build_dir=build_dir,
        build_rel=_rel(build_dir, selection.project_root),
        publish_dir=publish_dir(selection.root, selection),
        config_path=config_path,
    )
    flags = BuildFlags(
        chip=(options.mode.chip_override or selection.project.chip).upper(),
        build_type=options.mode.build_type,
        verbose=options.mode.verbose,
        legacy=False,
    )
    return BuildPlan(
        root=selection.root,
        selection=selection,
        paths=paths,
        flags=flags,
        sdk=sdk,
        config_sources=tuple(layers),
    )


def plan_build(cwd: Path, options: BuildOptions, sdk: SdkIdentity) -> BuildPlan:
    """Plan one build, preserving the legacy single-target route."""
    cwd = cwd.resolve()
    try:
        selection = select_target(
            cwd, project_name=options.selection.project, app_name=options.selection.app
        )
    except ManifestError:
        if options.mode.chip_override is None:
            raise
        return _plan_chip_override(cwd, options, sdk)
    if selection.legacy:
        return _plan_legacy(selection, options, sdk)
    return _plan_app(selection, options, sdk)


def build_command(plan: BuildPlan, docker_image: str) -> tuple[list[str], str]:
    """Return the Docker command and a display form of the CMake command."""
    cmake_options = cmake_configure_options(
        plan.paths.build_rel, None if plan.flags.legacy else "."
    )
    cmake_options.extend(
        [
            f"-DSTM32_CHIP={plan.flags.chip}",
            "-DSTM32_SDK=/sdk-repo/sdk",
        ]
    )
    if plan.paths.config_path is not None:
        config_rel = _rel(plan.paths.config_path, plan.root)
        cmake_options.append(f"-DSTM32_DOTCONFIG=/workspace/{config_rel}")
    cmake_options.append(f"-DCMAKE_BUILD_TYPE={plan.flags.build_type}")
    if not plan.flags.legacy and plan.selection is not None and plan.selection.app_name:
        cmake_options.append(f"-DSTM32_APP={plan.selection.app_name}")
        layout = slot_layout(plan.selection)
        if layout["app_offset"] or layout["app_size"]:
            cmake_options.append(f"-DSTM32_APP_OFFSET={layout['app_offset']}")
            if layout["app_size"]:
                cmake_options.append(f"-DSTM32_APP_SIZE={layout['app_size']}")
    workdir = (
        "/workspace" if plan.paths.workdir_rel == "." else f"/workspace/{plan.paths.workdir_rel}"
    )
    prefix = docker_prefix(plan.root, plan.sdk.root, docker_image, workdir)
    docker_cmd = cmake_build_command(
        prefix,
        plan.paths.build_rel,
        cmake_options,
        verbose=plan.flags.verbose,
    )
    return docker_cmd, shlex.join(["cmake", *cmake_options])


def _publish_plan(plan: BuildPlan, boot_sha: str | None) -> None:
    if plan.paths.publish_dir is None or plan.selection is None:
        return
    selection = plan.selection
    project_name = selection.group_project if selection.group is not None else None
    identity = ArtifactIdentity(
        project=project_name,
        app=selection.app_name,
        chip=plan.flags.chip,
        board=selection.project.board,
        sdk_version=plan.sdk.version,
        sdk_sha=plan.sdk.sha,
        build_type=plan.flags.build_type,
    )
    publish_firmware(
        plan.paths.build_dir,
        plan.paths.publish_dir,
        identity,
        load_address=expected_load_address(selection),
        boot_sha=boot_sha,
    )


def _boot_sha_for_plan(plan: BuildPlan, timeout_s: float | None) -> str | None:
    if plan.selection is None or not plan.selection.project.boot_enabled:
        return None
    boot = ensure_boot(plan.selection, plan.sdk, timeout_s=timeout_s)
    return boot.sha256


def run_build(plan: BuildPlan, docker_image: str, *, timeout_s: float | None = None) -> int:
    """Execute a planned build; publish only a successful artifact set."""
    started = time.monotonic()
    boot_sha = _boot_sha_for_plan(plan, timeout_s)
    remaining: float | None = None
    if timeout_s is not None:
        remaining = timeout_s - (time.monotonic() - started)
        if remaining <= 0:
            raise BuildTimeoutError(f"build exceeded {timeout_s}s")
    docker_cmd, _ = build_command(plan, docker_image)
    try:
        if plan.legacy:
            lock = plan.root / ".stmtool" / "locks" / "legacy-build.lock"
            with resource_lock(lock):
                completed = run_logged(docker_cmd, timeout=remaining)
        else:
            completed = run_logged(docker_cmd, timeout=remaining)
    except subprocess.TimeoutExpired as exc:
        raise BuildTimeoutError(f"build exceeded {timeout_s}s") from exc
    code = int(getattr(completed, "returncode", 1))
    if code == 0:
        _publish_plan(plan, boot_sha)
    return code
