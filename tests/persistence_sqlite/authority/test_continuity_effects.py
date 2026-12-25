"""A file write is declared as an ``effect`` before the tool runs, digested from the content the caller means to leave,
and the boot readback reader reconciles it from the disk: the writer's own re-encodings (line endings, a byte-order mark)
still count as the declared content, anything else is the disk disagreeing and counts an attempt."""

from __future__ import annotations

import hashlib
import os
from types import SimpleNamespace

import pytest
from hermes_constants import get_hermes_home, hermes_home_key

from tests.persistence_sqlite.authority._admission_support import EPOCH
from tests.persistence_sqlite.authority._checkpoint_support import (
    CHILD_RESULT, SESSION, claimed_with_follower, dispatch, restart)
from tests.persistence_sqlite.authority._support import dump
from tests.persistence_sqlite.authority.test_checkpoint_continuity import _claims, _dispatch_record

AGENT = SimpleNamespace(session_id=SESSION)
CONTENT = "# notes\n- first\n"


@pytest.fixture
def seam(seeded):
    """A claimed session whose plan holds one completed child, and the owner registered under the home key the
    agent's thread resolves; ``(path, store, claimed, register)``."""
    from gateway.session_continuity import child_dispatched, set_dispatch_hook

    path, store, claimed = seeded(lambda db, epoch: claimed_with_follower(db, epoch, follower=False))
    child_dispatched(store, EPOCH, _claims(claimed), _dispatch_record("d-1"))
    dispatch(store, "d-1", state="completed", result=CHILD_RESULT)

    def register(owner_store=store):
        set_dispatch_hook(hermes_home_key(get_hermes_home()), owner_store, EPOCH, _claims(claimed))

    register()
    try:
        yield path, store, claimed, register
    finally:
        set_dispatch_hook(None)


def _plan(store, claimed):
    return store.checkpoints.plan(admission_id=claimed["admission_id"], owner_epoch=EPOCH, generation=claimed["generation"])


def _identity(monkeypatch, target):
    monkeypatch.setattr("agent.continuity_effects._file_mutation_identity", lambda path, task_id: str(target))


def test_a_write_file_is_declared_before_it_runs_from_the_content_it_means_to_leave(seam, monkeypatch, tmp_path):
    from agent.continuity_effects import EFFECT_PREFIX, effect_declared

    _path, store, claimed, _register = seam
    target = tmp_path / "notes.md"
    _identity(monkeypatch, target)
    assert effect_declared(AGENT, "write_file", {"path": "notes.md", "content": CONTENT}, "default") == "declared"
    plan = _plan(store, claimed)
    assert [(s.kind, s.name) for s in plan.steps] == [("child", "d-1"), ("effect", f"{EFFECT_PREFIX}{target}")]
    assert plan.steps[1].digest == hashlib.sha256(CONTENT.encode()).hexdigest()
    # The same write declared again replays; the same target with other content conflicts and is logged, never raised.
    assert effect_declared(AGENT, "write_file", {"path": "notes.md", "content": CONTENT}, "default") == "declared"
    assert effect_declared(AGENT, "write_file", {"path": "notes.md", "content": "other"}, "default") is None
    assert _plan(store, claimed).steps[1].digest == hashlib.sha256(CONTENT.encode()).hexdigest()
    assert store.admissions.get(admission_id=claimed["admission_id"]).status == "started"


def test_only_a_write_file_on_this_host_is_declared(seam, monkeypatch):
    from agent.continuity_effects import effect_declared

    path, _store, _claimed, _register = seam
    _identity(monkeypatch, "/tmp/notes.md")
    before = dump(path, ("checkpoint_plans", "checkpoint_steps"))
    assert effect_declared(AGENT, "patch", {"path": "notes.md", "patch": "@@"}, "default") is None
    assert effect_declared(AGENT, "write_file", {"path": "notes.md", "content": "x", "device": "user"}, "default") is None
    assert effect_declared(AGENT, "write_file", {"path": "notes.md"}, "default") is None
    assert effect_declared(SimpleNamespace(session_id="other-session"), "write_file", {"path": "n", "content": "x"}, "default") is None
    assert effect_declared(AGENT, "write_file", {"path": "n", "content": "x"}, "default") == "declared"  # a bare target resolves
    assert dump(path, ("checkpoint_plans", "checkpoint_steps")) != before


def test_a_busy_seam_or_a_failing_store_never_reaches_the_tool_path(seam, monkeypatch, caplog):
    from agent import continuity_effects
    from gateway import session_continuity

    _path, store, claimed, register = seam
    _identity(monkeypatch, "/tmp/notes.md")
    lock = session_continuity._owners[hermes_home_key(get_hermes_home())][4]
    with lock, caplog.at_level("INFO"):  # a sibling holds the claim's seam: the write goes ahead untracked
        assert continuity_effects.effect_declared(AGENT, "write_file", {"path": "n", "content": "x"}, "default") is None
    assert "seam is busy" in caplog.text and len(_plan(store, claimed).steps) == 1
    register(SimpleNamespace(checkpoints=SimpleNamespace(declare_effect=lambda **kw: (_ for _ in ()).throw(RuntimeError("down")))))
    with caplog.at_level("WARNING"):
        assert continuity_effects.effect_declared(AGENT, "write_file", {"path": "n", "content": "x"}, "default") is None
    assert "Continuity effect" in caplog.text


def test_the_readback_reader_presents_the_disk_as_the_declared_content(tmp_path):
    from persistence.authority.checkpoints import CheckpointStep, CheckpointRecord
    from gateway.session_continuity import effect_readbacks

    def plan(*steps):
        return CheckpointRecord(admission_id="a", owner_epoch=1, generation=1, scope=SESSION, steps=tuple(steps),
                                max_attempts=2, expires_at=2e9, active=True, exhausted=False, producer="p",
                                provenance="x", registered_at=1e9)

    exact = tmp_path / "exact.md"
    exact.write_bytes(CONTENT.encode())
    crlf = tmp_path / "crlf.md"
    crlf.write_bytes(b"\xef\xbb\xbf" + CONTENT.replace("\n", "\r\n").encode())
    edited = tmp_path / "edited.md"
    edited.write_bytes(b"# notes\n- changed\n")
    digest = hashlib.sha256(CONTENT.encode()).hexdigest()
    steps = [CheckpointStep("effect", f"write_file:{p}", digest) for p in (exact, crlf, edited, tmp_path / "missing.md")]
    steps.append(CheckpointStep("effect", "write_file:relative.md", digest))
    steps.append(CheckpointStep("child", "d-1"))
    readbacks = effect_readbacks(None, plan(*steps))
    # The writer's re-encodings are the declared content; an edit is presented as it stands and a missing file as a
    # definite absence (the empty bytes, an attempt); a relative target is not presented and holds.
    assert readbacks == {0: CONTENT.encode(), 1: CONTENT.encode(), 2: b"# notes\n- changed\n", 3: b""}
    assert effect_readbacks(None, plan(CheckpointStep("child", "d-1"))) is None


def test_a_cron_create_or_remove_declares_the_job_by_name_and_the_store_answers_it(seam, monkeypatch):
    from persistence.authority.checkpoints import CheckpointRecord, CheckpointStep
    from gateway.session_continuity import effect_readbacks
    from agent.continuity_effects import cron_effect, cron_projection, effect_declared

    create = cron_effect({"action": "create", "name": "nightly", "schedule": "0 3 * * *", "prompt": "report"})
    assert (create.name, create.digest) == ("cron_create:nightly", hashlib.sha256(cron_projection("nightly")).hexdigest())
    remove = cron_effect({"action": "remove", "name": "nightly"})
    assert (remove.name, remove.digest) == ("cron_remove:nightly", hashlib.sha256(b"").hexdigest())
    assert cron_effect({"action": "update", "name": "nightly"}) is None and cron_effect({"action": "create"}) is None
    assert effect_declared(AGENT, "cron", {"action": "create", "name": "nightly", "schedule": "0 3 * * *", "prompt": "r"}) == "declared"
    assert effect_declared(AGENT, "cron", {"action": "list"}) is None

    def plan(*steps):
        return CheckpointRecord(admission_id="a", owner_epoch=1, generation=1, scope=SESSION, steps=tuple(steps),
                                max_attempts=2, expires_at=2e9, active=True, exhausted=False, producer="p",
                                provenance="x", registered_at=1e9)

    from cron import jobs as cron_jobs
    monkeypatch.setattr(cron_jobs, "load_jobs", lambda: [{"name": "nightly", "id": "j1"}, {"name": "other", "id": "j2"}])
    readbacks = effect_readbacks(None, plan(create, CheckpointStep("effect", "cron_create:absent", "0" * 64), remove,
                                            CheckpointStep("effect", "cron_remove:gone", "0" * 64),
                                            CheckpointStep("effect", "cron_remove:other", "0" * 64)))
    # A create lands only with the job standing, a remove only with the store without it; the other way round is the
    # empty bytes or the standing job's projection — a mismatch the resume counts as an attempt.
    assert readbacks == {0: cron_projection("nightly"), 1: b"", 2: cron_projection("nightly"), 3: b"", 4: cron_projection("other")}

    def refuse():
        raise RuntimeError("store down")

    monkeypatch.setattr(cron_jobs, "load_jobs", refuse)
    assert effect_readbacks(None, plan(create)) is None  # an unreadable store presents nothing: the effect holds


def test_boot_recovery_reconciles_a_declared_cron_create_from_the_store(seam, monkeypatch, backend, scope_a):
    from gateway.session_continuity import effect_readbacks, resume_recovered_plans
    from agent.continuity_effects import cron_projection, effect_declared

    _path, store, claimed, _register = seam
    assert effect_declared(AGENT, "cron", {"action": "create", "name": "nightly", "schedule": "0 3 * * *", "prompt": "r"}) == "declared"
    from cron import jobs as cron_jobs
    monkeypatch.setattr(cron_jobs, "load_jobs", lambda: [{"name": "nightly", "id": "j1"}])
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    assert resume_recovered_plans(store, epoch, readbacks_for=effect_readbacks) == {"progress": 2, "ready": 1}
    assert [(a.kind, a.value) for a in store.checkpoints.artifacts(admission_id=claimed["admission_id"], owner_epoch=EPOCH,
                                                                    generation=claimed["generation"])] == [
        ("child", __import__("json").dumps(CHILD_RESULT).encode()), ("effect", cron_projection("nightly"))]


def test_a_declared_cron_create_that_never_landed_is_an_attempt_never_a_second_create(seam, monkeypatch, backend, scope_a):
    from gateway.session_continuity import effect_readbacks, resume_recovered_plans
    from agent.continuity_effects import effect_declared

    _path, store, _claimed, _register = seam
    assert effect_declared(AGENT, "cron", {"action": "create", "name": "nightly", "schedule": "0 3 * * *", "prompt": "r"}) == "declared"
    from cron import jobs as cron_jobs
    created = []
    monkeypatch.setattr(cron_jobs, "load_jobs", lambda: created)
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    # The store without the job answers the empty bytes: a mismatch the resume counts as an attempt; nothing creates it.
    assert resume_recovered_plans(store, epoch, readbacks_for=effect_readbacks) == {"progress": 1, "failed": 1}
    assert created == []


def test_boot_recovery_reconciles_the_declared_write_from_the_disk(seam, monkeypatch, tmp_path, backend, scope_a):
    from gateway.session_continuity import effect_readbacks, resume_recovered_plans
    from agent.continuity_effects import effect_declared

    _path, store, claimed, _register = seam
    target = tmp_path / "notes.md"
    _identity(monkeypatch, target)
    assert effect_declared(AGENT, "write_file", {"path": "notes.md", "content": CONTENT}, "default") == "declared"
    target.write_bytes(CONTENT.replace("\n", "\r\n").encode())  # the writer preserved the file's line endings
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    assert resume_recovered_plans(store, epoch, readbacks_for=effect_readbacks) == {"progress": 2, "ready": 1}
    assert [(a.kind, a.value) for a in store.checkpoints.artifacts(admission_id=claimed["admission_id"], owner_epoch=EPOCH,
                                                                    generation=claimed["generation"])] == [
        ("child", __import__("json").dumps(CHILD_RESULT).encode()), ("effect", CONTENT.encode())]


def test_a_disk_that_disagrees_with_the_declaration_is_an_attempt_never_a_rewrite(seam, monkeypatch, tmp_path, backend, scope_a):
    from gateway.session_continuity import effect_readbacks, resume_recovered_plans
    from agent.continuity_effects import effect_declared

    _path, store, claimed, _register = seam
    target = tmp_path / "notes.md"
    _identity(monkeypatch, target)
    assert effect_declared(AGENT, "write_file", {"path": "notes.md", "content": CONTENT}, "default") == "declared"
    target.write_bytes(b"rewritten by someone else\n")
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    assert resume_recovered_plans(store, epoch, readbacks_for=effect_readbacks) == {"progress": 1, "failed": 1}
    assert target.read_bytes() == b"rewritten by someone else\n"  # nothing was written back
    artifacts = store.checkpoints.artifacts(admission_id=claimed["admission_id"], owner_epoch=EPOCH, generation=claimed["generation"])
    assert [a.kind for a in artifacts] == ["child"]  # the child recovered; the disputed write is no artifact


def test_the_executor_declares_a_write_file_before_the_checkpoint_preflight(monkeypatch):
    from agent.tool_executor import _ToolCallRef, _begin_tool_execution

    calls = []
    monkeypatch.setattr("agent.continuity_effects.effect_declared",
                        lambda agent, name, args, task_id, now=None: calls.append((name, args["path"], task_id)))
    monkeypatch.setattr("agent.tool_executor._tool_progress_enabled", lambda agent: False)
    monkeypatch.setattr("agent.tool_executor._set_worker_activity_callback", lambda agent: None)
    monkeypatch.setattr("agent.tool_executor._ensure_file_checkpoint",
                        lambda agent, name, args, task_id: calls.append(("checkpoint", args["path"], task_id)))
    agent = SimpleNamespace(verbose_logging=False, _current_tool=None, _touch_activity=lambda *a: None, tool_progress_callback=None,
                            tool_start_callback=None, log_prefix_chars=100, _checkpoint_mgr=SimpleNamespace(enabled=True))
    _begin_tool_execution(agent, _ToolCallRef(name="write_file", args={"path": "notes.md", "content": "x"}, task_id="t1", call_id="c1", trace=[]), 1)
    _begin_tool_execution(agent, _ToolCallRef(name="read_file", args={"path": "notes.md"}, task_id="t1", call_id="c2", trace=[]), 2)
    assert calls == [("write_file", "notes.md", "t1"), ("checkpoint", "notes.md", "t1")]  # declared first, then the preflight
