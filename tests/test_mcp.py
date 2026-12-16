"""Tests for the local MCP stdio server and shared service."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from stmtool import mcp


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _project(root: Path) -> None:
    _write(
        root / "stmproject.toml",
        '[project]\nname = "demo"\nboard = "f4-discovery"\napps = ["app", "factory"]\n'
        'default_app = "app"\n[target]\nchip = "STM32F407VG"\n',
    )
    for name in ("app", "factory"):
        _write(root / "app" / name / "main.cpp", "int main() {}\n")
        _write(root / "app" / name / "app.toml", f'[app]\nname = "{name}"\n')
    _write(root / ".config", "CONFIG_STM32_USE_DRIVERS=y\n")


def _sdk(tmp_path: Path) -> Path:
    sdk = tmp_path / "fake-sdk"
    (sdk / "sdk").mkdir(parents=True)
    (sdk / "templates").mkdir()
    (sdk / "sdk" / "boards.json").write_text(
        '{"boards": {"f4-discovery": {"chip": "STM32F407VG"}}}'
    )
    (sdk / "sdk" / "chips.json").write_text(
        '{"families": {"stm32f4": {"supported": true, "chips": ["STM32F407VG"]}}}'
    )
    return sdk


def _call(server: mcp.McpServer, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert response is not None
    result = response["result"]
    payload = json.loads(result["content"][0]["text"])
    assert isinstance(payload, dict)
    return {"is_error": result["isError"], "payload": payload}


def test_initialize_list_tools_and_clean_stdout(tmp_path: Path) -> None:
    sdk = _sdk(tmp_path)
    _project(tmp_path)
    server = mcp.McpServer(root=tmp_path, sdk_root=sdk)
    stdin = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        + "\n"
    )
    stdout = io.StringIO()
    assert server.serve(stdin, stdout) == 0
    lines = [line for line in stdout.getvalue().splitlines() if line.strip()]
    assert len(lines) == 2
    for line in lines:
        parsed = json.loads(line)
        assert parsed["jsonrpc"] == "2.0"
    tools = json.loads(lines[1])["result"]["tools"]
    names = {tool["name"] for tool in tools}
    assert {"stmtool_list_boards", "stmtool_validate", "stmtool_build"} <= names


def test_catalog_describe_and_validate(tmp_path: Path) -> None:
    sdk = _sdk(tmp_path)
    _project(tmp_path)
    server = mcp.McpServer(root=tmp_path, sdk_root=sdk)
    boards = _call(server, "stmtool_list_boards", {})
    assert "f4-discovery" in boards["payload"]["boards"]
    projects = _call(server, "stmtool_list_projects", {})
    assert projects["payload"]["projects"][0]["apps"] == ["app", "factory"]
    described = _call(server, "stmtool_describe", {"app": "app"})
    assert described["payload"]["selection"]["chip"] == "STM32F407VG"
    assert "CONFIG_STM32_USE_DRIVERS" in described["payload"]["config"]
    validated = _call(server, "stmtool_validate", {"app": "app"})
    assert validated["payload"]["valid"] is True
    doctor = _call(server, "stmtool_doctor", {})
    assert doctor["payload"]["sdk"]["revision"] is None


def test_root_escape_rejected(tmp_path: Path) -> None:
    sdk = _sdk(tmp_path)
    _project(tmp_path)
    outside = tmp_path.parent / "outside-dir"
    server = mcp.McpServer(root=tmp_path, sdk_root=sdk)
    result = _call(server, "stmtool_describe", {"cwd": str(outside)})
    assert result["is_error"] is True
    assert "escapes root" in result["payload"]["error"]


def test_read_only_rejects_build_and_flash(tmp_path: Path) -> None:
    sdk = _sdk(tmp_path)
    _project(tmp_path)
    server = mcp.McpServer(root=tmp_path, sdk_root=sdk)
    build = _call(server, "stmtool_build", {"app": "app"})
    assert build["is_error"] is True
    assert build["payload"]["status"] == "read_only"
    flash = _call(server, "stmtool_flash", {"confirm": True})
    assert flash["is_error"] is True
    assert "read-only" in flash["payload"]["error"]


def test_build_returns_structured_result_and_handles_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = _sdk(tmp_path)
    _project(tmp_path)
    server = mcp.McpServer(root=tmp_path, sdk_root=sdk, allow_write=True)

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        if cmd and cmd[0] == "docker":
            script = cmd[-1]
            build_rel = script.split("-B ", 1)[1].split(" ", 1)[0]
            root = Path(cmd[cmd.index("-v") + 1].split(":", 1)[0])
            build_dir = root / build_rel
            build_dir.mkdir(parents=True, exist_ok=True)
            (build_dir / "app.elf").write_bytes(b"elf")
            (build_dir / "app.bin").write_bytes(b"bin")
            (build_dir / "app.map").write_text("map\n")

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr("stmtool.builder.subprocess.run", fake_run)
    result = _call(server, "stmtool_build", {"app": "app"})
    assert result["is_error"] is False
    assert result["payload"]["status"] == "ok"
    assert result["payload"]["artifacts"]["app"] == "app"
    assert Path(result["payload"]["manifest"]).is_file()

    def failing_run(cmd: list[str], **_kwargs: Any) -> Any:
        class _R:
            returncode = 2

        return _R()

    monkeypatch.setattr("stmtool.builder.subprocess.run", failing_run)
    failed = _call(server, "stmtool_build", {"app": "factory"})
    assert failed["is_error"] is True
    assert failed["payload"]["returncode"] == 2


def test_build_timeout_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sdk = _sdk(tmp_path)
    _project(tmp_path)
    server = mcp.McpServer(root=tmp_path, sdk_root=sdk, allow_write=True)

    def slow_run(_seconds: float) -> int:
        import time

        time.sleep(0.2)
        return 0

    monkeypatch.setattr("stmtool.builder.run_build", lambda _plan, _image: slow_run(0.2))
    result = _call(server, "stmtool_build", {"app": "app", "timeout_s": 0})
    assert result["is_error"] is True
    assert result["payload"]["status"] == "timeout"


def test_flash_plan_rejects_qemu_and_accepts_confirmed_flash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = _sdk(tmp_path)
    _project(tmp_path)
    qemu_dir = tmp_path / "out" / "app" / "qemu" / "netduinoplus2"
    _write(qemu_dir / "firmware.elf", "qemu")
    server = mcp.McpServer(root=tmp_path, sdk_root=sdk, allow_write=True)
    plan = _call(server, "stmtool_flash_plan", {"app": "app"})
    assert plan["is_error"] is True
    assert "QEMU" in plan["payload"]["error"]
    firmware = tmp_path / "out" / "app" / "firmware"
    _write(firmware / "firmware.bin", "bin")
    import hashlib

    _write(
        firmware / "manifest.json",
        json.dumps(
            {
                "format": "stmtool-artifact-v1",
                "kind": "firmware",
                "project": "demo",
                "app": "app",
                "board": "f4-discovery",
                "chip": "STM32F407VG",
                "load_address": "0x08000000",
                "artifacts": {
                    "bin": {
                        "path": "firmware.bin",
                        "sha256": hashlib.sha256(b"bin").hexdigest(),
                    }
                },
            }
        ),
    )
    ok_plan = _call(server, "stmtool_flash_plan", {"app": "app"})
    assert ok_plan["is_error"] is False
    assert ok_plan["payload"]["address"] == "0x08000000"
    bad_tool = _call(server, "stmtool_flash_plan", {"app": "app", "tool": "jlink"})
    assert bad_tool["is_error"] is True
    calls: list[list[str]] = []

    def fake_flash(cmd: list[str], **_kwargs: Any) -> Any:
        calls.append(list(cmd))

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr("stmtool.service.subprocess.run", fake_flash)
    refused = _call(server, "stmtool_flash", {"app": "app", "confirm": False})
    assert refused["is_error"] is True
    assert calls == []
    executed = _call(server, "stmtool_flash", {"app": "app", "confirm": True})
    assert executed["is_error"] is False
    assert calls and calls[0][0] == "st-flash"
