"""Typed TOML model for ``stmproject.toml``, ``stmgroup.toml`` and app manifests."""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


class ManifestError(ValueError):
    """Raised when a project or group manifest is invalid or ambiguous."""


@dataclass(frozen=True)
class AppManifest:
    """Typed representation of ``app/<name>/app.toml``."""

    name: str
    description: str = ""
    depends_managers: tuple[str, ...] = ()
    depends_sensors: tuple[str, ...] = ()
    depends_algorithms: tuple[str, ...] = ()
    config_base: str | None = None
    config_fragment: str | None = None


@dataclass(frozen=True)
class ToolingSettings:
    """SDK, flashing, QEMU and bootloader settings of a project."""

    sdk_version: str = "develop"
    flash_tool: str = "stlink"
    qemu_model: str | None = None
    boot_enabled: bool = False


@dataclass(frozen=True)
class ProjectManifest:
    """Typed representation of ``stmproject.toml``."""

    name: str
    chip: str
    root: Path
    board: str | None = None
    apps: tuple[str, ...] = ()
    default_app: str | None = None
    tooling: ToolingSettings = ToolingSettings()

    @property
    def sdk_version(self) -> str:
        """Return the SDK ref declared for the project."""
        return self.tooling.sdk_version

    @property
    def flash_tool(self) -> str:
        """Return the configured flashing tool."""
        return self.tooling.flash_tool

    @property
    def qemu_model(self) -> str | None:
        """Return the default QEMU model, if configured."""
        return self.tooling.qemu_model

    @property
    def boot_enabled(self) -> bool:
        """Return whether the project enables a shared bootloader."""
        return self.tooling.boot_enabled


@dataclass(frozen=True)
class GroupManifest:
    """Typed representation of ``stmgroup.toml``."""

    name: str
    projects: tuple[str, ...]
    root: Path
    default_project: str | None = None
    sdk_version: str | None = None


@dataclass(frozen=True)
class Selection:
    """Resolved project/app/group selection for a command invocation."""

    root: Path
    project_root: Path
    project: ProjectManifest
    app_name: str | None
    app_dir: Path | None
    app: AppManifest | None
    group: GroupManifest | None

    @property
    def legacy(self) -> bool:
        """Return true when the selection uses the single-target legacy path."""
        return self.app_name is None

    @property
    def group_project(self) -> str | None:
        """Return the project entry name inside a group, if any."""
        if self.group is None:
            return None
        return self.project.name


def load_config(path: Path = Path("stmproject.toml")) -> dict[str, Any]:
    """Load and return the parsed contents of an ``stmproject.toml`` file."""
    with open(path, "rb") as f:
        return cast(dict[str, Any], tomllib.load(f))


def _require_table(data: Mapping[str, Any], key: str, origin: Path) -> dict[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ManifestError(f"{origin}: [{key}] must be a table")
    return cast(dict[str, Any], value)


def _string_list(table: Mapping[str, Any], key: str, origin: Path) -> tuple[str, ...]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ManifestError(f"{origin}: '{key}' must be a list of strings")
    items = [cast(str, item) for item in value]
    if len(set(items)) != len(items):
        raise ManifestError(f"{origin}: duplicate entries in '{key}'")
    return tuple(items)


def _check_keys(table: Mapping[str, Any], allowed: set[str], origin: Path, section: str) -> None:
    unknown = sorted(set(table) - allowed)
    if unknown:
        raise ManifestError(f"{origin}: unknown keys in [{section}]: {', '.join(unknown)}")


def load_group(path: Path) -> GroupManifest:
    """Load and validate a group manifest from ``stmgroup.toml`` or its directory."""
    manifest_path = path / "stmgroup.toml" if path.is_dir() else path
    if not manifest_path.is_file():
        raise ManifestError(f"group manifest not found: {manifest_path}")
    try:
        data = load_config(manifest_path)
    except tomllib.TOMLDecodeError as exc:
        raise ManifestError(f"{manifest_path}: invalid TOML: {exc}") from exc
    _check_keys(data, {"group", "sdk", "shared"}, manifest_path, "root")
    group = _require_table(data, "group", manifest_path)
    _check_keys(group, {"name", "projects", "default_project"}, manifest_path, "group")
    root = manifest_path.parent
    name = group.get("name", root.name)
    if not isinstance(name, str) or not name:
        raise ManifestError(f"{manifest_path}: [group].name must be a non-empty string")
    projects = _string_list(group, "projects", manifest_path)
    if not projects:
        raise ManifestError(f"{manifest_path}: [group].projects must not be empty")
    default_project = group.get("default_project")
    if default_project is not None and default_project not in projects:
        raise ManifestError(
            f"{manifest_path}: default_project '{default_project}' is not in projects"
        )
    sdk_section = _require_table(data, "sdk", manifest_path)
    sdk_version = sdk_section.get("version")
    if sdk_version is not None and not isinstance(sdk_version, str):
        raise ManifestError(f"{manifest_path}: [sdk].version must be a string")
    return GroupManifest(
        name=name,
        projects=projects,
        root=root,
        default_project=default_project,
        sdk_version=sdk_version,
    )


def load_app(app_dir: Path, expected_name: str | None = None) -> AppManifest:
    """Load and validate an app manifest (or synthesize defaults when absent)."""
    manifest_path = app_dir / "app.toml"
    name = expected_name or app_dir.name
    if not manifest_path.is_file():
        return AppManifest(name=name)
    try:
        data = load_config(manifest_path)
    except tomllib.TOMLDecodeError as exc:
        raise ManifestError(f"{manifest_path}: invalid TOML: {exc}") from exc
    _check_keys(data, {"app"}, manifest_path, "root")
    app = _require_table(data, "app", manifest_path)
    _check_keys(
        app,
        {"name", "description", "depends", "config"},
        manifest_path,
        "app",
    )
    declared_name = app.get("name", name)
    if not isinstance(declared_name, str) or not declared_name:
        raise ManifestError(f"{manifest_path}: [app].name must be a non-empty string")
    if expected_name is not None and declared_name != expected_name:
        raise ManifestError(
            f"{manifest_path}: app name '{declared_name}' does not match directory "
            f"'{expected_name}'"
        )
    description = app.get("description", "")
    if not isinstance(description, str):
        raise ManifestError(f"{manifest_path}: [app].description must be a string")
    depends = _require_table(app, "depends", manifest_path)
    _check_keys(depends, {"managers", "sensors", "algorithms"}, manifest_path, "app.depends")
    config = _require_table(app, "config", manifest_path)
    _check_keys(config, {"base", "fragment"}, manifest_path, "app.config")
    base = config.get("base")
    fragment = config.get("fragment")
    if base is not None and not isinstance(base, str):
        raise ManifestError(f"{manifest_path}: [app.config].base must be a string")
    if fragment is not None and not isinstance(fragment, str):
        raise ManifestError(f"{manifest_path}: [app.config].fragment must be a string")
    return AppManifest(
        name=declared_name,
        description=description,
        depends_managers=_string_list(depends, "managers", manifest_path),
        depends_sensors=_string_list(depends, "sensors", manifest_path),
        depends_algorithms=_string_list(depends, "algorithms", manifest_path),
        config_base=base,
        config_fragment=fragment,
    )


def _discover_app_dirs(project_root: Path) -> tuple[str, ...]:
    app_root = project_root / "app"
    if not app_root.is_dir():
        return ()
    names: list[str] = []
    for child in sorted(app_root.iterdir()):
        if child.is_dir() and ((child / "app.toml").is_file() or (child / "main.cpp").is_file()):
            names.append(child.name)
    return tuple(names)


def _parse_project_name(project: dict[str, Any], root: Path, origin: Path) -> str:
    name = project.get("name", root.name)
    if not isinstance(name, str) or not name:
        raise ManifestError(f"{origin}: [project].name must be a non-empty string")
    return name


def _resolve_board(project: dict[str, Any], target: dict[str, Any], origin: Path) -> str | None:
    project_board = project.get("board")
    target_board = target.get("board")
    if project_board is not None and target_board is not None and project_board != target_board:
        raise ManifestError(f"{origin}: conflicting boards in [project] and [target]")
    board = project_board if project_board is not None else target_board
    if board is not None and not isinstance(board, str):
        raise ManifestError(f"{origin}: board must be a string")
    return board


def _resolve_apps(
    project: dict[str, Any], root: Path, origin: Path
) -> tuple[tuple[str, ...], str | None]:
    if "apps" in project:
        apps = _string_list(project, "apps", origin)
        app_root = root / "app"
        for app_name in apps:
            if not (app_root / app_name).is_dir():
                raise ManifestError(
                    f"{origin}: declared app '{app_name}' has no directory app/{app_name}"
                )
    else:
        apps = _discover_app_dirs(root)
    default_app = project.get("default_app")
    if default_app is not None:
        if not isinstance(default_app, str):
            raise ManifestError(f"{origin}: [project].default_app must be a string")
        if apps and default_app not in apps:
            raise ManifestError(
                f"{origin}: default_app '{default_app}' is not in apps: {', '.join(apps)}"
            )
    return apps, default_app


def _parse_tooling(
    data: dict[str, Any], origin: Path, group: GroupManifest | None
) -> ToolingSettings:
    sdk_section = _require_table(data, "sdk", origin)
    _check_keys(sdk_section, {"version"}, origin, "sdk")
    flash_section = _require_table(data, "flash", origin)
    _check_keys(flash_section, {"tool"}, origin, "flash")
    qemu_section = _require_table(data, "qemu", origin)
    _check_keys(qemu_section, {"model"}, origin, "qemu")
    boot_section = _require_table(data, "boot", origin)
    _check_keys(boot_section, {"enabled"}, origin, "boot")

    sdk_version = sdk_section.get("version")
    if sdk_version is None and group is not None:
        sdk_version = group.sdk_version
    if sdk_version is None:
        sdk_version = "develop"
    if not isinstance(sdk_version, str) or not sdk_version:
        raise ManifestError(f"{origin}: [sdk].version must be a string")
    flash_tool = flash_section.get("tool", "stlink")
    if not isinstance(flash_tool, str) or not flash_tool:
        raise ManifestError(f"{origin}: [flash].tool must be a string")
    qemu_model = qemu_section.get("model")
    if qemu_model is not None and not isinstance(qemu_model, str):
        raise ManifestError(f"{origin}: [qemu].model must be a string")
    boot_enabled = boot_section.get("enabled", False)
    if not isinstance(boot_enabled, bool):
        raise ManifestError(f"{origin}: [boot].enabled must be a boolean")
    return ToolingSettings(
        sdk_version=sdk_version,
        flash_tool=flash_tool,
        qemu_model=qemu_model,
        boot_enabled=boot_enabled,
    )


def load_project(path: Path, group: GroupManifest | None = None) -> ProjectManifest:
    """Load and validate a project manifest from a file or project directory."""
    manifest_path = path / "stmproject.toml" if path.is_dir() else path
    if not manifest_path.is_file():
        raise ManifestError(f"project manifest not found: {manifest_path}")
    try:
        data = load_config(manifest_path)
    except tomllib.TOMLDecodeError as exc:
        raise ManifestError(f"{manifest_path}: invalid TOML: {exc}") from exc
    _check_keys(data, {"project", "target", "sdk", "flash", "qemu", "boot"}, manifest_path, "root")
    root = manifest_path.parent
    project = _require_table(data, "project", manifest_path)
    _check_keys(project, {"name", "board", "apps", "default_app"}, manifest_path, "project")
    target = _require_table(data, "target", manifest_path)
    _check_keys(target, {"chip", "board"}, manifest_path, "target")
    name = _parse_project_name(project, root, manifest_path)
    chip = target.get("chip")
    if not isinstance(chip, str) or not chip:
        raise ManifestError(f"{manifest_path}: [target].chip is required")
    board = _resolve_board(project, target, manifest_path)
    apps, default_app = _resolve_apps(project, root, manifest_path)
    tooling = _parse_tooling(data, manifest_path, group)
    return ProjectManifest(
        name=name,
        chip=chip.upper(),
        root=root,
        board=board,
        apps=apps,
        default_app=default_app,
        tooling=tooling,
    )


def _find_manifest_upwards(start: Path) -> tuple[Path | None, Path | None]:
    current = start.resolve()
    for parent in (current, *current.parents):
        group = parent / "stmgroup.toml"
        project = parent / "stmproject.toml"
        if group.is_file():
            return parent, None
        if project.is_file():
            return _find_group_root(parent), parent
    return None, None


def _find_group_root(start: Path) -> Path | None:
    current = start.resolve()
    for parent in (current, *current.parents):
        if (parent / "stmgroup.toml").is_file():
            return parent
        if parent.parent.name == "projects" and (parent / "stmproject.toml").is_file():
            group_root = parent.parent.parent
            if (group_root / "stmgroup.toml").is_file():
                return group_root
    return None


def _select_app(project: ProjectManifest, app_name: str | None) -> tuple[str, Path, AppManifest]:
    if not project.apps:
        raise ManifestError(f"project '{project.name}' has no apps declared under app/")
    if app_name is None:
        if project.default_app is not None:
            app_name = project.default_app
        elif len(project.apps) == 1:
            app_name = project.apps[0]
        else:
            raise ManifestError(
                f"project '{project.name}' provides several apps: "
                f"{', '.join(project.apps)}; select one with --app <name> or set "
                "[project].default_app in stmproject.toml"
            )
    if app_name not in project.apps:
        raise ManifestError(
            f"unknown app '{app_name}' for project '{project.name}' "
            f"(available: {', '.join(project.apps)})"
        )
    app_dir = project.root / "app" / app_name
    return app_name, app_dir, load_app(app_dir, expected_name=app_name)


def select_target(
    cwd: Path, project_name: str | None = None, app_name: str | None = None
) -> Selection:
    """Resolve a project/app selection from a working directory."""
    cwd = cwd.resolve()
    group_path = cwd / "stmgroup.toml"
    if group_path.is_file():
        group = load_group(group_path)
        chosen = project_name or group.default_project
        if chosen is None:
            if len(group.projects) == 1:
                chosen = group.projects[0]
            else:
                raise ManifestError(
                    f"group '{group.name}' provides several projects: "
                    f"{', '.join(group.projects)}; select one with --project <name>"
                )
        if chosen not in group.projects:
            raise ManifestError(
                f"unknown project '{chosen}' in group '{group.name}' "
                f"(available: {', '.join(group.projects)})"
            )
        project_root = group.root / "src" / "projects" / chosen
        project = load_project(project_root, group=group)
        if project.name != chosen:
            raise ManifestError(
                f"project manifest name '{project.name}' does not match group entry '{chosen}'"
            )
        resolved_app_name, app_dir, app_manifest = _select_app(project, app_name)
        return Selection(
            root=group.root,
            project_root=project_root,
            project=project,
            app_name=resolved_app_name,
            app_dir=app_dir,
            app=app_manifest,
            group=group,
        )

    manifest_path = cwd / "stmproject.toml"
    if not manifest_path.is_file():
        raise ManifestError(f"no stmproject.toml or stmgroup.toml found in {cwd}")
    group_root = _find_group_root(cwd)
    parent_group = load_group(group_root) if group_root is not None else None
    project = load_project(manifest_path, group=parent_group)
    if app_name is not None or project.apps:
        resolved_app_name, app_dir, app_manifest = _select_app(project, app_name)
        return Selection(
            root=parent_group.root if parent_group is not None else project.root,
            project_root=project.root,
            project=project,
            app_name=resolved_app_name,
            app_dir=app_dir,
            app=app_manifest,
            group=parent_group,
        )
    if app_name is not None:
        raise ManifestError(f"project '{project.name}' has no apps declared under app/")
    return Selection(
        root=parent_group.root if parent_group is not None else project.root,
        project_root=project.root,
        project=project,
        app_name=None,
        app_dir=None,
        app=None,
        group=parent_group,
    )


_NOT_SET_RE = re.compile(r"^#\s*(CONFIG_[A-Za-z0-9_]+)\s+is not set\s*$")


def parse_dotconfig_text(text: str) -> dict[str, str]:
    """Parse Kconfig assignments, including ``# CONFIG_X is not set`` as ``n``."""
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        disabled = _NOT_SET_RE.match(line)
        if disabled:
            values[disabled.group(1)] = "n"
            continue
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def merged_config_text(
    selection: Selection, explicit_config: Path | None = None
) -> tuple[str, list[Path]]:
    """Merge configuration layers in SPEC-01 priority order.

    Returns the rendered ``.config`` text and the list of source files in
    application order.
    """
    layers: list[Path] = []
    project_root = selection.project_root
    if selection.app is not None and selection.app_dir is not None:
        base = project_root / ".config"
        if selection.app.config_base is not None:
            base = selection.app_dir / selection.app.config_base
        if base.is_file():
            layers.append(base)
        fragment = selection.app_dir / "config.fragment"
        if selection.app.config_fragment is not None:
            fragment = selection.app_dir / selection.app.config_fragment
        if fragment.is_file():
            layers.append(fragment)
        saved = selection.app_dir / ".config"
        if saved.is_file():
            layers.append(saved)
    else:
        legacy_config = project_root / ".config"
        if legacy_config.is_file():
            layers.append(legacy_config)
    if explicit_config is not None:
        if not explicit_config.is_file():
            raise ManifestError(f"configuration file not found: {explicit_config}")
        layers.append(explicit_config)
    merged: dict[str, str] = {}
    for layer in layers:
        for key, value in parse_dotconfig_text(layer.read_text()).items():
            merged[key] = value
    rendered = "".join(
        f"# {key} is not set\n" if value == "n" else f"{key}={value}\n"
        for key, value in merged.items()
    )
    return rendered, layers


def saved_config_path(selection: Selection) -> Path:
    """Return the file ``stmtool config`` edits for the selected app."""
    if selection.app_dir is not None:
        return selection.app_dir / ".config"
    return selection.project_root / ".config"


def write_merged_config(
    selection: Selection, base_dir: Path, explicit_config: Path | None = None
) -> Path:
    """Write the merged app configuration into ``base_dir/config/.config``."""
    config_path = base_dir / "config" / ".config"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    text, _ = merged_config_text(selection, explicit_config)
    config_path.write_text(text)
    return config_path
