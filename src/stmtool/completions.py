"""Shell-completion callbacks for stmtool CLI options."""

from __future__ import annotations

from typing import Any

from stmtool.project import (
    load_board_catalog,
    load_chip_catalog,
    resolve_sdk_root,
    template_names,
)

_CHIPS = [
    "STM32F401CC",
    "STM32F401CE",
    "STM32F401RE",
    "STM32F405RG",
    "STM32F407VE",
    "STM32F407VG",
    "STM32F411CE",
    "STM32F411RE",
    "STM32F412VG",
    "STM32F429VI",
    "STM32F429ZI",
    "STM32F439VI",
    "STM32F439ZI",
    "STM32F446RE",
    "STM32G0B1CC",
]

_FLASH_TOOLS = ["stlink", "openocd", "pyocd", "jlink"]


def complete_chip(incomplete: str) -> list[str]:
    """Autocomplete chips from the selected SDK catalog with legacy fallback."""
    chips = list(_CHIPS)
    try:
        catalog = load_chip_catalog(resolve_sdk_root())
        if catalog:
            chips = catalog
    except (RuntimeError, OSError, ImportError, ValueError):
        pass
    return [c for c in chips if c.startswith(incomplete.upper())]


def complete_board(incomplete: str) -> list[str]:
    """Autocomplete boards from the selected SDK board catalog."""
    try:
        boards = load_board_catalog(resolve_sdk_root())
    except (RuntimeError, OSError, ImportError, ValueError):
        return []
    return sorted(name for name in boards if name.startswith(incomplete))


def _context_chip(ctx: Any) -> str | None:
    params = getattr(ctx, "params", None)
    if isinstance(params, dict):
        chip = params.get("chip")
        if isinstance(chip, str) and chip:
            return chip
    tokens = [str(token) for token in (getattr(ctx, "args", None) or [])]
    tokens += [str(token) for token in (getattr(ctx, "protected_args", None) or [])]
    for index, token in enumerate(tokens):
        if token == "--chip" and index + 1 < len(tokens):
            return str(tokens[index + 1])
        if token.startswith("--chip="):
            return token.split("=", 1)[1]
    return None


def complete_template(incomplete: str, chip: str | None = None) -> list[str]:
    """Autocomplete project template names; falls back to ``blink`` on error."""
    try:
        return template_names(resolve_sdk_root(), incomplete, chip)
    except (RuntimeError, OSError, ImportError):
        return ["blink"]


def complete_template_cli(ctx: Any, args: list[str], incomplete: str) -> list[str]:
    """Typer callback wrapper that reads the already chosen ``--chip``."""
    del args
    return complete_template(incomplete, chip=_context_chip(ctx))


def complete_flash_tool(incomplete: str) -> list[str]:
    """Autocomplete supported flash-tool identifiers."""
    return [tool for tool in _FLASH_TOOLS if tool.startswith(incomplete)]
