"""Tests for manifest and app configuration resolution."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from stmtool.config import (
    ManifestError,
    load_config,
    load_group,
    load_project,
    merged_config_text,
    select_target,
)

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


def test_load_config_parses_target_chip(tmp_path: Path) -> None:
    cfg = tmp_path / "stmproject.toml"
    cfg.write_text('[target]\nchip = "STM32F407VG"\n')
    data = load_config(cfg)
    assert data["target"]["chip"] == "STM32F407VG"


def test_load_config_parses_sdk_version(tmp_path: Path) -> None:
    cfg = tmp_path / "stmproject.toml"
    cfg.write_text('[sdk]\nversion = "0.1.3"\n')
    data = load_config(cfg)
    assert data["sdk"]["version"] == "0.1.3"


def test_load_config_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "does-not-exist.toml")


def test_load_config_invalid_toml_raises(tmp_path: Path) -> None:
    cfg = tmp_path / "stmproject.toml"
    cfg.write_text("this is = not = valid toml\n")
    with pytest.raises(tomllib.TOMLDecodeError):
        load_config(cfg)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_standalone_project_legacy_manifest(tmp_path: Path) -> None:
    _write(
        tmp_path / "stmproject.toml",
        '[sdk]\nversion = "develop"\n\n[target]\nchip = "STM32F407VG"\n',
    )
    selection = select_target(tmp_path)
    assert selection.legacy
    assert selection.project.chip == "STM32F407VG"
    assert selection.app_name is None
    assert selection.group is None


def test_standalone_project_multiple_apps_and_default(tmp_path: Path) -> None:
    _write(
        tmp_path / "stmproject.toml",
        '[project]\nname = "board"\nboard = "f4-discovery"\n'
        'apps = ["app", "factory"]\ndefault_app = "factory"\n'
        '[target]\nchip = "STM32F407VG"\n',
    )
    _write(tmp_path / "app" / "app" / "main.cpp", "int main() {}\n")
    _write(tmp_path / "app" / "factory" / "main.cpp", "int main() {}\n")
    selection = select_target(tmp_path)
    assert not selection.legacy
    assert selection.app_name == "factory"
    assert selection.app is not None
    assert selection.app.name == "factory"


def test_multiple_apps_without_default_is_ambiguous(tmp_path: Path) -> None:
    _write(
        tmp_path / "stmproject.toml",
        '[project]\napps = ["app", "factory"]\n[target]\nchip = "STM32F407VG"\n',
    )
    _write(tmp_path / "app" / "app" / "main.cpp", "int main() {}\n")
    _write(tmp_path / "app" / "factory" / "main.cpp", "int main() {}\n")
    with pytest.raises(ManifestError, match="several apps: app, factory"):
        select_target(tmp_path)
    selection = select_target(tmp_path, app_name="app")
    assert selection.app_name == "app"


def test_arbitrary_directory_and_app_names(tmp_path: Path) -> None:
    _write(
        tmp_path / "stmproject.toml",
        '[project]\nname = "my-controller"\ndefault_app = "some-name"\n'
        '[target]\nchip = "STM32G0B1CC"\n',
    )
    _write(tmp_path / "app" / "some-name" / "app.toml", '[app]\nname = "some-name"\n')
    _write(tmp_path / "app" / "some-name" / "main.cpp", "int main() {}\n")
    selection = select_target(tmp_path)
    assert selection.project.name == "my-controller"
    assert selection.app_name == "some-name"
    assert selection.app_dir == tmp_path / "app" / "some-name"


def test_explicit_apps_rejects_missing_directory(tmp_path: Path) -> None:
    _write(
        tmp_path / "stmproject.toml",
        '[project]\napps = ["ghost"]\n[target]\nchip = "STM32F407VG"\n',
    )
    with pytest.raises(ManifestError, match="ghost"):
        load_project(tmp_path)


def test_explicit_apps_rejects_duplicate_names(tmp_path: Path) -> None:
    _write(
        tmp_path / "stmproject.toml",
        '[project]\napps = ["app", "app"]\n[target]\nchip = "STM32F407VG"\n',
    )
    _write(tmp_path / "app" / "app" / "main.cpp", "int main() {}\n")
    with pytest.raises(ManifestError, match="duplicate"):
        load_project(tmp_path)


def test_unknown_default_app_is_error(tmp_path: Path) -> None:
    _write(
        tmp_path / "stmproject.toml",
        '[project]\napps = ["app"]\ndefault_app = "other"\n[target]\nchip = "STM32F407VG"\n',
    )
    _write(tmp_path / "app" / "app" / "main.cpp", "int main() {}\n")
    with pytest.raises(ManifestError, match="default_app 'other'"):
        load_project(tmp_path)


def test_conflicting_board_declarations_are_error(tmp_path: Path) -> None:
    _write(
        tmp_path / "stmproject.toml",
        '[project]\nboard = "one"\n[target]\nchip = "STM32F407VG"\nboard = "two"\n',
    )
    with pytest.raises(ManifestError, match="conflicting boards"):
        load_project(tmp_path)


def test_unknown_top_level_key_is_error(tmp_path: Path) -> None:
    _write(
        tmp_path / "stmproject.toml",
        '[target]\nchip = "STM32F407VG"\n[weird]\nx = 1\n',
    )
    with pytest.raises(ManifestError, match="unknown keys"):
        load_project(tmp_path)


def test_group_with_two_projects(tmp_path: Path) -> None:
    _write(
        tmp_path / "stmgroup.toml",
        '[group]\nname = "printer"\ndefault_project = "controller"\n'
        'projects = ["controller", "display"]\n',
    )
    _write(
        tmp_path / "src" / "projects" / "controller" / "stmproject.toml",
        '[project]\nname = "controller"\napps = ["app", "factory"]\n'
        'default_app = "app"\n[target]\nchip = "STM32G0B1CC"\n',
    )
    for app in ("app", "factory"):
        _write(
            tmp_path / "src" / "projects" / "controller" / "app" / app / "main.cpp",
            "int main() {}\n",
        )
    _write(
        tmp_path / "src" / "projects" / "display" / "stmproject.toml",
        '[project]\nname = "display"\napps = ["app"]\n[target]\nchip = "STM32F407VG"\n',
    )
    _write(
        tmp_path / "src" / "projects" / "display" / "app" / "app" / "main.cpp",
        "int main() {}\n",
    )
    group = load_group(tmp_path)
    assert group.projects == ("controller", "display")
    selection = select_target(tmp_path)
    assert selection.group_project == "controller"
    assert selection.project.chip == "STM32G0B1CC"
    assert selection.app_name == "app"
    other = select_target(tmp_path, project_name="display", app_name="app")
    assert other.project.chip == "STM32F407VG"
    assert other.project_root == tmp_path / "src" / "projects" / "display"


def test_group_ambiguous_project_without_default(tmp_path: Path) -> None:
    _write(
        tmp_path / "stmgroup.toml",
        '[group]\nprojects = ["a", "b"]\n',
    )
    for name in ("a", "b"):
        _write(
            tmp_path / "src" / "projects" / name / "stmproject.toml",
            f'[project]\nname = "{name}"\napps = ["app"]\n[target]\nchip = "STM32F407VG"\n',
        )
        _write(
            tmp_path / "src" / "projects" / name / "app" / "app" / "main.cpp",
            "int main() {}\n",
        )
    with pytest.raises(ManifestError, match="several projects: a, b"):
        select_target(tmp_path)


def test_group_unknown_project_is_error(tmp_path: Path) -> None:
    _write(tmp_path / "stmgroup.toml", '[group]\nprojects = ["a"]\n')
    (tmp_path / "src" / "projects" / "a").mkdir(parents=True)
    _write(
        tmp_path / "src" / "projects" / "a" / "stmproject.toml",
        '[project]\nname = "a"\napps = ["app"]\n[target]\nchip = "STM32F407VG"\n',
    )
    _write(
        tmp_path / "src" / "projects" / "a" / "app" / "app" / "main.cpp",
        "int main() {}\n",
    )
    with pytest.raises(ManifestError, match="unknown project 'z'"):
        select_target(tmp_path, project_name="z")


def test_manifest_name_mismatch_in_group(tmp_path: Path) -> None:
    _write(tmp_path / "stmgroup.toml", '[group]\nprojects = ["a"]\n')
    _write(
        tmp_path / "src" / "projects" / "a" / "stmproject.toml",
        '[project]\nname = "b"\napps = ["app"]\n[target]\nchip = "STM32F407VG"\n',
    )
    _write(
        tmp_path / "src" / "projects" / "a" / "app" / "app" / "main.cpp",
        "int main() {}\n",
    )
    with pytest.raises(ManifestError, match="does not match group entry"):
        select_target(tmp_path)


def test_app_manifest_depends_and_config_layers(tmp_path: Path) -> None:
    _write(
        tmp_path / "stmproject.toml",
        '[project]\napps = ["app", "factory"]\ndefault_app = "app"\n'
        '[target]\nchip = "STM32F407VG"\n',
    )
    _write(tmp_path / ".config", "CONFIG_A=y\nCONFIG_SHARED=base\n")
    _write(tmp_path / "app" / "app" / "main.cpp", "int main() {}\n")
    _write(
        tmp_path / "app" / "factory" / "app.toml",
        '[app]\nname = "factory"\n\n[app.depends]\nalgorithms = ["gcode"]\n\n'
        '[app.config]\nfragment = "config/factory.config"\n',
    )
    _write(
        tmp_path / "app" / "factory" / "config" / "factory.config",
        "CONFIG_SHARED=factory\nCONFIG_FACTORY=y\n",
    )
    factory = select_target(tmp_path, app_name="factory")
    assert factory.app is not None
    assert factory.app.depends_algorithms == ("gcode",)
    text, layers = merged_config_text(factory)
    assert [layer.name for layer in layers] == [".config", "factory.config"]
    assert "CONFIG_SHARED=factory" in text
    assert "CONFIG_FACTORY=y" in text
    app_sel = select_target(tmp_path, app_name="app")
    app_text, _ = merged_config_text(app_sel)
    assert "CONFIG_FACTORY" not in app_text
    assert "CONFIG_SHARED=base" in app_text


def test_top_layer_not_set_disables_lower_symbol(tmp_path: Path) -> None:
    _write(
        tmp_path / "stmproject.toml",
        '[project]\napps = ["app", "factory"]\ndefault_app = "app"\n'
        '[target]\nchip = "STM32F407VG"\n',
    )
    _write(tmp_path / ".config", "CONFIG_STM32_USE_DRIVERS=y\nCONFIG_STM32_USE_SENSORS=y\n")
    _write(tmp_path / "app" / "app" / "main.cpp", "int main() {}\n")
    _write(tmp_path / "app" / "factory" / "main.cpp", "int main() {}\n")
    _write(
        tmp_path / "app" / "factory" / "config.fragment",
        "# CONFIG_STM32_USE_SENSORS is not set\n",
    )
    selection = select_target(tmp_path, app_name="factory")
    from stmtool.config import parse_dotconfig_text

    text, _ = merged_config_text(selection)
    assert "# CONFIG_STM32_USE_SENSORS is not set" in text
    assert "CONFIG_STM32_USE_SENSORS=y" not in text
    assert "CONFIG_STM32_USE_DRIVERS=y" in text
    assert parse_dotconfig_text(text)["CONFIG_STM32_USE_SENSORS"] == "n"


def test_explicit_config_overrides_fragment_and_missing_fails(tmp_path: Path) -> None:
    _write(
        tmp_path / "stmproject.toml",
        '[project]\napps = ["app"]\n[target]\nchip = "STM32F407VG"\n',
    )
    _write(tmp_path / "app" / "app" / "main.cpp", "int main() {}\n")
    _write(tmp_path / "app" / "app" / "config.fragment", "CONFIG_X=1\n")
    explicit = tmp_path / "override.config"
    explicit.write_text("CONFIG_X=2\n")
    selection = select_target(tmp_path)
    text, layers = merged_config_text(selection, explicit)
    assert layers[-1] == explicit
    assert "CONFIG_X=2" in text
    with pytest.raises(ManifestError, match="not found"):
        merged_config_text(selection, tmp_path / "missing.config")


def test_app_manifest_unknown_keys_and_name_mismatch(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    _write(app_dir / "app.toml", '[app]\nname = "other"\n')
    with pytest.raises(ManifestError, match="does not match directory"):
        from stmtool.config import load_app

        load_app(app_dir, expected_name="app")
    _write(app_dir / "app.toml", '[app]\nname = "app"\n[bogus]\nx = 1\n')
    with pytest.raises(ManifestError, match="unknown keys"):
        from stmtool.config import load_app

        load_app(app_dir, expected_name="app")


def test_group_invalid_manifest_cases(tmp_path: Path) -> None:
    _write(tmp_path / "stmgroup.toml", "[group]\nprojects = []\n")
    with pytest.raises(ManifestError, match="must not be empty"):
        load_group(tmp_path)
    _write(
        tmp_path / "stmgroup.toml",
        '[group]\nprojects = ["a"]\ndefault_project = "b"\n',
    )
    with pytest.raises(ManifestError, match="not in projects"):
        load_group(tmp_path)
    _write(tmp_path / "stmgroup.toml", "bad = = toml\n")
    with pytest.raises(ManifestError, match="invalid TOML"):
        load_group(tmp_path)


def test_manifest_type_errors(tmp_path: Path) -> None:
    _write(
        tmp_path / "stmproject.toml",
        '[project]\napps = "app"\n[target]\nchip = "STM32F407VG"\n',
    )
    with pytest.raises(ManifestError, match="list of strings"):
        load_project(tmp_path)
    _write(tmp_path / "stmproject.toml", "[target]\nboard = 5\n")
    with pytest.raises(ManifestError, match="chip is required"):
        load_project(tmp_path)
    _write(tmp_path / "stmproject.toml", '[target]\nchip = "STM32F407VG"\n[flash]\ntool = 4\n')
    with pytest.raises(ManifestError, match="flash"):
        load_project(tmp_path)
    _write(
        tmp_path / "stmproject.toml",
        '[target]\nchip = "STM32F407VG"\n[boot]\nenabled = "yes"\n',
    )
    with pytest.raises(ManifestError, match="boolean"):
        load_project(tmp_path)
