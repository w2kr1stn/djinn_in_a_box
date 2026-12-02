"""Generation-owned dev creation, Git delivery and desktop helper observation."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pwd
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any, cast

from djinn_in_a_box.core import agent_docker, post_mortem
from djinn_in_a_box.core.console import warning
from djinn_in_a_box.core.docker_cli import DOCKER_EXECUTABLE, InspectResource, resource_absent
from djinn_in_a_box.core.git_agent import AgentFilter, agent_keys, start_agent, stop_agent
from djinn_in_a_box.core.lock_holders import describe_holders
from djinn_in_a_box.core.ssh_delivery import (
    AGENT_TARGET,
    GIT_ENVIRONMENT,
    SSH_TARGET,
    GitSSHError,
    read_public_delivery,
    with_tailnet,
    write_public_delivery,
)

if TYPE_CHECKING:
    from djinn_in_a_box.config.models import AppConfig
    from djinn_in_a_box.core.docker import ComposeFragment

GENERATION_LABEL = "djinn.git-agent.generation"
RUN_LABEL = "djinn.run"
STATE_FILE = "state.json"
STATE_TMP = "state.tmp"
CREATOR_LOCK = "creator.lock"
READY = "ready"
ATTACHED = "attached"
LOADED = "loaded"
OBSERVER_LOG = "observer.log"
STARTUP_SECONDS = 60
REMOVE_TIMEOUT_SECONDS = 60
OBSERVER_EXIT_CAUSES = {
    "dev-replaced": "dev was replaced or relabelled outside this runtime; its Git delivery ended",
    "key-set-changed": (
        "the dedicated Git agent's key set changed; Git delivery stopped (fail closed)"
    ),
    "agent-exited": "the dedicated Git ssh-agent exited; Git delivery ended",
    "filter-failed": "the Git agent filter could not be kept serving; Git delivery ended",
    "companion-resume-failed": (
        "the agent Docker companion could not be resumed; a dev stop was attempted (fail closed)"
    ),
    "observer-error": "the host observer ended on an unexpected error",
}
CONTAINER_USER_UID = 1000
"""Must match the ``USER_UID`` build argument used by the dev image."""
_creation_held = threading.local()


def private_directory(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise GitSSHError(f"Git runtime directory must be owned by you with mode 0700: {path}")
    return path


def runtime_root(*, create: bool = False) -> Path:
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    root = home / ".local" / "state" / "djinn" / "runtime" / "git-agent"
    if create:
        # Create the shared Djinn state directory itself as 0700: as an implicit parent
        # it would get the umask's mode, and hostctl refuses a group-writable parent.
        root.parent.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        private_directory(root.parent)
        private_directory(root)
    return root


def process_token(pid: int) -> str | None:
    """Linux process birth identity prevents signalling an unrelated reused PID."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
        fields = text.rsplit(")", 1)[1].split()
        return None if fields[0] == "Z" else fields[19]
    except (OSError, IndexError):
        return None


def process_alive(pid: int, token: str) -> bool | None:
    """True for the same live process, False when confirmed gone, None when unknown."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        fields = text.rsplit(")", 1)[1].split()
        return fields[0] != "Z" and fields[19] == token
    except IndexError:
        return None


def stop_owned_process(pid: int, token: str) -> None:
    if process_token(pid) != token:
        return
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 3
    while process_token(pid) == token and time.monotonic() < deadline:
        time.sleep(0.05)
    if process_token(pid) == token:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def inspect_object(
    name: str,
    docker_path: str = DOCKER_EXECUTABLE,
    *,
    missing: InspectResource,
    timeout: float = 5,
) -> dict[str, Any] | None:
    result = subprocess.run(
        [docker_path, missing, "inspect", name],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        cwd="/",
        stdin=subprocess.DEVNULL,
    )
    if result.returncode:
        if resource_absent(result.stderr, missing, name):
            return None
        raise GitSSHError("Docker inspection failed; runtime ownership is unknown")
    try:
        objects: Any = json.loads(result.stdout)
        if not isinstance(objects, list) or len(cast(list[Any], objects)) != 1:
            raise ValueError("expected one Docker object")
        value = cast(list[Any], objects)[0]
        if not isinstance(value, dict):
            raise ValueError("not an object")
        obj = cast(dict[str, Any], value)
        identity = obj.get("Name" if missing == "volume" else "Id")
        if not isinstance(identity, str) or not identity:
            raise ValueError("missing Docker identity")
        return obj
    except ValueError as exc:
        raise GitSSHError("invalid Docker inspection for runtime observation") from exc


def inspect_dev(name: str, docker_path: str | None = None) -> tuple[str, bool, str] | None:
    data = inspect_object(name, docker_path or DOCKER_EXECUTABLE, missing="container")
    if data is None:
        return None
    try:
        labels: dict[str, Any] = data["Config"].get("Labels") or {}
        return (
            str(data["Id"]),
            bool(data["State"]["Running"]),
            str(labels.get(GENERATION_LABEL, "")),
        )
    except (KeyError, TypeError) as exc:
        raise GitSSHError("invalid Docker dev ownership") from exc


def acquire_creation_lock(root: Path) -> int:
    fd = os.open(root / CREATOR_LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        message = "another dev container creation is pending; retry after it completes"
        holder = describe_holders(root / CREATOR_LOCK)
        raise GitSSHError(f"{message}; {holder}" if holder else message) from exc
    return fd


@contextlib.contextmanager
def creation_guard(root: Path | None = None, *, timeout: float = 15) -> Iterator[Path]:
    """One nonblocking guard for creators, observers and config-independent clean."""
    from djinn_in_a_box.core.hostctl import control_guard

    with control_guard(timeout=timeout):
        root = root or runtime_root(create=True)
        fd = acquire_creation_lock(root)
        try:
            _creation_held.descriptor = fd
            yield root
        finally:
            _creation_held.descriptor = None
            os.close(fd)


def held_creation_descriptor() -> int:
    """Return this thread's held creator fd without opening or acquiring anything."""
    descriptor = getattr(_creation_held, "descriptor", None)
    if descriptor is None:
        raise GitSSHError("no creation lock is held by this thread")
    return descriptor


def read_state(root: Path) -> dict[str, Any] | None:
    try:
        return json.loads((root / STATE_FILE).read_text())
    except FileNotFoundError:
        return None


def save_state(root: Path, state: dict[str, Any]) -> None:
    temporary = root / STATE_TMP
    from djinn_in_a_box.core.hostctl import control_guard

    with control_guard():
        temporary.write_text(json.dumps(state))
        temporary.chmod(0o600)
        temporary.replace(root / STATE_FILE)


def inspect_owned_resource(
    record: dict[str, Any], generation: str, docker_path: str, *, timeout: float = 5
) -> dict[str, Any] | None:
    actual = inspect_object(record["id"], docker_path, missing="container", timeout=timeout)
    if actual is None:
        return None
    labels: dict[str, Any] = actual.get("Config", {}).get("Labels") or {}
    if (
        actual.get("Id") != record["id"]
        or labels.get(GENERATION_LABEL) != generation
        or labels.get("com.docker.compose.project") != record.get("project", "djinn-in-a-box")
        or labels.get("com.docker.compose.service") != record["service"]
    ):
        raise GitSSHError("resource ownership changed; preserving it")
    return actual


def run_runtime_command(docker_path: str, *args: str, timeout: float = 5) -> None:
    result = subprocess.run(
        [docker_path, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd="/",
        check=False,
        stdin=subprocess.DEVNULL,
    )
    if result.returncode:
        raise GitSSHError(result.stderr.strip() or "Docker runtime operation failed")


def remove_runtime_object(docker_path: str, kind: str, identifier: str) -> None:
    args = ("rm", "-f", identifier) if kind == "container" else ("volume", "rm", identifier)
    try:
        run_runtime_command(docker_path, *args, timeout=REMOVE_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise GitSSHError(
            f"Docker is still removing {kind} {identifier} after {REMOVE_TIMEOUT_SECONDS} s; "
            "the daemon may finish it in the background. Retrying is safe."
        ) from exc


def _teardown_container(
    docker_path: str,
    actual: dict[str, Any] | None,
    *args: str,
    timeout: float = 5,
    root: Path | None = None,
) -> None:
    """Keep verified teardown provenance independent of the operation's result."""
    started_at = (
        actual.get("State", {}).get("StartedAt")
        if actual and actual.get("State", {}).get("Running") is True
        else None
    )

    try:
        if args[0] == "rm":
            remove_runtime_object(docker_path, "container", args[-1])
        else:
            run_runtime_command(docker_path, *args, timeout=timeout)
    finally:
        if started_at:
            with contextlib.suppress(Exception):
                post_mortem.mark_terminated(docker_path, args[-1], started_at, root=root)


def cleanup_owned(
    root: Path,
    generation: str,
    docker_path: str,
    *,
    terminate_dev: bool = False,
    incident: str | None = None,
    records_root: Path | None = None,
) -> bool:
    """Called under the guard. Preserve replacements, pending owners and unknown state."""
    state = read_state(root)
    if state is None or state["generation"] != generation:
        return False
    for record in state.get("resources", {}).values():
        inspect_owned_resource(record, generation, docker_path)
    for name in state.get("volumes", []):
        volume = inspect_object(name, docker_path, missing="volume")
        labels: dict[str, Any] = (volume.get("Labels") or {}) if volume else {}
        if volume and labels.get(GENERATION_LABEL) != generation:
            raise GitSSHError(f"runtime volume ownership changed: {name}")
    actual = inspect_dev(state["container_name"], docker_path)
    if actual is not None:
        if actual[2] != generation or state.get("dev_id", actual[0]) != actual[0]:
            return False
        if actual[1] and not terminate_dev:
            return False
    if incident is not None:
        with contextlib.suppress(Exception):
            post_mortem.record(
                incident,
                docker_path=docker_path,
                candidates=[
                    post_mortem.Candidate(
                        state["container_name"],
                        actual is not None or bool(state.get("dev_id")),
                        state.get("dev_id", actual[0] if actual else None),
                    ),
                    *(
                        post_mortem.Candidate(record["id"], True, record["id"])
                        for record in state.get("resources", {}).values()
                    ),
                ],
                runtime_generation=generation,
                root=records_root,
            )
    if actual is not None and terminate_dev:
        dev = None
        if actual[1]:
            with contextlib.suppress(Exception):
                inspected = inspect_object(actual[0], docker_path, missing="container")
                if inspected is not None and inspected.get("Id") == actual[0]:
                    dev = inspected
        _teardown_container(docker_path, dev, "rm", "-f", actual[0], root=records_root)
        if inspect_dev(state["container_name"], docker_path) is not None:
            return False
    for record in state.get("resources", {}).values():
        resource = inspect_owned_resource(record, generation, docker_path)
        if resource is not None:
            if (
                record["service"] == "agent-docker"
                and resource.get("State", {}).get("Running") is not False
            ):
                _teardown_container(
                    docker_path,
                    resource,
                    "stop",
                    "-t",
                    str(agent_docker.STOP_GRACE_SECONDS),
                    record["id"],
                    timeout=agent_docker.STOP_TIMEOUT_SECONDS,
                    root=records_root,
                )
            _teardown_container(docker_path, resource, "rm", "-f", record["id"], root=records_root)
    for name in state.get("volumes", []):
        volume = inspect_object(name, docker_path, missing="volume")
        if volume is None:
            continue
        labels: dict[str, Any] = volume.get("Labels") or {}
        if labels.get(GENERATION_LABEL) != generation:
            raise GitSSHError(f"runtime volume ownership changed: {name}")
        users = subprocess.run(
            [docker_path, "ps", "-aq", "--filter", f"volume={name}"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            timeout=5,
            cwd="/",
            check=False,
        )
        if users.returncode or users.stdout.strip():
            raise GitSSHError(f"runtime volume still consumed or inspection failed: {name}")
        remove_runtime_object(docker_path, "volume", name)
    return True


def remove_runtime_volume(name: str, docker_path: str) -> None:
    """Under the guard, remove only a project-owned volume with no consumers."""
    volume = inspect_object(name, docker_path, missing="volume")
    if volume is None:
        return
    labels: dict[str, Any] = volume.get("Labels") or {}
    if labels.get("com.docker.compose.project") != "djinn-in-a-box" or not labels.get(
        GENERATION_LABEL
    ):
        raise GitSSHError(f"runtime volume ownership is unknown: {name}")
    result = subprocess.run(
        [docker_path, "ps", "-aq", "--filter", f"volume={name}"],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        text=True,
        timeout=5,
        cwd="/",
        check=False,
    )
    if result.returncode or result.stdout.strip():
        raise GitSSHError(f"runtime volume consumed or inspection unavailable: {name}")
    remove_runtime_object(docker_path, "volume", name)


def clear_state(root: Path, generation: str) -> None:
    state = read_state(root)
    if state is None or state["generation"] != generation:
        return
    for name in (
        "private/agent.sock",
        "export/auth.sock",
        READY,
        ATTACHED,
        LOADED,
        STATE_FILE,
    ):
        (root / name).unlink(missing_ok=True)
    for path in observer_exit_paths(root):
        path.unlink(missing_ok=True)


@dataclass
class GitRuntime:
    root: Path | None
    generation: str
    observer: subprocess.Popen[bytes] | None = None
    agent: subprocess.Popen[bytes] | None = None
    detached: bool = False
    owns_generation: bool = False
    git_enabled: bool = True
    ssh_enabled: bool = True
    docker_path: str = DOCKER_EXECUTABLE
    project: str = "djinn-in-a-box"
    resources: dict[str, dict[str, str]] = field(
        default_factory=lambda: dict[str, dict[str, str]]()
    )

    lock_fd: int = -1
    handoff: threading.Thread | None = field(default=None, repr=False)
    creation_done: threading.Event = field(default_factory=threading.Event, repr=False)
    fd_guard: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def release_creator_lock(self) -> None:
        with self.fd_guard:
            if self.lock_fd != -1:
                os.close(self.lock_fd)
                self.lock_fd = -1

    def begin_creation(self) -> None:
        """Release the creator's inherited guard only after actual-ID attachment.

        The foreground Compose client can block for hours. Keeping this descriptor
        until client exit would prevent clean from stopping that session; giving it
        up during preparation would permit a second creator if the observer dies.
        """
        if self.root is None:
            return

        root = self.root

        def handoff() -> None:
            while not self.creation_done.wait(0.05):
                # A degraded desktop-only start still needs an actual-ID handoff.
                # The creator holds the guard while this thread records ownership.
                if self.observer is None or self.observer.poll() is not None:
                    try:
                        with self.fd_guard:
                            if self.lock_fd == -1:
                                return
                            state = read_state(root)
                            if state is None or state["generation"] != self.generation:
                                return
                            actual = inspect_dev(state["container_name"], self.docker_path)
                            if actual and actual[1] and actual[2] == self.generation:
                                state["dev_id"] = actual[0]
                                save_state(root, state)
                                self.release_creator_lock()
                                return
                    except (GitSSHError, OSError, subprocess.SubprocessError):
                        continue  # Unknown dev state keeps the preparation guard.
                if (root / ATTACHED).exists():
                    state = read_state(root)
                    if (
                        state is not None
                        and state["generation"] == self.generation
                        and state.get("dev_id")
                    ):
                        self.release_creator_lock()
                        return

        self.handoff = threading.Thread(target=handoff, daemon=True)
        self.handoff.start()

    def add_to_fragment(self, fragment: ComposeFragment) -> None:
        if self.root is None:
            return
        service = fragment["services"]["dev"]
        service.setdefault("labels", {})[GENERATION_LABEL] = self.generation
        if not self.ssh_enabled:
            return
        volumes = service.setdefault("volumes", [])
        mounts = [(self.root / "public", SSH_TARGET)]
        if self.git_enabled:
            mounts.append((self.root / "export", AGENT_TARGET))
        for source, target in mounts:
            volumes.append(
                {
                    "type": "bind",
                    "source": str(source).replace("$", "$$"),
                    "target": str(target),
                    "read_only": True,
                    "bind": {"create_host_path": False},
                }
            )
        if self.git_enabled:
            service.setdefault("environment", {}).update(GIT_ENVIRONMENT)

    def register(self, service: str, actual: dict[str, Any], volume: str | None = None) -> None:
        assert self.root is not None
        state = read_state(self.root)
        if state is None or state["generation"] != self.generation:
            raise GitSSHError("runtime generation changed during preparation")
        record = {"id": actual["Id"], "service": service, "project": self.project}
        labels: dict[str, Any] = actual.get("Config", {}).get("Labels") or {}
        if (
            labels.get(GENERATION_LABEL) != self.generation
            or labels.get("com.docker.compose.project") != self.project
            or labels.get("com.docker.compose.service") != service
        ):
            raise GitSSHError("new resource ownership is unverified")
        self.resources[service] = record
        state["resources"] = self.resources
        if volume is not None and volume not in state["volumes"]:
            state["volumes"].append(volume)
        save_state(self.root, state)

    def register_volume(self, name: str, *, timeout: float = 5) -> None:
        assert self.root is not None
        state = read_state(self.root)
        actual = inspect_object(name, self.docker_path, missing="volume", timeout=timeout)
        if state is None or state["generation"] != self.generation:
            raise GitSSHError("runtime generation changed")
        if actual is None:
            return
        labels: dict[str, Any] = actual.get("Labels") or {}
        if labels.get(GENERATION_LABEL) != self.generation:
            raise GitSSHError("runtime volume ownership is unknown")
        if name not in state["volumes"]:
            state["volumes"].append(name)
            save_state(self.root, state)

    def discard_volume(self, name: str) -> None:
        assert self.root is not None
        state = read_state(self.root)
        if state is None or state["generation"] != self.generation or name not in state["volumes"]:
            return
        volume = inspect_object(name, self.docker_path, missing="volume")
        if volume is not None:
            labels: dict[str, Any] = volume.get("Labels") or {}
            if labels.get(GENERATION_LABEL) != self.generation:
                raise GitSSHError("runtime volume ownership changed")
            result = subprocess.run(
                [self.docker_path, "ps", "-aq", "--filter", f"volume={name}"],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                text=True,
                timeout=5,
                cwd="/",
                check=False,
            )
            if result.returncode or result.stdout.strip():
                raise GitSSHError("runtime volume consumed or inspection unavailable")
            remove_runtime_object(self.docker_path, "volume", name)
        state["volumes"].remove(name)
        save_state(self.root, state)

    def forget(self, service: str) -> None:
        assert self.root is not None
        state = read_state(self.root)
        if state and state["generation"] == self.generation:
            self.resources.pop(service, None)
            state["resources"] = self.resources
            save_state(self.root, state)

    def retain(self) -> None:
        if self.root is None:
            return
        deadline = time.monotonic() + 10
        if self.observer is None:
            if self.git_enabled:
                raise GitSSHError("dev observer is unavailable")
            with self.fd_guard:
                state = read_state(self.root)
                if state is None:
                    raise GitSSHError("runtime generation changed")
                actual = inspect_dev(state["container_name"], self.docker_path)
                if actual is None or actual[2] != self.generation:
                    raise GitSSHError("dev creation ownership is unverified")
                state = read_state(self.root)
                if state is None or state["generation"] != self.generation:
                    raise GitSSHError("runtime generation changed")
                if self.lock_fd != -1:
                    state["dev_id"] = actual[0]
                    save_state(self.root, state)
                elif state.get("dev_id") != actual[0]:
                    raise GitSSHError("dev creation ownership is unverified")
                self.release_creator_lock()
                self.detached = True
                return
        while not (self.root / ATTACHED).exists():
            if self.observer.poll() is not None or time.monotonic() >= deadline:
                raise GitSSHError("host observer could not attach to the new dev container")
            time.sleep(0.05)
        self.release_creator_lock()
        self.detached = True

    def close(self) -> None:
        if self.root is None or not self.owns_generation:
            return
        if self.observer is not None and self.observer.poll() is None:
            self.observer.terminate()
            try:
                self.observer.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.observer.kill()
                self.observer.wait(timeout=3)
        if self.agent is not None:
            stop_agent(self.agent)
        try:
            with creation_guard(self.root):
                if cleanup_owned(
                    self.root,
                    self.generation,
                    self.docker_path,
                    terminate_dev=True,
                    incident="runtime-close",
                ):
                    clear_state(self.root, self.generation)
        except (GitSSHError, OSError, subprocess.SubprocessError) as exc:
            warning(f"Runtime cleanup preserved resources: {exc}")


@contextlib.contextmanager
def git_runtime(config: AppConfig, container_name: str) -> Iterator[GitRuntime]:
    """Always serialize dev creation; Git delivery is optional within that owner."""
    from djinn_in_a_box.core.docker import COMPOSE_PROJECT

    git_enabled = bool(config.git.identities)
    ssh_enabled = git_enabled or bool(config.hostctl.hosts)
    if ssh_enabled and os.getuid() != CONTAINER_USER_UID:
        raise GitSSHError(
            f"Generated SSH delivery requires host numeric UID {CONTAINER_USER_UID}, "
            "matching the dev image"
        )
    root = runtime_root(create=True)
    fd = acquire_creation_lock(root)
    runtime = GitRuntime(
        root,
        uuid.uuid4().hex,
        git_enabled=git_enabled,
        ssh_enabled=ssh_enabled,
        docker_path=DOCKER_EXECUTABLE,
        project=COMPOSE_PROJECT,
        lock_fd=fd,
    )
    try:
        # Inspect before any stale resource mutation, including without Git identities.
        actual = inspect_dev(container_name, runtime.docker_path)
        previous = read_state(root)
        # A host or Docker restart leaves the recorded dev stopped and its observer gone;
        # reclaim exactly that generation like `djinn clean` would. A running or foreign dev
        # keeps the refusal, and a surviving observer refuses below.
        stale_dev = (
            actual is not None
            and not actual[1]
            and previous is not None
            and actual[2] == previous["generation"]
        )
        if actual is not None and not stale_dev:
            raise GitSSHError(
                "a dev container already owns the runtime; clean it from the host first"
            )
        if previous is not None:
            if process_token(previous["observer_pid"]) == previous["observer_token"]:
                raise GitSSHError(
                    "a dev container already owns the runtime; clean it from the host first"
                )
            if not cleanup_owned(
                root,
                previous["generation"],
                runtime.docker_path,
                terminate_dev=stale_dev,
                incident="start-reclaim",
            ):
                raise GitSSHError("previous runtime ownership is unknown")
            if previous.get("agent_pid", -1) > 0:
                stop_owned_process(previous["agent_pid"], previous["agent_token"])
            clear_state(root, previous["generation"])
        runtime.owns_generation = True
        for name in (READY, ATTACHED, LOADED):
            (root / name).unlink(missing_ok=True)
        for path in observer_exit_paths(root):
            path.unlink(missing_ok=True)
        blobs: frozenset[bytes] = frozenset()
        if git_enabled:
            private_directory(root / "private")
            private_directory(root / "export")
            (root / "export/auth.sock").unlink(missing_ok=True)
        if ssh_enabled:
            from djinn_in_a_box.core.hostctl import cached_trust, control_guard

            delivery = read_public_delivery(config.git)
            blobs = delivery.blobs
            with control_guard():
                write_public_delivery(
                    root / "public", with_tailnet(delivery, config.hostctl, cached_trust())
                )
        state: dict[str, Any] = {
            "generation": runtime.generation,
            "project": runtime.project,
            "container_name": container_name,
            "creator_pid": os.getpid(),
            "creator_token": process_token(os.getpid()),
            "observer_pid": -1,
            "observer_token": "",
            "agent_pid": -1,
            "agent_token": "",
            "keys": [blob.hex() for blob in sorted(blobs)],
            "git_enabled": git_enabled,
            "hostctl_hosts": {
                name: host.model_dump() for name, host in config.hostctl.hosts.items()
            },
            "docker_path": runtime.docker_path,
            "resources": {},
            "volumes": [],
        }

        def observe_start(agent: subprocess.Popen[bytes] | None = None) -> None:
            runtime.agent = agent
            if agent is not None:
                state.update(agent_pid=agent.pid, agent_token=process_token(agent.pid))
            save_state(root, state)
            with (root / OBSERVER_LOG).open("ab") as log:
                runtime.observer = subprocess.Popen(
                    [
                        sys.executable,
                        "-I",
                        "-m",
                        "djinn_in_a_box.core.host_runtime",
                        str(root),
                        str(fd),
                        runtime.docker_path,
                        str(post_mortem.records_root(create=False)),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=log,
                    start_new_session=True,
                    pass_fds=(fd,),
                    cwd="/",
                )

        if git_enabled:
            runtime.agent = start_agent(
                config.git, root / "private/agent.sock", blobs, observe_start
            )
        else:
            try:
                observe_start()
            except OSError as exc:
                warning(f"Desktop observer failed: {exc}; desktop endpoints will be omitted")
        (root / LOADED).touch(mode=0o600)
        deadline = time.monotonic() + 5
        while runtime.observer is not None and not (root / READY).exists():
            if runtime.observer.poll() is not None or time.monotonic() >= deadline:
                if git_enabled:
                    raise GitSSHError(
                        "Git agent protocol filter failed to start; see host observer.log"
                    )
                warning("Desktop observer failed; desktop endpoints will be omitted")
                runtime.observer.terminate()
                runtime.observer.wait(timeout=5)
                runtime.observer = None
                break
            time.sleep(0.02)
        # Both creator and observer keep this flock during preparation. Attachment
        # releases the creator copy via begin_creation/retain while dev runs.
        yield runtime
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if isinstance(exc, GitSSHError):
            raise
        raise GitSSHError(f"Host runtime preparation failed: {exc}") from exc
    finally:
        runtime.creation_done.set()
        if runtime.handoff is not None:
            runtime.handoff.join(timeout=1)
        runtime.release_creator_lock()
        if runtime.owns_generation and not runtime.detached:
            runtime.close()


class _ObserverExitError(Exception):
    """A deliberate terminal exit of the Git observer (SPEC exit table), carrying its cause."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


_OBSERVER_RETRY = (GitSSHError, OSError, ValueError, subprocess.SubprocessError)
FILTER_REBINDS = 5
FILTER_REBIND_WINDOW_SECONDS = 300
OBSERVER_NOTE_SECONDS = 60
OBSERVER_DETAIL_CHARS = 512
FILTER_REBIND_BACKOFF_SECONDS = 5
FILTER_REBIND_BACKOFF_CAP_SECONDS = 60
OBSERVER_CLOSE_SECONDS = 30
OBSERVER_SIGNALLED_CLOSE_SECONDS = 2
HOSTCTL_CLOSE_NOTE_SECONDS = 300


def _utc() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def observer_exit_paths(root: Path) -> tuple[Path, Path]:
    """The dev-visible cause file and its atomic-write temporary, derived from the target."""
    target = root / "export/observer-exit"
    return target, target.with_name(target.name + ".tmp")


def _serve_filter(
    root: Path, allowed: frozenset[bytes], clients: threading.BoundedSemaphore | None = None
) -> tuple[AgentFilter, threading.Thread]:
    server = AgentFilter(root / "export/auth.sock", root / "private/agent.sock", allowed, clients)
    worker = threading.Thread(target=server.serve, daemon=True)
    try:
        worker.start()
    except BaseException:
        server.listener.close()
        server.retire_path()
        raise
    return server, worker


def _say(message: str) -> None:
    """Diagnostics are best effort: a full disk under observer.log must not end the observer."""
    with contextlib.suppress(Exception):
        print(message, file=sys.stderr, flush=True)


def _warn(message: str) -> None:
    with contextlib.suppress(Exception):
        warning(message)


def _terminal_line(code: str, error: str | None, rebinds: list[str]) -> None:
    """The cause survives in observer.log whatever the other channels do (flushed, bounded)."""
    line = f"{_utc()} observer-exit: {code}: {OBSERVER_EXIT_CAUSES[code]}"
    if error:
        line += f"; error: {' '.join(error.split())[:200]}"
    if rebinds:
        line += "; filter rebinds: " + ", ".join(rebinds[-FILTER_REBINDS:])
    _say(line)


def _publish_observer_exit(
    root: Path, generation: str, code: str, error: str | None, rebinds: list[str]
) -> bool:
    """Under the guard: the cause into state.json, then the dev-visible file; best effort.

    Returns whether the state still belongs to this generation.
    """
    fresh = read_state(root)
    if fresh is None or fresh["generation"] != generation:
        return False
    when = _utc()
    fixed = OBSERVER_EXIT_CAUSES[code]
    detail = fixed
    if error:
        detail = f"{fixed}: {error}"[:OBSERVER_DETAIL_CHARS]  # the fixed text always fits whole
    fresh["observer_exit"] = {
        "code": code,
        "detail": detail,
        "time": when,
        "rebinds": rebinds[-FILTER_REBINDS:],
    }
    try:
        save_state(root, fresh)
    except _OBSERVER_RETRY as exc:
        _say(f"{_utc()} observer-exit: state cause not written: {exc}")
    if code == "dev-replaced" or not (root / "export").is_dir():
        return True  # no dev-visible file: replaced dev, or a runtime without Git export
    target, temporary = observer_exit_paths(root)
    try:
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "w") as stream:
            os.fchmod(descriptor, 0o600)
            stream.write(
                f"{when}\n{OBSERVER_EXIT_CAUSES[code]}\n"
                "Recover from the host: djinn clean, then djinn start.\n"
            )
        temporary.replace(target)
    except OSError as exc:
        _say(f"{_utc()} observer-exit: cause file not written: {exc}")
    return True


def observe(root: Path, lock_fd: int, docker_path: str, records_root: Path) -> None:
    from djinn_in_a_box.core.hostctl import HostctlError, control_guard

    retry = (*_OBSERVER_RETRY, HostctlError)
    if not Path(docker_path).is_absolute():
        raise GitSSHError("observer requires a pinned absolute Docker executable")
    state = read_state(root)
    assert state is not None
    generation = state["generation"]
    state.update(observer_pid=os.getpid(), observer_token=process_token(os.getpid()))
    save_state(root, state)
    allowed = frozenset(bytes.fromhex(key) for key in state["keys"])
    server = None
    worker = None
    if state["git_enabled"]:
        server, worker = _serve_filter(root, allowed)
    stop = threading.Event()

    signalled_at: float | None = None  # a stop signal: the caller cleans up and kills us soon

    def stopping(_signum: int, _frame: FrameType | None) -> None:
        nonlocal signalled_at
        if signalled_at is None:
            signalled_at = time.monotonic()
        stop.set()

    signal.signal(signal.SIGTERM, stopping)
    signal.signal(signal.SIGINT, stopping)
    (root / READY).touch(mode=0o600)
    deadline = time.monotonic() + 120
    loading = True
    dev_id = None
    running = True
    # service -> the dev state last applied; None while a step's outcome is unclear.
    settled: dict[str, bool | None] = {}
    pending: list[str] = []  # rebind times not yet published to state.json
    rebind_times: list[str] = []
    rebind_marks: list[float] = []
    rebind_failures = 0  # consecutive failed attempts; spaces the next one (backoff)
    rebind_after = 0.0
    exit_code: str | None = None
    failure: str | None = None
    seen_id: str | None = None
    noted = ("", 0.0)

    def note(reason: str) -> None:
        nonlocal noted
        now = time.monotonic()
        if reason != noted[0] or now - noted[1] >= OBSERVER_NOTE_SECONDS:
            noted = (reason, now)
            _say(f"{_utc()} observer: {reason}; retrying")

    try:
        while not stop.wait(0.25):
            if loading:
                if not (root / LOADED).exists():
                    if (
                        time.monotonic() >= deadline
                        or process_token(state["creator_pid"]) != state["creator_token"]
                    ):
                        break
                    continue
                loading = False
                deadline = time.monotonic() + STARTUP_SECONDS
            if dev_id is None:
                # Startup bounds run before any inspection, so unknown ones cannot extend them.
                if (
                    time.monotonic() >= deadline
                    or process_token(state["creator_pid"]) != state["creator_token"]
                ):
                    break
                try:
                    actual = inspect_dev(state["container_name"], docker_path)
                    if actual and actual[2] == generation and actual[1]:
                        # One step, retried as a whole; the creator's lock copy is released last.
                        with control_guard(timeout=0):
                            fresh = read_state(root)
                            if fresh is None or fresh["generation"] != generation:
                                break
                            fresh["dev_id"] = actual[0]
                            save_state(root, fresh)
                            (root / ATTACHED).touch(mode=0o600)
                            os.close(lock_fd)
                            lock_fd = -1
                            dev_id = seen_id = actual[0]
                except retry as exc:
                    note(f"{type(exc).__name__}: {exc}")
            else:
                if server is not None and worker is not None:
                    try:
                        keys = agent_keys(root / "private/agent.sock")
                    except (GitSSHError, OSError, EOFError) as exc:
                        # Only a confirmed gone agent ends the observer; a failed read is unknown.
                        if process_alive(state["agent_pid"], state["agent_token"]) is False:
                            exit_code = "agent-exited"
                            break
                        note(f"agent read failed: {type(exc).__name__}: {exc}")
                    else:
                        if keys != allowed:
                            exit_code = "key-set-changed"
                            break
                try:
                    # Lock-free check: a stable dev takes no lock; changes are confirmed below.
                    actual = inspect_dev(state["container_name"], docker_path)
                    if actual is not None:
                        seen_id = actual[0]  # kept even when the state read below fails
                    fresh = read_state(root)
                except _OBSERVER_RETRY as exc:
                    note(f"{type(exc).__name__}: {exc}")
                    continue  # Unknown state never authorizes cleanup.
                if (
                    fresh is not None
                    and fresh["generation"] == generation
                    and actual is not None
                    and actual[0] == dev_id
                    and actual[2] == generation
                    and actual[1] == running
                    and all(settled.get(s, running) == running for s in fresh["resources"])
                    and not (
                        server is not None
                        and worker is not None
                        and not worker.is_alive()
                        and time.monotonic() >= rebind_after
                    )
                    and not pending
                ):
                    continue
                try:
                    with creation_guard(root, timeout=0):
                        fresh = read_state(root)
                        actual = inspect_dev(state["container_name"], docker_path)
                        if fresh is None or fresh["generation"] != generation:
                            break
                        if actual is None:
                            break
                        seen_id = actual[0]
                        if actual[0] != dev_id or actual[2] != generation:
                            exit_code = "dev-replaced"
                            break
                        target = actual[1]
                        if target != running or any(
                            settled.get(s, running) != target for s in fresh["resources"]
                        ):
                            for service, record in fresh["resources"].items():
                                if settled.get(service, running) == target:
                                    continue
                                settled[service] = None
                                if service == "agent-docker":
                                    from djinn_in_a_box.core.docker import resume_agent_docker

                                    if target:
                                        try:
                                            resume_agent_docker(root, fresh, docker_path)
                                        except (
                                            OSError,
                                            ValueError,
                                            RuntimeError,
                                            subprocess.SubprocessError,
                                        ) as exc:
                                            try:
                                                dev = None
                                                with contextlib.suppress(Exception):
                                                    inspected = inspect_object(
                                                        dev_id, docker_path, missing="container"
                                                    )
                                                    if (
                                                        inspected is not None
                                                        and inspected.get("Id") == dev_id
                                                    ):
                                                        dev = inspected
                                                if (
                                                    dev is None
                                                    or dev.get("State", {}).get("Running")
                                                    is not False
                                                ):
                                                    _teardown_container(
                                                        docker_path,
                                                        dev,
                                                        "stop",
                                                        "-t",
                                                        "3",
                                                        dev_id,
                                                        root=records_root,
                                                    )
                                            finally:
                                                # Fail closed also when the defensive stop fails.
                                                raise _ObserverExitError(
                                                    "companion-resume-failed"
                                                ) from exc
                                    else:
                                        resource = inspect_owned_resource(
                                            record, generation, docker_path
                                        )
                                        if (
                                            resource
                                            and resource.get("State", {}).get("Running") is True
                                        ):
                                            _teardown_container(
                                                docker_path,
                                                resource,
                                                "stop",
                                                "-t",
                                                str(agent_docker.STOP_GRACE_SECONDS),
                                                record["id"],
                                                timeout=agent_docker.STOP_TIMEOUT_SECONDS,
                                                root=records_root,
                                            )
                                    settled[service] = target
                                    continue
                                if service.endswith("-helper"):
                                    resource = inspect_owned_resource(
                                        record, generation, docker_path
                                    )
                                    if resource is not None:
                                        if target:
                                            run_runtime_command(docker_path, "start", record["id"])
                                        elif resource.get("State", {}).get("Running") is True:
                                            _teardown_container(
                                                docker_path,
                                                resource,
                                                "stop",
                                                record["id"],
                                                root=records_root,
                                            )
                                settled[service] = target
                            if not target and server is not None:
                                # Git shutdown completes before the stop is committed; a failure
                                # keeps target != running, so the next tick repeats it.
                                server.stop.set()
                                server.retire_path()
                                stop_owned_process(state["agent_pid"], state["agent_token"])
                                server = None
                            running = target
                            if not running and not fresh["resources"]:
                                break  # Preserve Git-only release-on-stop semantics.
                        now = time.monotonic()
                        if (
                            server is not None
                            and worker is not None
                            and not worker.is_alive()
                            and now >= rebind_after
                        ):
                            rebind_marks[:] = [
                                mark
                                for mark in rebind_marks
                                if now - mark < FILTER_REBIND_WINDOW_SECONDS
                            ]
                            if len(rebind_marks) >= FILTER_REBINDS:
                                exit_code = "filter-failed"
                                break
                            # One attempt block: the time is taken when the allowance is
                            # consumed, before any fallible step, and every outcome has a
                            # line, a place in the history and a place in the pending merge.
                            rebind_marks.append(now)
                            when = _utc()
                            pending.append(when)
                            rebind_times = [*rebind_times, when][-FILTER_REBINDS:]
                            try:
                                server.stop.set()
                                # The generation was re-checked under the guard: the path is
                                # this runtime's, whoever bound it last (a failed attempt may
                                # have left its own socket behind).
                                (root / "export/auth.sock").unlink(missing_ok=True)
                                server, worker = _serve_filter(root, allowed, server.clients)
                            except (OSError, RuntimeError) as exc:
                                _say(
                                    f"{when} observer: Git agent filter rebind failed: "
                                    f"{type(exc).__name__}: {exc}"
                                )
                                rebind_failures += 1
                                rebind_after = now + min(
                                    FILTER_REBIND_BACKOFF_SECONDS * 2 ** (rebind_failures - 1),
                                    FILTER_REBIND_BACKOFF_CAP_SECONDS,
                                )
                            else:
                                rebind_failures, rebind_after = 0, 0.0
                                _say(f"{when} observer: Git agent filter rebound")
                        if pending:  # also after Git shutdown, while the observer lives on
                            latest = read_state(root)
                            if latest is None or latest["generation"] != generation:
                                break
                            latest["filter_rebinds"] = [
                                *latest.get("filter_rebinds", []),
                                *pending,
                            ][-FILTER_REBINDS:]
                            save_state(root, latest)
                            pending.clear()
                except _ObserverExitError as exc:
                    exit_code = exc.code
                    if exc.__cause__ is not None:  # the chained reason, e.g. the resume failure
                        failure = f"{type(exc.__cause__).__name__}: {exc.__cause__}"
                    break
                except retry as exc:
                    note(f"{type(exc).__name__}: {exc}")
    except Exception as exc:
        exit_code = "observer-error"
        failure = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        if exit_code is not None:
            with contextlib.suppress(Exception):
                _terminal_line(exit_code, failure, rebind_times)
        if server is not None:
            server.stop.set()
        if worker is not None:
            worker.join(timeout=1)
        if state["agent_pid"] > 0:
            stop_owned_process(state["agent_pid"], state["agent_token"])
        if lock_fd != -1:
            os.close(lock_fd)
        if exit_code is not None:
            with contextlib.suppress(Exception):
                post_mortem.record(
                    "observer-exit",
                    docker_path=docker_path,
                    candidates=[],
                    observed={"state": exit_code, "expected_id": dev_id, "actual_id": seen_id},
                    runtime_generation=generation,
                    root=records_root,
                    detail={"rebinds": rebind_times, **({"error": failure} if failure else {})},
                )
        closing = time.monotonic()
        guard = contextlib.ExitStack()
        guarded = False
        while not guarded:
            # A signal at any time caps the wait at its time plus two seconds.
            limit = closing + OBSERVER_CLOSE_SECONDS
            if signalled_at is not None:
                limit = min(limit, signalled_at + OBSERVER_SIGNALLED_CLOSE_SECONDS)
            try:
                guard.enter_context(creation_guard(root, timeout=0))
                guarded = True
            except retry as exc:
                if time.monotonic() >= limit:
                    _warn(f"Observer cleanup preserved resources: {exc}")
                    break
                time.sleep(0.25)
        if guarded:
            with guard:
                try:
                    try:
                        if (
                            exit_code is not None
                            and _publish_observer_exit(
                                root, generation, exit_code, failure, rebind_times
                            )
                            and server is not None
                        ):
                            server.retire_path()
                    except Exception as exc:  # a diagnostic must never skip the cleanup
                        _say(f"{_utc()} observer-exit: not published: {exc}")
                    if cleanup_owned(
                        root,
                        generation,
                        docker_path,
                        incident="observer-cleanup",
                        records_root=records_root,
                    ):
                        clear_state(root, generation)
                    else:
                        # A stopped Git-only dev keeps no runtime resources.
                        fresh = read_state(root)
                        final = inspect_dev(state["container_name"], docker_path)
                        if (
                            fresh
                            and fresh["generation"] == generation
                            and not fresh["resources"]
                            and (
                                final is None
                                or (final[0] == dev_id and final[2] == generation and not final[1])
                            )
                        ):
                            clear_state(root, generation)
                except retry as exc:
                    _warn(f"Observer cleanup preserved resources: {exc}")


def start_hostctl_observer(helper_id: str, generation: str, docker_path: str) -> None:
    """The same detached observer entry point also serves standalone windows."""
    from djinn_in_a_box.core.hostctl import state_root

    with (state_root() / "observer.log").open("ab") as log:
        subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-m",
                "djinn_in_a_box.core.host_runtime",
                "--hostctl",
                helper_id,
                generation,
                docker_path,
                str(post_mortem.records_root(create=False)),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log,
            start_new_session=True,
            cwd="/",
        )


def observe_hostctl(
    helper_id: str,
    generation: str,
    docker_path: str,
    records_root: Path | None = None,
) -> None:
    """Enroll and report; every exit verifies closure of this ID and generation."""
    from djinn_in_a_box.core import hostctl

    if not Path(docker_path).is_absolute():
        raise GitSSHError("observer requires a pinned absolute Docker executable")
    hostctl.DOCKER_EXECUTABLE = docker_path
    hostctl.HELPER_NAME = helper_id
    enrollment = None
    dev_id = None
    admitted = False
    agent_evidence = None
    trust = None
    skipped = 0
    pending: list[tuple[str, dict[str, Any]]] = []
    external_teardown = False
    teardown = None
    cancel_requested = False

    def log(message: str) -> None:
        with contextlib.suppress(BaseException):
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            warning(f"{stamp} {message}")

    def ignore_signals() -> None:
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(signum, signal.SIG_IGN)

    def cancelled(_signum: int, _frame: FrameType | None) -> None:
        nonlocal cancel_requested
        ignore_signals()
        cancel_requested = True

    def publish_pending(*, until: float | None = None) -> None:
        while pending:
            wait = 0.5 if until is None else min(0.5, until - time.monotonic())
            if wait <= 0:
                break
            event, fields = pending[0]
            try:
                if hostctl.journal(event, wait=wait, **fields) is False:
                    break
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
                break
            pending.pop(0)

    def close_helper() -> None:
        ignore_signals()
        # Closure children inherit SIG_IGN. Inspect/stop commands all have timeouts
        # (subprocess.run kills on expiry), so they never depend on terminate().
        deadline = time.monotonic() + 2
        attempt = 0
        first = ""
        failed_reason = ""
        noted = (float("-inf"), 0)  # last queued failure row: monotonic time, attempt
        delay = 0.5
        logged = float("-inf")

        def note_failure(*, final: bool = False) -> None:
            # Coalesce repeated failures, whatever their reasons: one row per note interval plus
            # the final count on closure; an unpublished row is refreshed in place (bounded queue).
            nonlocal noted
            row: tuple[str, dict[str, Any]] = (
                "relay-close-failed",
                {
                    "generation": generation,
                    "helper_id": helper_id,
                    "attempt": attempt,
                    "reason": failed_reason,
                    "first": first,
                },
            )
            queued = [index for index, item in enumerate(pending) if item[0] == row[0]]
            if queued:
                pending[queued[0]] = row
                noted = (noted[0], attempt)
            elif final or time.monotonic() - noted[0] >= HOSTCTL_CLOSE_NOTE_SECONDS:
                pending.append(row)
                noted = (time.monotonic(), attempt)

        with hostctl.teardown_markers(root=records_root):
            while True:
                guarded = False
                verified: tuple[str, float] | None = None
                reason = "inspection-unknown"
                try:
                    with contextlib.ExitStack() as stack:
                        try:
                            stack.enter_context(hostctl.control_guard(timeout=0))
                            guarded = True
                        except Exception:  # any guard failure: fall back after the bound
                            remaining = deadline - time.monotonic()
                            if remaining > 0:
                                time.sleep(min(0.1, remaining))
                                continue
                        fresh = hostctl.inspect_helper()
                        if (
                            fresh is not None
                            and fresh["Id"] == helper_id
                            and hostctl.generation(fresh) == generation
                            and fresh["State"]["Running"]
                        ):
                            reason = "stop-unverified"
                            started_at = str(fresh["State"].get("StartedAt", ""))
                            try:
                                fresh = hostctl.stop_and_verify(helper_id, generation, strict=True)
                                verified = (
                                    "relay-closed" if guarded else "relay-closed-unlocked",
                                    time.monotonic(),
                                )
                            finally:
                                if guarded and started_at:
                                    with contextlib.suppress(Exception):
                                        hostctl._helper_marker(  # pyright: ignore[reportPrivateUsage]
                                            helper_id,
                                            started_at,
                                        )
                        else:
                            verified = ("relay-closed", time.monotonic())
                        if (
                            guarded
                            and fresh is not None
                            and fresh["Id"] == helper_id
                            and hostctl.generation(fresh) == generation
                        ):
                            # Reconciliation shares the post-stop publication budget.
                            try:
                                hostctl.reconcile(fresh, wait=0.5)
                            except BaseException:
                                log("Hostctl expiry reconciliation failed after verified closure")
                except BaseException as exc:
                    if verified is None:
                        if not isinstance(exc, Exception):
                            raise
                        attempt += 1
                        first = first or _utc()
                        failed_reason = reason
                        note_failure()
                    else:
                        log("Hostctl cleanup failed after verified closure")
                if verified is not None:
                    event, verified_at = verified
                    until = verified_at + 60
                    if attempt > noted[1]:
                        note_failure(final=True)
                    pending.append((event, {"generation": generation, "helper_id": helper_id}))
                    break
                publish_pending()
                if time.monotonic() - logged >= 60:
                    log("Hostctl closure pending; retrying the pinned helper stop")
                    logged = time.monotonic()
                time.sleep(delay)
                delay = min(delay * 2, 5)
            while pending:
                publish_pending(until=until)
                if not pending:
                    break
                remaining = until - time.monotonic()
                if remaining <= 0:
                    log("Hostctl helper closed; closure journal publication timed out")
                    break
                time.sleep(min(delay, remaining))
                delay = min(delay * 2, 5)

    try:
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(signum, cancelled)
            if cancel_requested:
                break
        root = hostctl.state_root()
        opening = json.loads((root / "opening.json").read_text())
        dev_id = opening.get("dev_id")
        while True:
            if cancel_requested:
                return
            helper = hostctl.inspect_helper()
            if (
                helper is None
                or helper["Id"] != helper_id
                or hostctl.generation(helper) != generation
            ):
                return
            if not helper["State"]["Running"]:
                return
            observation = {
                "generation": generation,
                "observer_pid": os.getpid(),
                "observer_token": process_token(os.getpid()),
                "time": time.time(),
            }
            node: dict[str, Any] = {}
            try:
                node = hostctl.node_status(helper)
                observation["node_state"] = node["BackendState"]
                if enrollment is None:
                    enrollment = subprocess.Popen(
                        [
                            docker_path,
                            "exec",
                            helper_id,
                            "/usr/local/bin/tailscale",
                            "--socket=" + hostctl.TAILSCALE_SOCKET,
                            "up",
                            "--reset",
                            "--hostname=" + hostctl.machine_name(),
                            "--accept-dns=false",
                            "--accept-routes=false",
                            "--ssh=false",
                            "--timeout=30s",
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        cwd="/",
                    )
                if enrollment.poll() is not None:
                    observation["enrollment_exit"] = enrollment.returncode
                opening = json.loads((root / "opening.json").read_text())
                pending_creator = opening.get("creator")
                if (
                    (not admitted or pending_creator)
                    and enrollment.poll() == 0
                    and node["BackendState"] == "Running"
                ):
                    if trust is None:
                        trust = hostctl.prepare_trust(generation, node)
                    checked = hostctl.admission_assessment(trust)
                    if checked is None:
                        time.sleep(0.1)
                        if cancel_requested:
                            return
                        continue
                    with hostctl.control_guard():
                        fresh = hostctl.inspect_helper()
                        if (
                            fresh is None
                            or fresh["Id"] != helper_id
                            or hostctl.generation(fresh) != generation
                            or not fresh["State"]["Running"]
                        ):
                            return
                        hostctl.commit_assessment(checked)
                        if not admitted:
                            hostctl.admit_locked(fresh, trust, sealing=checked["sealing"])
                        if checked["creator"]:
                            hostctl.resume_locked(fresh)
                        dev_id = checked["dev_id"]
                        agent_evidence = checked.get("agent")
                        admitted = True
                    observation["relay"] = "open"
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                observation["error"] = str(exc)
                if (
                    enrollment is not None
                    and enrollment.poll() == 0
                    and node.get("BackendState") == "Running"
                ):
                    pending.append(
                        (
                            "relay-refused",
                            {
                                "generation": generation,
                                "reason": str(exc),
                            },
                        )
                    )
                    return
            actual = inspect_dev("djinn", docker_path)
            # A no-dev window admits a new dev only through the guarded creator.
            if actual and actual[1] and dev_id is None:
                raise GitSSHError("unassessed dev appeared during open window")
            if dev_id is not None and (actual is None or not actual[1] or actual[0] != dev_id):
                pending.append(("external-dev-teardown", {"generation": generation}))
                teardown = actual
                external_teardown = True
                return
            if admitted and not opening.get("creator"):
                hostctl.verify_agent(dev_id, agent_evidence)
            temporary = root / f"observation-{generation}.tmp"
            temporary.write_text(json.dumps(observation))
            temporary.chmod(0o600)
            try:
                with hostctl.control_guard(timeout=0):
                    fresh = hostctl.inspect_helper()
                    if (
                        fresh is None
                        or fresh["Id"] != helper_id
                        or hostctl.generation(fresh) != generation
                        or not fresh["State"]["Running"]
                    ):
                        temporary.unlink(missing_ok=True)
                        return
                    temporary.replace(root / "observation.json")
                skipped = 0
            except hostctl.HostctlBusy:
                temporary.unlink(missing_ok=True)
                skipped += 1
                if skipped == 3:
                    pending.append(("observation-skipped", {"generation": generation}))
            publish_pending()
            time.sleep(0.5)
            if cancel_requested:
                return
    except BaseException as exc:
        log(f"Hostctl observation gap: {exc}")
        if not isinstance(
            exc,
            (KeyboardInterrupt, ValueError, OSError, RuntimeError, subprocess.SubprocessError),
        ):
            raise
    finally:
        close_helper()
        if external_teardown:
            with contextlib.suppress(Exception):
                post_mortem.record(
                    "hostctl-teardown",
                    docker_path=docker_path,
                    candidates=[post_mortem.Candidate(dev_id, True, dev_id)] if dev_id else [],
                    observed={
                        "state": (
                            "absent"
                            if teardown is None
                            else "replaced"
                            if teardown[0] != dev_id
                            else "stopped"
                        ),
                        "expected_id": dev_id,
                        "actual_id": teardown[0] if teardown else None,
                    },
                    hostctl_generation=generation,
                    root=records_root,
                )
        if enrollment is not None and enrollment.poll() is None:
            enrollment.terminate()
            try:
                enrollment.wait(timeout=3)
            except subprocess.TimeoutExpired:
                enrollment.kill()
                enrollment.wait(timeout=3)


if __name__ == "__main__":
    if sys.argv[1] == "--hostctl":
        observe_hostctl(sys.argv[2], sys.argv[3], sys.argv[4], Path(sys.argv[5]))
    else:
        observe(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3], Path(sys.argv[4]))
