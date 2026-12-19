"""Tests for the stmtool QEMU build/run/publish flow."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from stmtool.cli import app

runner = CliRunner()


def _fake_sdk(monkeypatch: pytest.MonkeyPatch, sdk: Path) -> None:
    from stmtool.project import SdkCheckout

    monkeypatch.setattr(
        "stmtool.cli.resolve_sdk_checkout",
        lambda **_: SdkCheckout(path=sdk, sha=None, source="STMSDK_PATH"),
    )


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _project(root: Path, *, group: bool = False, profile: bool = True) -> None:
    if group:
        _write(
            root / "stmgroup.toml",
            '[group]\nprojects = ["display"]\ndefault_project = "display"\n',
        )
        project = root / "src" / "projects" / "display"
    else:
        project = root
    text = (
        '[project]\nname = "display"\nboard = "f4-discovery"\napps = ["app"]\n'
        '[target]\nchip = "STM32F407VG"\n[qemu]\nmodel = "netduinoplus2"\n'
    )
    _write(project / "stmproject.toml", text)
    _write(project / "app" / "app" / "main.cpp", "int main() {}\n")
    _write(project / "app" / "app" / "app.toml", '[app]\nname = "app"\n')
    _write(project / ".config", "CONFIG_STM32_USE_DRIVERS=y\n")
    if profile:
        _write(
            project / "qemu" / "netduinoplus2.toml",
            '[qemu]\nmodel = "netduinoplus2"\nmachine = "netduinoplus2"\n'
            'serial_index = 1\ntimeout_s = 5\nexpect = ["ok"]\n',
        )


def _mock(monkeypatch: pytest.MonkeyPatch, qemu_code: int = 0) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        calls.append(list(cmd))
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
            workdir = cmd[cmd.index("-w") + 1]
            workdir_rel = workdir.removeprefix("/workspace").lstrip("/")
            build_dir = root / workdir_rel / build_rel
            build_dir.mkdir(parents=True, exist_ok=True)
            (build_dir / f"{app_name}.elf").write_bytes(b"qemu-elf")
        if any("run_smoke.py" in part for part in cmd):
            result_index = cmd.index("--result-json") + 1
            status = {0: "pass", 1: "fail", 3: "timeout"}.get(qemu_code, "infra_error")
            _write(Path(cmd[result_index]), json.dumps({"status": status}))

        class _R:
            returncode = qemu_code if any("run_smoke.py" in p for p in cmd) else 0

        return _R()

    monkeypatch.setattr("stmtool.cli.subprocess.run", fake_run)
    monkeypatch.setattr("stmtool.artifacts.subprocess.run", fake_run)
    return calls


def test_qemu_builds_and_publishes_separate_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path)
    monkeypatch.chdir(tmp_path)
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    _fake_sdk(monkeypatch, sdk)
    calls = _mock(monkeypatch)
    result = runner.invoke(app, ["qemu"])
    assert result.exit_code == 0
    out = tmp_path / "out" / "app" / "qemu" / "netduinoplus2"
    assert (out / "firmware.elf").is_file()
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["kind"] == "qemu"
    assert manifest["model"] == "netduinoplus2"
    assert manifest["artifacts"]["elf"]["path"] == "firmware.elf"
    assert json.loads((out / "result.json").read_text())["status"] == "pass"
    assert not (tmp_path / "out" / "app" / "firmware").exists()
    assert any("-DSTM32_QEMU_PROFILE=netduinoplus2" in c for c in calls if c[0] == "docker")
    assert any("-DSTM32_APP=app" in c for c in calls if c[0] == "docker")


def test_qemu_uses_resolved_checkout_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stmtool.project import SdkCheckout

    _project(tmp_path)
    manifest = tmp_path / "stmproject.toml"
    manifest.write_text(manifest.read_text() + '\n[sdk]\nversion = "0.1.0"\n')
    monkeypatch.chdir(tmp_path)
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    seen: list[str] = []

    def fake_checkout(version: str = "develop") -> SdkCheckout:
        seen.append(version)
        return SdkCheckout(path=sdk, sha="2222222222222222222222222222222222222222", source="cache")

    monkeypatch.setattr("stmtool.cli.resolve_sdk_checkout", fake_checkout)
    _mock(monkeypatch)
    assert runner.invoke(app, ["qemu"]).exit_code == 0
    assert seen == ["0.1.0"]
    out = tmp_path / "out" / "app" / "qemu" / "netduinoplus2"
    published = json.loads((out / "manifest.json").read_text())
    assert published["sdk_version"] == "0.1.0"
    assert published["sdk_sha"] == "2222222222222222222222222222222222222222"


def test_qemu_missing_profile_is_infra_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path, profile=False)
    monkeypatch.chdir(tmp_path)
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    _fake_sdk(monkeypatch, sdk)
    calls = _mock(monkeypatch)
    result = runner.invoke(app, ["qemu"])
    assert result.exit_code == 3
    assert "not found" in result.stdout
    assert not any("run_smoke.py" in " ".join(c) for c in calls)


def test_qemu_failure_and_timeout_are_distinct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path)
    monkeypatch.chdir(tmp_path)
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    _fake_sdk(monkeypatch, sdk)
    _mock(monkeypatch, qemu_code=1)
    assert runner.invoke(app, ["qemu"]).exit_code == 1
    _mock(monkeypatch, qemu_code=3)
    assert runner.invoke(app, ["qemu"]).exit_code == 2


def test_qemu_stale_pass_report_does_not_mask_failed_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path)
    monkeypatch.chdir(tmp_path)
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    _fake_sdk(monkeypatch, sdk)
    out = tmp_path / "out" / "app" / "qemu" / "netduinoplus2"
    _write(out / "firmware.elf", "elf-bytes")
    _write(
        out / "manifest.json",
        json.dumps(
            {
                "format": "stmtool-artifact-v1",
                "kind": "qemu",
                "model": "netduinoplus2",
                "artifacts": {"elf": {"path": "firmware.elf"}},
            }
        ),
    )
    old_result = out / "result.json"
    _write(old_result, json.dumps({"status": "pass", "profile": "netduinoplus2"}))

    def failing_run(cmd: list[str], **_kwargs: Any) -> Any:
        class _R:
            returncode = 1

        return _R()

    monkeypatch.setattr("stmtool.artifacts.subprocess.run", failing_run)
    result = runner.invoke(app, ["qemu", "--no-build"])
    assert result.exit_code == 1
    payload = json.loads((out / "result.json").read_text())
    assert payload["status"] == "fail"
    assert "no result report" in payload["error"]


def test_qemu_rejects_report_bound_to_other_elf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path)
    monkeypatch.chdir(tmp_path)
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    _fake_sdk(monkeypatch, sdk)
    out = tmp_path / "out" / "app" / "qemu" / "netduinoplus2"
    _write(out / "firmware.elf", "elf-bytes")
    _write(
        out / "manifest.json",
        json.dumps({"format": "stmtool-artifact-v1", "kind": "qemu"}),
    )

    def foreign_run(cmd: list[str], **_kwargs: Any) -> Any:
        report_index = cmd.index("--result-json") + 1
        _write(
            Path(cmd[report_index]),
            json.dumps({"status": "pass", "elf_sha256": "0" * 64}),
        )

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr("stmtool.artifacts.subprocess.run", foreign_run)
    result = runner.invoke(app, ["qemu", "--no-build"])
    assert result.exit_code == 3
    payload = json.loads((out / "result.json").read_text())
    assert payload["status"] == "infra_error"
    assert "checksum mismatch" in payload["error"]


def test_qemu_selects_non_default_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _project(tmp_path)
    manifest = tmp_path / "stmproject.toml"
    manifest.write_text(manifest.read_text().replace('apps = ["app"]', 'apps = ["app", "factory"]'))
    _write(tmp_path / "app" / "factory" / "main.cpp", "int main() {}\n")
    _write(tmp_path / "app" / "factory" / "app.toml", '[app]\nname = "factory"\n')
    monkeypatch.chdir(tmp_path)
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    _fake_sdk(monkeypatch, sdk)
    calls = _mock(monkeypatch)
    result = runner.invoke(app, ["qemu", "--app", "factory"])
    assert result.exit_code == 0
    out = tmp_path / "out" / "factory" / "qemu" / "netduinoplus2"
    assert (out / "firmware.elf").is_file()
    assert json.loads((out / "manifest.json").read_text())["app"] == "factory"
    assert any("-DSTM32_APP=factory" in c for c in calls if c[0] == "docker")


def test_qemu_group_output_has_project_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path, group=True)
    monkeypatch.chdir(tmp_path)
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    _fake_sdk(monkeypatch, sdk)
    _mock(monkeypatch)
    result = runner.invoke(app, ["qemu"])
    assert result.exit_code == 0
    out = tmp_path / "out" / "display" / "app" / "qemu" / "netduinoplus2"
    assert (out / "firmware.elf").is_file()
    assert json.loads((out / "manifest.json").read_text())["project"] == "display"
