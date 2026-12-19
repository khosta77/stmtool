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
    (sdk / "sdk" / "Kconfig").write_text('mainmenu "test"\n')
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
            args = cmd[cmd.index("bash") + 3 :]
            build_rel = args[args.index("-B") + 1]
            app_name = next(
                (
                    arg.removeprefix("-DSTM32_APP=")
                    for arg in args
                    if arg.startswith("-DSTM32_APP=")
                ),
                "app",
            )
            root = Path(cmd[cmd.index("-v") + 1].split(":", 1)[0])
            workdir = cmd[cmd.index("-w") + 1].removeprefix("/workspace").lstrip("/")
            build_dir = root / workdir / build_rel
            build_dir.mkdir(parents=True, exist_ok=True)
            (build_dir / f"{app_name}.elf").write_bytes(b"elf")
            (build_dir / f"{app_name}.bin").write_bytes(b"bin")
            (build_dir / f"{app_name}.map").write_text("map\n")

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


def test_mcp_build_resolves_project_sdk_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stmtool.project import SdkCheckout

    sdk = _sdk(tmp_path)
    _project(tmp_path)
    manifest = tmp_path / "stmproject.toml"
    manifest.write_text(manifest.read_text() + '\n[sdk]\nversion = "0.2.0"\n')
    server = mcp.McpServer(root=tmp_path, sdk_root=None, allow_write=True)
    seen: list[str] = []

    def fake_checkout(version: str = "develop") -> SdkCheckout:
        seen.append(version)
        return SdkCheckout(path=sdk, sha="3333333333333333333333333333333333333333", source="cache")

    monkeypatch.setattr("stmtool.service.resolve_sdk_checkout", fake_checkout)
    monkeypatch.setattr("stmtool.mcp.resolve_sdk_checkout", fake_checkout)

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        if cmd and cmd[0] == "docker":
            args = cmd[cmd.index("bash") + 3 :]
            build_rel = args[args.index("-B") + 1]
            root = Path(cmd[cmd.index("-v") + 1].split(":", 1)[0])
            workdir = cmd[cmd.index("-w") + 1].removeprefix("/workspace").lstrip("/")
            build_dir = root / workdir / build_rel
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
    assert seen == ["0.2.0"]
    manifest = json.loads(Path(result["payload"]["manifest"]).read_text())
    assert manifest["sdk_version"] == "0.2.0"
    assert manifest["sdk_sha"] == "3333333333333333333333333333333333333333"


def test_build_timeout_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sdk = _sdk(tmp_path)
    _project(tmp_path)
    server = mcp.McpServer(root=tmp_path, sdk_root=sdk, allow_write=True)

    def slow_run(_plan: Any, _image: str, *, timeout_s: float | None = None) -> int:
        from stmtool.artifacts import BuildTimeoutError

        raise BuildTimeoutError(f"build exceeded {timeout_s}s")

    monkeypatch.setattr("stmtool.builder.run_build", slow_run)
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
    plan = _call(server, "stmtool_flash_plan", {"app": "app", "probe": "ABC123"})
    assert plan["is_error"] is True
    assert "QEMU" in plan["payload"]["error"]
    firmware = tmp_path / "out" / "app" / "firmware"
    _write(firmware / "firmware.bin", "bin")
    _write(firmware / "firmware.elf", "elf")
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
                    },
                    "elf": {
                        "path": "firmware.elf",
                        "sha256": hashlib.sha256(b"elf").hexdigest(),
                    },
                },
            }
        ),
    )
    no_probe = _call(server, "stmtool_flash_plan", {"app": "app"})
    assert no_probe["is_error"] is True
    assert "probe" in no_probe["payload"]["error"]
    ok_plan = _call(server, "stmtool_flash_plan", {"app": "app", "probe": "ABC123"})
    assert ok_plan["is_error"] is False
    assert ok_plan["payload"]["address"] == "0x08000000"
    assert ok_plan["payload"]["probe"] == "ABC123"
    bad_tool = _call(
        server, "stmtool_flash_plan", {"app": "app", "probe": "ABC123", "tool": "jlink"}
    )
    assert bad_tool["is_error"] is True
    calls: list[list[str]] = []

    def fake_flash(cmd: list[str], **_kwargs: Any) -> Any:
        calls.append(list(cmd))

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr("stmtool.service.subprocess.run", fake_flash)
    refused = _call(server, "stmtool_flash", {"app": "app", "probe": "ABC123", "confirm": False})
    assert refused["is_error"] is True
    assert calls == []
    for bad_confirm in (1, "true", None):
        bad = _call(
            server,
            "stmtool_flash",
            {"app": "app", "probe": "ABC123", "confirm": bad_confirm},
        )
        assert bad["is_error"] is True
        assert calls == []
    executed = _call(server, "stmtool_flash", {"app": "app", "probe": "ABC123", "confirm": True})
    assert executed["is_error"] is False
    assert calls and calls[0][0] == "st-flash"
    assert "--serial" in calls[0] and "ABC123" in calls[0]


def _write_executable(path: Path, script: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script)
    path.chmod(0o755)


def test_mcp_real_process_build_and_flash_stdout_is_jsonrpc_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    import sys

    _project(tmp_path)
    sdk = _sdk(tmp_path)
    fake_bin = tmp_path / "fake-bin"
    _write_executable(
        fake_bin / "docker",
        f"""#!{sys.executable}
import sys
from pathlib import Path
print("DOCKER-NOISE-STDOUT")
print("DOCKER-NOISE-STDERR", file=sys.stderr)
args = sys.argv[1:]
workspace = None
workdir = "/workspace"
for index, arg in enumerate(args):
    if arg == "-v" and index + 1 < len(args) and args[index + 1].endswith(":/workspace"):
        workspace = Path(args[index + 1].split(":", 1)[0])
    if arg == "-w" and index + 1 < len(args):
        workdir = args[index + 1]
if "-B" in args and workspace is not None:
    build_rel = args[args.index("-B") + 1]
    wd = workdir.removeprefix("/workspace").lstrip("/")
    build_dir = workspace / wd / build_rel
    build_dir.mkdir(parents=True, exist_ok=True)
    app = next(
        (a.split("=", 1)[1] for a in args if a.startswith("-DSTM32_APP=")),
        "app",
    )
    (build_dir / f"{{app}}.elf").write_bytes(b"elf")
    (build_dir / f"{{app}}.bin").write_bytes(b"bin")
    (build_dir / f"{{app}}.map").write_text("map\\n")
sys.exit(0)
""",
    )
    _write_executable(
        fake_bin / "st-flash",
        f"""#!{sys.executable}
import sys
print("STFLASH-NOISE-STDOUT")
print("STFLASH-NOISE-STDERR", file=sys.stderr)
sys.exit(0)
""",
    )
    env = dict(**__import__("os").environ)
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    env["STMSDK_PATH"] = str(sdk)
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "stmtool_build", "arguments": {"app": "app"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "stmtool_flash",
                "arguments": {"app": "app", "probe": "ABC123", "confirm": True},
            },
        },
    ]
    stdin = "".join(json.dumps(item) + "\n" for item in requests)
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "from stmtool.cli import app; app()",
            "mcp",
            "serve",
            "--root",
            str(tmp_path),
            "--allow-write",
        ],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    assert len(lines) == 3
    parsed = [json.loads(line) for line in lines]
    assert all(item["jsonrpc"] == "2.0" for item in parsed)
    build_result = parsed[1]["result"]
    build_payload = json.loads(build_result["content"][0]["text"])
    assert build_result["isError"] is False
    assert build_payload["status"] == "ok"
    flash_result = parsed[2]["result"]
    flash_payload = json.loads(flash_result["content"][0]["text"])
    assert flash_result["isError"] is False
    assert flash_payload["ok"] is True
    assert "DOCKER-NOISE-STDOUT" in completed.stderr
    assert "DOCKER-NOISE-STDERR" in completed.stderr
    assert "STFLASH-NOISE-STDOUT" in completed.stderr
    assert "STFLASH-NOISE-STDERR" in completed.stderr
    assert "DOCKER-NOISE" not in completed.stdout
    assert "STFLASH-NOISE" not in completed.stdout


def test_mcp_build_timeout_kills_process_and_releases_boot_lock(
    tmp_path: Path,
) -> None:
    import os
    import sys
    import time

    _project(tmp_path)
    sdk = _sdk(tmp_path)
    manifest = tmp_path / "stmproject.toml"
    manifest.write_text(manifest.read_text() + "\n[boot]\nenabled = true\n")
    _write(tmp_path / "boot" / "CMakeLists.txt", "project(boot)\n")
    fake_bin = tmp_path / "fake-bin"
    mode_file = tmp_path / "docker-mode.txt"
    pid_file = tmp_path / "docker.pid"
    mode_file.write_text("slow")
    _write_executable(
        fake_bin / "docker",
        f"""#!{sys.executable}
import os
import sys
import time
from pathlib import Path
MODE = Path({str(mode_file)!r}).read_text().strip()
if MODE == "slow":
    Path({str(pid_file)!r}).write_text(str(os.getpid()))
    time.sleep(30)
    sys.exit(0)
args = sys.argv[1:]
workspace = None
workdir = "/workspace"
for index, arg in enumerate(args):
    if arg == "-v" and index + 1 < len(args) and args[index + 1].endswith(":/workspace"):
        workspace = Path(args[index + 1].split(":", 1)[0])
    if arg == "-w" and index + 1 < len(args):
        workdir = args[index + 1]
if "-B" in args and workspace is not None:
    build_rel = args[args.index("-B") + 1]
    wd = workdir.removeprefix("/workspace").lstrip("/")
    build_dir = workspace / wd / build_rel
    build_dir.mkdir(parents=True, exist_ok=True)
    is_boot = "-S" in args and args[args.index("-S") + 1] == "boot"
    prefix = "boot" if is_boot else next(
        (a.split("=", 1)[1] for a in args if a.startswith("-DSTM32_APP=")),
        "app",
    )
    (build_dir / f"{{prefix}}.elf").write_bytes(b"elf")
    (build_dir / f"{{prefix}}.bin").write_bytes(b"bin")
    (build_dir / f"{{prefix}}.map").write_text("map\\n")
sys.exit(0)
""",
    )
    monkeypatch_env = os.environ.copy()
    monkeypatch_env["PATH"] = f"{fake_bin}:{monkeypatch_env.get('PATH', '')}"
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = monkeypatch_env["PATH"]
    try:
        server = mcp.McpServer(root=tmp_path, sdk_root=sdk, allow_write=True)
        timed = _call(server, "stmtool_build", {"app": "app", "timeout_s": 0.3})
        assert timed["is_error"] is True
        assert timed["payload"]["status"] == "timeout"
        assert not (tmp_path / "out" / "app" / "firmware").exists()
        assert not (tmp_path / "out" / "boot").exists()
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        mode_file.write_text("fast")
        ok = _call(server, "stmtool_build", {"app": "app"})
        assert ok["is_error"] is False
        assert ok["payload"]["status"] == "ok"
        assert (tmp_path / "out" / "boot" / "manifest.json").is_file()
        assert (tmp_path / "out" / "app" / "firmware" / "manifest.json").is_file()
    finally:
        os.environ["PATH"] = old_path


def test_flash_execute_rejects_tampered_bin_after_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stmtool import service
    from stmtool.config import select_target

    sdk = _sdk(tmp_path)
    _project(tmp_path)
    firmware = tmp_path / "out" / "app" / "firmware"
    _write(firmware / "firmware.bin", "bin")
    _write(firmware / "firmware.elf", "elf")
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
                    },
                    "elf": {
                        "path": "firmware.elf",
                        "sha256": hashlib.sha256(b"elf").hexdigest(),
                    },
                },
            }
        ),
    )
    plan = service.flash_plan(tmp_path, None, "app", None, "ABC123")
    assert plan["ok"] is True
    assert plan["bin_sha256"] == hashlib.sha256(b"bin").hexdigest()
    (firmware / "firmware.bin").write_bytes(b"tampered")
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        calls.append(list(cmd))

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr("stmtool.service.subprocess.run", fake_run)
    result = service.flash_execute(plan, True)
    assert result["ok"] is False
    assert "checksum mismatch" in result["error"]
    assert calls == []
    selection = select_target(tmp_path, app_name="app")
    assert selection.project.chip == "STM32F407VG"
    assert sdk.is_dir()


def test_validate_uses_project_sdk_version_and_builder_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stmtool.project import SdkCheckout

    sdk = _sdk(tmp_path)
    _project(tmp_path)
    manifest = tmp_path / "stmproject.toml"
    manifest.write_text(manifest.read_text() + '\n[sdk]\nversion = "0.2.0"\n')
    seen: list[str] = []

    def fake_checkout(version: str = "develop") -> SdkCheckout:
        seen.append(version)
        return SdkCheckout(path=sdk, sha="4444444444444444444444444444444444444444", source="cache")

    monkeypatch.setattr("stmtool.service.resolve_sdk_checkout", fake_checkout)
    server = mcp.McpServer(root=tmp_path, sdk_root=None)
    validated = _call(server, "stmtool_validate", {"app": "app"})
    assert validated["is_error"] is False
    assert validated["payload"]["valid"] is True
    assert seen == ["0.2.0"]
    assert validated["payload"]["info"]["sdk"]["version"] == "0.2.0"
    assert (
        validated["payload"]["info"]["sdk"]["revision"]
        == "4444444444444444444444444444444444444444"
    )
    (sdk / "sdk" / "chips.json").write_text(
        '{"families": {"stm32f4": {"supported": true, "chips": ["STM32G0B1CC"]}}}'
    )
    invalid = _call(server, "stmtool_validate", {"app": "app"})
    assert invalid["payload"]["valid"] is False
    assert "not supported" in invalid["payload"]["errors"][0]
