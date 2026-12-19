"""Tests for stmtool autocomplete callbacks."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from stmtool.completions import (
    complete_chip,
    complete_flash_tool,
    complete_template,
    complete_template_cli,
)


def test_complete_chip_prefix_match() -> None:
    suggestions = complete_chip("STM32F407")
    assert "STM32F407VE" in suggestions
    assert "STM32F407VG" in suggestions
    assert all(s.startswith("STM32F407") for s in suggestions)


def test_complete_chip_case_insensitive() -> None:
    suggestions = complete_chip("stm32f411")
    assert "STM32F411CE" in suggestions
    assert "STM32F411RE" in suggestions


def test_complete_chip_no_match_returns_empty() -> None:
    assert complete_chip("STM99") == []


def test_complete_flash_tool_prefix_match() -> None:
    assert complete_flash_tool("st") == ["stlink"]
    assert "openocd" in complete_flash_tool("o")


def test_complete_flash_tool_empty_returns_all() -> None:
    assert set(complete_flash_tool("")) == {"stlink", "openocd", "pyocd", "jlink"}


def test_complete_template_falls_back_on_resolve_error() -> None:
    with patch(
        "stmtool.completions.resolve_sdk_root",
        side_effect=RuntimeError("SDK not found"),
    ):
        assert complete_template("bl") == ["blink"]


def test_complete_template_scans_template_dir(tmp_template_dir: Path) -> None:
    sdk_root = tmp_template_dir.parents[2]
    with patch("stmtool.completions.resolve_sdk_root", return_value=sdk_root):
        result = complete_template("bl")
    assert result == ["blink"]


def test_complete_template_filters_by_prefix(tmp_template_dir: Path) -> None:
    sdk_root = tmp_template_dir.parents[2]
    with patch("stmtool.completions.resolve_sdk_root", return_value=sdk_root):
        assert complete_template("xyz") == []


def test_complete_chip_reads_sdk_catalog(tmp_path: Path) -> None:
    sdk = tmp_path / "sdk"
    (sdk / "sdk").mkdir(parents=True)
    (sdk / "templates").mkdir()
    (sdk / "sdk" / "chips.json").write_text(
        '{"families": {"stm32g0": {"supported": true, "chips": ["STM32G0B1CC"]}},'
        ' "x": {"supported": false, "chips": ["STM32X000XX"]}}'
    )
    with patch("stmtool.completions.resolve_sdk_root", return_value=sdk):
        result = complete_chip("STM32G0")
    assert result == ["STM32G0B1CC"]


def test_complete_board_reads_catalog_and_fallback(tmp_path: Path) -> None:
    from stmtool.completions import complete_board
    from stmtool.project import load_board_catalog, validate_chip_supported

    sdk = tmp_path / "sdk"
    (sdk / "sdk").mkdir(parents=True)
    (sdk / "templates").mkdir()
    assert load_board_catalog(sdk) == {}
    validate_chip_supported(sdk, "STM32ANYXX")
    (sdk / "sdk" / "boards.json").write_text(
        '{"boards": {"f4-discovery": {"chip": "STM32F407VG"}}}'
    )
    with patch("stmtool.completions.resolve_sdk_root", return_value=sdk):
        assert complete_board("f4") == ["f4-discovery"]
    validate_chip_supported(sdk, "STM32F407VG")
    (sdk / "sdk" / "chips.json").write_text(
        '{"families": {"stm32f4": {"supported": true, "chips": ["STM32F407VG"]}}}'
    )
    validate_chip_supported(sdk, "STM32F407VG")
    with pytest.raises(ValueError, match="not supported"):
        validate_chip_supported(sdk, "STM32G0B1CC")


def test_complete_template_filters_by_chip_family(family_sdk: Path) -> None:
    with patch("stmtool.completions.resolve_sdk_root", return_value=family_sdk):
        assert complete_template("", chip="STM32F407VG") == [
            "blink",
            "blink-rtos",
            "unit-test-demo",
        ]
        assert complete_template("", chip="STM32G0B1CC") == ["blink"]


def test_complete_template_without_chip_deduplicates_names(family_sdk: Path) -> None:
    with patch("stmtool.completions.resolve_sdk_root", return_value=family_sdk):
        assert complete_template("bl") == ["blink", "blink-rtos"]


def test_complete_template_cli_reads_chip_from_context(family_sdk: Path) -> None:
    class _Ctx:
        def __init__(self) -> None:
            self.params: dict[str, str] = {"chip": "STM32G0B1CC"}
            self.args: list[str] = []

    with patch("stmtool.completions.resolve_sdk_root", return_value=family_sdk):
        assert complete_template_cli(_Ctx(), [], "") == ["blink"]
