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
    from stmtool.project import SdkCheckout

    sdk = root / "fake-sdk"
    sdk.mkdir(exist_ok=True)
    monkeypatch.setattr(
        "stmtool.cli.resolve_sdk_checkout",
        lambda **_: SdkCheckout(path=sdk, sha=None, source="STMSDK_PATH"),
    )
    monkeypatch.delenv("STMSDK_PATH", raising=False)
    return sdk


def _mock_docker(monkeypatch: pytest.MonkeyPatch, *, code: int = 0) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        calls.append(list(cmd))
        if cmd and cmd[0] == "docker" and code == 0 and "bash" in cmd:
            args = cmd[cmd.index("bash") + 3 :]
            if "-B" in args:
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
                (build_dir / f"{app_name}.elf").write_bytes(b"elf")
                (build_dir / f"{app_name}.bin").write_bytes(b"bin")
                (build_dir / f"{app_name}.map").write_text("map\n")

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
        arg.startswith("-DSTM32_DOTCONFIG=/workspace/.stmtool/build/demo/app/")
        for call in calls
        for arg in call
    )
    assert any(
        arg.startswith("-DSTM32_DOTCONFIG=/workspace/.stmtool/build/demo/factory/")
        for call in calls
        for arg in call
    )
    assert any("-DSTM32_APP=app" in call for call in calls)
    assert any("-DSTM32_APP=factory" in call for call in calls)
    for call in calls:
        script = call[call.index("-c") + 1]
        assert "factory" not in script
        assert "-DSTM32_APP=factory" in call or "-DSTM32_APP=app" in call


def test_config_show_top_layer_disables_symbol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_project(tmp_path)
    manifest = tmp_path / "stmproject.toml"
    manifest.write_text(manifest.read_text().replace('default_app = "app"\n', ""))
    config = tmp_path / ".config"
    config.write_text(config.read_text() + "CONFIG_STM32_USE_SENSORS=y\n")
    fragment = tmp_path / "app" / "factory" / "config.fragment"
    fragment.write_text(fragment.read_text() + "# CONFIG_STM32_USE_SENSORS is not set\n")
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["config", "--app", "factory", "--show"])
    assert result.exit_code == 0
    assert "# CONFIG_STM32_USE_SENSORS is not set" in result.stdout
    assert "CONFIG_STM32_USE_SENSORS=y" not in result.stdout


def test_build_writes_disabled_layer_to_cmake_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_project(tmp_path)
    config = tmp_path / ".config"
    config.write_text(config.read_text() + "CONFIG_STM32_USE_SENSORS=y\n")
    fragment = tmp_path / "app" / "factory" / "config.fragment"
    fragment.write_text(fragment.read_text() + "# CONFIG_STM32_USE_SENSORS is not set\n")
    monkeypatch.chdir(tmp_path)
    _fake_sdk(monkeypatch, tmp_path)
    calls = _mock_docker(monkeypatch)
    assert runner.invoke(app, ["build", "--app", "app"]).exit_code == 0
    assert runner.invoke(app, ["build", "--app", "factory"]).exit_code == 0
    configs: dict[str, str] = {}
    for call in calls:
        config_arg = next(
            (arg for arg in call if arg.startswith("-DSTM32_DOTCONFIG=/workspace/")), ""
        )
        if config_arg:
            rel = config_arg.removeprefix("-DSTM32_DOTCONFIG=/workspace/")
            app_label = "app" if "/demo/app/" in rel else "factory"
            configs[app_label] = (tmp_path / rel).read_text()
    assert "CONFIG_STM32_USE_SENSORS=y" in configs["app"]
    assert "# CONFIG_STM32_USE_SENSORS is not set" in configs["factory"]
    assert "CONFIG_STM32_USE_SENSORS=y" not in configs["factory"]


def test_build_uses_resolved_sdk_revision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from stmtool.project import SdkCheckout

    _make_project(tmp_path)
    manifest = tmp_path / "stmproject.toml"
    manifest.write_text(manifest.read_text() + '\n[sdk]\nversion = "0.1.0"\n')
    monkeypatch.chdir(tmp_path)
    sdk = tmp_path / "fake-sdk"
    sdk.mkdir()
    seen: list[str] = []

    def fake_checkout(version: str = "develop") -> SdkCheckout:
        seen.append(version)
        return SdkCheckout(path=sdk, sha="1111111111111111111111111111111111111111", source="cache")

    monkeypatch.setattr("stmtool.cli.resolve_sdk_checkout", fake_checkout)
    _mock_docker(monkeypatch)
    assert runner.invoke(app, ["build", "--app", "app"]).exit_code == 0
    assert seen == ["0.1.0"]
    published = json.loads((tmp_path / "out" / "app" / "firmware" / "manifest.json").read_text())
    assert published["sdk_version"] == "0.1.0"
    assert published["sdk_sha"] == "1111111111111111111111111111111111111111"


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
    import hashlib

    _make_project(root)
    out = root / "out" / "app" / "firmware"
    _write(out / "firmware.bin", "bin")
    _write(out / "firmware.elf", "elf")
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

    monkeypatch.setattr("stmtool.service.subprocess.run", fake_run)
    result = runner.invoke(app, ["flash", "--probe", "ABC123"])
    assert result.exit_code == 0
    flash_cmd = next(c for c in calls if c[0] == "st-flash")
    assert str(tmp_path / "out" / "app" / "firmware" / "firmware.bin") in flash_cmd
    assert "--serial" in flash_cmd and "ABC123" in flash_cmd
    assert flash_cmd[-1] == "0x08000000"

    (tmp_path / "out" / "app" / "firmware" / "firmware.bin").unlink()
    result = runner.invoke(app, ["flash", "--probe", "ABC123"])
    assert result.exit_code == 1


def test_flash_erase_uses_explicit_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_flash_project(tmp_path)
    manifest_path = tmp_path / "out" / "app" / "firmware" / "manifest.json"
    data = json.loads(manifest_path.read_text())
    data["artifacts"]["bin"]["sha256"] = __import__("hashlib").sha256(b"bin").hexdigest()
    manifest_path.write_text(json.dumps(data))
    monkeypatch.chdir(tmp_path)
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        calls.append(list(cmd))

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr("stmtool.service.subprocess.run", fake_run)
    result = runner.invoke(app, ["flash", "--erase", "--probe", "ABC123"])
    assert result.exit_code == 0
    assert calls[0] == ["st-flash", "--serial", "ABC123", "erase"]
    assert calls[1][:5] == [
        "st-flash",
        "--serial",
        "ABC123",
        "--reset",
        "write",
    ]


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
            args = cmd[cmd.index("bash") + 3 :] if "bash" in cmd else []
            if "-B" in args:
                build_rel = args[args.index("-B") + 1]
            else:
                script = cmd[-1]
                build_rel = script.split("-B ", 1)[1].split(" ", 1)[0]
            root = Path(cmd[cmd.index("-v") + 1].split(":", 1)[0])
            workdir = cmd[cmd.index("-w") + 1].removeprefix("/workspace").lstrip("/")
            build_dir = root / workdir / build_rel
            build_dir.mkdir(parents=True, exist_ok=True)
            prefix = "boot" if "-S boot" in " ".join(cmd) else "app"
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
    boot_calls = [c for c in calls if c and c[0] == "docker" and "-S boot" in " ".join(c)]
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


def test_concurrent_builds_isolate_work_dirs_and_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    from stmtool import service

    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    sdk = tmp_path / "fake-sdk"
    sdk.mkdir()
    seen_configs: list[str] = []
    lock = threading.Lock()

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        if cmd and cmd[0] == "docker":
            args = cmd[cmd.index("bash") + 3 :]
            build_rel = args[args.index("-B") + 1]
            app_name = next(
                arg.removeprefix("-DSTM32_APP=") for arg in args if arg.startswith("-DSTM32_APP=")
            )
            config_arg = next(arg for arg in args if arg.startswith("-DSTM32_DOTCONFIG="))
            with lock:
                seen_configs.append(config_arg)
            root = Path(cmd[cmd.index("-v") + 1].split(":", 1)[0])
            workdir = cmd[cmd.index("-w") + 1].removeprefix("/workspace").lstrip("/")
            build_dir = root / workdir / build_rel
            build_dir.mkdir(parents=True, exist_ok=True)
            time.sleep(0.05)
            (build_dir / f"{app_name}.elf").write_bytes(f"elf-{app_name}".encode())
            (build_dir / f"{app_name}.bin").write_bytes(f"bin-{app_name}".encode())
            (build_dir / f"{app_name}.map").write_text(f"map-{app_name}\n")

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr("stmtool.builder.subprocess.run", fake_run)
    context = service.ServiceContext(
        root=tmp_path,
        sdk_root=sdk,
        docker_image="stm32-sdk-build:test",
        allow_write=True,
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(service.build, context, tmp_path, service.BuildRequest(app_name=name))
            for name in ("app", "factory")
        ]
        results = [future.result(timeout=10) for future in futures]
    assert [result["status"] for result in results] == ["ok", "ok"]
    assert len(set(seen_configs)) == 2
    for name in ("app", "factory"):
        manifest = json.loads((tmp_path / "out" / name / "firmware" / "manifest.json").read_text())
        assert manifest["app"] == name
        assert (tmp_path / "out" / name / "firmware" / "firmware.bin").read_bytes() == (
            f"bin-{name}".encode()
        )


def test_publish_replacement_failure_restores_previous_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from stmtool.artifacts import ArtifactError, ArtifactIdentity, publish_firmware

    first_build = tmp_path / "first"
    second_build = tmp_path / "second"
    for build, payload in ((first_build, b"old-bin"), (second_build, b"new-bin")):
        _write(build / "firmware.elf", "elf")
        _write(build / "firmware.bin", payload.decode())
        _write(build / "firmware.map", "map\n")
    destination = tmp_path / "out" / "demo" / "app" / "firmware"
    identity = ArtifactIdentity(
        project="demo",
        app="app",
        chip="STM32F407VG",
        board="f4-discovery",
        sdk_version="develop",
        sdk_sha=None,
        build_type="Debug",
    )
    publish_firmware(first_build, destination, identity)
    old_manifest = (destination / "manifest.json").read_text()
    old_bin = (destination / "firmware.bin").read_bytes()
    original_rename = Path.rename

    def flaky_rename(self: Path, target: Path) -> Path:
        if ".staging." in self.name and Path(target) == destination:
            raise OSError("injected rename failure")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", flaky_rename)
    with pytest.raises(ArtifactError, match="failed to replace"):
        publish_firmware(second_build, destination, identity)
    assert (destination / "manifest.json").read_text() == old_manifest
    assert (destination / "firmware.bin").read_bytes() == old_bin
    leftovers = [
        path.name
        for path in destination.parent.iterdir()
        if path.name not in ("firmware", ".firmware.lock")
    ]
    assert leftovers == []


def test_flash_rejects_tampered_bin_and_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_flash_project(tmp_path)
    firmware = tmp_path / "out" / "app" / "firmware"
    (firmware / "firmware.bin").write_bytes(b"tampered")
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["flash"])
    assert result.exit_code == 1
    assert "checksum mismatch" in result.stdout

    _make_flash_project(tmp_path)
    manifest_path = firmware / "manifest.json"
    data = json.loads(manifest_path.read_text())
    data["artifacts"]["bin"]["path"] = "../escape.bin"
    manifest_path.write_text(json.dumps(data))
    _write(tmp_path / "out" / "app" / "escape.bin", "bin")
    result = runner.invoke(app, ["flash"])
    assert result.exit_code == 1
    assert "escapes artifact directory" in result.stdout


def test_flash_rejects_wrong_memory_map_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_flash_project(tmp_path)
    manifest_path = tmp_path / "out" / "app" / "firmware" / "manifest.json"
    data = json.loads(manifest_path.read_text())
    data["load_address"] = "0x08010000"
    manifest_path.write_text(json.dumps(data))
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["flash"])
    assert result.exit_code == 1
    assert "does not match memory map" in result.stdout


def test_flash_distinguishes_qemu_and_ambiguous_hardware_sets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    qemu = tmp_path / "out" / "app" / "qemu" / "netduinoplus2"
    _write(qemu / "manifest.json", json.dumps({"format": "stmtool-artifact-v1", "kind": "qemu"}))
    result = runner.invoke(app, ["flash"])
    assert result.exit_code == 1
    assert "only QEMU artifacts found" in result.stdout

    for name in ("first", "second"):
        manifest = tmp_path / "out" / name / "firmware" / "manifest.json"
        _write(
            manifest,
            json.dumps({"format": "stmtool-artifact-v1", "kind": "firmware", "project": name}),
        )
    result = runner.invoke(app, ["flash"])
    assert result.exit_code == 1
    assert "ambiguous hardware firmware sets" in result.stdout


def test_boot_g0_layout_args_project_config_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_project(tmp_path)
    manifest = tmp_path / "stmproject.toml"
    manifest.write_text(
        manifest.read_text()
        .replace('board = "f4-discovery"', 'board = "stm32g0-dev-board"')
        .replace('chip = "STM32F407VG"', 'chip = "STM32G0B1CC"')
        + "\n[boot]\nenabled = true\n"
    )
    boot_dir = tmp_path / "boot"
    _write(boot_dir / "CMakeLists.txt", "project(boot)\n")
    monkeypatch.chdir(tmp_path)
    _fake_sdk(monkeypatch, tmp_path)
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        calls.append(list(cmd))
        if cmd and cmd[0] == "docker":
            args = cmd[cmd.index("bash") + 3 :]
            build_rel = args[args.index("-B") + 1]
            root = Path(cmd[cmd.index("-v") + 1].split(":", 1)[0])
            workdir = cmd[cmd.index("-w") + 1].removeprefix("/workspace").lstrip("/")
            build_dir = root / workdir / build_rel
            build_dir.mkdir(parents=True, exist_ok=True)
            if "-S" in args and args[args.index("-S") + 1] == "boot":
                prefix = "boot"
            else:
                prefix = next(
                    arg.removeprefix("-DSTM32_APP=")
                    for arg in args
                    if arg.startswith("-DSTM32_APP=")
                )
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
    app_manifest = json.loads((tmp_path / "out" / "app" / "firmware" / "manifest.json").read_text())
    assert app_manifest["load_address"] == "0x08008000"
    assert app_manifest["boot_sha256"]
    boot_calls = [call for call in calls if "-S boot" in " ".join(call)]
    assert len(boot_calls) == 1
    app_calls = [call for call in calls if "-DSTM32_APP=app" in call]
    assert app_calls
    assert "-DSTM32_APP_OFFSET=32768" in app_calls[-1]
    assert "-DSTM32_APP_SIZE=98304" in app_calls[-1]
    assert "-DSTM32_APP_OFFSET=0" in boot_calls[0]
    assert "-DSTM32_APP_SIZE=32768" in boot_calls[0]
    boot_manifest = json.loads((tmp_path / "out" / "boot" / "manifest.json").read_text())
    assert boot_manifest["layout"] == {
        "boot_offset": 0,
        "boot_size": 32768,
        "app_offset": 32768,
        "app_size": 98304,
        "slot": "app-a",
    }
    boot_config_arg = next(
        arg for arg in boot_calls[0] if arg.startswith("-DSTM32_DOTCONFIG=/workspace/")
    )
    boot_config_rel = boot_config_arg.removeprefix("-DSTM32_DOTCONFIG=/workspace/")
    assert (tmp_path / boot_config_rel).read_text() == "CONFIG_STM32_USE_DRIVERS=y\n"

    assert runner.invoke(app, ["build", "--app", "factory"]).exit_code == 0
    factory_manifest = json.loads(
        (tmp_path / "out" / "factory" / "firmware" / "manifest.json").read_text()
    )
    assert factory_manifest["boot_sha256"] == app_manifest["boot_sha256"]
    assert factory_manifest["load_address"] == "0x08008000"
    assert len([call for call in calls if "-S boot" in " ".join(call)]) == 1

    fragment = tmp_path / "app" / "factory" / "config.fragment"
    fragment.write_text(fragment.read_text() + "CONFIG_STM32_LOG_LEVEL_TRACE=y\n")
    assert runner.invoke(app, ["build", "--app", "factory"]).exit_code == 0
    assert len([call for call in calls if "-S boot" in " ".join(call)]) == 1

    config = tmp_path / ".config"
    config.write_text(config.read_text() + "CONFIG_STM32_LOG_LEVEL_DEBUG=y\n")
    assert runner.invoke(app, ["build", "--app", "app"]).exit_code == 0
    assert len([call for call in calls if "-S boot" in " ".join(call)]) == 2


def test_boot_manifest_layout_mismatch_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_project(tmp_path)
    manifest = tmp_path / "stmproject.toml"
    manifest.write_text(manifest.read_text() + "\n[boot]\nenabled = true\n")
    (tmp_path / "boot").mkdir()
    _write(tmp_path / "boot" / "CMakeLists.txt", "project(boot)\n")
    boot_out = tmp_path / "out" / "boot"
    _write(
        boot_out / "manifest.json",
        json.dumps(
            {
                "format": "stmtool-artifact-v1",
                "kind": "boot",
                "chip": "STM32F407VG",
                "board": "f4-discovery",
                "layout": {"slot": "wrong"},
                "artifacts": {
                    "elf": {"path": "boot.elf", "sha256": "x"},
                    "bin": {"path": "boot.bin", "sha256": "x"},
                },
            }
        ),
    )
    monkeypatch.chdir(tmp_path)
    _fake_sdk(monkeypatch, tmp_path)
    _mock_docker(monkeypatch)
    result = runner.invoke(app, ["build", "--app", "app"])
    assert result.exit_code == 1
    assert "boot artifact layout" in result.stdout
