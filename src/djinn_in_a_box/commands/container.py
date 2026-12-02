"""Container lifecycle commands — build, start, status, clean, and more."""

from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import Annotated, ParamSpec, TypeVar

import typer
from rich.markup import escape
from rich.table import Table

from djinn_in_a_box.commands.doctor import preflight
from djinn_in_a_box.config.declarations import inspect_declarations
from djinn_in_a_box.config.defaults import (
    DESKTOP_RUNTIME_VOLUMES,
    SYNC_PATHS,
    VOLUME_CATEGORIES,
    volume_categories,
)
from djinn_in_a_box.config.loader import load_config
from djinn_in_a_box.config.models import AppConfig
from djinn_in_a_box.config.volumes import PROTECTED_INTERNAL_VOLUMES
from djinn_in_a_box.core import agent_docker, host_runtime, hostctl, opencode_credentials, paths
from djinn_in_a_box.core.agent_versions import (
    KNOWN_AGENT_ARGS,
    AgentVersionError,
    bake_overrides,
    effective_version,
    load_versions,
    save_versions,
)
from djinn_in_a_box.core.assistant import (
    credential_error_reason,
    opencode_carrier,
    recover_leftover_sessions,
)
from djinn_in_a_box.core.banner import banner
from djinn_in_a_box.core.config_workflow import (
    prepare_config_workflow,
    print_workflow_notices,
    start_workflow_targets,
)
from djinn_in_a_box.core.console import (
    blank,
    console,
    err_console,
    error,
    info,
    print_captured,
    rule,
    status_line,
    success,
    warning,
)
from djinn_in_a_box.core.decorators import handle_config_errors
from djinn_in_a_box.core.docker import (
    DJINN_NETWORK,
    ContainerOptions,
    CredentialExportError,
    MountCollisionError,
    clear_sync_path,
    compose_build,
    compose_down,
    compose_run,
    compose_up_detached,
    delete_network,
    delete_volume,
    delete_volumes,
    ensure_network,
    export_opencode_data_credentials,
    get_config_root,
    get_existing_sync_paths_by_category,
    get_existing_volumes_by_category,
    get_running_containers,
    get_shell_mount_args,
    get_sync_paths_to_clear_by_category,
    is_container_running,
    nested_declarations,
    network_exists,
    resolve_container_mounts,
    resolve_docker_mode,
    validate_managed_bind_sources,
    volume_exists,
)
from djinn_in_a_box.core.docker_cli import DOCKER_EXECUTABLE
from djinn_in_a_box.core.exceptions import (
    ConfigNotFoundError,
    ConfigValidationError,
    MountSpecificationError,
    RuntimeMountSpecificationError,
)
from djinn_in_a_box.core.paths import get_project_root
from djinn_in_a_box.core.ssh_delivery import GitSSHError


def _sync_build_files(config: AppConfig | None = None) -> None:
    """Copy build-time files from sync dir into the repo (both are gitignored).

    Docker COPY cannot follow symlinks outside the build context, so we keep
    real files in the repo and refresh them from the sync dir before each build.
    """
    import shutil

    repo_dotfiles = get_config_root(config) / "repo-dotfiles"
    if not repo_dotfiles.is_dir():
        return

    project_root = get_project_root()
    mappings: list[tuple[str, Path]] = [
        ("packages.txt", project_root / "packages.txt"),
        ("tools.txt", project_root / "tools" / "tools.txt"),
    ]
    for name, target in mappings:
        source = repo_dotfiles / name
        if source.is_file():
            shutil.copy2(source, target)


def _pull_agent_docker_image_if_missing() -> None:
    try:
        image = host_runtime.inspect_object(agent_docker.IMAGE, DOCKER_EXECUTABLE, missing="image")
    except (RuntimeMountSpecificationError, OSError, subprocess.SubprocessError) as exc:
        error(str(exc))
        raise typer.Exit(1) from None
    if image is not None:
        return

    info("Pulling the pinned agent Docker image...")
    try:
        result = subprocess.run(
            [DOCKER_EXECUTABLE, "pull", agent_docker.IMAGE],
            capture_output=True,
            text=True,
            timeout=120,
            cwd="/",
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = str(exc) or type(exc).__name__
        blank()
        error(f"Pulling the pinned agent Docker image failed: {detail}")
        raise typer.Exit(1) from None

    if result.returncode:
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        blank()
        error(f"Pulling the pinned agent Docker image failed: {detail}")
        raise typer.Exit(result.returncode or 1)


@handle_config_errors
def build(
    no_cache: Annotated[
        bool,
        typer.Option("--no-cache", help="Build without using cache"),
    ] = False,
) -> None:
    """Build/rebuild the Docker image.

    Must be done before first use and after Dockerfile changes.
    """
    config = load_config()
    try:
        agent_args = bake_overrides(get_project_root(), load_versions())
    except AgentVersionError as exc:
        error(str(exc))
        raise typer.Exit(1) from None
    preflight(config)
    _sync_build_files(config)
    info("Building djinn-in-a-box image...")

    result = compose_build(config, no_cache=no_cache, agent_args=agent_args)
    if result.success:
        info("Building hostctl supervisor...")
        result = hostctl.build_supervisor(no_cache=no_cache)
    if result.success:
        try:
            hostctl.install_supervisor()
        except (hostctl.HostctlError, OSError) as exc:
            blank()
            error(f"Installing the hostctl supervisor failed: {exc}")
            raise typer.Exit(1) from None

    if result.success:
        _pull_agent_docker_image_if_missing()

    if result.success:
        blank()
        success("Done! Run 'djinn start' to begin.")
    else:
        blank()
        error(f"Build failed with exit code {result.returncode}")
        # The build streams, so its log is already above this line — reprinting is
        # not possible and not wanted. `stderr` is only populated when the compose
        # binary could not be started at all, and that diagnosis exists nowhere else.
        if result.stderr:
            print_captured(result.stderr)
        else:
            info("The failing step's output is above.")
        raise typer.Exit(result.returncode)


@handle_config_errors
def start(
    docker: Annotated[
        bool,
        typer.Option("--docker", "-d", help="Enable rootless agent Docker daemon"),
    ] = False,
    docker_direct: Annotated[
        bool,
        typer.Option("--docker-direct", help="Enable host Docker daemon access"),
    ] = False,
    firewall: Annotated[
        bool,
        typer.Option("--firewall", "-f", help="Enable network firewall (restricts outbound)"),
    ] = False,
    here: Annotated[
        bool,
        typer.Option("--here", help="Mount current directory as ~/workspace"),
    ] = False,
    mount: Annotated[
        list[str] | None,
        typer.Option(
            "--mount",
            "-m",
            help="Host directory to mount; repeatable: SRC[:DST[:ro|rw]]",
        ),
    ] = None,
    detach: Annotated[
        bool,
        typer.Option(
            "--detach",
            help="Start in the background and return; attach later with `djinn enter`",
        ),
    ] = False,
) -> None:
    """Start interactive development shell.

    Launches the AI development container with an interactive shell.
    The container has access to the configured projects directory
    and optionally Docker socket access and firewall restrictions.

    Use --detach to leave the container running in the background. Do NOT
    background the foreground form with `&`: that keeps a TTY-attached Compose
    client in a background process group, which storms the container with
    SIGTTOU. That floods Docker's event ring buffer, so anything else that goes wrong
    in the container stops being diagnosable. `djinn start` refuses that shape rather
    than let it happen. A detached container still persists its settings: the entrypoint
    traps the SIGTERM from `docker stop` and reverse-syncs before exiting.

    Examples:
        djinn start                         # Basic interactive shell
        djinn start --docker                # With agent Docker daemon
        djinn start --docker-direct         # With Docker access (direct)
        djinn start --here                  # Mount cwd as workspace
        djinn start --detach --docker-direct  # Background; then `djinn enter`
        djinn start -d -f --here            # Full options
    """
    try:
        docker_mode = resolve_docker_mode(docker, docker_direct)
    except ValueError as e:
        error(str(e))
        raise typer.Exit(1) from None

    # `up -d` collides with the fixed container_name; say so before doing work.
    if detach and is_container_running("djinn"):
        error("A Djinn container is already running.")
        err_console.print("Attach to it with: djinn enter")
        raise typer.Exit(1)

    config = load_config()
    try:
        validate_managed_bind_sources(config)
    except MountSpecificationError as e:
        error(escape(str(e)))
        raise typer.Exit(1) from None
    preflight(config, provision_host=False)

    workflow = prepare_config_workflow(
        get_project_root(),
        start_workflow_targets(config),
        config_snapshot=config,
        require_compose_host_env=True,
    )
    print_workflow_notices(workflow)
    if not workflow.success:
        problem = workflow.problems[0]
        error(escape(problem.message))
        warning(escape(problem.remedy))
        raise typer.Exit(1)

    if not ensure_network():
        error(f"Failed to create Docker network '{DJINN_NETWORK}'")
        raise typer.Exit(1)

    try:
        mounts = resolve_container_mounts(tuple(mount or ()), here=here)
    except (MountSpecificationError, FileNotFoundError, NotADirectoryError) as e:
        error(escape(str(e)))
        raise typer.Exit(1) from None

    # Print status output (to stderr, matching Bash format)
    banner()
    rule("Environment")

    root_label = "aimi root" if config.workspace == "aimi" else "Projects"
    status_line(root_label, str(config.code_dir), value_style="path")
    status_line("Workspace", f"{config.workspace} ({config.workspace_target})")

    if docker:
        status_line("Docker", "Enabled (agent daemon)", "status.enabled")
    elif docker_direct:
        status_line("Docker", "Enabled (host daemon)", "warning")
    else:
        status_line("Docker", "Disabled (use --docker to enable)", "status.disabled")

    if firewall:
        status_line("Firewall", "Enabled (outbound restricted)", "status.enabled")
    else:
        status_line("Firewall", "Disabled (use --firewall to enable)", "status.disabled")

    for resolved_mount in mounts:
        mode = "ro" if resolved_mount.read_only else "rw"
        status_line(
            "Mount",
            f"{resolved_mount.source} -> {resolved_mount.target} ({mode})",
            value_style="path",
        )

    declared = inspect_declarations(config.mounts, config.environment).mounts
    for skipped in nested_declarations(
        ((name, declaration.target) for name, declaration in declared.items()),
        mounts,
    ):
        status_line(
            "Skipped",
            f"mounts.{skipped.name} -> {skipped.target} (inside {skipped.enclosing_target})",
        )

    # Shell mount status
    shell_args = get_shell_mount_args(config)
    if config.shell.skip_mounts:
        status_line("Shell", "Using container defaults (skip_mounts=true)", "status.disabled")
    elif shell_args:
        status_line("Shell", "Host config mounted", "status.enabled")
    else:
        status_line("Shell", "No host config found", "status.disabled")

    # The mount itself is built (and refused when unsafe) by the compose layer.
    if config.sops_age_key_file is not None:
        status_line("SOPS", f"{config.sops_age_key_file} (read-only)", value_style="path")

    # Security warning for direct mode
    if docker_direct:
        blank()
        warning(
            "Direct Docker socket access grants full Docker control. "
            "This is equivalent to root access on the host. "
            "Use --docker for an isolated agent daemon."
        )

    # Leftover OpenCode audit sessions still hold logins that were not merged back. Only warns.
    recover_leftover_sessions(get_project_root(), config)

    rule("Container")

    # Run container
    options = ContainerOptions(
        docker_mode=docker_mode,
        firewall_enabled=firewall,
        mounts=mounts,
    )

    result = None
    try:
        if detach:
            result = compose_up_detached(
                config,
                options,
                shell_mount_args=shell_args,
            )
        else:
            result = compose_run(
                config,
                options,
                interactive=True,
                shell_mount_args=shell_args,
            )
    except (MountCollisionError, MountSpecificationError) as e:
        error(escape(str(e)))
        raise typer.Exit(1) from None
    except RuntimeMountSpecificationError as e:
        error(f"Internal runtime mount construction failed: {e}")
        raise typer.Exit(1) from None

    assert result is not None
    if result.stderr:
        # Captured Docker output is data, not markup. Rich would silently delete
        # every bracketed token — `[internal]`, `[auth]`, `[dev 3/25]` — which is
        # exactly the part that locates a failing build step.
        print_captured(result.stderr)

    if (
        detach
        and not result.success
        and (
            "port is already allocated" in result.stderr
            or "address already in use" in result.stderr
        )
        and f"127.0.0.1:{config.serve.opencode_host_port}" in result.stderr
    ):
        info(
            f"Port {config.serve.opencode_host_port} is in use; choose another with: "
            "djinn config set serve.opencode_host_port <n>"
        )

    if detach and result.success:
        # `up -d` exits 0 the moment the container is created and observes nothing
        # afterwards; the dev service has no healthcheck. This catches a container
        # that is already gone, and nothing more — seeding runs for ~30s after
        # this point, so an abort in that window is invisible from here. Hence
        # "started", never "ready", and a pointer at the log rather than a claim.
        if not is_container_running("djinn"):
            error("Container is not running after start.")
            err_console.print("Inspect the cause with: docker logs djinn")
            raise typer.Exit(1)
        blank()
        success("Container started in the background.")
        info("Initialization runs for ~30s; follow it with: docker logs -f djinn")
        info("Attach with: djinn enter")
        info("Stop with:   djinn clean")

    raise typer.Exit(result.returncode)


def _print_resource_table(title: str, value_header: str, entries: dict[str, list[str]]) -> None:
    table = Table(
        title=title,
        title_style="table.title",
        show_header=True,
        header_style="table.header",
        border_style="border",
    )

    table.add_column("Category", style="table.category", width=15)
    table.add_column(value_header, style="table.value")

    filtered = [(cat, items) for cat, items in entries.items() if items]
    for i, (category, items) in enumerate(filtered):
        table.add_row(category.title(), items[0])
        for item in items[1:]:
            table.add_row("", item)
        if i < len(filtered) - 1:
            table.add_row("", "")

    console.print(table)


def _print_docker_table(title: str, columns: list[str], output: str) -> bool:
    rows = [line.split("\t") for line in output.strip().splitlines() if line.strip()]
    if not rows:
        return False

    table = Table(
        title=title,
        title_style="table.title",
        show_header=True,
        header_style="table.header",
        border_style="border",
    )
    for index, column in enumerate(columns):
        style = "table.category" if index == 0 else "table.value"
        table.add_column(column, style=style)
    for row in rows:
        table.add_row(*row)
    console.print(table)
    return True


def _list_existing_volumes(config: AppConfig | None = None) -> dict[str, list[str]]:
    entries: dict[str, list[str]] = {}
    builtins = {name for names in VOLUME_CATEGORIES.values() for name in names}
    for category, names in volume_categories(config).items():
        existing = get_existing_volumes_by_category(category, config)
        missing = [
            f"{name} (not created)"
            for name in names
            if name not in builtins and name not in existing
        ]
        if existing or missing:
            entries[category] = existing + missing
    protected = [name for name in sorted(PROTECTED_INTERNAL_VOLUMES) if volume_exists(name)]
    if protected:
        entries["protected (only clean all)"] = protected
    return entries


def _list_existing_sync_paths(config: AppConfig | None = None) -> dict[str, list[str]]:
    return {
        cat: [str(p) for p in paths]
        for cat in SYNC_PATHS
        if (paths := get_existing_sync_paths_by_category(cat, config))
    }


def _load_optional_config() -> AppConfig | None:
    try:
        return load_config()
    except ConfigNotFoundError:
        return None
    except ConfigValidationError as e:
        # Destructive callers (clean volumes/all) must not guess a root from
        # a broken config — abort instead of falling back to the default.
        error(str(e))
        raise typer.Exit(1) from e


def status() -> None:
    """Show container, volume, network, and service status."""
    config: AppConfig | None = None

    # Check Docker availability
    try:
        docker_check = subprocess.run(
            [DOCKER_EXECUTABLE, "info"],
            capture_output=True,
            check=False,
        )
    except FileNotFoundError:
        error("Docker is not installed or not on PATH.")
        raise typer.Exit(1) from None
    if docker_check.returncode != 0:
        error("Docker is not available. Is the Docker daemon running?")
        raise typer.Exit(1)

    # Configuration
    rule("Configuration")
    try:
        config = load_config()
        status_line("CODE_DIR", str(config.code_dir), value_style="path")
        status_line("Workspace", f"{config.workspace} ({config.workspace_target})")
    except ConfigNotFoundError:
        warning("Configuration not found. Run 'djinn init' to create one.")

    blank()

    # Containers
    rule("Containers")
    result = subprocess.run(
        [
            DOCKER_EXECUTABLE,
            "ps",
            "-a",
            "--filter",
            "name=djinn",
            "--filter",
            "name=mcp-",
            "--format",
            "{{.Names}}\t{{.Status}}\t{{.Image}}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if not _print_docker_table("Djinn Containers", ["Names", "Status", "Image"], result.stdout):
        err_console.print("  No containers found")

    blank()

    # Volumes
    rule("Volumes")
    try:
        volume_entries = _list_existing_volumes(config)
    except RuntimeMountSpecificationError as exc:
        error(str(exc))
        raise typer.Exit(1) from None
    if volume_entries:
        _print_resource_table("Djinn Volumes", "Volume", volume_entries)
    else:
        err_console.print("  No volumes found")

    blank()

    # Synced Paths
    rule("Synced Paths")
    status_line("Root", str(get_config_root(config)), value_style="path")
    sync_entries = _list_existing_sync_paths(config)
    if sync_entries:
        _print_resource_table("Djinn Sync Paths", "Path", sync_entries)
    else:
        err_console.print("  No sync paths found")

    blank()

    # Networks
    rule("Networks")
    result = subprocess.run(
        [
            DOCKER_EXECUTABLE,
            "network",
            "ls",
            "--filter",
            "name=djinn",
            "--format",
            "{{.Name}}\t{{.Driver}}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if not _print_docker_table("Djinn Networks", ["Name", "Driver"], result.stdout):
        err_console.print("  No networks found")

    blank()

    # Service Status
    rule("Services")

    # Agent Docker status
    if is_container_running("djinn-agent-docker"):
        status_line("Agent Docker", "Running", "status.enabled")
    else:
        status_line("Agent Docker", "Not running", "status.disabled")

    # Serve is advisory: a failed snapshot must not break the container status command.
    from djinn_in_a_box.core import serve as serve_core
    from djinn_in_a_box.core.console import escape_nonprintable

    try:
        snapshot = serve_core.collect_snapshot(config, quick=True)
        if snapshot.container.state == serve_core.ContainerState.UNKNOWN:
            status_line("Serve", "Unknown (Docker error)", "status.disabled")
        elif snapshot.container.state == serve_core.ContainerState.ABSENT:
            status_line("Serve", "Container not running", "status.disabled")
        elif not snapshot.container.detached:
            status_line(
                "Serve", "Not available (container not started with --detach)", "status.disabled"
            )
        elif snapshot.busy:
            status_line("Serve", "busy (start/stop in progress)", "status.disabled")
        else:
            for name in serve_core.NAMES:
                row = snapshot.servers[name]
                label = "OpenCode" if name == serve_core.OPENCODE else "Claude"
                state = row["state"]
                value = "Not running"
                if state == "running":
                    value = "Running"
                    if name == serve_core.OPENCODE:
                        value += (
                            f" - http://127.0.0.1:{snapshot.port}"
                            if snapshot.published
                            else " - port not published (recreate once)"
                        )
                elif state == "degraded":
                    value = f"Degraded: {row['reason']}"
                elif state == "exited":
                    value = f"Exited: {row['last_line'] or ''}"
                status_line(
                    label,
                    escape_nonprintable(value),
                    "status.enabled" if state == "running" else "status.disabled",
                )
                if name == serve_core.OPENCODE and row["foreign_listener"]:
                    status_line(
                        label, "note: port 4096 is used by another process", "status.disabled"
                    )
            if snapshot.funnel:
                status_line("Serve", serve_core.FUNNEL_WARNING, "status.disabled")
    except serve_core.ServeError:
        status_line("Serve", "Unknown (Docker error)", "status.disabled")


clean_app = typer.Typer(
    name="clean",
    help="Manage containers and volumes",
    no_args_is_help=False,
)

P = ParamSpec("P")
R = TypeVar("R")


def _with_control_guard(func: Callable[P, R]) -> Callable[P, R]:
    """Serialize the whole command with restore, backup, clean all and dev transitions."""

    @wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with contextlib.ExitStack() as guards:
            try:
                guards.enter_context(hostctl.control_guard())
            except (hostctl.HostctlError, OSError) as exc:
                error(str(exc))
                raise typer.Exit(1) from exc
            try:
                return func(*args, **kwargs)
            except GitSSHError as exc:
                error(str(exc))
                raise typer.Exit(1) from None

    return wrapper


@clean_app.callback(invoke_without_command=True)
@handle_config_errors
def clean_default(ctx: typer.Context) -> None:
    """Remove containers only (default action when no subcommand given).

    Runs `docker compose down` to stop and remove containers.
    Desktop runtime volumes are removed; data/cache volumes and networks are preserved.

    """
    if ctx.invoked_subcommand is None:
        info("Stopping and removing containers...")
        # Teardown intentionally uses best-effort env (config=None): `docker compose
        # down` acts by project label, so it must work even when config.toml is
        # absent or broken. clean_all keeps compose_down config-free too; only
        # sync-path cleanup loads optional config to resolve the correct root.
        result = compose_down()
        if result.success:
            success("Containers removed.")
        else:
            error(f"Failed to remove containers (exit code: {result.returncode})")
            if result.stderr:
                print_captured(result.stderr)
            raise typer.Exit(result.returncode)


def _validate_opencode_carrier(config: AppConfig | None) -> None:
    """Refuse invalid carrier files before recovery or clearing any other credentials."""
    try:
        opencode_credentials.validate_carrier(opencode_carrier(config))
    except FileNotFoundError:
        return


def _refuse_running_audit_sessions() -> None:
    """Keep a global logout from being undone by a running audit's final merge."""
    running = opencode_credentials.sessions_in_use()
    if running:
        sessions = "\n".join(
            f"{identity} (running since {datetime.fromtimestamp(start):%Y-%m-%d %H:%M:%S}): "
            "finish that audit, then run the command again."
            for identity, start in running
        )
        raise opencode_credentials.CredentialsError(
            f"Audit sessions are in use:\n{sessions}\n"
            "For an urgent single logout, run "
            "djinn clean volumes --credentials --opencode-id <credential-id>."
        )


def _logout_opencode(config: AppConfig | None) -> None:
    """Recover and export outside the single lease, then tombstone and clear under it."""
    _refuse_running_audit_sessions()
    recover_leftover_sessions(get_project_root(), config)
    _refuse_running_audit_sessions()
    exported = b"[]"
    try:
        exported = export_opencode_data_credentials()
        extra_ids = [
            entry.id
            for entry in opencode_credentials.parse_entries(
                exported, opencode_credentials.EXPORT_LIMIT
            )
        ]
    except (CredentialExportError, opencode_credentials.CredentialsError, OSError) as exc:
        warning(
            f"OpenCode credential export failed: {credential_error_reason(exc)}; "
            "logins only in the database are not covered."
        )
        exported, extra_ids = b"[]", []
    carrier = opencode_carrier(config)
    if not carrier.exists() and not extra_ids:
        return
    carrier.mkdir(parents=True, exist_ok=True, mode=0o700)
    with opencode_credentials.carrier_lock(carrier) as lease:
        opencode_credentials.merge_back(carrier, exported, lease)
        opencode_credentials.tombstone_all(carrier, extra_ids, lease)
        opencode_credentials.validate_carrier(carrier, lease)
        if not clear_sync_path(carrier, keep=frozenset({"credentials.removed.json"})):
            raise opencode_credentials.CredentialsError("could not clear the OpenCode carrier")


def _protect_opencode_volume(config: AppConfig | None, discard: bool) -> None:
    try:
        exported = export_opencode_data_credentials()
        carrier = opencode_carrier(config)
        carrier.mkdir(parents=True, exist_ok=True, mode=0o700)
        with opencode_credentials.carrier_lock(carrier) as lease:
            opencode_credentials.merge_back(carrier, exported, lease)
    except (CredentialExportError, opencode_credentials.CredentialsError, OSError) as exc:
        reason = credential_error_reason(exc)
        if not discard:
            error(
                f"OpenCode data volume preserved: {reason}. "
                "Use --discard-unexported-credentials to delete it anyway."
            )
            raise typer.Exit(1) from None
        warning(f"OpenCode credential preservation failed: {reason}; unexported logins are lost.")


@clean_app.command("volumes")
@handle_config_errors
@_with_control_guard
def clean_volumes(
    credentials: Annotated[
        bool,
        typer.Option(
            "--credentials",
            help="Clear credential sync paths (claude, codex, opencode, gh, age)",
        ),
    ] = False,
    opencode_id: Annotated[
        list[str] | None,
        typer.Option(
            "--opencode-id",
            help=(
                "Log out these IDs on every host (repeatable; requires --credentials). "
                "Find IDs with opencode auth list --format json in the dev container. "
                "For orphaned or cold MCP entries: "
                "jq -r '.[] | \"\\(.id) \\(.integrationID) \\(.label)\"' "
                "<config-root>/opencode/credentials.json"
            ),
        ),
    ] = None,
    discard_unexported_credentials: Annotated[
        bool,
        typer.Option(
            "--discard-unexported-credentials",
            help=(
                "Delete the OpenCode data volume even if preservation fails; "
                "unexported logins are lost"
            ),
        ),
    ] = False,
    repo_dotfiles: Annotated[
        bool,
        typer.Option("--repo-dotfiles", help="Clear repo-dotfiles sync path"),
    ] = False,
    cache: Annotated[
        bool,
        typer.Option("--cache", help="Delete built-in and declared cache volumes"),
    ] = False,
    data: Annotated[
        bool,
        typer.Option("--data", help="Delete built-in and declared data volumes"),
    ] = False,
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Skip confirmation for sync path clearing"),
    ] = False,
    name: Annotated[
        str | None,
        typer.Argument(help="Specific volume name to delete"),
    ] = None,
) -> None:
    """Manage Docker volumes (delete) and sync paths (clear contents).

    Without options, lists volumes and sync paths grouped by category.
    Sync-path categories (credentials, repo-dotfiles) clear contents of
    bind-mount directories under $DJINN_CONFIG_ROOT — if you mirror this directory
    across machines, the deletion will propagate.
    Volume categories (cache, data) delete Docker named volumes locally.
    Declared none volumes are deleted only by name or clean all.
    With an actual djinn-* volume name argument, deletes that specific named volume.

    Examples:
        djinn clean volumes                    # List volumes and sync paths
        djinn clean volumes --credentials      # Clear credential sync paths
        djinn clean volumes --cache            # Delete cache volumes
        djinn clean volumes djinn-uv-cache     # Delete specific volume
    """
    if opencode_id:
        if not credentials:
            raise typer.BadParameter("--opencode-id requires --credentials")
        if not all(re.fullmatch(r"[A-Za-z0-9._:@/-]{1,200}", identity) for identity in opencode_id):
            error("OpenCode credential id is not valid")
            raise typer.Exit(1)
        config = _load_optional_config()
        try:
            _validate_opencode_carrier(config)
            if not force:
                typer.confirm(
                    "These OpenCode IDs will be logged out on every host. Continue?", abort=True
                )
            carrier = opencode_carrier(config)
            carrier.mkdir(parents=True, exist_ok=True, mode=0o700)
            with opencode_credentials.carrier_lock(carrier) as lease:
                report = opencode_credentials.tombstone_ids(carrier, opencode_id, lease)
            for identity in report.unknown:
                warning(
                    f"Unknown OpenCode credential ID {identity}; recorded as logged out everywhere."
                )
        except (opencode_credentials.CredentialsError, OSError) as exc:
            error(f"OpenCode credentials refused: {credential_error_reason(exc)}")
            raise typer.Exit(1) from None
        return

    if name:
        if name in PROTECTED_INTERNAL_VOLUMES:
            error("Hostctl identity is protected; only djinn clean all deletes it")
            raise typer.Exit(1)
        if not name.startswith("djinn-"):
            error(f"Refusing to delete volume '{name}': only djinn-* volumes are managed")
            raise typer.Exit(1)
        if volume_exists(name):
            if name == "djinn-opencode-data":
                _protect_opencode_volume(_load_optional_config(), discard_unexported_credentials)
            info(f"Deleting volume: {name}")
            if delete_volume(name):
                success(f"Volume '{name}' deleted.")
            else:
                error(f"Failed to delete volume '{name}' (may be in use)")
                raise typer.Exit(1)
        else:
            error(f"Volume '{name}' does not exist")
            raise typer.Exit(1)
        return

    selected: list[str] = []
    if credentials:
        selected.append("credentials")
    if repo_dotfiles:
        selected.append("repo-dotfiles")
    if cache:
        selected.append("cache")
    if data:
        selected.append("data")

    if not selected:
        config = _load_optional_config()
        rule("Volumes by category")
        blank()
        volume_entries = _list_existing_volumes(config)
        if volume_entries:
            _print_resource_table("Djinn Volumes", "Volume", volume_entries)
        else:
            err_console.print("  No volumes found")
        rule("Sync paths by category")
        blank()
        sync_entries = _list_existing_sync_paths(config)
        if sync_entries:
            _print_resource_table("Djinn Sync Paths", "Path", sync_entries)
        else:
            err_console.print("  No sync paths found")
        blank()
        err_console.print(
            "Use --credentials, --repo-dotfiles, --cache, or --data to clean.",
        )
        return

    config = _load_optional_config()
    if credentials:
        try:
            _validate_opencode_carrier(config)
        except (opencode_credentials.CredentialsError, OSError) as exc:
            error(f"OpenCode credentials refused: {credential_error_reason(exc)}")
            raise typer.Exit(1) from None
    sync_selected = [c for c in selected if c in SYNC_PATHS]
    if sync_selected and not force:
        warning(
            "Clearing sync paths deletes their contents; if you mirror them across "
            "machines the deletion will propagate.",
        )
        typer.confirm(
            f"Really clear {', '.join(sync_selected)} sync path contents?",
            abort=True,
        )

    if credentials:
        try:
            _logout_opencode(config)
        except (opencode_credentials.CredentialsError, OSError) as exc:
            error(f"OpenCode credentials refused: {credential_error_reason(exc)}")
            raise typer.Exit(1) from None
    categories = volume_categories(config)
    sync_clear_failed = False
    for category in selected:
        if category in categories:
            volumes = get_existing_volumes_by_category(category, config)
            if not volumes:
                warning(f"No existing volumes in category '{category}'")
                continue
            info(f"Deleting {category} volumes...")
            if "djinn-opencode-data" in volumes:
                _protect_opencode_volume(config, discard_unexported_credentials)
            results = delete_volumes(volumes)
            for vol, deleted in results.items():
                if deleted:
                    success(f"  Deleted: {vol}")
                else:
                    error(f"  Failed: {vol} (may be in use)")
        else:
            paths = get_sync_paths_to_clear_by_category(category, config)
            if not paths:
                warning(f"No existing sync paths in category '{category}'")
                continue
            info(f"Clearing {category} sync paths...")
            for path in paths:
                if category == "credentials" and path.name == "opencode":
                    continue
                if clear_sync_path(path):
                    success(f"  Cleared: {path}")
                else:
                    error(f"  Failed: {path}")
                    sync_clear_failed = True
    if sync_clear_failed:
        raise typer.Exit(1)


@clean_app.command("all")
@handle_config_errors
def clean_all(
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Skip confirmation prompt"),
    ] = False,
) -> None:
    """Remove containers, volumes, config-zone sync paths, and network.

    This is a destructive operation that removes:
    - All djinn containers
    - All built-in and declared named volumes (cache, data, none)
    - Contents of config-zone sync paths under $DJINN_CONFIG_ROOT — if you
      mirror them across machines the deletion will propagate. Shared and local
      zone data are not removed.
    - The djinn-network

    """
    if not force:
        confirm = typer.confirm(
            "This will delete ALL containers, volumes, config-zone sync path contents, "
            "and the network. Shared and local zone data are not removed. If you mirror "
            "config-zone paths across machines the deletion will propagate. Continue?",
            default=False,
        )
        if not confirm:
            info("Aborted.")
            raise typer.Exit(0)

    with contextlib.ExitStack() as guards:
        try:
            guards.enter_context(hostctl.control_guard())
        except (hostctl.HostctlError, OSError) as exc:
            error(str(exc))
            raise typer.Exit(1) from exc
        config = _load_optional_config()
        categories = volume_categories(config)
        try:
            _validate_opencode_carrier(config)
            _refuse_running_audit_sessions()
        except (opencode_credentials.CredentialsError, OSError) as exc:
            error(f"OpenCode credentials refused: {credential_error_reason(exc)}")
            raise typer.Exit(1) from None

        info("Stopping and removing containers...")
        down_result = compose_down()
        if not down_result.success:
            warning(f"Failed to stop containers: {down_result.stderr.strip() or 'unknown error'}")
            raise typer.Exit(down_result.returncode)

        sync_clear_failed = False
        try:
            with host_runtime.creation_guard():
                if host_runtime.inspect_dev("djinn", host_runtime.DOCKER_EXECUTABLE) is not None:
                    raise RuntimeMountSpecificationError(
                        "A replacement dev owns the runtime; retry clean"
                    )
                _logout_opencode(config)
                hostctl.delete_state_locked()
                info("Deleting all volumes...")
                all_volumes = [
                    v
                    for vols in categories.values()
                    for v in vols
                    if v not in DESKTOP_RUNTIME_VOLUMES
                ]
                results = delete_volumes(all_volumes)
                for vol, deleted in results.items():
                    if deleted:
                        success(f"  Deleted: {vol}")
                    else:
                        error(f"  Failed: {vol}")
                        raise typer.Exit(1)

                info("Clearing all sync paths...")
                for category in SYNC_PATHS:
                    for path in get_sync_paths_to_clear_by_category(category, config):
                        # OpenCode was already cleared under its lease before deleting volumes.
                        if path.name == "opencode":
                            continue
                        if clear_sync_path(path):
                            success(f"  Cleared: {path}")
                        else:
                            error(f"  Failed: {path}")
                            sync_clear_failed = True

                info("Removing network...")
                if network_exists(DJINN_NETWORK):
                    if delete_network(DJINN_NETWORK):
                        success(f"  Deleted: {DJINN_NETWORK}")
                    else:
                        raise typer.Exit(1)
                else:
                    err_console.print(f"  {DJINN_NETWORK} does not exist")

        except (
            RuntimeMountSpecificationError,
            opencode_credentials.CredentialsError,
            OSError,
            subprocess.SubprocessError,
        ) as exc:
            error(f"Cleanup preserved resources: {exc}")
            raise typer.Exit(1) from None

        blank()
        if sync_clear_failed:
            raise typer.Exit(1)
        success("Cleanup complete.")


UPDATE_TIMEOUT_SECONDS = 120


def _parse_agent_versions(stdout: str) -> dict[str, str]:
    versions: dict[str, str] = {}
    for line in stdout.splitlines():
        match = re.fullmatch(r"([A-Z_]+)=([0-9]+\.[0-9]+\.[0-9]+)", line)
        if match is None or match[1] not in KNOWN_AGENT_ARGS or match[1] in versions:
            raise AgentVersionError(f"Invalid update script output: {line!r}")
        versions[match[1]] = match[2]
    if versions.keys() != KNOWN_AGENT_ARGS:
        raise AgentVersionError(
            "Incomplete update script output: expected all three agent versions"
        )
    return versions


def update() -> None:
    """Record latest CLI agent versions locally for the next build."""
    info("Updating CLI agent versions...")
    blank()

    project_root = get_project_root()
    script_path = project_root / "scripts" / "update-agents.sh"

    if not script_path.exists():
        error(f"Update script not found: {script_path}")
        raise typer.Exit(1)

    try:
        previous = load_versions()
        before = {
            arg: effective_version(project_root, arg, previous) for arg in sorted(KNOWN_AGENT_ARGS)
        }
        proc = subprocess.Popen(
            [str(script_path), "--print"],
            cwd=project_root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=UPDATE_TIMEOUT_SECONDS)
        except BaseException as exc:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            _, late_stderr = proc.communicate()
            if not isinstance(exc, subprocess.TimeoutExpired):
                raise
            error(
                f"Update timed out after {UPDATE_TIMEOUT_SECONDS} seconds; no versions were saved"
            )
            # A fast-failing lookup may have explained the stall before it.
            if late_stderr:
                print_captured(late_stderr)
            raise typer.Exit(1) from None
        if proc.returncode != 0:
            error(f"Update failed with exit code {proc.returncode}")
            if stderr:
                print_captured(stderr)
            raise typer.Exit(1)
        resolved = _parse_agent_versions(stdout)
        after = {
            arg: effective_version(project_root, arg, resolved) for arg in sorted(KNOWN_AGENT_ARGS)
        }
        save_versions(resolved)
    except (AgentVersionError, OSError, UnicodeError) as exc:
        error(str(exc))
        raise typer.Exit(1) from None

    blank()
    for arg in sorted(KNOWN_AGENT_ARGS):
        info(f"{arg}: {before[arg]} -> {after[arg]}")
    success(f"Agent versions saved to {paths.AGENT_VERSIONS_FILE}")
    info("Run 'djinn build' to install these versions in the next image.")


def enter() -> None:
    """Open a new shell in a running container."""
    if not sys.stdin.isatty():
        error("Cannot enter container: no TTY available (stdin is not a terminal)")
        raise typer.Exit(1)

    # Desktop and hostctl helpers share the name prefix; only the dev container has a shell.
    containers = get_running_containers("djinn")
    if containers is None:
        error("Could not determine whether a Djinn container is running.")
        err_console.print("Restore Docker access, then retry.")
        raise typer.Exit(1)
    if "djinn" not in containers:
        error("No running Djinn container found.")
        err_console.print("Start one with: djinn start")
        raise typer.Exit(1)

    container = "djinn"
    info(f"Opening new Zsh session in: {container}")
    blank()

    result = subprocess.run(
        [DOCKER_EXECUTABLE, "exec", "-it", container, "zsh"],
        check=False,
    )
    raise typer.Exit(result.returncode)
