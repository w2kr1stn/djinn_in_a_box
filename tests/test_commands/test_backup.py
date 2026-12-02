"""Tests for volume backup and restore commands."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from unittest.mock import ANY, patch

import pytest
import typer
from test_restore_lock_holders import fast_clock, flock_holder
from typer.testing import CliRunner

from djinn_in_a_box.cli.djinn import app
from djinn_in_a_box.commands import _lifecycle
from djinn_in_a_box.commands import backup as backup_module
from djinn_in_a_box.config.defaults import VOLUME_CATEGORIES, volume_categories
from djinn_in_a_box.config.loader import load_config, save_config
from djinn_in_a_box.config.models import AppConfig
from djinn_in_a_box.core import host_runtime, hostctl
from djinn_in_a_box.core.docker import RunResult, SyncRestoreResult
from djinn_in_a_box.core.exceptions import ZoneConfigurationError
from djinn_in_a_box.core.host_runtime import inspect_object
from djinn_in_a_box.core.ssh_delivery import GitSSHError

runner = CliRunner()


@pytest.fixture(autouse=True)
def _isolate_opencode_restore(monkeypatch: pytest.MonkeyPatch, mock_home: Path) -> None:
    from djinn_in_a_box.core import assistant
    from djinn_in_a_box.core import opencode_credentials as oc

    monkeypatch.setattr(assistant, "container_exists", lambda _: False)
    monkeypatch.setattr(
        oc, "default_audit_root", lambda: str(mock_home / ".local/state/djinn/opencode-audit")
    )
    monkeypatch.setattr(backup_module, "export_opencode_data_credentials", lambda: b"[]")


@pytest.fixture(autouse=True)
def isolate_backup_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup_module.tempfile, "tempdir", str(tmp_path))


def _sync_backup_fixture(tmp_path: Path, names: tuple[str, ...]) -> Path:
    backups = tmp_path / "backups"
    backups.mkdir()
    content = tmp_path / "restored.txt"
    content.write_bytes(b"restored bytes")
    outer_path = backups / "djinn-backup-2026-10-12.tar.gz"
    with tarfile.open(outer_path, "w:gz") as outer:
        for name in names:
            inner_path = tmp_path / f"djinn-sync-{name}.tar.gz"
            with tarfile.open(inner_path, "w:gz") as inner:
                inner.add(content, arcname="restored.txt")
            outer.add(inner_path, arcname=inner_path.name)
    return backups


@pytest.mark.parametrize("refusal", ["unknown", "parent", "link", "dangling", "file", "clear"])
def test_restore_refused_items_skip_extraction_and_hardening_and_continue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    from djinn_in_a_box.core import docker

    code = tmp_path / "code"
    code.mkdir()
    root = tmp_path / "config"
    root.mkdir()
    config = AppConfig(code_dir=code, config_root=root)
    refused_name = {"unknown": "unknown", "parent": ".."}.get(refusal, "claude")
    target = root / refused_name
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    (outside / "keep").write_bytes(b"outside bytes")
    before = (outside.stat().st_mode, (outside / "keep").stat().st_mode)
    if refusal in {"link", "dangling"}:
        target.symlink_to(outside if refusal == "link" else outside / "missing")
    elif refusal == "file":
        target.write_bytes(b"wrong type")
    elif refusal == "clear":
        target.mkdir()
    backups = _sync_backup_fixture(tmp_path, (refused_name, "codex"))
    monkeypatch.delenv("DJINN_CONFIG_ROOT", raising=False)
    real_clear = docker.clear_directory

    def clear(path: Path) -> None:
        if refusal == "clear" and path == target:
            raise PermissionError("clear denied")
        real_clear(path)

    with (
        patch.object(backup_module, "load_config", return_value=config),
        patch.object(_lifecycle, "get_running_containers", return_value=[]),
        patch.object(backup_module, "BACKUPS_DIR", backups),
        patch.object(docker, "clear_directory", side_effect=clear),
        patch.object(docker, "_run_captured", wraps=docker._run_captured) as extract,
        patch.object(
            backup_module,
            "_harden_restored_sync_directories",
            wraps=backup_module._harden_restored_sync_directories,
        ) as harden,
    ):
        result = runner.invoke(app, ["restore"], input="y\n")
    assert result.exit_code == 1, result.output
    assert f"sync/{refused_name}:" in result.output
    assert "Restore completed with errors" in result.output
    extract.assert_called_once()
    assert extract.call_args.args[0][-1] == str(root / "codex")
    harden.assert_called_once_with(root / "codex")
    assert (root / "codex/restored.txt").read_bytes() == b"restored bytes"
    assert (root / "codex").stat().st_mode & 0o777 == 0o700
    assert (outside / "keep").read_bytes() == b"outside bytes"
    assert before == (outside.stat().st_mode, (outside / "keep").stat().st_mode)
    if refusal == "unknown":
        assert not target.exists()


def test_backup_restore_lifecycle_guard_order(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    @contextmanager
    def control() -> Iterator[None]:
        calls.append("control-enter")
        yield
        calls.append("control-exit")

    @contextmanager
    def creation() -> Iterator[None]:
        calls.append("creation-enter")
        yield
        calls.append("creation-exit")

    monkeypatch.setattr(hostctl, "control_guard", control)
    monkeypatch.setattr(host_runtime, "creation_guard", creation)
    with _lifecycle.lifecycle_guard():
        calls.append("body")
    assert calls == ["control-enter", "creation-enter", "body", "creation-exit", "control-exit"]


@pytest.mark.parametrize("command", ["backup", "restore"])
@pytest.mark.parametrize("failure", ["state-parent", "control-lock", "creator-lock"])
def test_backup_restore_guard_filesystem_failure_exits_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, failure: str
) -> None:
    state = tmp_path / "state"
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    monkeypatch.setattr(host_runtime, "runtime_root", lambda **kwargs: runtime)
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    outside = tmp_path / "keep"
    outside.write_bytes(b"outside bytes")
    outside.chmod(0o640)
    before = outside.stat().st_mode
    if failure == "state-parent":
        state.write_bytes(b"state file")
        refused = state
    else:
        refused = (
            hostctl.state_root() / "control.lock"
            if failure == "control-lock"
            else runtime / "creator.lock"
        )
        refused.symlink_to(outside)
    fds = len(os.listdir("/proc/self/fd"))
    with (
        patch.object(backup_module, "load_config") as load,
        patch.object(_lifecycle, "get_running_containers") as running,
    ):
        result = runner.invoke(app, [command])
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    assert str(refused) in result.output.replace("\n", "")
    load.assert_not_called()
    running.assert_not_called()
    assert len(os.listdir("/proc/self/fd")) == fds
    assert not hostctl._held.active
    assert outside.read_bytes() == b"outside bytes"
    assert outside.stat().st_mode == before


@pytest.mark.parametrize(
    "failure", [hostctl.HostctlError("body"), GitSSHError("body"), OSError("body")]
)
def test_lifecycle_guard_body_exceptions_pass_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    monkeypatch.setattr(host_runtime, "runtime_root", lambda **kwargs: runtime)
    fds = len(os.listdir("/proc/self/fd"))
    with (
        patch.object(_lifecycle, "error") as error,
        pytest.raises(type(failure)) as raised,
        _lifecycle.lifecycle_guard(),
    ):
        raise failure
    assert raised.value is failure
    error.assert_not_called()
    assert len(os.listdir("/proc/self/fd")) == fds
    assert not hostctl._held.active


@pytest.mark.parametrize("failure", [ZoneConfigurationError("wrong type"), OSError("denied")])
def test_restore_hardening_failure_is_failed_item_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    code = tmp_path / "code"
    code.mkdir()
    root = tmp_path / "config"
    config = AppConfig(code_dir=code, config_root=root)
    backups = _sync_backup_fixture(tmp_path, ("claude", "codex"))
    monkeypatch.delenv("DJINN_CONFIG_ROOT", raising=False)
    real_harden = backup_module._harden_restored_sync_directories

    def harden(path: Path) -> None:
        if path.name == "claude":
            raise failure
        real_harden(path)

    with (
        patch.object(backup_module, "load_config", return_value=config),
        patch.object(_lifecycle, "get_running_containers", return_value=[]),
        patch.object(backup_module, "BACKUPS_DIR", backups),
        patch.object(
            backup_module, "_harden_restored_sync_directories", side_effect=harden
        ) as secure,
    ):
        result = runner.invoke(app, ["restore"], input="y\n")
    assert result.exit_code == 1, result.output
    assert "failed to secure restored sync directory" in result.output
    assert "Restore completed with errors" in result.output
    assert [call.args[0] for call in secure.call_args_list] == [root / "claude", root / "codex"]
    assert (root / "codex").stat().st_mode & 0o777 == 0o700


def test_restore_deep_sync_tree_hardens_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = tmp_path / "code"
    code.mkdir()
    root = tmp_path / "config"
    config = AppConfig(code_dir=code, config_root=root)
    backups = _sync_backup_fixture(tmp_path, ("claude", "codex"))
    depth = sys.getrecursionlimit() + 11
    directories = [root / "claude"]
    for _ in range(depth):
        directories.append(directories[-1] / "d")
    content = tmp_path / "restored.txt"
    inner_path = tmp_path / "djinn-sync-claude.tar.gz"
    with tarfile.open(inner_path, "w:gz") as inner:
        for level in range(1, depth + 1):
            directory = tarfile.TarInfo("/".join(["d"] * level))
            directory.type = tarfile.DIRTYPE
            directory.mode = 0o755
            inner.addfile(directory)
        inner.add(content, arcname="/".join(["d"] * depth + ["deep-file"]))
    with tarfile.open(backups / "djinn-backup-2026-10-12.tar.gz", "w:gz") as outer:
        for name in ("claude", "codex"):
            inner_path = tmp_path / f"djinn-sync-{name}.tar.gz"
            outer.add(inner_path, arcname=inner_path.name)
    monkeypatch.delenv("DJINN_CONFIG_ROOT", raising=False)
    fds = len(os.listdir("/proc/self/fd"))
    try:
        with (
            patch.object(backup_module, "load_config", return_value=config),
            patch.object(_lifecycle, "get_running_containers", return_value=[]),
            patch.object(backup_module, "BACKUPS_DIR", backups),
            patch.object(backup_module.typer, "confirm", return_value=True),
        ):
            backup_module.restore()
        assert (directories[-1] / "deep-file").read_bytes() == b"restored bytes"
        assert all(directory.stat().st_mode & 0o777 == 0o700 for directory in directories)
        assert (root / "codex/restored.txt").read_bytes() == b"restored bytes"
        assert (root / "codex").stat().st_mode & 0o777 == 0o700
        assert len(os.listdir("/proc/self/fd")) == fds
    finally:
        leaf = directories[-1] / "deep-file"
        if leaf.exists():
            leaf.unlink()
        for directory in reversed(directories):
            if directory.is_dir():
                directory.rmdir()


def test_restore_walk_error_fails_item_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = tmp_path / "code"
    code.mkdir()
    root = tmp_path / "config"
    config = AppConfig(code_dir=code, config_root=root)
    backups = _sync_backup_fixture(tmp_path, ("claude", "codex"))
    inner_path = tmp_path / "djinn-sync-claude.tar.gz"
    with tarfile.open(inner_path, "w:gz") as inner:
        directory = tarfile.TarInfo("denied-child")
        directory.type = tarfile.DIRTYPE
        directory.mode = 0o755
        inner.addfile(directory)
        inner.add(tmp_path / "restored.txt", arcname="denied-child/restored.txt")
    with tarfile.open(backups / "djinn-backup-2026-10-12.tar.gz", "w:gz") as outer:
        for name in ("claude", "codex"):
            inner_path = tmp_path / f"djinn-sync-{name}.tar.gz"
            outer.add(inner_path, arcname=inner_path.name)
    monkeypatch.delenv("DJINN_CONFIG_ROOT", raising=False)
    real_scandir = os.scandir
    probed = False

    def denied(path: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal probed
        if Path(path) == root / "claude/denied-child":
            probed = True
            raise PermissionError("walk denied")
        return real_scandir(path, *args, **kwargs)

    fds = len(os.listdir("/proc/self/fd"))
    with (
        patch.object(backup_module, "load_config", return_value=config),
        patch.object(_lifecycle, "get_running_containers", return_value=[]),
        patch.object(backup_module, "BACKUPS_DIR", backups),
        patch.object(backup_module.os, "scandir", side_effect=denied),
    ):
        result = runner.invoke(app, ["restore"], input="y\n")
    assert probed
    assert result.exit_code == 1, result.output
    assert "failed to secure restored sync directory: walk denied" in result.output
    assert "Restore completed with errors" in result.output
    assert (root / "claude/denied-child/restored.txt").read_bytes() == b"restored bytes"
    assert (root / "codex/restored.txt").read_bytes() == b"restored bytes"
    assert (root / "codex").stat().st_mode & 0o777 == 0o700
    assert len(os.listdir("/proc/self/fd")) == fds


def test_hardening_chmods_before_scan_without_following_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "restored"
    outside = tmp_path / "outside"
    child = root / "child"
    for directory in (root, outside, child):
        directory.mkdir()
        directory.chmod(0o755)
    (root / "outside-link").symlink_to(outside, target_is_directory=True)
    (root / "dangling").symlink_to(outside / "missing")
    (child / "file").write_bytes(b"restored")
    real_chmod = os.chmod
    real_scandir = os.scandir
    chmodded: list[Path] = []
    scanned: list[Path] = []

    class Entry:
        def __init__(self, entry: os.DirEntry[str]) -> None:
            self.entry = entry
            self.path = entry.path

        def is_symlink(self) -> bool:
            return self.entry.is_symlink()

        def is_dir(self, *args: Any, **kwargs: Any) -> bool:
            assert not self.entry.is_symlink(), "links must be skipped before checking directories"
            assert kwargs.get("follow_symlinks") is False
            return self.entry.is_dir(*args, **kwargs)

    def chmod(path: Any, *args: Any, **kwargs: Any) -> None:
        assert kwargs.get("follow_symlinks") is False
        chmodded.append(Path(path))
        real_chmod(path, *args, **kwargs)

    @contextmanager
    def scandir(path: Any, *args: Any, **kwargs: Any) -> Iterator[Iterator[Entry]]:
        assert Path(path) in chmodded
        assert Path(path).stat().st_mode & 0o777 == 0o700
        scanned.append(Path(path))
        with real_scandir(path, *args, **kwargs) as entries:
            yield (Entry(entry) for entry in entries)

    monkeypatch.setattr(backup_module.os, "chmod", chmod)
    monkeypatch.setattr(backup_module.os, "scandir", scandir)
    fds = len(os.listdir("/proc/self/fd"))
    backup_module._harden_restored_sync_directories(root)
    assert chmodded == scanned == [root, child]
    assert (child / "file").read_bytes() == b"restored"
    assert outside.stat().st_mode & 0o777 == 0o755
    assert len(os.listdir("/proc/self/fd")) == fds


@pytest.mark.parametrize("command", ["backup", "restore"])
def test_backup_restore_hold_lifecycle_guards_through_last_host_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    monkeypatch.setattr(host_runtime, "runtime_root", lambda **kwargs: runtime)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    code = tmp_path / "code"
    code.mkdir()
    root = tmp_path / "config"
    (root / "claude").mkdir(parents=True)
    config = AppConfig(code_dir=code, config_root=root)
    backups = _sync_backup_fixture(tmp_path, ("claude",))
    monkeypatch.delenv("DJINN_CONFIG_ROOT", raising=False)
    probes: list[str] = []
    real_rmtree = backup_module.shutil.rmtree

    def probe(label: str) -> None:
        with pytest.raises(GitSSHError, match="creation is pending"):
            descriptor = host_runtime.acquire_creation_lock(runtime)
            os.close(descriptor)
        assert hostctl._held.active
        probes.append(label)

    def running(*, prefix: str) -> list[str]:
        assert prefix == "djinn"
        probe("running-check")
        return []

    def cleanup(path: Path, *args: Any, **kwargs: Any) -> None:
        probe("last-host-step")
        real_rmtree(path, *args, **kwargs)

    with (
        patch.object(backup_module, "load_config", return_value=config),
        patch.object(_lifecycle, "get_running_containers", side_effect=running),
        patch.object(backup_module, "get_existing_volumes_by_category", return_value=[]),
        patch.object(backup_module, "BACKUPS_DIR", backups),
        patch.object(backup_module.shutil, "rmtree", side_effect=cleanup),
    ):
        result = runner.invoke(
            app, ["backup", "--no-encrypt"] if command == "backup" else ["restore"], input="y\n"
        )
    assert result.exit_code == 0, result.output
    assert probes == ["running-check", "last-host-step"]
    descriptor = host_runtime.acquire_creation_lock(runtime)
    os.close(descriptor)
    assert not hostctl._held.active


@pytest.mark.parametrize("command", ["backup", "restore"])
@pytest.mark.parametrize("held", ["creator", "control"])
def test_backup_restore_held_lock_precedes_every_host_path_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, held: str
) -> None:
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    monkeypatch.setattr(host_runtime, "runtime_root", lambda **kwargs: runtime)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    backups = tmp_path / "backups"
    descriptor = host_runtime.acquire_creation_lock(runtime) if held == "creator" else None
    try:
        with (
            patch.object(backup_module, "load_config") as load,
            patch.object(_lifecycle, "get_running_containers") as running,
            patch.object(backup_module, "_collect_items") as collect,
            patch.object(backup_module, "_list_backups") as listing,
            patch.object(backup_module.tempfile, "mkdtemp") as stage,
            patch.object(backup_module, "BACKUPS_DIR", backups),
        ):
            if held == "control":
                monkeypatch.setattr(
                    hostctl,
                    "control_guard",
                    lambda: (_ for _ in ()).throw(hostctl.HostctlError("busy")),
                )
            result = runner.invoke(
                app, ["backup", "--no-encrypt"] if command == "backup" else ["restore"], input="y\n"
            )
        assert result.exit_code == 1, result.output
        message = "creation is pending" if held == "creator" else "busy"
        assert message in result.output
        assert isinstance(result.exception, SystemExit)
        for spy in (load, running, collect, listing, stage):
            spy.assert_not_called()
        assert not backups.exists()
    finally:
        if descriptor is not None:
            os.close(descriptor)


@pytest.mark.parametrize(
    ("selection", "expected_volumes", "expected_sync"),
    [
        (
            "default",
            {"djinn-opencode-data", "djinn-packages", "djinn-journal"},
            {"claude", "codex", "opencode", "gh", "age", "repo-dotfiles"},
        ),
        ("data", {"djinn-opencode-data", "djinn-packages", "djinn-journal"}, set()),
        (
            "cache",
            {"djinn-agent-docker", "djinn-uv-cache", "djinn-tools-cache", "djinn-scratch"},
            set(),
        ),
        (
            "combined",
            {
                "djinn-opencode-data",
                "djinn-packages",
                "djinn-journal",
                "djinn-uv-cache",
                "djinn-tools-cache",
                "djinn-scratch",
                "djinn-agent-docker",
            },
            {"claude", "codex", "opencode", "gh", "age", "repo-dotfiles"},
        ),
        ("credentials", set(), {"claude", "codex", "opencode", "gh", "age"}),
        ("repo-dotfiles", set(), {"repo-dotfiles"}),
        (
            "unplugged-bind",
            {"djinn-opencode-data", "djinn-packages", "djinn-journal"},
            {"claude", "codex", "opencode", "gh", "age", "repo-dotfiles"},
        ),
        ("none", set(), set()),
    ],
    ids=[
        "default",
        "data",
        "cache",
        "combined",
        "credentials",
        "repo-dotfiles",
        "unplugged-bind",
        "none",
    ],
)
def test_declared_backup_categories(
    selection: str,
    expected_volumes: set[str],
    expected_sync: set[str],
    declared_app_config: AppConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = declared_app_config
    if selection == "unplugged-bind":
        data = config.model_dump()
        data["mounts"]["archive"]["source"] = str(tmp_path / "unplugged")
        config = AppConfig.model_validate(data)
    monkeypatch.delenv("DJINN_CONFIG_ROOT", raising=False)
    original = {category: list(names) for category, names in VOLUME_CATEGORIES.items()}
    snapshot = volume_categories(config)
    assert snapshot == {
        "cache": [
            "djinn-agent-docker",
            "djinn-uv-cache",
            "djinn-tools-cache",
            "djinn-vscode-server",
            "djinn-scratch",
        ],
        "data": [
            "djinn-opencode-data",
            "djinn-vscode-workspaces",
            "djinn-packages",
            "djinn-journal",
        ],
        "none": ["djinn-desktop-dbus", "djinn-desktop-audio", "djinn-worker"],
    }
    snapshot["data"].clear()
    assert original == VOLUME_CATEGORIES
    assert volume_categories(config)["data"] == [
        "djinn-opencode-data",
        "djinn-vscode-workspaces",
        "djinn-packages",
        "djinn-journal",
    ]
    assert volume_categories() == original

    def write_volume(name: str, dest: Path) -> RunResult:
        with tarfile.open(dest / f"{name}.tar.gz", "w:gz"):
            pass
        return RunResult(0)

    def write_sync(path: Path, dest: Path) -> RunResult:
        with tarfile.open(dest / f"djinn-sync-{path.name}.tar.gz", "w:gz"):
            pass
        return RunResult(0)

    backups_dir = tmp_path / "backups"
    selected = {
        "default": [],
        "unplugged-bind": [],
        "combined": ["data", "cache", "credentials", "repo-dotfiles"],
    }.get(selection, [selection])
    args = ["backup", "--no-encrypt"]
    for category in selected:
        args.extend(["--categories", category])
    with (
        patch.object(backup_module, "load_config", return_value=config) as load,
        patch.object(_lifecycle, "get_running_containers", return_value=[]),
        patch(
            "djinn_in_a_box.core.docker.volume_exists",
            side_effect=lambda name: name
            not in {
                "djinn-vscode-server",
                "djinn-vscode-workspaces",
            },
        ),
        patch.object(backup_module, "backup_volume", side_effect=write_volume) as volumes,
        patch.object(backup_module, "backup_sync_path", side_effect=write_sync) as sync,
        patch.object(backup_module, "BACKUPS_DIR", backups_dir),
    ):
        result = runner.invoke(app, args)
    load.assert_called_once()
    if selection == "none":
        assert result.exit_code == 0, result.output
        assert "No existing volumes" in result.output
        volumes.assert_not_called()
        sync.assert_not_called()
        assert not backups_dir.exists()
        return
    assert result.exit_code == 0, result.output
    assert {call.args[0] for call in volumes.call_args_list} == expected_volumes
    assert {call.args[0] for call in sync.call_args_list} == {
        config.config_root / name for name in expected_sync
    }
    with tarfile.open(next(backups_dir.glob("*.tar.gz"))) as outer:
        members = {member.name for member in outer.getmembers() if member.isfile()}
    assert members == {
        (
            f"declared-volumes/{name}.tar.gz"
            if name in {"djinn-journal", "djinn-scratch"}
            else f"{name}.tar.gz"
        )
        for name in expected_volumes
    } | {f"djinn-sync-{name}.tar.gz" for name in expected_sync}
    assert not (tmp_path / "unplugged").exists()
    assert (tmp_path / "external" / ".drive-ready").is_file()
    assert (tmp_path / "external" / "sentinel").read_text() == "external"


@pytest.mark.parametrize(
    ("case", "members", "mounts", "expected_volumes", "expected_sync", "skipped"),
    [
        (
            "desktop-runtime",
            [
                "djinn-desktop-dbus.tar.gz",
                "djinn-desktop-audio.tar.gz",
                "declared-volumes/djinn-desktop-audio.tar.gz",
            ],
            {},
            set(),
            set(),
            set(),
        ),
        ("data", ["declared-volumes/djinn-journal.tar.gz"], {}, {"djinn-journal"}, set(), set()),
        ("cache", ["declared-volumes/djinn-scratch.tar.gz"], {}, {"djinn-scratch"}, set(), set()),
        (
            "sync-project",
            ["declared-volumes/djinn-sync-project.tar.gz"],
            {"sync-project": "data"},
            {"djinn-sync-project"},
            set(),
            set(),
        ),
        (
            "changed-category",
            ["declared-volumes/djinn-journal.tar.gz"],
            {"journal": "cache"},
            {"djinn-journal"},
            set(),
            set(),
        ),
        ("none", ["declared-volumes/djinn-worker.tar.gz"], {}, set(), set(), {"djinn-worker"}),
        ("removed", ["declared-volumes/djinn-removed.tar.gz"], {}, set(), set(), {"djinn-removed"}),
        (
            "built-in",
            ["djinn-opencode-data.tar.gz", "djinn-packages.tar.gz", "djinn-sync-codex.tar.gz"],
            {},
            {"djinn-opencode-data", "djinn-packages"},
            {"codex"},
            set(),
        ),
        (
            "sync-claude-pair",
            ["djinn-sync-claude.tar.gz", "declared-volumes/djinn-sync-claude.tar.gz"],
            {"sync-claude": "none"},
            set(),
            {"claude"},
            {"djinn-sync-claude"},
        ),
    ],
    ids=[
        "desktop-runtime",
        "data",
        "cache",
        "sync-project",
        "changed-category",
        "none",
        "removed",
        "built-in",
        "sync-claude-pair",
    ],
)
def test_declared_volume_restore_namespace(
    case: str,
    members: list[str],
    mounts: dict[str, str],
    expected_volumes: set[str],
    expected_sync: set[str],
    skipped: set[str],
    declared_app_config: AppConfig,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DJINN_CONFIG_ROOT", raising=False)
    data = declared_app_config.model_dump()
    for name, category in mounts.items():
        data["mounts"][name] = {
            "volume": True,
            "target": f"/home/dev/{name}",
            "backup": category,
        }
    config = AppConfig.model_validate(data)
    if case == "sync-project":
        # Let a prefix-first mutation reach the routing assertions, not a missing-path error.
        (config.config_root / "project").mkdir()
    backups_dir = tmp_path / "backups"
    backups_dir.mkdir()
    inner = tmp_path / "inner.tar.gz"
    with tarfile.open(inner, "w:gz"):
        pass
    with tarfile.open(backups_dir / "djinn-backup-2026-10-04.tar.gz", "w:gz") as outer:
        for member in members:
            outer.add(inner, arcname=member)
    with (
        patch.object(backup_module, "load_config", return_value=config),
        patch.object(_lifecycle, "get_running_containers", return_value=[]),
        patch.object(backup_module, "BACKUPS_DIR", backups_dir),
        patch.object(backup_module, "restore_volume", return_value=RunResult(0)) as volume,
        patch.object(
            backup_module,
            "restore_sync_path",
            return_value=SyncRestoreResult(0, extraction_admitted=True),
        ) as sync,
    ):
        result = runner.invoke(app, ["restore"], input="y\n")
    assert result.exit_code == 0, (case, result.output)
    assert {call.args[0] for call in volume.call_args_list} == expected_volumes
    assert {call.args[0] for call in sync.call_args_list} == expected_sync
    assert len(volume.call_args_list) == len(expected_volumes)
    assert len(sync.call_args_list) == len(expected_sync)
    for call in volume.call_args_list:
        declared = f"declared-volumes/{call.args[0]}.tar.gz" in members
        assert (call.args[1].name == "declared-volumes") == declared
    for call in sync.call_args_list:
        assert call.args[1].name != "declared-volumes"
        assert call.args[2] is config
    for name in skipped:
        assert name in result.output and "Skipping declared volume" in result.output
    assert (tmp_path / "external" / ".drive-ready").is_file()
    assert (tmp_path / "external" / "sentinel").read_text() == "external"


@pytest.fixture(autouse=True)
def mock_backup_config(mock_app_config: AppConfig) -> Generator[None]:
    """Existing command tests do not exercise config loading."""
    with patch("djinn_in_a_box.commands.backup.load_config", return_value=mock_app_config):
        yield


@pytest.fixture(autouse=True)
def mock_age_for_backup_commands() -> Generator[None]:
    """Keep command tests non-interactive while preserving age orchestration."""

    def encrypt_for_test(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        temp_path = Path(argv[argv.index("-o") + 1])
        archive_source = Path(argv[-1])
        temp_path.write_bytes(b"age-encryption.org/v1\n" + archive_source.read_bytes())
        return subprocess.CompletedProcess(argv, 0)

    with (
        patch("djinn_in_a_box.commands.backup.shutil.which", return_value="/usr/bin/age"),
        patch("djinn_in_a_box.commands.backup._has_controlling_terminal", return_value=True),
        patch("djinn_in_a_box.commands.backup.subprocess") as mock_subprocess,
    ):
        mock_subprocess.run.side_effect = encrypt_for_test
        yield


class TestGuardNoContainersRunning:
    """Tests for _guard_no_containers_running."""

    def test_passes_when_no_containers(self) -> None:
        with patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]):
            _lifecycle.guard_no_containers_running()

    def test_refuses_an_unknown_container_state_from_the_docker_probe(self) -> None:
        with (
            patch(
                "djinn_in_a_box.core.docker.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    ["docker", "ps"], 1, stdout="", stderr="daemon unavailable"
                ),
            ),
            pytest.raises(typer.Exit) as exc_info,
        ):
            _lifecycle.guard_no_containers_running()

        assert exc_info.value.exit_code == 1

    def test_exits_when_containers_running(self) -> None:
        with patch.object(_lifecycle, "get_running_containers", return_value=["djinn"]):
            with pytest.raises(typer.Exit) as exc_info:
                _lifecycle.guard_no_containers_running()
            assert exc_info.value.exit_code == 1


class TestCollectItems:
    """Tests for _collect_items."""

    def test_collects_volumes_only(self) -> None:
        with (
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-uv-cache"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
        ):
            volumes, sync_paths = backup_module._collect_items(["cache"])
            assert volumes == ["djinn-uv-cache"]
            assert sync_paths == []

    def test_collects_sync_paths_only(self, tmp_path: Path) -> None:
        fake_path = tmp_path / "claude"
        with (
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[fake_path],
            ),
        ):
            volumes, sync_paths = backup_module._collect_items(["credentials"])
            assert volumes == []
            assert sync_paths == [fake_path]

    def test_exits_on_unknown_category(self) -> None:
        with pytest.raises(typer.Exit) as exc_info:
            backup_module._collect_items(["invalid"])
        assert exc_info.value.exit_code == 1

    def test_collects_from_multiple_categories(self, tmp_path: Path) -> None:
        fake_path = tmp_path / "claude"
        with (
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                side_effect=[["djinn-uv-cache"], []],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                side_effect=[[], [fake_path]],
            ),
        ):
            volumes, sync_paths = backup_module._collect_items(["cache", "credentials"])
            assert volumes == ["djinn-uv-cache"]
            assert sync_paths == [fake_path]

    def test_passes_config_to_sync_path_collection(self, tmp_path: Path) -> None:
        config = AppConfig(code_dir=tmp_path, config_root=tmp_path / "configured-root")
        with (
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ) as mock_sync,
        ):
            backup_module._collect_items(["credentials"], config)

        mock_sync.assert_called_once_with("credentials", config)


class TestBackupCommand:
    """Tests for the backup command."""

    def test_backup_refuses_unknown_container_state_from_the_docker_probe(self) -> None:
        with (
            patch(
                "djinn_in_a_box.core.docker.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    ["docker", "ps"], 1, stdout="", stderr="daemon unavailable"
                ),
            ),
            patch(
                "djinn_in_a_box.commands.backup._collect_items",
                side_effect=AssertionError("backup proceeded after an unknown Docker state"),
            ),
            pytest.raises(typer.Exit) as exc_info,
        ):
            backup_module.backup()

        assert exc_info.value.exit_code == 1

    def test_unknown_volume_inspection_preserves_existing_backup(self, tmp_path, monkeypatch):
        archive = tmp_path / "djinn-backup-2026-01-01.tar.gz"
        archive.write_bytes(b"previous backup")
        failure = subprocess.CompletedProcess([], 1, "", "open metadata: no such file or directory")
        monkeypatch.setattr(_lifecycle, "get_running_containers", lambda **kw: [])
        monkeypatch.setattr(backup_module, "load_config", lambda: AppConfig(code_dir=tmp_path))
        monkeypatch.setattr(backup_module, "BACKUPS_DIR", tmp_path)
        monkeypatch.setattr(host_runtime, "inspect_object", inspect_object)
        monkeypatch.setattr(subprocess, "run", lambda *a, **kw: failure)
        result = runner.invoke(app, ["backup", "--categories", "data"])
        assert result.exit_code == 1 and "ownership is unknown" in result.output
        assert archive.read_bytes() == b"previous backup"

    def test_aborts_when_containers_running(self) -> None:
        with patch.object(_lifecycle, "get_running_containers", return_value=["djinn"]):
            with pytest.raises(typer.Exit) as exc_info:
                backup_module.backup()
            assert exc_info.value.exit_code == 1

    def test_exits_when_no_volumes_found(self) -> None:
        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
        ):
            with pytest.raises(typer.Exit) as exc_info:
                backup_module.backup()
            assert exc_info.value.exit_code == 0

    def test_backup_creates_archive(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        staged_outer = staging_dir / f"djinn-backup-{datetime.now(tz=UTC):%Y-%m-%d}.tar.gz"
        real_iterdir = Path.iterdir
        real_add = cast(Callable[..., Any], tarfile.TarFile.add)
        added_paths: list[str] = []

        def include_staged_outer(path: Path) -> Iterator[Path]:
            children = list(real_iterdir(path))
            if path == staging_dir:
                children.append(staged_outer)
            return iter(children)

        def record_add(
            archive: tarfile.TarFile, name: str, *args: object, **kwargs: object
        ) -> None:
            added_paths.append(name)
            real_add(archive, name, *args, **kwargs)

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.get_existing_volumes_by_category") as mock_get,
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch("djinn_in_a_box.commands.backup.backup_volume") as mock_backup,
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch.object(Path, "iterdir", new=include_staged_outer),
            patch.object(tarfile.TarFile, "add", new=record_add),
        ):
            mock_get.side_effect = [["djinn-opencode-data"], [], []]
            mock_backup.return_value = RunResult(returncode=0, stdout="", stderr="")

            fake_archive = staging_dir / "djinn-opencode-data.tar.gz"
            with tarfile.open(fake_archive, "w:gz") as _tar:
                pass  # empty archive is fine for test

            backup_module.backup()

            mock_backup.assert_called_once_with("djinn-opencode-data", staging_dir)
            archives = list(backups_dir.glob("djinn-backup-*.tar.gz.age"))
            assert len(archives) == 1
            assert archives[0].read_bytes().startswith(b"age-encryption.org/v1\n")
            assert str(staged_outer) not in added_paths

    def test_backup_replaces_previous(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        old_backup = backups_dir / "djinn-backup-2026-01-01.tar.gz"
        old_backup.touch()

        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.get_existing_volumes_by_category") as mock_get,
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch("djinn_in_a_box.commands.backup.backup_volume") as mock_backup,
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
        ):
            mock_get.return_value = ["djinn-opencode-data"]
            mock_backup.return_value = RunResult(returncode=0, stdout="", stderr="")

            fake_archive = staging_dir / "djinn-opencode-data.tar.gz"
            with tarfile.open(fake_archive, "w:gz") as _tar:
                pass

            backup_module.backup()

            assert not old_backup.exists()
            archives = list(backups_dir.glob("djinn-backup-*.tar.gz.age"))
            assert len(archives) == 1

        message = capsys.readouterr().err
        assert "Removed unencrypted backup" in message
        assert old_backup.name in message

    def test_no_encrypt_replaces_previous_encrypted_archive(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        old_backup = backups_dir / "djinn-backup-2026-01-01.tar.gz.age"
        old_backup.write_bytes(b"age-encryption.org/v1\nold")
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_archive = staging_dir / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-opencode-data"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.backup_volume", return_value=RunResult(0, "", "")
            ),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
        ):
            backup_module.backup(no_encrypt=True)

        assert not old_backup.exists()
        assert len(list(backups_dir.glob("djinn-backup-*.tar.gz"))) == 1
        assert not list(backups_dir.glob("djinn-backup-*.tar.gz.age"))

    def test_backup_removes_stale_temp_archives_during_backup(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        stale = backups_dir / ".djinn-backup-orphan"
        stale.write_bytes(b"stale")
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_archive = staging_dir / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-opencode-data"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.backup_volume", return_value=RunResult(0, "", "")
            ),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
        ):
            backup_module.backup()

        assert not stale.exists()

    def test_backup_aborts_on_volume_failure(self, tmp_path: Path) -> None:
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.get_existing_volumes_by_category") as mock_get,
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch("djinn_in_a_box.commands.backup.backup_volume") as mock_backup,
            patch("djinn_in_a_box.commands.backup.tempfile") as mock_tempfile,
        ):
            mock_get.return_value = ["djinn-opencode-data"]
            mock_backup.return_value = RunResult(returncode=1, stdout="", stderr="backup failed")
            mock_tempfile.mkdtemp.return_value = str(staging_dir)

            with pytest.raises(typer.Exit) as exc_info:
                backup_module.backup()
            assert exc_info.value.exit_code == 1

    def test_backup_with_categories_flag(self, tmp_path: Path, mock_app_config: AppConfig) -> None:
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        backups_dir = tmp_path / "backups"

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.get_existing_volumes_by_category") as mock_get,
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch("djinn_in_a_box.commands.backup.backup_volume") as mock_backup,
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
        ):
            mock_get.return_value = ["djinn-uv-cache"]
            mock_backup.return_value = RunResult(returncode=0, stdout="", stderr="")

            fake_archive = staging_dir / "djinn-uv-cache.tar.gz"
            with tarfile.open(fake_archive, "w:gz") as _tar:
                pass

            backup_module.backup(categories=["cache"])

            mock_get.assert_called_once_with("cache", mock_app_config)

    def test_backup_collects_sync_paths_from_config_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("DJINN_CONFIG_ROOT", raising=False)
        code_dir = tmp_path / "code"
        code_dir.mkdir()
        configured_root = tmp_path / "configured-root"
        (configured_root / "claude").mkdir(parents=True)
        config_file = tmp_path / "config.toml"
        save_config(AppConfig(code_dir=code_dir, config_root=configured_root), config_file)

        backups_dir = tmp_path / "backups"
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()

        with (
            patch(
                "djinn_in_a_box.commands.backup.load_config",
                side_effect=lambda: load_config(config_file),
            ),
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=[],
            ),
            patch("djinn_in_a_box.commands.backup.backup_sync_path") as mock_backup_sync,
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
        ):
            mock_backup_sync.return_value = RunResult(returncode=0, stdout="", stderr="")

            backup_module.backup(categories=["credentials"])

        mock_backup_sync.assert_called_once_with(configured_root / "claude", staging_dir)

    def test_backup_tightens_existing_directory_and_archive_modes(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir(mode=0o755)
        backups_dir.chmod(0o755)
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_archive = staging_dir / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass
        real_mkstemp = backup_module.tempfile.mkstemp

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-opencode-data"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.backup_volume", return_value=RunResult(0, "", "")
            ),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch(
                "djinn_in_a_box.commands.backup.tempfile.mkstemp", wraps=real_mkstemp
            ) as mock_mkstemp,
        ):
            backup_module.backup()

        archive = next(backups_dir.glob("djinn-backup-*.tar.gz.age"))
        assert backups_dir.stat().st_mode & 0o777 == 0o700
        assert archive.stat().st_mode & 0o777 == 0o600
        assert mock_mkstemp.call_args.kwargs["dir"] == backups_dir

    def test_backup_preserves_previous_archive_when_publication_fails(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        previous = backups_dir / "djinn-backup-2026-01-01.tar.gz"
        previous.write_bytes(b"known-good")
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_archive = staging_dir / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-opencode-data"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.backup_volume", return_value=RunResult(0, "", "")
            ),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.os.replace", side_effect=OSError("disk full")),
            pytest.raises(OSError, match="disk full"),
        ):
            backup_module.backup()

        assert previous.read_bytes() == b"known-good"
        assert not list(backups_dir.glob(".djinn-backup-*"))

    def test_backup_reports_rotation_failure_after_publication(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        previous = backups_dir / "djinn-backup-2026-01-01.tar.gz"
        previous.touch()
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_archive = staging_dir / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass
        original_unlink = Path.unlink
        events: list[tuple[str, str]] = []
        warnings: list[str] = []

        def fail_for_previous(path: Path, missing_ok: bool = False) -> None:
            if path == previous:
                raise OSError("permission denied")
            original_unlink(path, missing_ok=missing_ok)

        def record_success(message: str) -> None:
            events.append(("success", message))

        def record_warning(message: str) -> None:
            events.append(("warning", message))
            warnings.append(message)

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-opencode-data"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.backup_volume", return_value=RunResult(0, "", "")
            ),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch.object(Path, "unlink", new=fail_for_previous),
            patch(
                "djinn_in_a_box.commands.backup.success",
                side_effect=record_success,
            ),
            patch(
                "djinn_in_a_box.commands.backup.warning",
                side_effect=record_warning,
            ),
        ):
            backup_module.backup()

        assert previous.exists()
        assert (
            len(list(backups_dir.glob("djinn-backup-*.tar.gz")))
            + len(list(backups_dir.glob("djinn-backup-*.tar.gz.age")))
            == 2
        )
        saved_at = next(
            index
            for index, (_, message) in enumerate(events)
            if message.startswith("Backup saved:")
        )
        warned_at = next(
            index
            for index, (kind, message) in enumerate(events)
            if kind == "warning" and message.startswith("Failed to remove old backup")
        )
        assert saved_at < warned_at
        assert "djinn-backup-2026-01-01.tar.gz" in warnings[-1]

    def test_backup_no_encrypt_publishes_cleartext_without_calling_age(
        self, tmp_path: Path
    ) -> None:
        backups_dir = tmp_path / "backups"
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_archive = staging_dir / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-opencode-data"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.backup_volume", return_value=RunResult(0, "", "")
            ),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.subprocess") as mock_subprocess,
            patch("djinn_in_a_box.commands.backup.warning") as mock_warning,
        ):
            backup_module.backup(no_encrypt=True)

        assert len(list(backups_dir.glob("djinn-backup-*.tar.gz"))) == 1
        assert not list(backups_dir.glob("djinn-backup-*.tar.gz.age"))
        mock_subprocess.run.assert_not_called()
        assert "can contain credentials" in mock_warning.call_args.args[0]

    def test_cli_no_encrypt_without_age_uses_atomic_private_publish(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir(mode=0o775)
        backups_dir.chmod(0o775)
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_archive = staging_dir / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass
        real_mkstemp = backup_module.tempfile.mkstemp
        real_replace = backup_module.os.replace

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-opencode-data"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.backup_volume", return_value=RunResult(0, "", "")
            ),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.shutil.which", return_value=None),
            patch(
                "djinn_in_a_box.commands.backup.tempfile.mkstemp", wraps=real_mkstemp
            ) as mock_mkstemp,
            patch("djinn_in_a_box.commands.backup.os.replace", wraps=real_replace) as mock_replace,
        ):
            result = runner.invoke(app, ["backup", "--no-encrypt"])

        assert result.exit_code == 0, result.output
        archives = list(backups_dir.glob("djinn-backup-*.tar.gz"))
        assert len(archives) == 1
        archive = archives[0]
        assert backups_dir.stat().st_mode & 0o777 == 0o700
        assert archive.stat().st_mode & 0o777 == 0o600
        mock_mkstemp.assert_called_once_with(prefix=".djinn-backup-", dir=backups_dir)
        mock_replace.assert_called_once()
        published_temp, published_archive = mock_replace.call_args.args
        assert Path(published_temp).parent == backups_dir
        assert Path(published_temp).name.startswith(".djinn-backup-")
        assert Path(published_archive) == archive
        assert not list(backups_dir.glob(".djinn-backup-*"))

    def test_backup_invokes_age_passphrase_without_a_secret(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_archive = staging_dir / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass
        events: list[tuple[str, str | None]] = []

        def record_warning_for_invocation(message: str) -> None:
            events.append(("warning", message))

        def run_age(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            events.append(("age", None))
            temp_path = Path(argv[argv.index("-o") + 1])
            temp_path.write_bytes(b"age-encryption.org/v1\n")
            return subprocess.CompletedProcess(argv, 0)

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-opencode-data"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.backup_volume", return_value=RunResult(0, "", "")
            ),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.subprocess") as mock_subprocess,
            patch(
                "djinn_in_a_box.commands.backup.warning",
                side_effect=record_warning_for_invocation,
            ),
        ):
            mock_subprocess.run.side_effect = run_age
            backup_module.backup()

        argv = mock_subprocess.run.call_args.args[0]
        assert argv[:2] == ["age", "--passphrase"]
        assert argv[2] == "-o"
        assert len(argv) == 5
        assert Path(argv[3]).parent == backups_dir
        assert Path(argv[4]).parent == staging_dir
        assert Path(argv[4]).name.startswith("djinn-backup-")
        assert Path(argv[4]).name.endswith(".tar.gz")
        assert mock_subprocess.run.call_args.kwargs == {"check": False}
        age_index = next(index for index, (kind, _) in enumerate(events) if kind == "age")
        pre_age_warnings = [
            message
            for kind, message in events[:age_index]
            if kind == "warning" and message is not None
        ]
        assert len(pre_age_warnings) == 1
        warning = pre_age_warnings[0]
        assert "empty input generates a passphrase shown once" in warning
        assert "older unencrypted backup is removed" in warning

    @pytest.mark.parametrize(
        "age_output",
        [
            pytest.param(b"", id="zero-byte"),
            pytest.param(b"not age", id="nonempty-without-header"),
        ],
    )
    def test_zero_byte_age_success_preserves_same_day_previous_archive(
        self, tmp_path: Path, age_output: bytes
    ) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        date_str = datetime.now(tz=UTC).strftime("%Y-%m-%d")
        previous = backups_dir / f"djinn-backup-{date_str}.tar.gz.age"
        previous_bytes = b"age-encryption.org/v1\nknown-good"
        previous.write_bytes(previous_bytes)
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_archive = staging_dir / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass

        def run_age(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            temp_path = Path(argv[argv.index("-o") + 1])
            temp_path.write_bytes(age_output)
            return subprocess.CompletedProcess(argv, 0)

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-opencode-data"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.backup_volume", return_value=RunResult(0, "", "")
            ),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.subprocess") as mock_subprocess,
            pytest.raises(typer.Exit) as exc_info,
        ):
            mock_subprocess.run.side_effect = run_age
            backup_module.backup()

        assert exc_info.value.exit_code == 1
        assert previous.read_bytes() == previous_bytes
        assert list(backups_dir.glob("djinn-backup-*.tar.gz.age")) == [previous]
        assert not list(backups_dir.glob(".djinn-backup-*"))

    def test_backup_missing_age_explains_the_opt_out(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        backups_dir = tmp_path / "backups"
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_archive = staging_dir / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-opencode-data"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.backup_volume", return_value=RunResult(0, "", "")
            ),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.shutil.which", return_value=None),
            pytest.raises(typer.Exit) as exc_info,
        ):
            backup_module.backup()

        assert exc_info.value.exit_code == 1
        assert "Install age or use --no-encrypt" in capsys.readouterr().err
        assert not list(backups_dir.glob("djinn-backup-*"))

    def test_backup_without_a_controlling_terminal_exits_before_publication(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        backups_dir = tmp_path / "backups"
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_archive = staging_dir / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-opencode-data"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.backup_volume", return_value=RunResult(0, "", "")
            ),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup._has_controlling_terminal", return_value=False),
            pytest.raises(typer.Exit) as exc_info,
        ):
            backup_module.backup()

        assert exc_info.value.exit_code == 1
        message = capsys.readouterr().err
        assert "controlling terminal" in message
        assert "interactive terminal" in message
        assert "--no-encrypt" in message
        assert not list(backups_dir.glob("djinn-backup-*"))

    def test_encryption_failure_preserves_previous_backup_and_cleans_temp(
        self, tmp_path: Path
    ) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        previous = backups_dir / "djinn-backup-2026-01-01.tar.gz"
        previous.write_bytes(b"known-good")
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_archive = staging_dir / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-opencode-data"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.backup_volume", return_value=RunResult(0, "", "")
            ),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.subprocess") as mock_subprocess,
            pytest.raises(typer.Exit) as exc_info,
        ):
            mock_subprocess.run.return_value = subprocess.CompletedProcess([], 1)
            backup_module.backup()

        assert exc_info.value.exit_code == 1
        assert previous.read_bytes() == b"known-good"
        assert not list(backups_dir.glob(".djinn-backup-*"))
        assert not list(backups_dir.glob("djinn-backup-*.tar.gz.age"))

    def test_backup_removes_publish_temp_when_age_is_interrupted(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_archive = staging_dir / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-opencode-data"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.backup_volume", return_value=RunResult(0, "", "")
            ),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.subprocess") as mock_subprocess,
            pytest.raises(KeyboardInterrupt),
        ):
            mock_subprocess.run.side_effect = KeyboardInterrupt
            backup_module.backup()

        assert not list(backups_dir.glob(".djinn-backup-*"))

    def test_backup_removes_staging_when_age_is_interrupted(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_archive = staging_dir / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-opencode-data"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch(
                "djinn_in_a_box.commands.backup.backup_volume", return_value=RunResult(0, "", "")
            ),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.subprocess") as mock_subprocess,
            pytest.raises(KeyboardInterrupt),
        ):
            mock_subprocess.run.side_effect = KeyboardInterrupt
            backup_module.backup()

        assert not staging_dir.exists()


class TestRestoreCommand:
    """Tests for the restore command."""

    def test_restore_refuses_unknown_container_state_from_the_docker_probe(self) -> None:
        with (
            patch(
                "djinn_in_a_box.core.docker.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    ["docker", "ps"], 1, stdout="", stderr="daemon unavailable"
                ),
            ),
            patch(
                "djinn_in_a_box.commands.backup._list_backups",
                side_effect=AssertionError("restore proceeded after an unknown Docker state"),
            ),
            pytest.raises(typer.Exit) as exc_info,
        ):
            backup_module.restore()

        assert exc_info.value.exit_code == 1

    def test_aborts_when_containers_running(self) -> None:
        with patch.object(_lifecycle, "get_running_containers", return_value=["djinn"]):
            with pytest.raises(typer.Exit) as exc_info:
                backup_module.restore()
            assert exc_info.value.exit_code == 1

    def test_restore_missing_age_explains_installation_without_backup_opt_out(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        (backups_dir / "djinn-backup-2026-03-13.tar.gz.age").write_bytes(
            b"age-encryption.org/v1\nplaceholder"
        )

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.typer.confirm"),
            patch("djinn_in_a_box.commands.backup.shutil.which", return_value=None),
            pytest.raises(typer.Exit) as exc_info,
        ):
            backup_module.restore()

        assert exc_info.value.exit_code == 1
        message = capsys.readouterr().err
        assert "age is required to restore" in message
        assert "Install age" in message
        assert "--no-encrypt" not in message

    def test_restore_cleartext_archive_works_without_age(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_staging = tmp_path / "inner"
        inner_staging.mkdir()
        inner_archive = inner_staging / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass
        backup_file = backups_dir / "djinn-backup-2026-03-13.tar.gz"
        with tarfile.open(backup_file, "w:gz") as outer:
            outer.add(inner_archive, arcname=inner_archive.name)

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.restore_volume") as mock_restore,
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.typer.confirm"),
            patch("djinn_in_a_box.commands.backup.shutil.which", return_value=None),
            patch("djinn_in_a_box.commands.backup.subprocess") as mock_subprocess,
        ):
            mock_restore.return_value = RunResult(0, "", "")
            backup_module.restore()

        mock_restore.assert_called_once_with("djinn-opencode-data", staging_dir, inherit_fds=ANY)
        mock_subprocess.run.assert_not_called()
        assert not staging_dir.exists()

    def test_exits_when_no_backup_found(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
        ):
            with pytest.raises(typer.Exit) as exc_info:
                backup_module.restore()
            assert exc_info.value.exit_code == 1

    def test_restore_restores_volumes(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        backups_dir.chmod(0o775)
        assert backups_dir.stat().st_mode & 0o777 == 0o775
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()

        # Create a backup archive with one inner archive
        inner_staging = tmp_path / "inner"
        inner_staging.mkdir()
        inner_archive = inner_staging / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz") as _tar:
            pass

        backup_file = backups_dir / "djinn-backup-2026-03-13.tar.gz"
        with tarfile.open(backup_file, "w:gz") as outer:
            outer.add(str(inner_archive), arcname="djinn-opencode-data.tar.gz")

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.restore_volume") as mock_restore,
            patch("djinn_in_a_box.commands.backup.tempfile") as mock_tempfile,
            patch("djinn_in_a_box.commands.backup.typer.confirm"),
            patch("djinn_in_a_box.commands.backup.subprocess") as mock_subprocess,
        ):
            mock_restore.return_value = RunResult(returncode=0, stdout="", stderr="")
            mock_tempfile.mkdtemp.return_value = str(staging_dir)

            backup_module.restore()

            mock_restore.assert_called_once_with(
                "djinn-opencode-data", staging_dir, inherit_fds=ANY
            )
            mock_subprocess.run.assert_not_called()

        assert backups_dir.stat().st_mode & 0o777 == 0o700

    def test_restore_handles_failure(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()

        inner_staging = tmp_path / "inner"
        inner_staging.mkdir()
        inner_archive = inner_staging / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz") as _tar:
            pass

        backup_file = backups_dir / "djinn-backup-2026-03-13.tar.gz"
        with tarfile.open(backup_file, "w:gz") as outer:
            outer.add(str(inner_archive), arcname="djinn-opencode-data.tar.gz")

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.restore_volume") as mock_restore,
            patch("djinn_in_a_box.commands.backup.tempfile") as mock_tempfile,
            patch("djinn_in_a_box.commands.backup.typer.confirm"),
        ):
            mock_restore.return_value = RunResult(returncode=1, stdout="", stderr="restore failed")
            mock_tempfile.mkdtemp.return_value = str(staging_dir)

            with pytest.raises(typer.Exit) as exc_info:
                backup_module.restore()
            assert exc_info.value.exit_code == 1

    def test_restore_aborts_on_user_cancel(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        backup_file = backups_dir / "djinn-backup-2026-03-13.tar.gz"
        with tarfile.open(backup_file, "w:gz") as _tar:
            pass

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.typer.confirm", side_effect=typer.Abort()),
            pytest.raises(typer.Abort),
        ):
            backup_module.restore()

    def test_restore_exits_when_archive_has_no_inner_volumes(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()

        inner_staging = tmp_path / "inner"
        inner_staging.mkdir()
        (inner_staging / "some-file.txt").write_text("not a tar")

        backup_file = backups_dir / "djinn-backup-2026-03-13.tar.gz"
        with tarfile.open(backup_file, "w:gz") as outer:
            outer.add(str(inner_staging / "some-file.txt"), arcname="some-file.txt")

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile") as mock_tempfile,
            patch("djinn_in_a_box.commands.backup.typer.confirm"),
        ):
            mock_tempfile.mkdtemp.return_value = str(staging_dir)
            with pytest.raises(typer.Exit) as exc_info:
                backup_module.restore()
            assert exc_info.value.exit_code == 1

    def test_restore_exits_when_backups_dir_missing(self, tmp_path: Path) -> None:
        nonexistent = tmp_path / "does-not-exist"
        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", nonexistent),
        ):
            with pytest.raises(typer.Exit) as exc_info:
                backup_module.restore()
            assert exc_info.value.exit_code == 1

    def test_restore_with_multiple_volumes(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()

        inner_staging = tmp_path / "inner"
        inner_staging.mkdir()

        backup_file = backups_dir / "djinn-backup-2026-03-13.tar.gz"
        with tarfile.open(backup_file, "w:gz") as outer:
            for name in ["djinn-opencode-data", "djinn-vscode-workspaces", "djinn-packages"]:
                archive = inner_staging / f"{name}.tar.gz"
                with tarfile.open(archive, "w:gz") as _tar:
                    pass
                outer.add(str(archive), arcname=archive.name)

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.restore_volume") as mock_restore,
            patch("djinn_in_a_box.commands.backup.tempfile") as mock_tempfile,
            patch("djinn_in_a_box.commands.backup.typer.confirm"),
        ):
            mock_restore.return_value = RunResult(returncode=0, stdout="", stderr="")
            mock_tempfile.mkdtemp.return_value = str(staging_dir)

            backup_module.restore()

            assert mock_restore.call_count == 3

    def test_restore_sync_path_uses_config_file_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("DJINN_CONFIG_ROOT", raising=False)
        code_dir = tmp_path / "code"
        code_dir.mkdir()
        configured_root = tmp_path / "configured-root"
        config_file = tmp_path / "config.toml"
        save_config(AppConfig(code_dir=code_dir, config_root=configured_root), config_file)

        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()

        inner_source = tmp_path / "inner-source"
        inner_source.mkdir()
        (inner_source / "token.txt").write_text("secret\n")
        inner_archive = tmp_path / "djinn-sync-claude.tar.gz"
        with tarfile.open(inner_archive, "w:gz") as inner:
            inner.add(str(inner_source / "token.txt"), arcname="token.txt")

        backup_file = backups_dir / "djinn-backup-2026-03-13.tar.gz"
        with tarfile.open(backup_file, "w:gz") as outer:
            outer.add(str(inner_archive), arcname=inner_archive.name)

        with (
            patch(
                "djinn_in_a_box.commands.backup.load_config",
                side_effect=lambda: load_config(config_file),
            ),
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile") as mock_tempfile,
            patch("djinn_in_a_box.commands.backup.typer.confirm"),
        ):
            mock_tempfile.mkdtemp.return_value = str(staging_dir)

            backup_module.restore()

        assert (configured_root / "claude" / "token.txt").read_text() == "secret\n"

    def test_restore_rehardens_sync_target_after_extracting_cleartext_archive(
        self, tmp_path: Path
    ) -> None:
        code_dir = tmp_path / "code"
        code_dir.mkdir()
        config = AppConfig(code_dir=code_dir, config_root=tmp_path / "config")
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir(mode=0o755)
        outside.chmod(0o755)
        inner_archives: list[Path] = []
        for name in ("claude", "codex"):
            cleartext_target = tmp_path / f"cleartext-{name}"
            cleartext_target.mkdir(mode=0o755)
            cleartext_target.chmod(0o755)
            (cleartext_target / "credentials.json").write_text("secret\n")
            nested = cleartext_target / "nested"
            nested.mkdir(mode=0o755)
            nested.chmod(0o755)
            (nested / "session.jsonl").write_text("history\n")
            if name == "claude":
                (cleartext_target / "outside-link").symlink_to(outside, target_is_directory=True)
            inner_archive = tmp_path / f"djinn-sync-{name}.tar.gz"
            with tarfile.open(inner_archive, "w:gz") as inner:
                inner.add(cleartext_target, arcname=".")
            inner_archives.append(inner_archive)
        backup_file = backups_dir / "djinn-backup-2026-03-13.tar.gz"
        with tarfile.open(backup_file, "w:gz") as outer:
            for inner_archive in inner_archives:
                outer.add(inner_archive, arcname=inner_archive.name)

        with (
            patch("djinn_in_a_box.commands.backup.load_config", return_value=config),
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.typer.confirm", return_value=True),
        ):
            backup_module.restore()

        for name in ("claude", "codex"):
            assert (config.config_root / name).stat().st_mode & 0o777 == 0o700
            assert (config.config_root / name / "nested").stat().st_mode & 0o777 == 0o700
        assert outside.stat().st_mode & 0o777 == 0o755

    def test_restore_rehardens_a_partially_extracted_sync_target(self, tmp_path: Path) -> None:
        code_dir = tmp_path / "code"
        code_dir.mkdir()
        config = AppConfig(code_dir=code_dir, config_root=tmp_path / "config")
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        cleartext_claude = tmp_path / "cleartext-claude"
        nested = cleartext_claude / "nested"
        nested.mkdir(parents=True, mode=0o755)
        cleartext_claude.chmod(0o755)
        nested.chmod(0o755)
        (nested / "session.jsonl").write_text("history\n")
        inner_archive = tmp_path / "djinn-sync-claude.tar.gz"
        with tarfile.open(inner_archive, "w:gz") as inner:
            inner.add(cleartext_claude, arcname=".")
        inner_archive.write_bytes(inner_archive.read_bytes()[:-8])
        backup_file = backups_dir / "djinn-backup-2026-03-13.tar.gz"
        with tarfile.open(backup_file, "w:gz") as outer:
            outer.add(inner_archive, arcname=inner_archive.name)

        with (
            patch("djinn_in_a_box.commands.backup.load_config", return_value=config),
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.typer.confirm", return_value=True),
            pytest.raises(typer.Exit) as exc_info,
        ):
            backup_module.restore()

        assert exc_info.value.exit_code == 1
        assert (config.config_root / "claude").stat().st_mode & 0o777 == 0o700
        assert (config.config_root / "claude" / "nested").stat().st_mode & 0o777 == 0o700

    def test_restore_decrypts_age_archive_before_restoring(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_dir = tmp_path / "inner"
        inner_dir.mkdir()
        inner_archive = inner_dir / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass
        outer_archive = tmp_path / "outer.tar.gz"
        with tarfile.open(outer_archive, "w:gz") as outer:
            outer.add(inner_archive, arcname=inner_archive.name)
        (backups_dir / "djinn-backup-2026-03-13.tar.gz").write_bytes(b"cleartext")
        encrypted_backup = backups_dir / "djinn-backup-2026-03-13.tar.gz.age"
        encrypted_backup.write_bytes(b"age-encryption.org/v1\nplaceholder")

        def decrypt_for_test(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            Path(argv[argv.index("-o") + 1]).write_bytes(outer_archive.read_bytes())
            return subprocess.CompletedProcess(argv, 0)

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.restore_volume") as mock_restore,
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.typer.confirm"),
            patch("djinn_in_a_box.commands.backup.subprocess") as mock_subprocess,
        ):
            mock_restore.return_value = RunResult(0, "", "")
            mock_subprocess.run.side_effect = decrypt_for_test
            backup_module.restore()

        argv = mock_subprocess.run.call_args.args[0]
        assert argv[:2] == ["age", "--decrypt"]
        assert mock_restore.call_count == 1
        assert mock_restore.call_args.args[0] == "djinn-opencode-data"
        assert not staging_dir.exists()

    def test_restore_decryption_failure_cleans_partial_cleartext(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        encrypted_backup = backups_dir / "djinn-backup-2026-03-13.tar.gz.age"
        encrypted_backup.write_bytes(b"age-encryption.org/v1\nplaceholder")

        def partial_decrypt(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            Path(argv[argv.index("-o") + 1]).write_bytes(b"partial cleartext")
            return subprocess.CompletedProcess(argv, 1)

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.typer.confirm"),
            patch("djinn_in_a_box.commands.backup.subprocess") as mock_subprocess,
            patch("djinn_in_a_box.commands.backup.restore_volume") as mock_restore,
            pytest.raises(typer.Exit) as exc_info,
        ):
            mock_subprocess.run.side_effect = partial_decrypt
            backup_module.restore()

        assert exc_info.value.exit_code == 1
        mock_restore.assert_not_called()
        assert not staging_dir.exists()

    def test_restore_decryption_exit_failure_precedes_valid_partial_cleartext(
        self, tmp_path: Path
    ) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        inner_staging = tmp_path / "inner"
        inner_staging.mkdir()
        inner_archive = inner_staging / "djinn-opencode-data.tar.gz"
        with tarfile.open(inner_archive, "w:gz"):
            pass
        valid_outer = tmp_path / "valid-outer.tar.gz"
        with tarfile.open(valid_outer, "w:gz") as outer:
            outer.add(inner_archive, arcname=inner_archive.name)
        encrypted_backup = backups_dir / "djinn-backup-2026-03-13.tar.gz.age"
        encrypted_backup.write_bytes(b"age-encryption.org/v1\nplaceholder")

        def failed_decrypt(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            Path(argv[argv.index("-o") + 1]).write_bytes(valid_outer.read_bytes())
            return subprocess.CompletedProcess(argv, 1)

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.typer.confirm"),
            patch("djinn_in_a_box.commands.backup.subprocess") as mock_subprocess,
            patch("djinn_in_a_box.commands.backup.restore_volume") as mock_restore,
            pytest.raises(typer.Exit) as exc_info,
        ):
            mock_subprocess.run.side_effect = failed_decrypt
            mock_restore.return_value = RunResult(0, "", "")
            backup_module.restore()

        assert exc_info.value.exit_code == 1
        mock_restore.assert_not_called()
        assert not staging_dir.exists()

    def test_restore_removes_staging_when_age_is_interrupted(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        encrypted_backup = backups_dir / "djinn-backup-2026-03-13.tar.gz.age"
        encrypted_backup.write_bytes(b"age-encryption.org/v1\nplaceholder")

        def interrupted_decrypt(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            Path(argv[argv.index("-o") + 1]).write_bytes(b"partial cleartext")
            raise KeyboardInterrupt

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.typer.confirm"),
            patch("djinn_in_a_box.commands.backup.subprocess") as mock_subprocess,
            patch("djinn_in_a_box.commands.backup.restore_volume") as mock_restore_volume,
            patch("djinn_in_a_box.commands.backup.restore_sync_path") as mock_restore_sync_path,
            pytest.raises(KeyboardInterrupt),
        ):
            mock_subprocess.run.side_effect = interrupted_decrypt
            backup_module.restore()

        mock_restore_volume.assert_not_called()
        mock_restore_sync_path.assert_not_called()
        assert not staging_dir.exists()

    def test_restore_without_controlling_terminal_exits_with_recovery_hint(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()
        (backups_dir / "djinn-backup-2026-03-13.tar.gz.age").write_bytes(
            b"age-encryption.org/v1\nplaceholder"
        )

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.tempfile.mkdtemp", return_value=str(staging_dir)),
            patch("djinn_in_a_box.commands.backup.typer.confirm"),
            patch("djinn_in_a_box.commands.backup._has_controlling_terminal", return_value=False),
            pytest.raises(typer.Exit) as exc_info,
        ):
            backup_module.restore()

        assert exc_info.value.exit_code == 1
        message = capsys.readouterr().err
        assert "controlling terminal" in message
        assert "interactive terminal" in message

    def test_restore_rejects_age_name_without_header(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        (backups_dir / "djinn-backup-2026-03-13.tar.gz.age").write_bytes(b"not age")

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.typer.confirm") as mock_confirm,
            pytest.raises(typer.Exit) as exc_info,
        ):
            backup_module.restore()

        assert exc_info.value.exit_code == 1
        mock_confirm.assert_not_called()
        assert "intact age-encrypted archive" in capsys.readouterr().err

    def test_restore_invalid_cleartext_archive_has_format_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        (backups_dir / "djinn-backup-2026-03-13.tar.gz").write_bytes(b"bad")

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.typer.confirm"),
            pytest.raises(typer.Exit) as exc_info,
        ):
            backup_module.restore()

        assert exc_info.value.exit_code == 1
        message = capsys.readouterr().err
        assert "neither a valid age archive nor a readable gzip tar" in message
        assert "intact backup archive" in message

    def test_restore_three_byte_gzip_has_format_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        (backups_dir / "djinn-backup-2026-03-13.tar.gz").write_bytes(b"\x1f\x8b\x08")

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.typer.confirm"),
            pytest.raises(typer.Exit) as exc_info,
        ):
            backup_module.restore()

        assert exc_info.value.exit_code == 1
        message = capsys.readouterr().err
        assert "neither a valid age archive nor a readable gzip tar" in message

    def test_age_recipient_round_trip_uses_production_file_orchestration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        identity = tmp_path / "test-identity.txt"
        subprocess.run(["age-keygen", "-o", str(identity)], check=True, capture_output=True)
        recipient = subprocess.run(
            ["age-keygen", "-y", str(identity)], check=True, capture_output=True, text=True
        ).stdout.strip()
        backups_dir = tmp_path / "backups"

        def write_inner_archive(_: str, staging_dir: Path) -> RunResult:
            with tarfile.open(staging_dir / "djinn-opencode-data.tar.gz", "w:gz"):
                pass
            return RunResult(0, "", "")

        def encrypt_for_round_trip(source: Path, output: Path) -> list[str]:
            return ["age", "-r", recipient, "-o", str(output), str(source)]

        def decrypt_for_round_trip(source: Path, output: Path) -> list[str]:
            return [
                "age",
                "--decrypt",
                "-i",
                str(identity),
                "-o",
                str(output),
                str(source),
            ]

        monkeypatch.setattr(
            backup_module,
            "_age_encrypt_argv",
            encrypt_for_round_trip,
        )
        monkeypatch.setattr(
            backup_module,
            "_age_decrypt_argv",
            decrypt_for_round_trip,
        )

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_volumes_by_category",
                return_value=["djinn-opencode-data"],
            ),
            patch(
                "djinn_in_a_box.commands.backup.get_existing_sync_paths_by_category",
                return_value=[],
            ),
            patch("djinn_in_a_box.commands.backup.backup_volume", side_effect=write_inner_archive),
            patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir),
            patch("djinn_in_a_box.commands.backup.subprocess", subprocess),
            patch("djinn_in_a_box.commands.backup.typer.confirm"),
            patch("djinn_in_a_box.commands.backup.restore_volume") as mock_restore,
        ):
            mock_restore.return_value = RunResult(0, "", "")
            backup_module.backup()
            archive = next(backups_dir.glob("djinn-backup-*.tar.gz.age"))
            assert archive.read_bytes().startswith(b"age-encryption.org/v1")
            backup_module.restore()

        mock_restore.assert_called_once()


class TestBackupCleanup:
    """Tests for staging directory cleanup."""

    def test_backup_search_uses_only_the_two_archive_patterns(self, tmp_path: Path) -> None:
        """A trailing-wildcard pattern would sweep up partial writes and let
        ``sorted()[-1]`` pick one as the newest archive. The unsuffixed name
        below is the case a hidden temp prefix does not cover.
        """
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        plain = backups_dir / "djinn-backup-2026-01-01.tar.gz"
        encrypted = backups_dir / "djinn-backup-2026-01-02.tar.gz.age"
        hidden_temp = backups_dir / ".djinn-backup-orphan"
        suffixed = backups_dir / "djinn-backup-2026-01-03.tar.gz.age.part"
        for archive in (plain, encrypted, hidden_temp, suffixed):
            archive.touch()

        with patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir):
            assert backup_module._list_backups() == [plain, encrypted]


class TestControllingTerminalCheck:
    """The terminal probe itself -- the module-wide fixture stubs it out."""

    @pytest.fixture(autouse=True)
    def mock_age_for_backup_commands(self) -> Generator[None]:
        """Override the module fixture so the real probe runs."""
        yield

    def test_terminal_check_asks_for_the_controlling_terminal(self) -> None:
        """`age -p` reads from /dev/tty, not stdin -- a `sys.stdin.isatty()`
        gate would refuse `djinn backup < /dev/null` from an interactive shell.
        This pins that the probe opens /dev/tty.
        """
        opened: list[str] = []

        def record_open(path: str, *_args: object, **_kwargs: object) -> Any:
            opened.append(path)
            msg = "no controlling terminal"
            raise OSError(msg)

        with patch("builtins.open", side_effect=record_open):
            assert backup_module._has_controlling_terminal() is False

        assert opened == ["/dev/tty"]

    def test_backup_removes_stale_temp_archives(self, tmp_path: Path) -> None:
        backups_dir = tmp_path / "backups"
        backups_dir.mkdir()
        temp = backups_dir / ".djinn-backup-orphan"
        temp.touch()

        with patch("djinn_in_a_box.commands.backup.BACKUPS_DIR", backups_dir):
            backup_module._remove_stale_temp_archives()

        assert not temp.exists()

    def test_backup_cleans_staging_on_failure(self, tmp_path: Path) -> None:
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.get_existing_volumes_by_category") as mock_get,
            patch("djinn_in_a_box.commands.backup.backup_volume") as mock_backup,
            patch("djinn_in_a_box.commands.backup.tempfile") as mock_tempfile,
            patch("djinn_in_a_box.commands.backup.shutil") as mock_shutil,
        ):
            mock_get.return_value = ["djinn-opencode-data"]
            mock_backup.return_value = RunResult(returncode=1, stdout="", stderr="fail")
            mock_tempfile.mkdtemp.return_value = str(staging_dir)

            with pytest.raises(typer.Exit):
                backup_module.backup()

            mock_shutil.rmtree.assert_called_once()

    def test_backup_attempts_all_volumes_before_aborting(self, tmp_path: Path) -> None:
        staging_dir = tmp_path / "staging"
        staging_dir.mkdir()

        with (
            patch("djinn_in_a_box.commands._lifecycle.get_running_containers", return_value=[]),
            patch("djinn_in_a_box.commands.backup.get_existing_volumes_by_category") as mock_get,
            patch("djinn_in_a_box.commands.backup.backup_volume") as mock_backup,
            patch("djinn_in_a_box.commands.backup.tempfile") as mock_tempfile,
        ):
            mock_get.side_effect = [["vol-a", "vol-b"], [], []]
            mock_backup.side_effect = [
                RunResult(returncode=0, stdout="", stderr=""),
                RunResult(returncode=1, stdout="", stderr="disk full"),
            ]
            mock_tempfile.mkdtemp.return_value = str(staging_dir)

            with pytest.raises(typer.Exit) as exc_info:
                backup_module.backup()
            assert exc_info.value.exit_code == 1
            assert mock_backup.call_count == 2


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory read permissions")
def test_restore_unreadable_sync_root_and_child_hardens_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = tmp_path / "code"
    code.mkdir()
    root = tmp_path / "config"
    config = AppConfig(code_dir=code, config_root=root)
    backups = _sync_backup_fixture(tmp_path, ("claude", "codex"))
    inner_path = tmp_path / "djinn-sync-claude.tar.gz"
    with tarfile.open(inner_path, "w:gz") as inner:
        inner.add(tmp_path / "restored.txt", arcname="blocked/nested/restored.txt")
        inner.add(tmp_path / "restored.txt", arcname="later/restored.txt")
        for name, mode in (
            (".", 0o000),
            ("blocked", 0o000),
            ("blocked/nested", 0o755),
            ("later", 0o755),
        ):
            directory = tarfile.TarInfo(name)
            directory.type = tarfile.DIRTYPE
            directory.mode = mode
            inner.addfile(directory)
    with tarfile.open(backups / "djinn-backup-2026-10-12.tar.gz", "w:gz") as outer:
        for name in ("claude", "codex"):
            inner_path = tmp_path / f"djinn-sync-{name}.tar.gz"
            outer.add(inner_path, arcname=inner_path.name)
    monkeypatch.delenv("DJINN_CONFIG_ROOT", raising=False)
    directories = [
        root / "claude",
        root / "claude/blocked",
        root / "claude/blocked/nested",
        root / "claude/later",
        root / "codex",
    ]
    real_chmod = os.chmod
    archived_modes: dict[Path, int] = {}

    def chmod(path: Any, *args: Any, **kwargs: Any) -> None:
        if Path(path) in directories[:2]:
            archived_modes[Path(path)] = Path(path).stat().st_mode & 0o777
        real_chmod(path, *args, **kwargs)

    monkeypatch.setattr(backup_module.os, "chmod", chmod)
    fds = len(os.listdir("/proc/self/fd"))
    try:
        with (
            patch.object(backup_module, "load_config", return_value=config),
            patch.object(_lifecycle, "get_running_containers", return_value=[]),
            patch.object(backup_module, "BACKUPS_DIR", backups),
            patch.object(backup_module.typer, "confirm", return_value=True),
        ):
            backup_module.restore()
        assert archived_modes == {root / "claude": 0o000, root / "claude/blocked": 0o000}
        assert all(directory.stat().st_mode & 0o777 == 0o700 for directory in directories)
        for path in (
            root / "claude/blocked/nested/restored.txt",
            root / "claude/later/restored.txt",
            root / "codex/restored.txt",
        ):
            assert path.read_bytes() == b"restored bytes"
        assert len(os.listdir("/proc/self/fd")) == fds
    finally:
        for directory in directories:
            if directory.is_dir():
                real_chmod(directory, 0o700)


def test_default_backup_excludes_postmortem_records(tmp_path, monkeypatch):
    from djinn_in_a_box.config.defaults import SYNC_PATHS
    from djinn_in_a_box.core import docker, post_mortem

    home = tmp_path / "home"
    config_root = home / ".djinn/config"
    root = home / ".local/state/djinn/post-mortem"
    root.mkdir(parents=True, mode=0o700)
    (root / "evidence.json").write_text("private evidence")
    for names in SYNC_PATHS.values():
        for name in names:
            (config_root / name).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(post_mortem, "records_root", lambda **kw: root)
    monkeypatch.setattr(docker, "get_config_root", lambda *a: config_root)
    monkeypatch.setattr(backup_module, "get_existing_volumes_by_category", lambda *a: [])
    monkeypatch.setattr(
        backup_module,
        "get_existing_sync_paths_by_category",
        docker.get_existing_sync_paths_by_category,
    )
    _, paths = backup_module._collect_items(["credentials", "repo-dotfiles", "data"])
    assert paths
    assert all(not root.is_relative_to(path) and not path.is_relative_to(root) for path in paths)
    assert set(paths) == {
        config_root / name
        for category in ("credentials", "repo-dotfiles", "data")
        for name in SYNC_PATHS.get(category, [])
    }


@pytest.fixture
def credential_restore(tmp_path, mock_app_config, monkeypatch):
    from djinn_in_a_box.core import opencode_credentials as oc

    config = mock_app_config
    monkeypatch.delenv("DJINN_CONFIG_ROOT", raising=False)
    monkeypatch.setattr(_lifecycle, "get_running_containers", lambda **_: [])
    monkeypatch.setattr(backup_module, "load_config", lambda: config)
    monkeypatch.setattr(backup_module.typer, "confirm", lambda *args, **kwargs: True)
    monkeypatch.setattr(backup_module, "_harden_restored_sync_directories", lambda _: None)
    carrier = config.config_root / "opencode"
    carrier.mkdir(parents=True, mode=0o700)

    def entry(identity):
        return {
            "id": identity,
            "integrationID": "provider",
            "label": os.urandom(8).hex(),
            "active": True,
            "value": {"type": "key", "key": os.urandom(24).hex()},
        }

    current = json.dumps([entry("after-backup")]).encode()
    exported = json.dumps([entry("database-only")]).encode()
    (carrier / "credentials.json").write_bytes(current)
    (carrier / "credentials.json").chmod(0o600)
    monkeypatch.setattr(backup_module, "export_opencode_data_credentials", lambda: exported)
    backups = tmp_path / "backups"
    backups.mkdir()
    monkeypatch.setattr(backup_module, "BACKUPS_DIR", backups)

    def archives(names):
        with tarfile.open(backups / "djinn-backup-2026-10-20.tar.gz", "w:gz") as outer:
            for name in names:
                archive = tmp_path / f"{name}.tar.gz"
                archive.parent.mkdir(parents=True, exist_ok=True)
                with tarfile.open(archive, "w:gz"):
                    pass
                outer.add(archive, arcname=f"{name}.tar.gz")

    return config, carrier, exported, archives, oc


@pytest.mark.parametrize(
    "names",
    [
        ["djinn-opencode-data", "djinn-sync-opencode"],
        ["djinn-opencode-data"],
        ["djinn-sync-opencode"],
    ],
)
def test_restore_parks_before_destruction_and_recovers_after_archives(
    credential_restore, monkeypatch, names
):
    _, carrier, _, archives, oc = credential_restore
    archives(names)
    calls = []
    park = oc.park_for_restore
    original_lock = oc.carrier_lock
    inside = False

    @contextmanager
    def locked(path, *args, **kwargs):
        nonlocal inside
        with original_lock(path, *args, **kwargs) as lease:
            inside = True
            try:
                yield lease
            finally:
                inside = False

    def export():
        assert not inside
        return credential_restore[2]

    recover = backup_module.recover_leftover_sessions

    def parked(*args):
        assert inside
        assert hostctl._held.active
        # a session merged between parking and the gate would be missing from the parked copy
        assert _audit_root_is_gated(oc)
        calls.append("park")
        return park(*args)

    def restored(name, *_, **__):
        assert calls[0] == "park"
        calls.append(name)
        if name == "opencode":
            for child in carrier.iterdir():
                child.unlink()
        return SyncRestoreResult(0, extraction_admitted=True)

    def recovered(*args):
        assert calls[1:] == ["djinn-opencode-data"] * ("djinn-opencode-data" in names) + [
            "opencode"
        ] * ("djinn-sync-opencode" in names)
        calls.append("recover")
        return recover(*args)

    monkeypatch.setattr(oc, "carrier_lock", locked)
    monkeypatch.setattr(backup_module, "export_opencode_data_credentials", export)
    monkeypatch.setattr(oc, "park_for_restore", parked)
    monkeypatch.setattr(backup_module, "restore_volume", restored)
    monkeypatch.setattr(backup_module, "restore_sync_path", restored)
    monkeypatch.setattr(backup_module, "recover_leftover_sessions", recovered)
    result = runner.invoke(app, ["restore"])
    assert result.exit_code == 0, result.output
    assert calls[-1] == "recover"
    assert {item["id"] for item in json.loads((carrier / "credentials.json").read_text())} == {
        "after-backup",
        "database-only",
    }
    assert not list(Path(oc.default_audit_root()).iterdir())


def test_restore_interruption_keeps_session_for_later_recovery(credential_restore, monkeypatch):
    config, carrier, _, archives, oc = credential_restore
    archives(["djinn-opencode-data", "djinn-sync-opencode"])

    def volume(*_, **__):
        return RunResult(0)

    def interrupted(*_, **__):
        # Simulate interruption after the destructive clear and before carrier extraction.
        (carrier / "credentials.json").unlink()
        raise RuntimeError("restore interrupted")

    monkeypatch.setattr(backup_module, "restore_volume", volume)
    monkeypatch.setattr(backup_module, "restore_sync_path", interrupted)
    result = runner.invoke(app, ["restore"])
    assert result.exit_code == 1
    assert isinstance(result.exception, RuntimeError)
    root = Path(oc.default_audit_root())
    assert len(list(root.iterdir())) == 1
    report = oc.recover_audit_sessions(None, carrier, lambda _: b"[]", lambda _: False)
    assert len(report.recovered) == 1
    assert not report.kept
    assert {item["id"] for item in json.loads((carrier / "credentials.json").read_text())} == {
        "after-backup",
        "database-only",
    }
    assert config.config_root == carrier.parent


def test_restore_holds_the_parked_session_against_a_concurrent_recovery(
    credential_restore, monkeypatch
):
    _, carrier, _, archives, oc = credential_restore
    archives(["djinn-opencode-data", "djinn-sync-opencode"])
    concurrent = []

    def volume(*_, **__):
        # an audit or start recovers while the restore has not reached the carrier yet
        report = oc.recover_audit_sessions(None, carrier, lambda _: b"[]", lambda _: False)
        concurrent.append(report)
        return RunResult(0)

    def carrier_from_backup(*_, **__):
        (carrier / "credentials.json").write_text("[]\n")
        return SyncRestoreResult(0, extraction_admitted=True)

    monkeypatch.setattr(backup_module, "restore_volume", volume)
    monkeypatch.setattr(backup_module, "restore_sync_path", carrier_from_backup)
    result = runner.invoke(app, ["restore"])
    assert result.exit_code == 0, result.output
    assert [len(report.recovered) for report in concurrent] == [0]
    assert [reason for _, reason in concurrent[0].kept] == ["restore in progress"]
    assert {item["id"] for item in json.loads((carrier / "credentials.json").read_text())} == {
        "after-backup",
        "database-only",
    }
    assert not list(Path(oc.default_audit_root()).iterdir())


def test_an_earlier_audit_session_lands_in_the_restored_carrier(credential_restore, monkeypatch):
    _, carrier, _, archives, oc = credential_restore
    archives(["djinn-opencode-data", "djinn-sync-opencode"])
    # an audit whose merge failed left its final export behind
    with oc.create_audit_session() as left:
        earlier = {
            "id": "earlier-audit",
            "integrationID": "provider-audit",
            "label": os.urandom(8).hex(),
            "active": False,
            "value": {"type": "key", "key": os.urandom(24).hex()},
        }
        final = Path(left.io_path) / "final.json"
        final.write_text(json.dumps([earlier]))
        final.chmod(0o600)
    concurrent = []

    def volume(*_, **__):
        # without the gate this merge lands in the carrier the backup is about to replace
        report = oc.recover_audit_sessions(None, carrier, lambda _: b"[]", lambda _: False)
        concurrent.append(report)
        return RunResult(0)

    def carrier_from_backup(*_, inherit_fds=()):
        assert hostctl._held.active
        assert _audit_root_is_gated(oc)
        root = os.stat(oc.default_audit_root())
        assert len(inherit_fds) == 3
        assert os.path.samestat(os.fstat(inherit_fds[2]), root)
        (carrier / "credentials.json").write_text("[]\n")
        return SyncRestoreResult(0, extraction_admitted=True)

    monkeypatch.setattr(backup_module, "restore_volume", volume)
    monkeypatch.setattr(backup_module, "restore_sync_path", carrier_from_backup)
    result = runner.invoke(app, ["restore"])
    assert result.exit_code == 0, result.output
    assert concurrent[0].recovered == []
    assert dict(concurrent[0].kept)[left.id] == "restore in progress"
    assert [reason for _, reason in concurrent[0].kept] == ["restore in progress"] * 2
    assert {item["id"] for item in json.loads((carrier / "credentials.json").read_text())} == {
        "after-backup",
        "database-only",
        "earlier-audit",
    }
    assert not list(Path(oc.default_audit_root()).iterdir())


def test_a_second_restore_is_refused_while_one_runs(credential_restore, monkeypatch, tmp_path):
    _, _, _, archives, oc = credential_restore
    archives(["djinn-opencode-data", "djinn-sync-opencode"])
    lock = hostctl.state_root() / "control.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    ready = tmp_path / "first-restore-holds-the-lock"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX)\n"
            "open(sys.argv[2], 'w').close()\n"
            "time.sleep(60)\n",
            str(lock),
            str(ready),
        ],
        stdin=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while not ready.exists():
            assert holder.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        clock = iter(range(0, 10_000, 10))
        monkeypatch.setattr(hostctl.time, "monotonic", lambda: float(next(clock)))
        monkeypatch.setattr(hostctl.time, "sleep", lambda _: None)
        touched = []
        monkeypatch.setattr(
            backup_module, "export_opencode_data_credentials", lambda: touched.append("export")
        )
        monkeypatch.setattr(backup_module, "restore_volume", lambda *_: touched.append("volume"))
        result = runner.invoke(app, ["restore"])
    finally:
        holder.kill()
        holder.wait()
    assert result.exit_code == 1
    assert "host control is busy" in result.output
    assert touched == []
    root = Path(oc.default_audit_root())
    assert not root.exists() or not list(root.iterdir())


def _audit_root_is_gated(oc) -> bool:
    probe = os.open(oc.default_audit_root(), os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(probe)
    return False


@pytest.mark.parametrize("failure", ["export", "park", "gate"])
@pytest.mark.parametrize("discard", [False, True])
def test_restore_preservation_failure_refuses_or_discards(
    credential_restore, monkeypatch, failure, discard
):
    _, carrier, exported, archives, oc = credential_restore
    archives(["djinn-opencode-data", "djinn-sync-opencode"])
    calls = []
    original = oc.park_for_restore
    original_gate = oc.restore_gate
    gates = []

    @contextmanager
    def gate():
        gates.append("gate")
        if failure == "gate" and len(gates) == 1:
            raise oc.LockTimeout("audit sessions are being recovered")
        with original_gate() as descriptor:
            yield descriptor

    def export():
        if failure == "export":
            raise backup_module.CredentialExportError("image unavailable")
        return exported

    def park(root, path, data, lease):
        if failure == "park" and data != b"[]":
            raise oc.NotUnderstood("parking failed")
        calls.append("park")
        return original(root, path, data, lease)

    def destructive(*_, **__):
        calls.append("destroy" if _audit_root_is_gated(oc) else "ungated")
        return SyncRestoreResult(0, extraction_admitted=True)

    monkeypatch.setattr(backup_module, "export_opencode_data_credentials", export)
    monkeypatch.setattr(oc, "park_for_restore", park)
    monkeypatch.setattr(oc, "restore_gate", gate)
    monkeypatch.setattr(backup_module, "restore_volume", destructive)
    monkeypatch.setattr(backup_module, "restore_sync_path", destructive)
    args = ["restore"] + (["--discard-unexported-credentials"] if discard else [])
    result = runner.invoke(app, args)
    proceed = discard and failure != "gate"
    assert result.exit_code == (0 if proceed else 1), result.output
    assert ("destroy" in calls) == proceed
    assert "ungated" not in calls
    if proceed:
        assert calls[0] == "park"
        assert "unexported logins are lost" in result.output
        assert "after-backup" in {
            item["id"] for item in json.loads((carrier / "credentials.json").read_text())
        }
    else:
        if failure != "gate":
            assert "--discard-unexported-credentials" in result.output
        assert {
            "export": "image unavailable",
            "park": "parking failed",
            "gate": "audit sessions are being recovered",
        }[failure] in result.output
        assert not calls


def test_restore_recovery_failure_only_warns_and_retains_session(credential_restore, monkeypatch):
    _, _, _, archives, oc = credential_restore
    archives(["djinn-opencode-data"])
    monkeypatch.setattr(backup_module, "restore_volume", lambda *_, **__: RunResult(0))

    def failed(*args, **kwargs):
        raise oc.NotUnderstood("recovery failed")

    monkeypatch.setattr(oc, "recover_audit_sessions", failed)
    result = runner.invoke(app, ["restore"])
    assert result.exit_code == 0, result.output
    assert "recovery failed" in result.output
    assert len(list(Path(oc.default_audit_root()).iterdir())) == 1


def test_restore_other_archives_skip_opencode_preservation(credential_restore, monkeypatch):
    _, _, _, archives, _ = credential_restore
    archives(["djinn-packages"])

    def forbidden(*args, **kwargs):
        pytest.fail("unrelated archives must not touch OpenCode credentials")

    monkeypatch.setattr(backup_module, "export_opencode_data_credentials", forbidden)
    monkeypatch.setattr(backup_module, "recover_leftover_sessions", forbidden)
    monkeypatch.setattr(backup_module, "restore_volume", lambda *_, **__: RunResult(0))
    assert runner.invoke(app, ["restore"]).exit_code == 0


@pytest.mark.parametrize("discard", [False, True])
def test_restore_unparkable_carrier_refuses_unless_discarded(
    credential_restore, monkeypatch, discard
):
    _, carrier, _, archives, _ = credential_restore
    archives(["djinn-opencode-data"])
    (carrier / "credentials.json").write_text("{}")
    calls = []

    def destructive(*_, **__):
        calls.append("destroy")
        return RunResult(0)

    monkeypatch.setattr(backup_module, "restore_volume", destructive)
    result = runner.invoke(
        app, ["restore"] + (["--discard-unexported-credentials"] if discard else [])
    )
    assert result.exit_code == (0 if discard else 1), result.output
    assert bool(calls) == discard
    if discard:
        assert "OpenCode carrier could not be parked" in result.output
        assert "unexported logins are lost" in result.output
    else:
        assert "--discard-unexported-credentials" in result.output


@pytest.mark.parametrize("opencode", [False, True])
def test_restore_children_inherit_exactly_the_held_locks(credential_restore, monkeypatch, opencode):
    config, _, _, archives, oc = credential_restore
    config = AppConfig.model_validate(
        {
            **config.model_dump(),
            "mounts": {
                "journal": {"volume": True, "target": "/home/dev/journal", "backup": "data"}
            },
        }
    )
    monkeypatch.setattr(backup_module, "load_config", lambda: config)
    names = (
        ["djinn-opencode-data", "djinn-sync-opencode"]
        if opencode
        else [
            "djinn-packages",
            "djinn-sync-claude",
        ]
    )
    archives([*names, "declared-volumes/djinn-journal"])
    paths = [
        hostctl.state_root() / "control.lock",
        host_runtime.runtime_root(create=True) / "creator.lock",
    ]
    if opencode:
        paths.append(Path(oc.default_audit_root()))
    calls = []

    def restored(name, *args, inherit_fds=()):
        assert len(inherit_fds) == len(paths)
        assert all(
            sum(os.path.samestat(os.fstat(fd), path.stat()) for fd in inherit_fds) == 1
            for path in paths
        )
        calls.append(name)
        return SyncRestoreResult(0, extraction_admitted=True)

    monkeypatch.setattr(backup_module, "restore_volume", restored)
    monkeypatch.setattr(backup_module, "restore_sync_path", restored)
    result = runner.invoke(app, ["restore"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert set(calls) == {
        "djinn-journal",
        "djinn-opencode-data" if opencode else "djinn-packages",
        "opencode" if opencode else "claude",
    }


@pytest.mark.parametrize("discard", [False, True])
def test_restore_shared_gate_holder_refuses_before_preservation(
    credential_restore, monkeypatch, discard
):
    _, carrier, _, archives, oc = credential_restore
    archives(["djinn-opencode-data", "djinn-sync-opencode"])
    with oc.create_audit_session() as session:
        identity = session.id
    before = {p.name: p.read_bytes() for p in carrier.iterdir()}
    calls = []

    def forbidden(*args, **kwargs):
        calls.append("side effect")
        pytest.fail("a failed restore gate must precede preservation and destruction")

    monkeypatch.setattr(backup_module, "export_opencode_data_credentials", forbidden)
    monkeypatch.setattr(oc, "park_for_restore", forbidden)
    monkeypatch.setattr(backup_module, "restore_volume", forbidden)
    monkeypatch.setattr(backup_module, "restore_sync_path", forbidden)
    fast_clock(monkeypatch, oc)
    with flock_holder(Path(oc.default_audit_root()), shared=True) as child:
        result = runner.invoke(
            app, ["restore"] + (["--discard-unexported-credentials"] if discard else [])
        )
    assert result.exit_code == 1, result.output
    assert "Restore refused" in result.output
    assert "audit sessions are being recovered" in result.output
    assert f"PID {child.pid} (restore-writer) since" in result.output
    assert f"kill {child.pid}" in result.output
    assert calls == []
    assert before == {p.name: p.read_bytes() for p in carrier.iterdir()}
    assert (Path(oc.default_audit_root()) / identity).is_dir()
