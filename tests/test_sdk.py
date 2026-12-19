"""Tests for ``stmtool.sdk`` cache-management helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from stmtool import sdk as sdk_module


def _fake_completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> Any:
    class _R:
        def __init__(self) -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    return _R()


def test_list_versions_parses_git_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_module, "_ensure_cache", lambda: tmp_path)
    with patch(
        "stmtool.sdk.subprocess.run",
        return_value=_fake_completed(0, "v0.1.3\nv0.1.2\nv0.1.1\n"),
    ):
        versions = sdk_module.list_versions()
    assert versions == ["v0.1.3", "v0.1.2", "v0.1.1"]


def test_list_versions_returns_empty_on_git_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sdk_module, "_ensure_cache", lambda: tmp_path)
    with patch(
        "stmtool.sdk.subprocess.run",
        return_value=_fake_completed(returncode=128, stderr="fatal: not a git repo"),
    ):
        assert sdk_module.list_versions() == []


def test_current_version_returns_describe_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sdk_module, "_ensure_cache", lambda: tmp_path)
    with patch(
        "stmtool.sdk.subprocess.run",
        return_value=_fake_completed(0, "v0.1.3-2-gabcdef\n"),
    ):
        assert sdk_module.current_version() == "v0.1.3-2-gabcdef"


def test_current_version_empty_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_module, "_ensure_cache", lambda: tmp_path)
    with patch(
        "stmtool.sdk.subprocess.run",
        return_value=_fake_completed(returncode=128),
    ):
        assert sdk_module.current_version() == ""


def test_project_sdk_version_reads_toml(tmp_path: Path) -> None:
    (tmp_path / "stmproject.toml").write_text('[sdk]\nversion = "0.1.2"\n')
    assert sdk_module.project_sdk_version(tmp_path) == "0.1.2"


def test_project_sdk_version_missing_file_returns_none(tmp_path: Path) -> None:
    assert sdk_module.project_sdk_version(tmp_path) is None


def test_project_sdk_version_no_sdk_section(tmp_path: Path) -> None:
    (tmp_path / "stmproject.toml").write_text('[target]\nchip = "STM32F407VG"\n')
    assert sdk_module.project_sdk_version(tmp_path) is None


def test_project_sdk_version_handles_malformed_toml(tmp_path: Path) -> None:
    (tmp_path / "stmproject.toml").write_text("not = = valid")
    assert sdk_module.project_sdk_version(tmp_path) is None


def _git_repo(path: Path) -> None:
    import subprocess

    path.mkdir(parents=True, exist_ok=True)
    (path / "sdk").mkdir(exist_ok=True)
    (path / "templates").mkdir(exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=path, check=True)
    (path / "sdk" / "Kconfig").write_text('mainmenu "one"\n')
    (path / "templates" / "keep").write_text("x\n")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "one"], cwd=path, check=True)
    subprocess.run(["git", "tag", "v0.1.0"], cwd=path, check=True)
    (path / "sdk" / "Kconfig").write_text('mainmenu "two"\n')
    subprocess.run(["git", "commit", "-qam", "two"], cwd=path, check=True)
    subprocess.run(["git", "tag", "v0.2.0"], cwd=path, check=True)


def test_resolve_checkout_pins_distinct_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stmtool.project as project_module

    repo = tmp_path / "sdk-cache"
    _git_repo(repo)
    snapshots = tmp_path / "snapshots"
    monkeypatch.delenv("STMSDK_PATH", raising=False)
    monkeypatch.setenv("STMTOOL_SNAPSHOT_DIR", str(snapshots))
    monkeypatch.setattr(project_module, "_SDK_CACHE_DIR", repo)

    old = project_module.resolve_sdk_checkout("0.1.0")
    new = project_module.resolve_sdk_checkout("0.2.0")
    assert old.sha is not None and new.sha is not None
    assert old.sha != new.sha
    assert old.path != new.path
    assert old.path.parent == snapshots
    assert "one" in (old.path / "sdk" / "Kconfig").read_text()
    assert "two" in (new.path / "sdk" / "Kconfig").read_text()
    assert project_module.sdk_revision(old.path) == old.sha
    assert project_module.sdk_revision(new.path) == new.sha
    assert old.sha != project_module.sdk_revision(repo)
    assert new.sha == project_module.sdk_revision(repo)
    again = project_module.resolve_sdk_checkout("0.2.0")
    assert again.path == new.path
    assert project_module.sdk_revision(new.path) == new.sha


def test_resolve_checkout_bad_ref_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import stmtool.project as project_module

    repo = tmp_path / "sdk-cache"
    _git_repo(repo)
    monkeypatch.delenv("STMSDK_PATH", raising=False)
    monkeypatch.setenv("STMTOOL_SNAPSHOT_DIR", str(tmp_path / "snapshots"))
    monkeypatch.setattr(project_module, "_SDK_CACHE_DIR", repo)
    with pytest.raises(RuntimeError, match=r"0\.9\.9"):
        project_module.resolve_sdk_checkout("0.9.9")


def test_resolve_checkout_prefers_stmsdk_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stmtool.project as project_module

    repo = tmp_path / "local-sdk"
    _git_repo(repo)
    monkeypatch.setenv("STMSDK_PATH", str(repo))
    head = project_module.sdk_revision(repo)
    checkout = project_module.resolve_sdk_checkout("0.1.0")
    assert checkout.path == repo
    assert checkout.source == "STMSDK_PATH"
    assert checkout.sha is not None
    assert checkout.sha == head
    assert project_module.sdk_revision(repo) == head
    with pytest.raises(RuntimeError, match="missing"):
        project_module.resolve_sdk_checkout("missing")


def test_resolve_local_non_git_for_non_develop_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stmtool.project as project_module

    fake = tmp_path / "fake"
    (fake / "sdk").mkdir(parents=True)
    (fake / "templates").mkdir()
    monkeypatch.setenv("STMSDK_PATH", str(fake))
    checkout = project_module.resolve_sdk_checkout()
    assert checkout.path == fake
    assert checkout.sha is None
    with pytest.raises(RuntimeError, match="not a git repository"):
        project_module.resolve_sdk_checkout("0.1.0")
