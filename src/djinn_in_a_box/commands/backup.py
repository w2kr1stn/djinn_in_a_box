"""Volume and sync path backup/restore commands for Djinn in a Box."""

from __future__ import annotations

import gzip
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Annotated, ParamSpec, TypeVar

import typer

from djinn_in_a_box.commands import _lifecycle
from djinn_in_a_box.config.defaults import (
    DESKTOP_RUNTIME_VOLUMES,
    SYNC_PATHS,
    VOLUME_CATEGORIES,
    volume_categories,
)
from djinn_in_a_box.config.loader import load_config
from djinn_in_a_box.config.models import AppConfig
from djinn_in_a_box.config.volumes import PROTECTED_INTERNAL_VOLUMES
from djinn_in_a_box.core import host_runtime, hostctl, opencode_credentials
from djinn_in_a_box.core.assistant import (
    credential_error_reason,
    opencode_carrier,
    recover_leftover_sessions,
)
from djinn_in_a_box.core.console import blank, error, info, success, warning
from djinn_in_a_box.core.decorators import handle_config_errors
from djinn_in_a_box.core.docker import (
    CredentialExportError,
    backup_sync_path,
    backup_volume,
    export_opencode_data_credentials,
    extract_sync_path_name,
    get_existing_sync_paths_by_category,
    get_existing_volumes_by_category,
    is_sync_archive,
    resolve_zone_roots,
    restore_sync_path,
    restore_volume,
)
from djinn_in_a_box.core.exceptions import ZoneConfigurationError
from djinn_in_a_box.core.lock_holders import describe_holders
from djinn_in_a_box.core.paths import BACKUPS_DIR, get_project_root
from djinn_in_a_box.core.ssh_delivery import GitSSHError

# "cache" excluded: uv-cache/tools-cache/vscode-server are large and rebuildable
DEFAULT_CATEGORIES: list[str] = ["credentials", "repo-dotfiles", "data"]
_VOLUME_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]+$")
_AGE_HEADER = b"age-encryption.org/v1"
_BACKUP_GLOBS = ("djinn-backup-*.tar.gz", "djinn-backup-*.tar.gz.age")

P = ParamSpec("P")
R = TypeVar("R")


def _harden_restored_sync_directories(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        msg = f"Restored sync path is not a directory: {path}"
        raise ZoneConfigurationError(msg)

    stack = [path]
    while stack:
        directory = stack.pop()
        os.chmod(directory, 0o700, follow_symlinks=False)
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))


def _with_lifecycle_guard(func: Callable[P, R]) -> Callable[P, R]:
    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with _lifecycle.lifecycle_guard():
            return func(*args, **kwargs)

    return wrapper


def _known_categories() -> set[str]:
    return set(VOLUME_CATEGORIES) | set(SYNC_PATHS)


def _collect_items(
    categories: list[str], config: AppConfig | None = None
) -> tuple[list[str], list[Path]]:
    """Return (volume_names, sync_paths) for the given categories."""
    known = _known_categories()
    volumes: list[str] = []
    sync_paths: list[Path] = []
    for cat in categories:
        if cat not in known:
            error(f"Unknown category: '{cat}'. Valid: {', '.join(sorted(known))}")
            raise typer.Exit(1)
        if cat == "none":
            continue
        volumes.extend(
            v
            for v in get_existing_volumes_by_category(cat, config)
            if v not in DESKTOP_RUNTIME_VOLUMES and v not in PROTECTED_INTERNAL_VOLUMES
        )
        sync_paths.extend(get_existing_sync_paths_by_category(cat, config))
    return volumes, sync_paths


def _publish_archive(archive_path: Path, write_temp: Callable[[Path], None]) -> None:
    """Write an archive into BACKUPS_DIR and atomically publish it."""
    temp_path: Path | None = None
    try:
        fd, temp_name = tempfile.mkstemp(prefix=".djinn-backup-", dir=BACKUPS_DIR)
        temp_path = Path(temp_name)
        os.close(fd)
        write_temp(temp_path)
        os.replace(temp_path, archive_path)
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError as exc:
                warning(f"Failed to clean up temporary backup file: {exc}")


def _age_encrypt_argv(archive_source: Path, temp_path: Path) -> list[str]:
    """Build the age invocation without ever handling a passphrase."""
    return ["age", "--passphrase", "-o", str(temp_path), str(archive_source)]


def _age_decrypt_argv(archive_source: Path, output_path: Path) -> list[str]:
    """Build the age decryption invocation without handling a passphrase."""
    return ["age", "--decrypt", "-o", str(output_path), str(archive_source)]


def _list_backups() -> list[Path]:
    if not BACKUPS_DIR.exists():
        return []
    return sorted(archive for pattern in _BACKUP_GLOBS for archive in BACKUPS_DIR.glob(pattern))


def _remove_stale_temp_archives() -> None:
    for temp_archive in BACKUPS_DIR.glob(".djinn-backup-*"):
        try:
            temp_archive.unlink()
        except OSError as exc:
            warning(f"Failed to remove stale temporary backup {temp_archive.name}: {exc}")


def _has_age_header(archive_path: Path) -> bool:
    with archive_path.open("rb") as archive:
        return archive.read(len(_AGE_HEADER)) == _AGE_HEADER


def _is_plausible_age_archive(archive_path: Path) -> bool:
    try:
        return archive_path.stat().st_size > 0 and _has_age_header(archive_path)
    except OSError:
        return False


def _has_controlling_terminal() -> bool:
    try:
        with open("/dev/tty", encoding="utf-8"):
            pass
    except OSError:
        return False
    return True


def _require_age(*, restore: bool = False) -> None:
    if shutil.which("age") is None:
        if restore:
            error("age is required to restore an encrypted backup. Install age, then retry.")
        else:
            error("age is required for encrypted backups. Install age or use --no-encrypt.")
        raise typer.Exit(1)


@handle_config_errors
@_with_lifecycle_guard
def backup(
    categories: Annotated[
        list[str] | None,
        typer.Option(
            "--categories",
            "-c",
            help="Categories to backup (default: credentials, repo-dotfiles, data)",
        ),
    ] = None,
    no_encrypt: Annotated[
        bool,
        typer.Option(
            "--no-encrypt",
            help="Create an unencrypted backup archive.",
        ),
    ] = False,
) -> None:
    """Back up Docker volumes and sync paths to a single archive.

    Creates a compressed archive covering both named volumes (cache/data categories)
    and sync paths (credentials/repo-dotfiles under ${DJINN_CONFIG_ROOT}).
    The archive is encrypted with an age passphrase and replaces any previous backup.
    """
    _lifecycle.guard_no_containers_running()

    config = load_config()
    selected = categories or DEFAULT_CATEGORIES
    try:
        volumes, sync_paths = _collect_items(selected, config)
    except GitSSHError as exc:
        error(str(exc))
        raise typer.Exit(1) from None
    builtins = {name for names in VOLUME_CATEGORIES.values() for name in names}

    if not volumes and not sync_paths:
        warning("No existing volumes or sync paths found for selected categories")
        raise typer.Exit(0)

    blank()
    info(f"Backing up {len(volumes)} volume(s) and {len(sync_paths)} sync path(s)...")
    blank()

    staging_dir = Path(tempfile.mkdtemp(prefix="djinn-backup-"))
    failed = False

    try:
        for vol in volumes:
            info(f"  {vol}")
            dest_dir = staging_dir
            if vol not in builtins:
                dest_dir = staging_dir / "declared-volumes"
                dest_dir.mkdir(exist_ok=True)
            result = backup_volume(vol, dest_dir)
            if result.success:
                success(f"  {vol}")
            else:
                error(f"  {vol}: {result.stderr.strip()}")
                failed = True

        for path in sync_paths:
            label = f"sync/{path.name}"
            info(f"  {label}")
            result = backup_sync_path(path, staging_dir)
            if result.success:
                success(f"  {label}")
            else:
                error(f"  {label}: {result.stderr.strip()}")
                failed = True

        if failed:
            error("Backup aborted due to errors")
            raise typer.Exit(1)

        BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
        BACKUPS_DIR.chmod(0o700)
        _remove_stale_temp_archives()
        date_str = datetime.now(tz=UTC).strftime("%Y-%m-%d")
        archive_path = BACKUPS_DIR / f"djinn-backup-{date_str}.tar.gz"
        staged_archive = staging_dir / archive_path.name

        with tarfile.open(staged_archive, "w:gz") as tar:
            for archive_file in staging_dir.iterdir():
                if archive_file != staged_archive:
                    tar.add(str(archive_file), arcname=archive_file.name)

        if no_encrypt:
            warning("Unencrypted backup can contain credentials.")

            def copy_to_temp(temp_path: Path) -> None:
                shutil.copyfile(staged_archive, temp_path)

            _publish_archive(
                archive_path,
                copy_to_temp,
            )
        else:
            _require_age()
            if not _has_controlling_terminal():
                error(
                    "A controlling terminal is required for the age passphrase prompt. "
                    "Use an interactive terminal or --no-encrypt."
                )
                raise typer.Exit(1)
            warning(
                "age will prompt for a passphrase; empty input generates a passphrase shown once. "
                "After success, an older unencrypted backup is removed."
            )

            def encrypt_to_temp(temp_path: Path) -> None:
                result = subprocess.run(
                    _age_encrypt_argv(staged_archive, temp_path),
                    check=False,
                )
                if result.returncode != 0 or not _is_plausible_age_archive(temp_path):
                    error("Backup encryption failed; the previous backup is unchanged.")
                    raise typer.Exit(1)

            archive_path = Path(f"{archive_path}.age")
            _publish_archive(archive_path, encrypt_to_temp)

        blank()
        success(f"Backup saved: {archive_path}")

        for old in _list_backups():
            if old != archive_path:
                try:
                    old.unlink()
                    if old.suffix != ".age":
                        info(f"Removed unencrypted backup: {old.name}")
                except OSError as exc:
                    warning(f"Failed to remove old backup {old.name}: {exc}")

    finally:
        try:
            shutil.rmtree(staging_dir)
        except OSError as e:
            warning(f"Failed to clean up staging directory: {e}")


@handle_config_errors
@_with_lifecycle_guard
def restore(
    discard_unexported_credentials: Annotated[
        bool,
        typer.Option(
            "--discard-unexported-credentials",
            help="Restore even if OpenCode preservation fails; unexported logins are lost",
        ),
    ] = False,
) -> None:
    """Restore Docker volumes and sync paths from a backup archive.

    Finds the backup archive in ~/.djinn/backups/ and restores all contained
    volumes and sync paths. Existing contents are overwritten.
    """
    _lifecycle.guard_no_containers_running()
    config = load_config()
    categories = volume_categories(config)
    builtins = {name for names in VOLUME_CATEGORIES.values() for name in names}
    declared_restorable = {
        name
        for category in ("data", "cache")
        for name in categories.get(category, [])
        if name not in builtins
    }

    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    BACKUPS_DIR.chmod(0o700)
    backups = _list_backups()

    if not backups:
        error(f"No backup found in {BACKUPS_DIR}")
        raise typer.Exit(1)

    backup_file = backups[-1]

    try:
        encrypted = _has_age_header(backup_file)
    except OSError as exc:
        error(f"Backup archive cannot be read: {exc}")
        raise typer.Exit(1) from exc

    if backup_file.suffix == ".age" and not encrypted:
        error(
            f"Backup archive {backup_file.name} ends in .age but lacks an age encryption header. "
            "Use an intact age-encrypted archive, then retry."
        )
        raise typer.Exit(1)

    blank()
    info(f"Restoring from: {backup_file.name}")
    blank()

    typer.confirm(
        "This will overwrite current volume and sync path contents. Continue?", abort=True
    )

    staging_dir = Path(tempfile.mkdtemp(prefix="djinn-restore-"))
    decrypt_dir: Path | None = None
    # Held until the archives are restored, so a concurrent recovery cannot merge it early.
    parked: opencode_credentials.Session | None = None
    # While held, no audit-session recovery merges into the carrier this restore overwrites.
    gates = ExitStack()
    gate: int | None = None

    try:
        archive_to_extract = backup_file
        if encrypted:
            _require_age(restore=True)
            if not _has_controlling_terminal():
                error(
                    "A controlling terminal is required for the age passphrase prompt. "
                    "Use an interactive terminal to enter the passphrase, then retry."
                )
                raise typer.Exit(1)
            decrypt_dir = staging_dir / "decrypted"
            decrypt_dir.mkdir(mode=0o700)
            archive_to_extract = decrypt_dir / "backup.tar.gz"
            result = subprocess.run(
                _age_decrypt_argv(backup_file, archive_to_extract),
                check=False,
            )
            if result.returncode != 0:
                error("Backup decryption failed; check the passphrase and archive integrity.")
                raise typer.Exit(1)

        try:
            with tarfile.open(archive_to_extract, "r:gz") as tar:
                tar.extractall(path=staging_dir, filter="data")
        except (tarfile.TarError, EOFError, gzip.BadGzipFile, OSError) as exc:
            error(
                f"Backup is neither a valid age archive nor a readable gzip tar: {exc}. "
                "Use an intact backup archive, then retry."
            )
            raise typer.Exit(1) from exc

        declared_dir = staging_dir / "declared-volumes"
        inner_archives = sorted(
            [
                *staging_dir.glob("*.tar.gz"),
                *declared_dir.glob("*.tar.gz"),
            ]
        )

        if not inner_archives:
            error("Backup archive contains no volume archives")
            raise typer.Exit(1)

        preserve_opencode = any(
            archive.name in {"djinn-opencode-data.tar.gz", "djinn-sync-opencode.tar.gz"}
            and archive.parent != declared_dir
            for archive in inner_archives
        )
        if preserve_opencode:
            try:
                gate = gates.enter_context(opencode_credentials.restore_gate())
            except (opencode_credentials.CredentialsError, OSError) as exc:
                message = (
                    "Restore refused: OpenCode restore gate could not be held: "
                    f"{credential_error_reason(exc)}."
                )
                holder = describe_holders(opencode_credentials.default_audit_root())
                error(f"{message} {holder}" if holder else message)
                raise typer.Exit(1) from None
            carrier = opencode_carrier(config)
            try:
                exported = export_opencode_data_credentials()
                carrier.mkdir(parents=True, exist_ok=True, mode=0o700)
                with opencode_credentials.carrier_lock(carrier) as lease:
                    parked = opencode_credentials.park_for_restore(None, carrier, exported, lease)
            except (CredentialExportError, opencode_credentials.CredentialsError, OSError) as exc:
                reason = credential_error_reason(exc)
                if not discard_unexported_credentials:
                    error(
                        f"Restore refused: OpenCode credentials could not be preserved: {reason}. "
                        "Use --discard-unexported-credentials to overwrite them anyway."
                    )
                    raise typer.Exit(1) from None
                warning(
                    f"OpenCode credential preservation failed: {reason}; "
                    "unexported logins are lost."
                )
                try:
                    carrier.mkdir(parents=True, exist_ok=True, mode=0o700)
                    with opencode_credentials.carrier_lock(carrier) as lease:
                        parked = opencode_credentials.park_for_restore(None, carrier, b"[]", lease)
                except (opencode_credentials.CredentialsError, OSError) as park_error:
                    warning(
                        "OpenCode carrier could not be parked: "
                        f"{credential_error_reason(park_error)}"
                    )

        inherit = (
            hostctl.held_control_descriptor(),
            host_runtime.held_creation_descriptor(),
            *((gate,) if gate is not None else ()),
        )
        failed = False
        for archive in inner_archives:
            if archive.name.removesuffix(".tar.gz") in PROTECTED_INTERNAL_VOLUMES:
                error("Refusing to restore protected hostctl identity")
                failed = True
                continue
            if archive.name.removesuffix(".tar.gz") in DESKTOP_RUNTIME_VOLUMES:
                warning(f"Skipping desktop runtime archive: {archive.name}")
                continue
            hardening_error: ZoneConfigurationError | OSError | None = None
            if archive.parent == declared_dir:
                vol_name = archive.name.removesuffix(".tar.gz")
                if vol_name not in declared_restorable:
                    warning(
                        f"Skipping declared volume '{vol_name}': no current data/cache declaration "
                        "(removed or backup = 'none')."
                    )
                    continue
                label = vol_name
                info(f"  {label}")
                result = restore_volume(vol_name, declared_dir, inherit_fds=inherit)
            elif is_sync_archive(archive.name):
                path_name = extract_sync_path_name(archive.name)
                label = f"sync/{path_name}"
                info(f"  {label}")
                if path_name not in {name for names in SYNC_PATHS.values() for name in names}:
                    error(f"  {label}: unknown sync path name")
                    failed = True
                    continue
                result = restore_sync_path(path_name, staging_dir, config, inherit_fds=inherit)
                if result.extraction_admitted:
                    try:
                        _harden_restored_sync_directories(
                            resolve_zone_roots(config).config_root / path_name
                        )
                    except (ZoneConfigurationError, OSError) as exc:
                        hardening_error = exc
            else:
                vol_name = archive.name.removesuffix(".tar.gz")
                if not _VOLUME_NAME_RE.fullmatch(vol_name):
                    error(f"  Skipping invalid volume name: {vol_name!r}")
                    failed = True
                    continue
                label = vol_name
                info(f"  {label}")
                result = restore_volume(vol_name, staging_dir, inherit_fds=inherit)

            if result.success and hardening_error is None:
                success(f"  {label}")
            else:
                detail = result.stderr.strip()
                if hardening_error is not None:
                    hardened_detail = f"failed to secure restored sync directory: {hardening_error}"
                    detail = f"{detail}; {hardened_detail}" if detail else hardened_detail
                error(f"  {label}: {detail}")
                failed = True

        gates.close()
        if preserve_opencode:
            recover_leftover_sessions(get_project_root(), config, parked)

        blank()
        if failed:
            error("Restore completed with errors")
            raise typer.Exit(1)
        success(f"Restore complete: {len(inner_archives)} item(s)")

    finally:
        gates.close()
        if parked is not None:
            parked.close()
        if decrypt_dir is not None:
            try:
                shutil.rmtree(decrypt_dir)
            except OSError as exc:
                warning(f"Failed to clean up decrypted backup archive: {exc}")
        try:
            shutil.rmtree(staging_dir)
        except OSError as e:
            warning(f"Failed to clean up staging directory: {e}")
