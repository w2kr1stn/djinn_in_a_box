"""Pytest configuration and fixtures for Djinn in a Box tests."""

import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# Rich reads color-forcing variables from the live process environment at
# print time; an inherited FORCE_COLOR injects ANSI codes mid-string and
# breaks substring assertions. Scrub before any CLI module is imported so
# the suite behaves identically regardless of the caller's shell.
os.environ.pop("FORCE_COLOR", None)

from djinn_in_a_box.config.models import AppConfig, ResourceLimits, ShellConfig
from djinn_in_a_box.core.paths import get_project_root

_MUTATING_DOCKER_VERBS = frozenset(
    {
        "attach",
        "build",
        "bake",
        "commit",
        "connect",
        "create",
        "disconnect",
        "down",
        "exec",
        "kill",
        "load",
        "pause",
        "prune",
        "pull",
        "push",
        "rename",
        "restart",
        "rm",
        "rmi",
        "run",
        "start",
        "stop",
        "tag",
        "unpause",
        "up",
        "update",
    }
)


@pytest.fixture(autouse=True)
def _pin_console_width(monkeypatch):
    """CLI assertions must not depend on COLUMNS, terminal width or tmp path length."""
    from djinn_in_a_box.core.console import console, err_console

    monkeypatch.setattr(console, "width", 1000)
    monkeypatch.setattr(err_console, "width", 1000)


@pytest.fixture(autouse=True)
def _forbid_real_docker(request, monkeypatch):
    """Unit tests never change the host daemon; opt-in live modules are exempt."""
    if request.module.__name__.endswith("_live_docker"):
        return
    from djinn_in_a_box.core.docker_cli import DOCKER_EXECUTABLE

    original = subprocess.Popen.__init__

    def guarded(self, args, *rest, **kwargs):
        argv = [str(arg) for arg in args] if isinstance(args, list | tuple) else [str(args)]
        if (
            argv[0] in {DOCKER_EXECUTABLE, "docker"}
            and "--help" not in argv
            and _MUTATING_DOCKER_VERBS.intersection(argv[1:])
        ):
            raise AssertionError(f"unit test would change the real Docker host: {argv!r}")
        original(self, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded)


@pytest.fixture
def quiet_doctor(monkeypatch):
    """Doctor rows run without the Docker CLI: probes are stubbed and any CLI call fails (#194)."""
    from djinn_in_a_box.commands import doctor
    from djinn_in_a_box.core import docker, git_diagnostics
    from djinn_in_a_box.core.docker_cli import DOCKER_EXECUTABLE

    for name in (
        "_docker_installed",
        "docker_daemon_ok",
        "_docker_socket_ok",
        "compose_v2_ok",
        "buildx_ok",
        "_image_built",
        "network_exists",
    ):
        monkeypatch.setattr(doctor, name, lambda *a: True)
    monkeypatch.setattr(doctor, "agent_docker_checks", lambda **kw: [])
    monkeypatch.setattr(doctor, "hostctl_checks", lambda *a, **kw: [])
    monkeypatch.setattr(git_diagnostics, "git_diagnostics", lambda c: [])
    monkeypatch.setattr(
        docker,
        "inspect_running_desktop",
        lambda: MagicMock(channels=(), raw_sources=(), raw_verified=True),
    )
    # The OpenCode runtime row inspects and execs into a running `djinn` container; its own tests
    # fake Docker. Here the result must not depend on whether such a container exists.
    monkeypatch.setattr(
        doctor,
        "_opencode_runtime_check",
        lambda config, *, daemon: doctor.Check(
            "OpenCode runtime", doctor.Status.WARN, "check unavailable"
        ),
    )
    original = subprocess.Popen.__init__

    def refuse_docker(self, args, *rest, **kwargs):
        argv = [str(arg) for arg in args] if isinstance(args, list | tuple) else [str(args)]
        if argv[0] in {DOCKER_EXECUTABLE, "docker"}:
            raise AssertionError(f"doctor test reached the real Docker CLI: {argv!r}")
        original(self, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", refuse_docker)


def _proc_stat(pid: int) -> list[str] | None:
    """Fields after the command name in /proc/<pid>/stat: state, ppid, pgrp, ..."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None


def _descends_from_test(pid: int) -> bool:
    me = os.getpid()
    for _ in range(4096):
        fields = _proc_stat(pid)
        if fields is None:
            return False
        pid = int(fields[1])
        if pid == me:
            return True
        if pid <= 1:
            return False
    return False


def _group_exists(pgid: int) -> bool:
    for entry in Path("/proc").iterdir():
        fields = _proc_stat(int(entry.name)) if entry.name.isdigit() else None
        if fields is not None and int(fields[2]) == pgid:
            return True
    return False


@pytest.fixture(autouse=True)
def _forbid_foreign_signals(request, monkeypatch):
    """Unit tests signal only processes they started; opt-in live modules are exempt.

    The dev container's PID 1 runs as the same user as the suite, so a stray
    ``kill``/``killpg`` (a fake PID that happens to exist, group 0/1, -1) can end
    another session or the whole container. A target must descend from the test
    process; a group whose leader is gone must have been spawned by this test.
    A target that does not exist gets ``ProcessLookupError`` and no signal at all.
    """
    if request.module.__name__.endswith("_live_docker"):
        return
    spawned: set[int] = set()
    original_init = subprocess.Popen.__init__

    def recording(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        spawned.add(self.pid)

    monkeypatch.setattr(subprocess.Popen, "__init__", recording)
    real_kill, real_killpg = os.kill, os.killpg

    def refuse(call: str):
        raise AssertionError(f"unit test would signal a foreign process: {call}")

    def missing():
        raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH))

    def check_group(pgid: int, call: str) -> None:
        if pgid <= 1 or pgid == os.getpgrp():
            refuse(call)
        if _proc_stat(pgid) is not None:
            if not _descends_from_test(pgid):
                refuse(call)
        elif pgid not in spawned:
            if _group_exists(pgid):
                refuse(call)
            missing()

    def guarded_killpg(pgid, sig):
        check_group(pgid, f"killpg({pgid}, {sig})")
        real_killpg(pgid, sig)

    def guarded_kill(pid, sig):
        call = f"kill({pid}, {sig})"
        if pid < -1:
            check_group(-pid, call)
        elif pid in (-1, 0, 1) or pid == os.getpid():
            refuse(call)
        elif _proc_stat(pid) is None:
            missing()
        elif not _descends_from_test(pid):
            refuse(call)
        real_kill(pid, sig)

    monkeypatch.setattr(os, "kill", guarded_kill)
    monkeypatch.setattr(os, "killpg", guarded_killpg)


@pytest.fixture(autouse=True)
def _isolate_host_workflow_trust(monkeypatch, tmp_path):
    from djinn_in_a_box.core import config_workflow

    monkeypatch.setattr(
        config_workflow,
        "HOST_WORKFLOW_TRUST_FILE",
        tmp_path / "trust-home" / "host-workflow-trust.json",
    )


@pytest.fixture(autouse=True)
def _isolate_agent_versions(monkeypatch, tmp_path):
    from djinn_in_a_box.core import paths

    monkeypatch.setattr(paths, "AGENT_VERSIONS_FILE", tmp_path / "host-config/agent-versions.toml")


@pytest.fixture
def default_child_signals():
    """Pass as preexec_fn for children whose signal handling assumes a normal launch."""

    def reset():
        for signum in (
            signal.SIGHUP,
            signal.SIGINT,
            signal.SIGQUIT,
            signal.SIGTERM,
            signal.SIGPIPE,
        ):
            signal.signal(signum, signal.SIG_DFL)

    return reset


@pytest.fixture(autouse=True)
def _restore_signal_dispositions():
    """In-process observer runs ignore termination signals; later children would inherit it."""
    signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    saved = {signum: signal.getsignal(signum) for signum in signals}
    yield
    for signum, handler in saved.items():
        signal.signal(signum, handler)


@pytest.fixture(autouse=True)
def _isolate_hostctl_state(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "hostctl-state-home"))


@pytest.fixture(autouse=True)
def _isolate_legacy_compose_subprocess_tests(request, monkeypatch, tmp_path):
    """Legacy Compose tests mock Docker. Dedicated Git tests exercise the real lifecycle."""
    dedicated = {
        "test_git_runtime",
        "test_desktop",
        "test_desktop_runtime",
        "test_desktop_live",
        "test_hostctl",
        "test_hostctl_observer",
        "test_hostctl_doctor",
        "test_agent_docker",
        "test_agent_docker_p2",
        "test_post_mortem",
        "test_guest_run",
        "test_guest_sources",
        "test_observer_tolerance",
    }
    if request.module.__name__.split(".")[-1] in dedicated:
        return
    from djinn_in_a_box.core import docker

    @contextmanager
    def isolated(*args):
        owner = MagicMock()
        owner.observer.poll.return_value = None
        yield owner

    monkeypatch.setattr(docker, "git_runtime", isolated)
    monkeypatch.setattr(docker, "_prepare_companions", lambda *args: None)
    # These construction tests replace Docker responses and host sources. The
    # dedicated guest boundary tests exercise real source checks and inspections.
    monkeypatch.setattr(docker, "_guest_source_check", lambda *args, **kwargs: None)
    runtime = tmp_path / "runtime-owner"
    runtime.mkdir(mode=0o700)
    monkeypatch.setattr(docker.host_runtime, "runtime_root", lambda **kwargs: runtime)
    monkeypatch.setattr(docker.host_runtime, "inspect_object", lambda *args, **kwargs: None)


@pytest.fixture
def git_inputs(tmp_path, monkeypatch, request):
    """Two disposable identities and public trust; never touches the user's keys."""
    from types import SimpleNamespace

    from djinn_in_a_box.config.ssh import GitConfig, GitIdentity
    from djinn_in_a_box.core import host_runtime

    home = tmp_path / "home"
    ssh = home / ".ssh"
    ssh.mkdir(parents=True, mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    passwd_home = tempfile.TemporaryDirectory(prefix="djinn-h-")
    request.addfinalizer(passwd_home.cleanup)
    monkeypatch.setenv("DJINN_TEST_PASSWD_HOME", passwd_home.name)
    monkeypatch.setattr(
        host_runtime.pwd,
        "getpwuid",
        lambda uid: SimpleNamespace(pw_dir=passwd_home.name),
    )
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    identities = {}
    for alias, name in (("git-work", "work_git"), ("git-personal", "personal_git")):
        key = ssh / name
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        identities[alias] = GitIdentity(
            hostname="git.example.com",
            user="git",
            key_file=key,
            public_key_file=Path(str(key) + ".pub"),
        )
    public = identities["git-work"].public_key_file.read_text().split()[:2]
    (ssh / "known_hosts").write_text(
        "git.example.com "
        + " ".join(public)
        + "\n"
        + "other.example.com "
        + " ".join(public)
        + "\n"
    )
    signers = ssh / "allowed_signers"
    signers.write_text("signer@example.com " + " ".join(public) + "\n")
    projects = tmp_path / "projects"
    projects.mkdir()
    config = AppConfig(
        code_dir=projects,
        config_root=tmp_path / "config",
        git=GitConfig(
            identities=identities, signing_identity="git-work", allowed_signers_file=signers
        ),
    )
    with tempfile.TemporaryDirectory(prefix="djinn-git-") as temporary:
        monkeypatch.setenv("XDG_RUNTIME_DIR", temporary)
        yield config


@pytest.fixture(autouse=True)
def _clear_project_root_cache() -> Iterator[None]:
    """Keep the ``get_project_root`` cache from carrying between tests.

    ``get_project_root`` is ``@functools.cache``d and walks upward looking for
    ``docker-compose.yml``. A test that stubs ``Path.exists`` therefore poisons
    the cache process-wide: with ``True`` it caches the first candidate it hits,
    and every later test reaching the real function is served that wrong value.
    The inverse is just as bad — a test can pass only because an earlier test
    warmed the cache, which makes it fail under ``-k``, ``--lf`` or xdist while
    the full sequential run stays green.
    """
    get_project_root.cache_clear()
    yield
    get_project_root.cache_clear()


@pytest.fixture
def mock_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Mock the home directory for testing XDG paths."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    return fake_home


@pytest.fixture
def mock_app_config(tmp_path: Path) -> AppConfig:
    """Provide mock app configuration for tests."""
    projects_dir = tmp_path / "projects"
    projects_dir.mkdir()
    return AppConfig(
        code_dir=projects_dir,
        config_root=tmp_path / "config",
        resources=ResourceLimits(),
        shell=ShellConfig(),
    )


@pytest.fixture
def declared_app_config(mock_app_config: AppConfig, tmp_path: Path) -> AppConfig:
    """Declared storage alongside sync paths and host data that must survive cleanup."""
    config_root = mock_app_config.config_root
    for name in ("claude", "codex", "opencode", "gh", "age", "repo-dotfiles"):
        path = config_root / name
        path.mkdir(parents=True)
        (path / "sentinel").write_text(name)
    for root in (tmp_path / "shared", tmp_path / "local", tmp_path / "external"):
        root.mkdir()
        (root / "sentinel").write_text(root.name)
    (tmp_path / "external" / ".drive-ready").touch()
    return AppConfig.model_validate(
        {
            **mock_app_config.model_dump(),
            "shared_root": tmp_path / "shared",
            "local_root": tmp_path / "local",
            "mounts": {
                "journal": {"volume": True, "target": "/home/dev/journal", "backup": "data"},
                "scratch": {"volume": True, "target": "/home/dev/scratch", "backup": "cache"},
                "worker": {"volume": True, "target": "/home/dev/worker", "backup": "none"},
                "archive": {
                    "source": str(tmp_path / "external"),
                    "target": "/home/dev/archive",
                    "marker": ".drive-ready",
                },
            },
        }
    )


@pytest.fixture
def generated_overrides() -> Callable[..., list[Path]]:
    """Select generated overrides; project files may live under paths with Djinn prefixes.

    ``_compose_override`` creates ``<prefix>*.yml`` directly in the temp dir.
    """

    def select(cmd: Sequence[str], prefix: str = "djinn-") -> list[Path]:
        temp_dir = Path(os.path.abspath(tempfile.gettempdir()))
        overrides = []
        for index, arg in enumerate(cmd[:-1]):
            if arg != "-f":
                continue
            path = Path(cmd[index + 1])
            if path.parent == temp_dir and path.name.startswith(prefix) and path.suffix == ".yml":
                overrides.append(path)
        return overrides

    return select


@pytest.fixture
def djinn_named_project_root(tmp_path: Path) -> Path:
    """Create a decoy root so loose path predicates also match project compose files."""
    project_root = tmp_path / "djinn-detach-export"
    project_root.mkdir()
    repository_root = Path(__file__).resolve().parents[1]
    for compose_file in repository_root.glob("docker-compose*.yml"):
        shutil.copy(compose_file, project_root / compose_file.name)
    return project_root


@pytest.fixture(scope="session", autouse=True)
def _post_mortem_real_directory_guard():
    """Detect any real passwd-home evidence changes without creating that directory."""
    import pwd
    import stat

    root = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/djinn/post-mortem"

    def snapshot():
        entries = {}
        pending = [root]
        while pending:
            path = pending.pop()
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            entries[str(path.relative_to(root))] = (
                info.st_mode,
                info.st_uid,
                info.st_gid,
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )
            if stat.S_ISDIR(info.st_mode):
                pending.extend(path.iterdir())
        return entries

    before = snapshot()
    yield
    assert snapshot() == before, "tests changed the real passwd-home post-mortem directory"


@pytest.fixture(autouse=True)
def _isolate_post_mortem_records(monkeypatch, tmp_path, _post_mortem_real_directory_guard):
    from djinn_in_a_box.core import host_runtime, post_mortem

    original = post_mortem.records_root
    root = tmp_path / "post-mortem"

    def isolated(*, create):
        if create:
            host_runtime.private_directory(root)
        return root

    monkeypatch.setattr(post_mortem, "records_root", isolated)
    return original


@pytest.fixture
def fake_owner(git_inputs, tmp_path, monkeypatch):
    from djinn_in_a_box.core import docker, host_runtime, hostctl, post_mortem

    directory = tmp_path / "trusted"
    directory.mkdir()
    binary = directory / "docker"
    objects = directory / "objects.json"
    log = directory / "calls.jsonl"
    objects.write_text(json.dumps({}))
    settings = directory / "behavior.json"
    settings.write_text(json.dumps({}))
    records = post_mortem.records_root(create=False)
    binary.write_text(f"""#!{sys.executable}
import json, os, pathlib, sys, tempfile
store = pathlib.Path({str(objects)!r})
log = pathlib.Path({str(log)!r})
settings = json.loads(pathlib.Path({str(settings)!r}).read_text())
records = pathlib.Path({str(records)!r})

def write_json(data):
    fd, temporary = tempfile.mkstemp(dir=store.parent)
    with os.fdopen(fd, 'w') as stream:
        stream.write(json.dumps(data))
    os.replace(temporary, store)

args = sys.argv[1:]
logged = False
# Docker 29 daemon messages for missing objects; volumes use lower case.
MISSING = {{
    'container': 'No such container: %s',
    'image': 'No such image: %s',
    'volume': 'get %s: no such volume',
    'network': 'network %s not found',
}}
try:
    data = json.loads(store.read_text())
    def lookup(name):
        return next((key for key, obj in data.items()
                     if key == name or obj.get('Id') == name), None)

    mutating = args[0] in ('stop', 'start', 'rm', 'compose-down') or args[:2] == ['volume', 'rm']
    if mutating:
        documents = [json.loads(p.read_text()) for p in records.glob('*Z-*.json')]
        if settings.get('record'):
            expected = settings['record']
            assert any(doc['trigger'] == expected['trigger']
                       and doc['runtime_generation'] == expected['generation']
                       and set(expected['ids']) == {{s['id'] for s in doc['subjects']}}
                       for doc in documents), 'readable record missing before mutation'
        if settings.get('no_record'):
            assert not documents, 'unexpected record before mutation'
        if settings.get('markers') and args[0] == 'rm':
            assert json.loads((records / 'provenance.json').read_text()) == settings['markers']
        failure = settings.get('failure', {{}})
        if args == failure.get('argv'):
            key = lookup(failure.get('target', args[-1]))
            if 'running' in failure:
                data[key]['State']['Running'] = failure['running']
            if failure.get('new_started'):
                data[key]['State']['StartedAt'] = failure['new_started']
            if failure.get('unclear'):
                data[key]['InspectionError'] = True
            write_json(data)
            print('operation refused', file=sys.stderr)
            sys.exit(1)
    message = settings.get('errors', {{}}).get(' '.join(args))
    if message:
        print(message, file=sys.stderr)
        sys.exit(1)
    if args[0] == 'stop' and settings.get('stop_timeout'):
        os.execlp('sleep', 'sleep', '60')
    if args[0] == 'info':
        print(json.dumps({{'DockerRootDir': str(store.parent / 'docker-data')}}))
    elif args[0] == 'compose' and 'config' in args:
        print(json.dumps(settings.get('compose_config', {{
            'services': {{'dev': {{'networks': {{'default': None}}, 'volumes': []}}}},
            'networks': {{'default': {{'name': 'djinn-in-a-box_default'}}}},
        }})))
        sys.exit(settings.get('config_rc', 0))
    elif args[0] == 'compose' and 'run' in args:
        name = args[args.index('--name') + 1]
        run_id = args[args.index('-l') + 1].split('=', 1)[1]
        if not settings.get('run_absent'):
            data[name] = settings.get('run_replace', {{
                'Id': 'guest-' + run_id, 'Name': '/' + name,
                'Config': {{'Labels': {{'djinn.run': run_id,
                    'com.docker.compose.project': 'djinn-in-a-box',
                    'com.docker.compose.service': 'dev', 'com.docker.compose.oneoff': 'True'}}}},
                'State': {{'Running': True}},
            }})
            write_json(data)
        (store.parent / 'ready').write_text(name)
        if settings.get('run_hang'):
            with log.open('a') as stream:
                stream.write(json.dumps(args) + '\\n')
            logged = True
            os.execlp('sleep', 'sleep', '60')
        print('guest output')
        print('guest diagnostic', file=sys.stderr)
        sys.exit(settings.get('run_rc', 0))
    elif len(args) > 1 and args[1] == 'inspect':
        name = lookup(args[2])
        if name is None:
            print('Error response from daemon: ' + MISSING[args[0]] % args[2], file=sys.stderr)
            sys.exit(1)
        if (settings.get('post_stop_error')
            and data[name].get('State', {{}}).get('Running') is False):
            print(settings['post_stop_error'], file=sys.stderr)
            sys.exit(1)
        if data[name].get('InspectionError'):
            print('inspection unavailable', file=sys.stderr)
            sys.exit(2)
        if args[0] == 'container':
            state = data[name].setdefault('State', {{}})
            for key, value in {{'Running': False, 'Status': 'exited', 'ExitCode': 0,
                               'OOMKilled': False, 'Error': '', 'StartedAt': 'run-a',
                               'FinishedAt': 'finish-a'}}.items():
                state.setdefault(key, value)
        print(json.dumps([data[name]]))
    elif args[0] == 'logs':
        print('isolated container log')
    elif args[0] == 'ps':
        constraints = [args[i + 1][6:].partition('=')
                       for i, arg in enumerate(args) if arg == '--filter']
        for obj in data.values():
            labels = obj.get('Config', {{}}).get('Labels', {{}})
            if (all(label in labels and (not equal or labels[label] == expected)
                    for label, equal, expected in constraints)
                and ('-aq' in args or obj.get('State', {{}}).get('Running'))):
                print(obj['Id'])
    elif args[0] == 'compose-down':
        data = {{k: v for k, v in data.items()
                 if v.get('Config', {{}}).get('Labels', {{}}).get('com.docker.compose.project')
                 != 'djinn-in-a-box'}}
        write_json(data)
    elif args[0] == 'rm' or args[:2] in (['volume', 'rm'], ['network', 'rm']):
        for key in list(data):
            if key == args[-1] or data[key].get('Id') == args[-1]:
                data.pop(key, None)
        write_json(data)
    elif args[0] in ('stop', 'start'):
        key = lookup(args[-1])
        state = data[key].setdefault('State', {{}})
        state['Running'] = args[0] == 'start'
        state['Status'] = 'running' if state['Running'] else 'exited'
        if state['Running']:
            state['StartedAt'] = 'restart-' + str(len(log.read_text().splitlines()))
        else:
            state['FinishedAt'] = 'djinn-stop'

        write_json(data)
    else:
        sys.exit(2)
finally:
    if not logged:
        with log.open('a') as stream:
            stream.write(json.dumps(args) + '\\n')
""")
    binary.chmod(0o700)
    monkeypatch.setattr(host_runtime, "DOCKER_EXECUTABLE", str(binary))
    monkeypatch.setattr(docker, "DOCKER_EXECUTABLE", str(binary))
    monkeypatch.setattr(hostctl, "DOCKER_EXECUTABLE", str(binary))
    monkeypatch.setattr(host_runtime, "CONTAINER_USER_UID", os.getuid())
    try:
        yield git_inputs, binary, objects, log
    finally:
        metadata = host_runtime.runtime_root() / "state.json"
        if metadata.exists():
            state = json.loads(metadata.read_text())
            if state.get("observer_pid", -1) > 0:
                host_runtime.stop_owned_process(state["observer_pid"], state["observer_token"])
            if state.get("agent_pid", -1) > 0:
                host_runtime.stop_owned_process(state["agent_pid"], state["agent_token"])


@pytest.fixture
def legacy_guest_inputs(monkeypatch):
    """Keep mount/argv unit tests focused; dedicated guest tests exercise real preflight."""
    from djinn_in_a_box.core import docker

    monkeypatch.setattr(docker, "_run_preflight", lambda *args: {})


@pytest.fixture
def compose_yaml_loader():
    """Compose supports precisely these two local merge tags, never arbitrary YAML tags."""
    import yaml

    class ComposeLoader(yaml.SafeLoader):
        pass

    def merge_value(loader, node):
        if isinstance(node, yaml.SequenceNode):
            return loader.construct_sequence(node)
        if isinstance(node, yaml.MappingNode):
            return loader.construct_mapping(node)
        return loader.construct_scalar(node)

    for tag in ("!override", "!reset"):
        ComposeLoader.add_constructor(tag, merge_value)
    return ComposeLoader
