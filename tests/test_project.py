"""Tests for ``stmtool.project`` template instantiation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from stmtool.project import (
    _is_sdk_root,
    chip_family,
    create_project,
    discover_template,
    list_templates,
    resolve_sdk_root,
)


def test_is_sdk_root_requires_sdk_and_templates(tmp_path: Path) -> None:
    assert not _is_sdk_root(tmp_path)
    (tmp_path / "sdk").mkdir()
    assert not _is_sdk_root(tmp_path)
    (tmp_path / "templates").mkdir()
    assert _is_sdk_root(tmp_path)


def test_list_templates_reads_metadata(tmp_template_dir: Path) -> None:
    sdk_root = tmp_template_dir.parents[2]
    items = list_templates(sdk_root)
    assert len(items) == 1
    assert items[0] == {
        "name": "blink",
        "description": "LED blink demo",
        "category": "bare-metal",
        "family": "*",
    }


def test_list_templates_empty_dir(tmp_sdk_root: Path) -> None:
    assert list_templates(tmp_sdk_root) == []


def test_discover_template_returns_path(tmp_template_dir: Path) -> None:
    sdk_root = tmp_template_dir.parents[2]
    found = discover_template(sdk_root, "blink")
    assert found == tmp_template_dir


def test_discover_template_unknown_raises(tmp_template_dir: Path) -> None:
    sdk_root = tmp_template_dir.parents[2]
    with pytest.raises(RuntimeError, match="nonexistent"):
        discover_template(sdk_root, "nonexistent")


def test_resolve_sdk_root_honors_env(stmsdk_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert resolve_sdk_root() == stmsdk_env


def _silence_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent ``git init`` in create_project from spawning a real subprocess."""

    def fake_run(*args: Any, **kwargs: Any) -> Any:
        class _Result:
            returncode = 0

        return _Result()

    monkeypatch.setattr("stmtool.project.subprocess.run", fake_run)


def test_create_project_substitutes_tokens(
    tmp_template_dir: Path,
    stmsdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _silence_git(monkeypatch)
    out = create_project("demo", "STM32F407VG", "blink")
    assert out == project_workdir / "demo"
    cmakefile = out / "CMakeLists.txt"
    assert cmakefile.exists()
    content = cmakefile.read_text()
    assert "project(demo)" in content
    assert "STM32_CHIP STM32F407VG" in content
    assert "SDK_VERSION develop" in content


def test_create_project_copies_cpp_into_src(
    tmp_template_dir: Path,
    stmsdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _silence_git(monkeypatch)
    out = create_project("demo", "STM32F407VG", "blink")
    assert (out / "src" / "main.cpp").read_text().startswith("int main()")


def test_create_project_rejects_invalid_chip(
    tmp_template_dir: Path,
    stmsdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _silence_git(monkeypatch)
    with pytest.raises(ValueError, match="BAD_CHIP"):
        create_project("demo", "BAD_CHIP", "blink")


def test_create_project_refuses_existing_dir(
    tmp_template_dir: Path,
    stmsdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _silence_git(monkeypatch)
    (project_workdir / "demo").mkdir()
    with pytest.raises(FileExistsError):
        create_project("demo", "STM32F407VG", "blink")


def test_create_project_defaults_generate_agents_and_claude_import(
    tmp_template_dir: Path,
    stmsdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_template_dir / "AGENTS.md.template").write_text(
        "# @PROJECT_NAME@ for @STM32_CHIP@ on @SDK_VERSION@\n"
    )
    _silence_git(monkeypatch)
    out = create_project("demo", "STM32F407VG", "blink", sdk_version="0.2.4")
    agents = out / "AGENTS.md"
    claude = out / "CLAUDE.md"
    assert agents.exists()
    assert agents.read_text() == "# demo for STM32F407VG on 0.2.4\n"
    assert claude.read_text() == "@AGENTS.md\n"
    assert not (out / "AGENTS.md.template").exists()
    assert not (out / "CLAUDE.md.template").exists()


def test_create_project_reads_legacy_claude_template_as_agents(
    tmp_template_dir: Path,
    stmsdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_template_dir / "CLAUDE.md.template").write_text("# @PROJECT_NAME@ for @STM32_CHIP@\n")
    _silence_git(monkeypatch)
    out = create_project("demo", "STM32F407VG", "blink")
    assert (out / "AGENTS.md").read_text() == "# demo for STM32F407VG\n"
    assert (out / "CLAUDE.md").read_text() == "@AGENTS.md\n"
    assert "demo for STM32F407VG" not in (out / "CLAUDE.md").read_text()


def test_create_project_without_instruction_template_writes_short_agents(
    tmp_template_dir: Path,
    stmsdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _silence_git(monkeypatch)
    out = create_project("demo", "STM32F407VG", "blink")
    agents = (out / "AGENTS.md").read_text()
    assert "# demo" in agents
    assert "STM32F407VG" in agents
    assert "stmtool build" in agents
    assert "stmtool test" in agents
    assert (out / "CLAUDE.md").read_text() == "@AGENTS.md\n"


def test_create_project_prefers_agents_template_over_claude_template(
    tmp_template_dir: Path,
    stmsdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_template_dir / "AGENTS.md.template").write_text("# agents for @PROJECT_NAME@\n")
    (tmp_template_dir / "CLAUDE.md.template").write_text("# claude for @PROJECT_NAME@\n")
    _silence_git(monkeypatch)
    out = create_project("demo", "STM32F407VG", "blink")
    agents = (out / "AGENTS.md").read_text()
    assert agents == "# agents for demo\n"
    assert "claude" not in agents
    assert (out / "CLAUDE.md").read_text() == "@AGENTS.md\n"


def test_create_project_with_claude_matches_default(
    tmp_template_dir: Path,
    stmsdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_template_dir / "AGENTS.md.template").write_text("# @PROJECT_NAME@\n")
    _silence_git(monkeypatch)
    first = project_workdir / "first"
    second = project_workdir / "second"
    first.mkdir()
    second.mkdir()
    monkeypatch.chdir(first)
    default = create_project("demo", "STM32F407VG", "blink")
    monkeypatch.chdir(second)
    flagged = create_project("demo", "STM32F407VG", "blink", with_claude=True)
    assert (default / "CLAUDE.md").read_text() == "@AGENTS.md\n"
    assert (flagged / "CLAUDE.md").read_text() == (default / "CLAUDE.md").read_text()
    assert (flagged / "AGENTS.md").read_text() == (default / "AGENTS.md").read_text()


def test_create_project_writes_dotconfig_from_defconfig(
    tmp_template_dir: Path,
    stmsdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _silence_git(monkeypatch)
    (tmp_template_dir / "defconfig").write_text("CONFIG_STM32_USE_DRIVERS=y\n")
    out = create_project("demo", "STM32F407VG", "blink")
    dotconfig = out / ".config"
    assert dotconfig.read_text() == "CONFIG_STM32_USE_DRIVERS=y\n"
    assert not (out / "defconfig").exists()


def test_create_project_rejects_family_mismatch(
    tmp_template_dir: Path,
    stmsdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _silence_git(monkeypatch)
    (tmp_template_dir / "template.toml").write_text(
        '[template]\nname = "blink"\ndescription = "d"\n'
        'category = "bare-metal"\nfamilies = ["stm32f4"]\n'
    )
    with pytest.raises(ValueError, match="STM32G070RB"):
        create_project("demo", "STM32G070RB", "blink")


def test_create_project_accepts_matching_family(
    tmp_template_dir: Path,
    stmsdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _silence_git(monkeypatch)
    (tmp_template_dir / "template.toml").write_text(
        '[template]\nname = "blink"\ndescription = "d"\n'
        'category = "bare-metal"\nfamilies = ["stm32f4"]\n'
    )
    out = create_project("demo", "STM32F407VG", "blink")
    assert out.is_dir()


def test_create_project_wildcard_family_accepts_any_chip(
    tmp_template_dir: Path,
    stmsdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _silence_git(monkeypatch)
    (tmp_template_dir / "template.toml").write_text(
        '[template]\nname = "blink"\ndescription = "d"\ncategory = "bare-metal"\nfamilies = ["*"]\n'
    )
    out = create_project("demo", "STM32G070RB", "blink")
    assert out.is_dir()


def test_list_templates_reports_families(family_sdk_env: Path) -> None:
    items = list_templates(family_sdk_env)
    assert [(item["family"], item["name"]) for item in items] == [
        ("stm32f4", "blink"),
        ("stm32f4", "blink-rtos"),
        ("stm32f4", "unit-test-demo"),
        ("stm32g0", "blink"),
    ]


@pytest.mark.parametrize(
    ("chip", "top", "dirname"),
    [
        ("STM32F407VG", "f4", "blink"),
        ("STM32G0B1CC", "g0", "blink"),
    ],
)
def test_create_project_resolves_blink_by_chip_family(
    family_sdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
    chip: str,
    top: str,
    dirname: str,
) -> None:
    _silence_git(monkeypatch)
    out = create_project("demo", chip, "blink")
    cmake = (out / "CMakeLists.txt").read_text()
    assert f"# family {chip_family(chip)}" in cmake
    main = (out / "src" / "main.cpp").read_text()
    assert f"template {top}/{dirname}" in main
    agents = (out / "AGENTS.md").read_text()
    assert f"Template {top}/{dirname} for {chip}." in agents


def test_discover_template_rejects_name_from_other_family(family_sdk_env: Path) -> None:
    with pytest.raises(RuntimeError, match="stm32g0"):
        discover_template(family_sdk_env, "blink-rtos", "stm32g0")
    with pytest.raises(RuntimeError, match="blink-rtos"):
        create_project("demo", "STM32G0B1CC", "blink-rtos")


def test_create_project_resolves_blink_rtos_for_f4(
    family_sdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _silence_git(monkeypatch)
    out = create_project("rtos-demo", "STM32F407VG", "blink-rtos")
    assert "template f4/blink-rtos" in (out / "src" / "main.cpp").read_text()
    assert "CONFIG_STM32_USE_FREERTOS=y" in (out / ".config").read_text()


def test_old_sdk_template_names_still_resolve(
    tmp_template_dir: Path,
    stmsdk_env: Path,
    project_workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy = tmp_template_dir.parents[1] / "freertos" / "blink"
    legacy.mkdir(parents=True)
    (legacy / "template.toml").write_text(
        '[template]\nname = "freertos-blink"\ndescription = "rtos"\n'
        'category = "freertos"\nfamilies = ["*"]\n'
    )
    (legacy / "main.cpp").write_text("int main() { return 0; }\n")
    _silence_git(monkeypatch)
    out = create_project("legacy-rtos", "STM32F407VG", "freertos-blink")
    assert out.is_dir()
    assert discover_template(stmsdk_env, "blink") == tmp_template_dir
    assert discover_template(stmsdk_env, "freertos-blink") == legacy
