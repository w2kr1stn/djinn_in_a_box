from __future__ import annotations

import errno
import hashlib
import json
import multiprocessing
import stat
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from multiprocessing.synchronize import Event as ProcessEvent
from pathlib import Path, PurePosixPath

import pytest

import djinn_in_a_box.core.config_sync as sync_module
import djinn_in_a_box.core.workflow_publisher as publisher_module
from djinn_in_a_box.config.loader import save_config
from djinn_in_a_box.config.models import AppConfig, ConfigSyncConfig, ConfigSyncSource
from djinn_in_a_box.core.config_sync import (
    LOCK_REMEDY,
    MANIFEST_NAME,
    DriftClass,
    audit_config_sync,
    load_canonical_delivery_view,
    sync_config,
)
from djinn_in_a_box.core.config_workflow import WorkflowDeliveryTarget, prepare_config_workflow
from djinn_in_a_box.core.workflow_publisher import (
    RUNTIME_MANIFEST_NAME,
    CanonicalLockLease,
    ManifestError,
    PublishedFile,
    WorkflowView,
    canonical_lock,
    decode_lean_manifest,
    publish_workflow_view,
)


def _workspace(tmp_path: Path, *, source: ConfigSyncSource = "claude") -> tuple[Path, Path]:
    project = tmp_path / "project"
    for tool in ("claude", "codex", "opencode"):
        (project / "config" / tool).mkdir(parents=True)
    (project / "config" / source / "AGENTS.md").write_text("Shared instructions.\n")
    code_dir = tmp_path / "code"
    code_dir.mkdir()
    config_path = tmp_path / "operator.toml"
    save_config(
        AppConfig(
            code_dir=code_dir,
            config_root=tmp_path / "runtime",
            config_sync=ConfigSyncConfig(source=source),
        ),
        config_path,
    )
    return project, config_path


def _tree(root: Path) -> dict[PurePosixPath, tuple[bytes, int]]:
    return {
        PurePosixPath(path.relative_to(root).as_posix()): (
            path.read_bytes(),
            stat.S_IMODE(path.stat().st_mode),
        )
        for path in root.rglob("*")
        if path.is_file()
    }


def _hold_lock(root: Path, ready: ProcessEvent, release: ProcessEvent) -> None:
    with canonical_lock(root, exclusive=True):
        ready.set()
        release.wait(5)


def test_representative_sync_publishes_all_views_and_lean_manifest(tmp_path: Path) -> None:
    project, config_path = _workspace(tmp_path)

    result = sync_config(project, config_path=config_path)
    manifest = json.loads((project / "config" / MANIFEST_NAME).read_text())

    assert result.success
    assert audit_config_sync(project, config_path=config_path).clean
    assert (project / "config/codex/AGENTS.md").read_text() == "Shared instructions.\n"
    assert (project / "config/opencode/AGENTS.md").read_text() == "Shared instructions.\n"
    assert set(manifest) == {"source", "items"}
    assert manifest["source"] == "claude"
    assert manifest["items"]
    assert all(
        set(item)
        in (
            {"path", "content_hash", "executable"},
            {"path", "key_path", "content_hash", "executable"},
        )
        for item in manifest["items"]
    )


def test_settings_copy_residue_is_inert_in_real_audit_and_delivery(tmp_path: Path) -> None:
    project, config_path = _workspace(tmp_path)
    assert sync_config(project, config_path=config_path).success
    residue = project / "config/claude/.djinn-settings-Ab12Cd34"
    residue.write_bytes(b'{"partial":')
    residue.chmod(0o600)

    audit = audit_config_sync(project, config_path=config_path)
    assert DriftClass.INVALID_OR_SEMANTIC not in audit.drift_classes
    runtime = tmp_path / "delivery"
    runtime.mkdir()
    result = prepare_config_workflow(
        project,
        (WorkflowDeliveryTarget("claude", runtime),),
        config_path=config_path,
        confirm_host_workflow=lambda review: True,
    )
    assert result.success
    assert (
        DriftClass.INVALID_OR_SEMANTIC
        not in audit_config_sync(project, config_path=config_path).drift_classes
    )
    assert residue.read_bytes() == b'{"partial":'
    assert stat.S_IMODE(residue.stat().st_mode) == 0o600
    assert not list(runtime.rglob(".djinn-settings-*"))
    assert not list((project / "config/codex").rglob(".djinn-settings-*"))
    assert not list((project / "config/opencode").rglob(".djinn-settings-*"))
    manifest = json.loads((project / "config" / MANIFEST_NAME).read_bytes())
    assert all(".djinn-settings-" not in item["path"] for item in manifest["items"])


@pytest.mark.parametrize("source", ("claude", "codex", "opencode"))
def test_each_source_delivers_one_global_instruction_file(
    tmp_path: Path, source: ConfigSyncSource
) -> None:
    project, config_path = _workspace(tmp_path, source=source)
    authored = project / "config" / source / "AGENTS.md"
    authored.chmod(0o755)
    content = authored.read_bytes()

    assert sync_config(project, config_path=config_path).success
    assert audit_config_sync(project, config_path=config_path).clean
    canonical = project / "config"
    manifest = json.loads((canonical / MANIFEST_NAME).read_bytes())
    assert all(PurePosixPath(item["path"]).name != "CLAUDE.md" for item in manifest["items"])
    assert not any(item["path"].startswith(f"{source}/") for item in manifest["items"])

    for tool in ("claude", "codex", "opencode"):
        native_root = canonical / tool
        assert {path.name for path in native_root.glob("*.md")} == {"AGENTS.md"}
        assert (native_root / "AGENTS.md").read_bytes() == content
        assert stat.S_IMODE((native_root / "AGENTS.md").stat().st_mode) == 0o755
        assert not (native_root / "CLAUDE.md").exists()
        loaded = load_canonical_delivery_view(project, tool, config_path=config_path)
        assert loaded.success and loaded.view is not None
        runtime = tmp_path / f"host-{tool}"
        runtime.mkdir()
        published = prepare_config_workflow(
            project,
            (WorkflowDeliveryTarget(tool, runtime),),
            config_path=config_path,
            confirm_host_workflow=lambda review: True,
        )
        assert published.success
        expected = {"AGENTS.md", "CLAUDE.md"} if tool == "claude" else {"AGENTS.md"}
        assert {path.name for path in runtime.glob("*.md")} == expected
        assert (runtime / "AGENTS.md").read_bytes() == content
        assert stat.S_IMODE((runtime / "AGENTS.md").stat().st_mode) == 0o555
        runtime_manifest = json.loads((runtime / RUNTIME_MANIFEST_NAME).read_bytes())
        if tool != "claude":
            assert not (runtime / "CLAUDE.md").exists()
            assert all(item["path"] != "CLAUDE.md" for item in runtime_manifest["items"])

        bridge = PublishedFile(PurePosixPath("CLAUDE.md"), b"@AGENTS.md\n")
        if tool == "claude":
            bridge_runtime = tmp_path / "host-claude-bridge"
            bridge_runtime.mkdir()
            accepted = publish_workflow_view(
                WorkflowView(source, (bridge,), target_tool="claude"),
                canonical,
                bridge_runtime,
                bridge_runtime / RUNTIME_MANIFEST_NAME,
            )
            assert accepted.success
            assert (bridge_runtime / "CLAUDE.md").read_bytes() == bridge.content

            nested = PublishedFile(PurePosixPath("context/CLAUDE.md"), b"Nested context.\n")
            nested_runtime = tmp_path / "host-claude-nested"
            nested_runtime.mkdir()
            accepted = publish_workflow_view(
                WorkflowView(source, (nested,), target_tool="claude"),
                canonical,
                nested_runtime,
                nested_runtime / RUNTIME_MANIFEST_NAME,
            )
            assert accepted.success
            assert (nested_runtime / nested.relative_path).read_bytes() == nested.content
            assert not publisher_module._is_claude_instruction_position(
                nested.relative_path, canonical_target=False
            )
        else:
            invalid = WorkflowView(source, (bridge,), target_tool=tool)
            before = _tree(runtime)
            rejected = publish_workflow_view(
                invalid, canonical, runtime, runtime / RUNTIME_MANIFEST_NAME
            )
            assert rejected.drift_class is DriftClass.INVALID_OR_SEMANTIC
            assert _tree(runtime) == before

        canonical_bridge = PublishedFile(PurePosixPath(f"{tool}/CLAUDE.md"), bridge.content)
        invalid = WorkflowView(source, (canonical_bridge,))
        before = _tree(canonical)
        rejected = publish_workflow_view(invalid, canonical, canonical, canonical / MANIFEST_NAME)
        assert rejected.drift_class is DriftClass.INVALID_OR_SEMANTIC
        assert _tree(canonical) == before

        # Prior manifests obey the same boundary as newly submitted files.
        item = {
            "path": "CLAUDE.md",
            "content_hash": hashlib.sha256(bridge.content).hexdigest(),
            "executable": False,
        }
        if tool == "claude":
            decoded = decode_lean_manifest(
                json.dumps({"source": source, "items": [item]}).encode(),
                canonical_target=False,
                target_tool=tool,
            )
            assert any(
                manifest_item.path == PurePosixPath("CLAUDE.md") for manifest_item in decoded.items
            )
        else:
            with pytest.raises(ManifestError):
                decode_lean_manifest(
                    json.dumps({"source": source, "items": [item]}).encode(),
                    canonical_target=False,
                    target_tool=tool,
                )
        item["path"] = f"{tool}/CLAUDE.md"
        with pytest.raises(ManifestError):
            decode_lean_manifest(
                json.dumps({"source": source, "items": [item]}).encode(),
                canonical_target=True,
                target_tool="claude",
            )


def test_audit_reports_canonical_lock_failure_as_an_operational_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, config_path = _workspace(tmp_path)

    def fail_acquisition(_descriptor: int, _operation: int) -> None:
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(publisher_module.fcntl, "flock", fail_acquisition)

    audit = audit_config_sync(project, config_path=config_path)

    assert not audit.clean
    assert audit.drift_classes == (DriftClass.CLEAN,)
    assert audit.problems[0].identifier == "canonical-lock-failed"
    assert str(project / "config") in audit.problems[0].message
    assert "No locks available" in audit.problems[0].message
    assert audit.problems[0].remedy == LOCK_REMEDY


def test_sync_reports_canonical_lock_failure_as_an_operational_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, config_path = _workspace(tmp_path)

    def fail_acquisition(_descriptor: int, _operation: int) -> None:
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(publisher_module.fcntl, "flock", fail_acquisition)

    result = sync_config(project, config_path=config_path)

    assert not result.success
    assert result.audit.drift_classes == (DriftClass.CLEAN,)
    assert result.audit.problems[0].identifier == "canonical-lock-failed"
    assert str(project / "config") in result.audit.problems[0].message
    assert "No locks available" in result.audit.problems[0].message
    assert result.audit.problems[0].remedy == LOCK_REMEDY


def _change_source(project: Path) -> None:
    (project / "config/claude/AGENTS.md").write_text("changed\n")


def _change_target(project: Path) -> None:
    (project / "config/codex/AGENTS.md").write_text("edited\n")


_DRIFT_CASES: list[tuple[DriftClass, Callable[[Path], None]]] = [
    (DriftClass.SOURCE_CHANGED, _change_source),
    (DriftClass.TARGET_DRIFT, _change_target),
]


@pytest.mark.parametrize(("drift", "prepare"), _DRIFT_CASES)
def test_sync_audit_classifies_source_and_managed_drift(
    tmp_path: Path,
    drift: DriftClass,
    prepare: Callable[[Path], None],
) -> None:
    project, config_path = _workspace(tmp_path)
    assert sync_config(project, config_path=config_path).success
    prepare(project)

    audit = audit_config_sync(project, config_path=config_path)
    result = sync_config(project, config_path=config_path)

    assert drift in audit.drift_classes
    assert result.success is (drift is DriftClass.SOURCE_CHANGED)


def test_collision_and_invalid_artifacts_block_without_mutation(tmp_path: Path) -> None:
    project, config_path = _workspace(tmp_path)
    collision = project / "config/codex/AGENTS.md"
    collision.write_text("operator file\n")
    before = _tree(project / "config")

    blocked = sync_config(project, config_path=config_path)

    assert blocked.audit.drift_classes == (DriftClass.COLLISION,)
    assert _tree(project / "config") == before
    collision.unlink()
    agent = project / "config/claude/agents/reviewer.md"
    agent.parent.mkdir()
    agent.write_text("---\nname: reviewer\ndescription: Review\nmodel: native\n---\n\nReview.\n")
    before = _tree(project / "config")

    invalid = sync_config(project, config_path=config_path)

    assert invalid.audit.drift_classes == (DriftClass.INVALID_OR_SEMANTIC,)
    assert _tree(project / "config") == before


def test_unmanaged_claude_instructions_block_non_claude_source_without_mutation(
    tmp_path: Path,
) -> None:
    project, config_path = _workspace(tmp_path, source="codex")
    instructions = project / "config/claude/AGENTS.md"
    instructions.write_text("operator content\n")
    before = _tree(project / "config")

    result = sync_config(project, config_path=config_path)

    assert result.success is False
    assert result.audit.drift_classes == (DriftClass.COLLISION,)
    assert _tree(project / "config") == before


@pytest.mark.parametrize("source_file", ("AGENTS.md", "settings.local.json"))
def test_snapshot_before_commit_blocks_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_file: str
) -> None:
    project, config_path = _workspace(tmp_path)
    before = _tree(project / "config")
    original = sync_module._build_views  # pyright: ignore[reportPrivateUsage]
    changed = False

    def race(*args: object, **kwargs: object) -> object:
        nonlocal changed
        result = original(*args, **kwargs)  # pyright: ignore[reportArgumentType]
        if not changed:
            changed = True
            (project / "config/claude" / source_file).write_text(
                "operator change\n" if source_file == "AGENTS.md" else '{"personal":true}\n'
            )
        return result

    monkeypatch.setattr(sync_module, "_build_views", race)
    result = sync_config(project, config_path=config_path)

    assert result.success is False
    assert result.audit.drift_classes == (DriftClass.SOURCE_CHANGED,)
    assert _tree(project / "config") != before
    assert not (project / "config" / MANIFEST_NAME).exists()


def test_snapshot_after_commit_finishes_frozen_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, config_path = _workspace(tmp_path)
    changed = False

    def edit_source(count: int) -> None:
        nonlocal changed
        if count == 1 and not changed:
            changed = True
            (project / "config/claude/AGENTS.md").write_text("later change\n")

    monkeypatch.setattr(publisher_module, "_after_target_mutation", edit_source)
    result = sync_config(project, config_path=config_path)

    assert result.success
    assert (project / "config/codex/AGENTS.md").read_text() == "Shared instructions.\n"
    assert (
        DriftClass.SOURCE_CHANGED
        in audit_config_sync(project, config_path=config_path).drift_classes
    )


def test_status_audit_uses_shared_canonical_lock(tmp_path: Path) -> None:
    project, config_path = _workspace(tmp_path)
    root = project / "config"
    context = multiprocessing.get_context("fork")
    ready = context.Event()
    release = context.Event()
    holder = context.Process(target=_hold_lock, args=(root, ready, release))
    holder.start()
    assert ready.wait(5)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(audit_config_sync, project, config_path=config_path)
            assert not future.done()
            release.set()
            audit = future.result(5)
    finally:
        release.set()
        holder.join(5)

    assert holder.exitcode == 0
    assert DriftClass.SOURCE_CHANGED in audit.drift_classes


def test_sync_uses_config_source_read_under_canonical_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, config_path = _workspace(tmp_path)
    (project / "config/claude/AGENTS.md").unlink()
    (project / "config/codex/AGENTS.md").write_text("Codex source.\n")
    original_lock = sync_module.canonical_lock
    source_switched = False

    @contextmanager
    def switch_source_after_lock(root: Path, *, exclusive: bool) -> Iterator[CanonicalLockLease]:
        nonlocal source_switched
        with original_lock(root, exclusive=exclusive) as lease:
            if not source_switched:
                source_switched = True
                save_config(
                    AppConfig(
                        code_dir=tmp_path / "code",
                        config_root=tmp_path / "runtime",
                        config_sync=ConfigSyncConfig(source="codex"),
                    ),
                    config_path,
                )
            yield lease

    monkeypatch.setattr(sync_module, "canonical_lock", switch_source_after_lock)
    result = sync_config(project, config_path=config_path)

    assert result.success
    assert result.audit.clean
    assert result.audit.configured_source == "codex"
    assert (project / "config/claude/AGENTS.md").read_text() == "Codex source.\n"


@pytest.mark.parametrize("foreign_kind", ("file", "fragment"))
def test_lean_manifest_rejects_unowned_items_without_mutation(
    tmp_path: Path, foreign_kind: str
) -> None:
    project, config_path = _workspace(tmp_path)
    assert sync_config(project, config_path=config_path).success
    config_root = project / "config"
    manifest_path = config_root / MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text())
    if foreign_kind == "file":
        operator_file = config_root / "codex/operator-private.txt"
        operator_file.write_bytes(b"operator-owned\n")
        manifest["items"].append(
            {
                "path": "codex/operator-private.txt",
                "content_hash": hashlib.sha256(operator_file.read_bytes()).hexdigest(),
                "executable": False,
            }
        )
    else:
        carrier = config_root / "claude/settings.json"
        carrier.write_bytes(b'{"operator":{"keep":true}}\n')
        manifest["items"].append(
            {
                "path": "claude/settings.json",
                "key_path": ["operator", "keep"],
                "content_hash": hashlib.sha256(b"true").hexdigest(),
                "executable": False,
            }
        )
    manifest_path.write_text(json.dumps(manifest))
    before = _tree(config_root)

    result = sync_config(project, config_path=config_path)

    assert result.success is False
    assert result.audit.drift_classes == (DriftClass.INVALID_OR_SEMANTIC,)
    assert _tree(config_root) == before


def test_nonselected_native_carrier_duplicate_key_blocks_without_mutation(tmp_path: Path) -> None:
    project, config_path = _workspace(tmp_path)
    carrier = project / "config/codex/hooks.json"
    carrier.write_bytes(b'{"hooks":{"Stop":[]},"hooks":{"Stop":[]}}')
    before = _tree(project / "config")

    result = sync_config(project, config_path=config_path)

    assert result.success is False
    assert result.audit.drift_classes == (DriftClass.INVALID_OR_SEMANTIC,)
    assert _tree(project / "config") == before


def test_missing_managed_canonical_file_is_target_drift_without_reconstruction(
    tmp_path: Path,
) -> None:
    project, config_path = _workspace(tmp_path)
    assert sync_config(project, config_path=config_path).success
    managed = project / "config/codex/AGENTS.md"
    managed.unlink()
    before = _tree(project / "config")

    audit = audit_config_sync(project, config_path=config_path)
    result = sync_config(project, config_path=config_path)

    assert audit.drift_classes == (DriftClass.TARGET_DRIFT,)
    assert result.success is False
    assert result.audit.drift_classes == (DriftClass.TARGET_DRIFT,)
    assert _tree(project / "config") == before


def test_switch_is_allowed_only_without_edited_managed_targets(tmp_path: Path) -> None:
    project, config_path = _workspace(tmp_path)
    assert sync_config(project, config_path=config_path).success
    source = project / "config/codex/AGENTS.md"
    source.write_text("Codex source.\n")
    (project / "config/claude/AGENTS.md").write_text("Codex source.\n")
    save_config(
        AppConfig(
            code_dir=tmp_path / "code",
            config_root=tmp_path / "runtime",
            config_sync=ConfigSyncConfig(source="codex"),
        ),
        config_path,
    )

    assert sync_config(project, config_path=config_path).success
    assert (project / "config/claude/AGENTS.md").read_text() == "Codex source.\n"
    manifest = json.loads((project / "config" / MANIFEST_NAME).read_bytes())
    assert not any(item["path"].startswith("codex/") for item in manifest["items"])
    (project / "config/opencode/AGENTS.md").write_text("operator edit\n")
    save_config(
        AppConfig(
            code_dir=tmp_path / "code",
            config_root=tmp_path / "runtime",
            config_sync=ConfigSyncConfig(source="claude"),
        ),
        config_path,
    )

    blocked = sync_config(project, config_path=config_path)

    assert blocked.success is False
    assert DriftClass.TARGET_DRIFT in blocked.audit.drift_classes


def test_source_switch_target_drift_keeps_manifest_byte_identical(tmp_path: Path) -> None:
    project, config_path = _workspace(tmp_path)
    assert sync_config(project, config_path=config_path).success
    (project / "config/codex/AGENTS.md").write_text("Codex source.\n")
    (project / "config/claude/AGENTS.md").write_text("Codex source.\n")
    (project / "config/opencode/AGENTS.md").write_text("operator edit\n")
    save_config(
        AppConfig(
            code_dir=tmp_path / "code",
            config_root=tmp_path / "runtime",
            config_sync=ConfigSyncConfig(source="codex"),
        ),
        config_path,
    )
    manifest_path = project / "config" / MANIFEST_NAME
    before_manifest = manifest_path.read_bytes()

    result = sync_config(project, config_path=config_path)

    assert result.success is False
    assert result.audit.drift_classes == (DriftClass.TARGET_DRIFT,)
    assert manifest_path.read_bytes() == before_manifest


def test_source_switch_rejects_untracked_old_source_content(tmp_path: Path) -> None:
    project, config_path = _workspace(tmp_path)
    reviewer = project / "config/claude/agents/reviewer.md"
    reviewer.parent.mkdir()
    reviewer.write_text("---\nname: reviewer\ndescription: Review\n---\n\nOriginal review.\n")
    assert sync_config(project, config_path=config_path).success
    before_reviewer = reviewer.read_bytes()
    (project / "config/codex/AGENTS.md").write_text("Codex source.\n")
    codex_reviewer = project / "config/codex/agents/reviewer.toml"
    codex_reviewer.parent.mkdir(exist_ok=True)
    codex_reviewer.write_text(
        'name = "reviewer"\ndescription = "Review"\n'
        'developer_instructions = "Replacement review."\n'
    )
    (project / "config/claude/AGENTS.md").write_text("Codex source.\n")
    save_config(
        AppConfig(
            code_dir=tmp_path / "code",
            config_root=tmp_path / "runtime",
            config_sync=ConfigSyncConfig(source="codex"),
        ),
        config_path,
    )
    manifest_path = project / "config" / MANIFEST_NAME
    before_manifest = manifest_path.read_bytes()

    result = sync_config(project, config_path=config_path)

    assert result.success is False
    assert result.audit.drift_classes == (DriftClass.COLLISION,)
    assert reviewer.read_bytes() == before_reviewer
    assert manifest_path.read_bytes() == before_manifest


def test_canonical_delivery_view_returns_publisher_view(tmp_path: Path) -> None:
    project, config_path = _workspace(tmp_path)
    assert sync_config(project, config_path=config_path).success

    loaded = load_canonical_delivery_view(project, "codex", config_path=config_path)

    assert loaded.success and loaded.view is not None and loaded.revision is not None
    assert {item.relative_path for item in loaded.view.files} == {PurePosixPath("AGENTS.md")}


def test_canonical_delivery_view_blocks_nonportable_source_added_after_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, config_path = _workspace(tmp_path)
    agent = project / "config/claude/agents/reviewer.md"
    agent.parent.mkdir()
    agent.write_text("---\nname: reviewer\ndescription: Review\n---\n\nReview.\n")
    assert sync_config(project, config_path=config_path).success
    original_audit = sync_module._audit_locked  # pyright: ignore[reportPrivateUsage]

    def audit_then_make_source_nonportable(
        project_root: Path, source: ConfigSyncSource
    ) -> sync_module.ConfigSyncAudit:
        audit = original_audit(project_root, source)
        agent.write_text(
            "---\nname: reviewer\ndescription: Review\nmodel: native\n---\n\nReview.\n"
        )
        return audit

    monkeypatch.setattr(sync_module, "_audit_locked", audit_then_make_source_nonportable)

    loaded = load_canonical_delivery_view(project, "codex", config_path=config_path)

    assert loaded.success is False
    assert loaded.view is None
    assert loaded.audit.drift_classes == (DriftClass.INVALID_OR_SEMANTIC,)
