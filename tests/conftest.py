"""Shared pytest fixtures for the stmtool test suite."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture
def tmp_sdk_root(tmp_path: Path) -> Path:
    """Build a minimal directory layout that ``_is_sdk_root`` accepts."""
    sdk = tmp_path / "sdk-fake"
    (sdk / "sdk").mkdir(parents=True)
    (sdk / "templates").mkdir()
    return sdk


@pytest.fixture
def tmp_template_dir(tmp_sdk_root: Path) -> Path:
    """Create a single ``blink``-style template under ``tmp_sdk_root``."""
    tpl = tmp_sdk_root / "templates" / "bare-metal" / "blink"
    tpl.mkdir(parents=True)
    (tpl / "template.toml").write_text(
        '[template]\nname = "blink"\ndescription = "LED blink demo"\ncategory = "bare-metal"\n'
    )
    (tpl / "CMakeLists.txt.template").write_text(
        "project(@PROJECT_NAME@)\nset(STM32_CHIP @STM32_CHIP@)\nset(SDK_VERSION @SDK_VERSION@)\n"
    )
    (tpl / "main.cpp").write_text("int main() { return 0; }\n")
    return tpl


@pytest.fixture
def project_workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Cd into a clean temporary directory for the duration of the test."""
    monkeypatch.chdir(tmp_path)
    yield tmp_path


@pytest.fixture
def stmsdk_env(tmp_sdk_root: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point ``STMSDK_PATH`` at ``tmp_sdk_root`` for the test."""
    monkeypatch.setenv("STMSDK_PATH", str(tmp_sdk_root))
    yield tmp_sdk_root
    monkeypatch.delenv("STMSDK_PATH", raising=False)


@pytest.fixture
def clean_stmtool_lang(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force English locale so message assertions are stable."""
    monkeypatch.setenv("STMTOOL_LANG", "en")
    os.environ["STMTOOL_LANG"] = "en"


@pytest.fixture
def family_sdk(tmp_path: Path) -> Path:
    """SDK checkout with family-scoped templates (f4/g0 layout)."""
    sdk = tmp_path / "sdk-family"
    (sdk / "sdk").mkdir(parents=True)
    templates = sdk / "templates"
    specs = [
        ("f4", "blink", "blink", "bare-metal", "stm32f4"),
        ("f4", "blink-rtos", "blink-rtos", "freertos", "stm32f4"),
        ("f4", "unit-test-demo", "unit-test-demo", "bare-metal", "stm32f4"),
        ("g0", "blink", "blink", "bare-metal", "stm32g0"),
    ]
    for top, dirname, name, category, family in specs:
        tpl = templates / top / dirname
        tpl.mkdir(parents=True)
        (tpl / "template.toml").write_text(
            f'[template]\nname = "{name}"\ndescription = "{name} demo"\n'
            f'category = "{category}"\nfamilies = ["{family}"]\n'
        )
        (tpl / "CMakeLists.txt.template").write_text(
            f"# family {family}\nproject(@PROJECT_NAME@)\n"
        )
        (tpl / "main.cpp").write_text(f"// template {top}/{dirname}\nint main() {{ return 0; }}\n")
        (tpl / "AGENTS.md.template").write_text(
            f"# @PROJECT_NAME@\nTemplate {top}/{dirname} for @STM32_CHIP@.\n"
        )
        if (top, dirname) == ("f4", "blink-rtos"):
            (tpl / "defconfig").write_text("CONFIG_STM32_USE_FREERTOS=y\n")
    return sdk


@pytest.fixture
def family_sdk_env(family_sdk: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point ``STMSDK_PATH`` at the family-scoped template fixture."""
    monkeypatch.setenv("STMSDK_PATH", str(family_sdk))
    yield family_sdk
    monkeypatch.delenv("STMSDK_PATH", raising=False)
