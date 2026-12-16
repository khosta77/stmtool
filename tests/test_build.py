"""Tests for app selection, isolated builds, manifests and flash resolution."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from stmtool.cli import app

runner = CliRunner()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _make_project(root: Path, *, group: bool = False) -> Path:
    if group:
        _write(
            root / "stmgroup.toml",
            '[group]\nname = "printer"\ndefault_project = "controller"\n'
            'projects = ["controller", "display"]\n',
        )
        project = root / "src" / "projects" / "controller"
        _write(
            project / "stmproject.toml",
            '[project]\nname = "controller"\nboard = "stm32g0-dev-board"\n'
            'apps = ["app", "factory"]\ndefault_app = "app"\n'
            '[target]\nchip = "STM32G0B1CC"\n',
        )
        for name in ("app", "factory"):
            _write(project / "app" / name / "main.cpp", "int main() {}\n")
            _write(project / "app" / name / "app.toml", f'[app]\nname = "{name}"\n')
        display = root / "src" / "projects" / "display"
        _write(
            display / "stmproject.toml",
            '[project]\nname = "display"\napps = ["app"]\n[target]\nchip = "STM32F407VG"\n',
        )
        _write(display / "app" / "app" / "main.cpp", "int main() {}\n")
        _write(display / "app" / "app" / "app.toml", '[app]\nname = "app"\n')
        _write(root / "src" / "algorithms" / "gcode" / "gcode.cpp", "int g() { return 0; }\n")
        return project
    _write(
        root / "stmproject.toml",
        '[project]\nname = "demo"\nboard = "f4-discovery"\n'
        'apps = ["app", "factory"]\ndefault_app = "app"\n'
        '[target]\nchip = "STM32F407VG"\n',
    )
    for name in ("app", "factory"):
        _write(root / "app" / name / "main.cpp", "int main() {}\n")
        _write(root / "app" / name / "app.toml", f'[app]\nname = "{name}"\n')
    _write(root / ".config", "CONFIG_STM32_USE_DRIVERS=y\n")
    _write(root / "app" / "factory" / "config.fragment", "CONFIG_STM32_LOG_LEVEL_DEBUG=y\n")
    return root


def _fake_sdk(monkeypatch: pytest.MonkeyPatch, root: Path) -> Path:
    sdk = root / "fake-sdk"
    sdk.mkdir(exist_ok=True)
    monkeypatch.setattr("stmtool.cli.resolve_sdk_root", lambda **_: sdk)
    monkeypatch.delenv("STMSDK_PATH", raising=False)
    return sdk


def _mock_docker(monkeypatch: pytest.MonkeyPatch, *, code: int = 0) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        calls.append(list(cmd))
        if cmd and cmd[0] == "docker" and code == 0:
            script = cmd[-1]
            if "-B " in script and ".stmtool/build/" in script:
                build_rel = script.split("-B ", 1)[1].split(" ", 1)[0]
                root = Path(cmd[cmd.index("-v") + 1].split(":", 1)[0])
                workdir = cmd[cmd.index("-w") + 1]
                workdir_rel = workdir.removeprefix("/workspace").lstrip("/")
                build_dir = root / workdir_rel / build_rel
                build_dir.mkdir(parents=True, exist_ok=True)
                (build_dir / "app.elf").write_bytes(b"elf")
                (build_dir / "app.bin").write_bytes(b"bin")
                (build_dir / "app.map").write_text("map\n")

        class _R:
            returncode = code

        return _R()

    monkeypatch.setattr("stmtool.cli.subprocess.run", fake_run)
    return calls


def test_config_show_lists_sources_and_merged_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["config", "--app", "factory", "--show"])
    assert result.exit_code == 0
    assert "source:" in result.stdout
    assert "config.fragment" in result.stdout
    assert "CONFIG_STM32_USE_DRIVERS=y" in result.stdout
    assert "CONFIG_STM32_LOG_LEVEL_DEBUG=y" in result.stdout


def test_factory_edit_does_not_change_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    fragment = tmp_path / "app" / "factory" / "config.fragment"
    fragment.write_text("CONFIG_STM32_LOG_LEVEL_DEBUG=y\nCONFIG_STM32_LOG_LEVEL_TRACE=y\n")
    app_result = runner.invoke(app, ["config", "--app", "app", "--show"])
    factory_result = runner.invoke(app, ["config", "--app", "factory", "--show"])
    assert "CONFIG_STM32_LOG_LEVEL_TRACE" not in app_result.stdout
    assert "CONFIG_STM32_LOG_LEVEL_TRACE=y" in factory_result.stdout


def test_ambiguous_app_fails_before_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_project(tmp_path)
    manifest = tmp_path / "stmproject.toml"
    manifest.write_text(manifest.read_text().replace('default_app = "app"\n', ""))
    monkeypatch.chdir(tmp_path)
    _fake_sdk(monkeypatch, tmp_path)
    calls = _mock_docker(monkeypatch)
    result = runner.invoke(app, ["build"])
    assert result.exit_code == 1
    assert "several apps" in result.stdout
    assert calls == []


def test_build_two_apps_publish_separate_manifests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _fake_sdk(monkeypatch, tmp_path)
    calls = _mock_docker(monkeypatch)

    app_result = runner.invoke(app, ["build", "--app", "app"])
    assert app_result.exit_code == 0
    factory_result = runner.invoke(app, ["build", "--app", "factory"])
    assert factory_result.exit_code == 0

    app_out = tmp_path / "out" / "app" / "firmware"
    factory_out = tmp_path / "out" / "factory" / "firmware"
    assert app_out != factory_out
    assert (app_out / "firmware.elf").is_file()
    assert (factory_out / "firmware.bin").is_file()
    app_manifest = json.loads((app_out / "manifest.json").read_text())
    factory_manifest = json.loads((factory_out / "manifest.json").read_text())
    assert app_manifest["app"] == "app"
    assert factory_manifest["app"] == "factory"
    assert app_manifest["chip"] == "STM32F407VG"
    assert app_manifest["sdk_version"] == "develop"
    assert set(app_manifest["artifacts"]) == {"elf", "bin", "map"}
    assert any(
        "-DSTM32_DOTCONFIG=/workspace/.stmtool/build/demo/app/config/.config" in call[-1]
        for call in calls
    )
    assert any(
        "-DSTM32_DOTCONFIG=/workspace/.stmtool/build/demo/factory/config/.config" in call[-1]
        for call in calls
    )


def test_failed_build_keeps_previous_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _fake_sdk(monkeypatch, tmp_path)
    _mock_docker(monkeypatch)
    assert runner.invoke(app, ["build", "--app", "app"]).exit_code == 0
    published = tmp_path / "out" / "app" / "firmware" / "manifest.json"
    original = published.read_text()
    _mock_docker(monkeypatch, code=1)
    result = runner.invoke(app, ["build", "--app", "app"])
    assert result.exit_code == 1
    assert published.read_text() == original


def test_successful_build_without_artifacts_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _fake_sdk(monkeypatch, tmp_path)

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr("stmtool.cli.subprocess.run", fake_run)
    result = runner.invoke(app, ["build", "--app", "app"])
    assert result.exit_code == 1
    assert not (tmp_path / "out" / "app" / "firmware").exists()


def test_group_build_publishes_project_scoped_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_project(tmp_path, group=True)
    monkeypatch.chdir(tmp_path)
    _fake_sdk(monkeypatch, tmp_path)
    _mock_docker(monkeypatch)
    result = runner.invoke(app, ["build", "--project", "controller", "--app", "factory"])
    assert result.exit_code == 0
    out = tmp_path / "out" / "controller" / "factory" / "firmware"
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["project"] == "controller"
    assert manifest["app"] == "factory"
    assert manifest["board"] == "stm32g0-dev-board"
    assert manifest["chip"] == "STM32G0B1CC"


def _make_flash_project(root: Path) -> None:
    _make_project(root)
    out = root / "out" / "app" / "firmware"
    _write(out / "firmware.bin", "bin")
    _write(
        out / "manifest.json",
        json.dumps(
            {
                "format": "stmtool-artifact-v1",
                "kind": "firmware",
                "project": "demo",
                "app": "app",
                "board": "f4-discovery",
                "chip": "STM32F407VG",
                "load_address": "0x08000000",
                "artifacts": {"bin": {"path": "firmware.bin", "sha256": "x"}},
            }
        ),
    )


def test_flash_manifest_ok_and_missing_bin_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_flash_project(tmp_path)
    manifest_path = tmp_path / "out" / "app" / "firmware" / "manifest.json"
    data = json.loads(manifest_path.read_text())
    import hashlib

    data["artifacts"]["bin"]["sha256"] = hashlib.sha256(b"bin").hexdigest()
    manifest_path.write_text(json.dumps(data))
    monkeypatch.chdir(tmp_path)
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        calls.append(list(cmd))

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr("stmtool.cli.subprocess.run", fake_run)
    result = runner.invoke(app, ["flash"])
    assert result.exit_code == 0
    flash_cmd = next(c for c in calls if c[0] == "st-flash")
    assert str(tmp_path / "out" / "app" / "firmware" / "firmware.bin") in flash_cmd
    assert flash_cmd[-1] == "0x08000000"

    (tmp_path / "out" / "app" / "firmware" / "firmware.bin").unlink()
    result = runner.invoke(app, ["flash"])
    assert result.exit_code == 1


def test_flash_rejects_qemu_artifact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_project(tmp_path)
    qemu = tmp_path / "out" / "app" / "qemu" / "netduinoplus2"
    _write(qemu / "firmware.elf", "qemu-elf")
    _write(qemu / "manifest.json", json.dumps({"format": "stmtool-artifact-v1", "kind": "qemu"}))
    monkeypatch.chdir(tmp_path)
    calls = _mock_docker(monkeypatch)
    result = runner.invoke(app, ["flash"])
    assert result.exit_code == 1
    assert not any(c[0] == "st-flash" for c in calls)


def test_boot_built_once_and_shared_by_apps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_project(tmp_path)
    manifest = tmp_path / "stmproject.toml"
    manifest.write_text(manifest.read_text() + "\n[boot]\nenabled = true\n")
    (tmp_path / "boot").mkdir()
    _write(tmp_path / "boot" / "CMakeLists.txt", "project(boot)\n")
    monkeypatch.chdir(tmp_path)
    _fake_sdk(monkeypatch, tmp_path)
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        calls.append(list(cmd))
        if cmd and cmd[0] == "docker":
            script = cmd[-1]
            build_rel = script.split("-B ", 1)[1].split(" ", 1)[0]
            root = Path(cmd[cmd.index("-v") + 1].split(":", 1)[0])
            workdir = cmd[cmd.index("-w") + 1].removeprefix("/workspace").lstrip("/")
            build_dir = root / workdir / build_rel
            build_dir.mkdir(parents=True, exist_ok=True)
            prefix = "boot" if "-S boot" in script else "app"
            (build_dir / f"{prefix}.elf").write_bytes(b"elf")
            (build_dir / f"{prefix}.bin").write_bytes(b"bin")
            (build_dir / f"{prefix}.map").write_text("map\n")

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr("stmtool.cli.subprocess.run", fake_run)
    monkeypatch.setattr("stmtool.boot.subprocess.run", fake_run)
    monkeypatch.setattr("stmtool.builder.subprocess.run", fake_run)
    assert runner.invoke(app, ["build", "--app", "app"]).exit_code == 0
    assert runner.invoke(app, ["build", "--app", "factory"]).exit_code == 0
    boot_calls = [c for c in calls if c and c[0] == "docker" and "-S boot" in c[-1]]
    assert len(boot_calls) == 1
    app_manifest = json.loads((tmp_path / "out" / "app" / "firmware" / "manifest.json").read_text())
    factory_manifest = json.loads(
        (tmp_path / "out" / "factory" / "firmware" / "manifest.json").read_text()
    )
    boot_manifest = json.loads((tmp_path / "out" / "boot" / "manifest.json").read_text())
    assert boot_manifest["kind"] == "boot"
    assert app_manifest["boot_sha256"] == boot_manifest["artifacts"]["elf"]["sha256"]
    assert factory_manifest["boot_sha256"] == app_manifest["boot_sha256"]


def test_incompatible_boot_artifact_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_project(tmp_path)
    manifest = tmp_path / "stmproject.toml"
    manifest.write_text(manifest.read_text() + "\n[boot]\nenabled = true\n")
    (tmp_path / "boot").mkdir()
    _write(tmp_path / "boot" / "CMakeLists.txt", "project(boot)\n")
    boot_out = tmp_path / "out" / "boot"
    _write(boot_out / "boot.elf", "elf")
    _write(boot_out / "boot.bin", "bin")
    _write(
        boot_out / "manifest.json",
        json.dumps(
            {
                "format": "stmtool-artifact-v1",
                "kind": "boot",
                "chip": "STM32F103RB",
                "artifacts": {"elf": {"path": "boot.elf", "sha256": "x"}},
            }
        ),
    )
    monkeypatch.chdir(tmp_path)
    _fake_sdk(monkeypatch, tmp_path)
    _mock_docker(monkeypatch)
    result = runner.invoke(app, ["build", "--app", "app"])
    assert result.exit_code == 1
    assert "boot artifact chip" in result.stdout
