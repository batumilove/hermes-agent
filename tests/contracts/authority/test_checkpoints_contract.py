"""Contract suite for ``CheckpointRepository``.

Runs against every registered backend: the reference proves the contract through its in-memory rows over the shared
authority state; SQLite proves the same contract through its real transactions. The backend-specific cases (a
process killed mid-turn, concurrent resumers, rollback, the clock inside the write) live with the SQLite suite
(``tests/persistence_sqlite/authority/test_checkpoints_*``).
"""

from __future__ import annotations

import hashlib
import json
import time
from types import SimpleNamespace

import pytest

from persistence import (
    AuthorityEpoch,
    AuthorityRefusal,
    FenceStale,
    ProfileScope,
    SessionId,
    StaleFenceKind,
    UnknownExecution,
)
from persistence.authority.checkpoints import CheckpointStep, ResumeOutcome
from persistence.authority.coordination import OwnerStamp
from persistence.conversation.sessions import NewSession

from tests.contracts.conftest import require_capability

SESSION = SessionId("sess-checkpoint")
PRINCIPAL = "principal-a"
NOW = 1_800_000_000.0
CHILD_RESULT = {"answer": "verified"}


def _require(backend) -> None:
    require_capability(backend, "durable_admissions")


def _seed(backend, scope: ProfileScope, instance: str = "owner") -> tuple[AuthorityEpoch, SessionId]:
    store = backend.open(scope)
    store.sessions.create(NewSession(session_id=SESSION, source="contract"))
    return AuthorityEpoch(store.runtime.begin_epoch(instance_id=instance)), SESSION


def _claim(backend, scope, epoch: int):
    store = backend.open(scope)
    store.admissions.admit(epoch=epoch, principal_id=PRINCIPAL, session_id=SESSION, request_id="req-1", payload={"input": "hello"})
    return store.admissions.claim(epoch=epoch, session_id=SESSION)


def _complete_child(store, delegation_id: str, state: str = "completed", result=None) -> None:
    store.coordination.record_delegation_dispatch(
        delegation_id=delegation_id, origin_session=f"agent:main:telegram:dm:1:{SESSION}", origin_ui_session_id="",
        parent_session_id=SESSION, dispatched_at=NOW, owner=OwnerStamp(pid=1, started_at=1), task={}, origin_session_id=SESSION)
    if state is not None:
        store.coordination.record_delegation_completion(delegation_id=delegation_id, state=state, completed_at=NOW, event={},
                                                        result=result if result is not None else CHILD_RESULT)


def _resume(store, claimed, epoch, readbacks=None, now=NOW):
    return store.checkpoints.resume(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                    readbacks=readbacks, now=now)


# ── the lost claim ────────────────────────────────────────────────────────────


def test_register_record_and_resume_over_a_lost_claim(backend, scope_a):
    _require(backend)
    epoch, _ = _seed(backend, scope_a)
    store = backend.open(scope_a)
    claimed = _claim(backend, scope_a, epoch)
    steps = [CheckpointStep("read", "inventory"), CheckpointStep("child", "d-1"), CheckpointStep("effect", "PR-407", "b" * 64)]
    steps[2] = CheckpointStep("effect", "PR-407", hashlib.sha256(b"merged").hexdigest())
    plan, created = store.checkpoints.register(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                               steps=steps, expires_at=NOW + 3600, now=NOW)
    assert created and plan.scope == SESSION and plan.producer == "owner" and plan.steps == tuple(steps)
    recorded = store.checkpoints.record(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                        step=0, value=b"items", now=NOW)
    assert (recorded.state, recorded.digest) == ("recorded", hashlib.sha256(b"items").hexdigest())
    _complete_child(store, "d-1")
    # The owner is lost: a new epoch fences the claim, and the plan resumes over its verified evidence.
    next_epoch = store.runtime.begin_epoch(instance_id="owner-2")
    assert store.admissions.recover(epoch=next_epoch) == 1
    assert _resume(store, claimed, next_epoch) == ResumeOutcome("progress", 0, None)
    assert _resume(store, claimed, next_epoch) == ResumeOutcome("progress", 1, None)
    assert _resume(store, claimed, next_epoch) == ResumeOutcome("hold", 2, "awaiting_readback")
    assert _resume(store, claimed, next_epoch, readbacks={2: b"merged"}) == ResumeOutcome("progress", 2, None)
    assert _resume(store, claimed, next_epoch) == ResumeOutcome("ready", None, None)
    artifacts = store.checkpoints.artifacts(admission_id=claimed.admission_id, owner_epoch=epoch, generation=claimed.generation)
    assert [(a.step, a.kind, a.name, a.value) for a in artifacts] == [
        (0, "read", "inventory", b"items"), (1, "child", "d-1", json.dumps(CHILD_RESULT).encode()), (2, "effect", "PR-407", b"merged")]
    # The admission never moved: the person's barrier stands until their resolution.
    assert store.admissions.get(admission_id=claimed.admission_id).status == "unknown"
    with pytest.raises(UnknownExecution):
        store.admissions.claim(epoch=next_epoch, session_id=SESSION)


def test_a_lost_claim_without_a_plan_is_untouched(backend, scope_a):
    _require(backend)
    epoch, _ = _seed(backend, scope_a)
    store = backend.open(scope_a)
    claimed = _claim(backend, scope_a, epoch)
    next_epoch = store.runtime.begin_epoch(instance_id="owner-2")
    assert store.admissions.recover(epoch=next_epoch) == 1
    assert _resume(store, claimed, next_epoch) == ResumeOutcome("hold", None, "no_plan")
    assert store.checkpoints.plan(admission_id=claimed.admission_id, owner_epoch=epoch, generation=claimed.generation) is None
    assert store.admissions.get(admission_id=claimed.admission_id).status == "unknown"


def test_failed_child_remediation_is_bounded(backend, scope_a):
    _require(backend)
    epoch, _ = _seed(backend, scope_a)
    store = backend.open(scope_a)
    claimed = _claim(backend, scope_a, epoch)
    store.checkpoints.register(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                               steps=[CheckpointStep("child", "review-1")], expires_at=NOW + 3600, now=NOW)
    _complete_child(store, "review-1", state="error", result={"error": "provider timeout"})
    next_epoch = store.runtime.begin_epoch(instance_id="owner-2")
    assert store.admissions.recover(epoch=next_epoch) == 1
    assert _resume(store, claimed, next_epoch) == ResumeOutcome("hold", 0, "failed")
    assert _resume(store, claimed, next_epoch) == ResumeOutcome("exhausted", 0, "attempts")
    assert _resume(store, claimed, next_epoch) == ResumeOutcome("exhausted", 0, "attempts")
    assert store.checkpoints.plan(admission_id=claimed.admission_id, owner_epoch=epoch, generation=claimed.generation).exhausted


# ── the live owner ────────────────────────────────────────────────────────────


def test_extend_appends_children_and_the_provenance_follows(backend, scope_a):
    _require(backend)
    epoch, _ = _seed(backend, scope_a)
    store = backend.open(scope_a)
    claimed = _claim(backend, scope_a, epoch)
    plan, _ = store.checkpoints.register(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                         steps=[CheckpointStep("child", "d-1")], expires_at=NOW + 3600, now=NOW)
    grown = store.checkpoints.extend(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                     steps=[CheckpointStep("child", "d-2")], now=NOW)
    assert [step.name for step in grown.steps] == ["d-1", "d-2"] and grown.provenance != plan.provenance
    assert store.checkpoints.extend(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                    steps=[CheckpointStep("child", "d-2")], now=NOW) == grown  # the retry replays
    with pytest.raises(AuthorityRefusal) as exc:
        store.checkpoints.extend(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                 steps=[CheckpointStep("effect", "late", "0" * 64)], now=NOW)
    assert (exc.value.reason, exc.value.field) == ("admission_conflict", "kind")


def test_fail_exhausts_and_record_refuses_after_the_bound(backend, scope_a):
    _require(backend)
    epoch, _ = _seed(backend, scope_a)
    store = backend.open(scope_a)
    claimed = _claim(backend, scope_a, epoch)
    store.checkpoints.register(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                               steps=[CheckpointStep("child", "d-1")], expires_at=NOW + 3600, now=NOW)
    _complete_child(store, "d-1", state=None)  # running
    assert store.checkpoints.fail(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation, step=0, now=NOW).exhausted is False
    assert store.checkpoints.fail(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation, step=0, now=NOW).exhausted is True
    with pytest.raises(AuthorityRefusal) as exc:
        store.checkpoints.record(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation, step=0, now=NOW)
    assert (exc.value.reason, exc.value.field, exc.value.detail) == ("admission_conflict", "plan", "exhausted")
    assert _resume(store, claimed, epoch) == ResumeOutcome("exhausted", 0, "attempts")


def test_revoked_and_expired_plans_hold(backend, scope_a):
    _require(backend)
    epoch, _ = _seed(backend, scope_a)
    store = backend.open(scope_a)
    claimed = _claim(backend, scope_a, epoch)
    store.checkpoints.register(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                               steps=[CheckpointStep("read", "a")], expires_at=NOW + 3600, now=NOW)
    revoked = store.checkpoints.revoke(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation, now=NOW)
    assert revoked.active is False and _resume(store, claimed, epoch) == ResumeOutcome("hold", None, "inactive")
    store.admissions.settle(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation, outcome="completed")
    store.admissions.admit(epoch=epoch, principal_id=PRINCIPAL, session_id=SESSION, request_id="req-2", payload={"input": "again"})
    later = store.admissions.claim(epoch=epoch, session_id=SESSION)
    store.checkpoints.register(epoch=epoch, admission_id=later.admission_id, generation=later.generation,
                               steps=[CheckpointStep("read", "b")], expires_at=NOW + 10, now=NOW)
    assert _resume(store, later, epoch) == ResumeOutcome("ready", None, None)  # live: a read nobody recorded is passed over
    assert _resume(store, later, epoch, now=NOW + 11) == ResumeOutcome("hold", None, "expired")


def test_prune_drops_terminal_plans_past_retention_only(backend, scope_a):
    _require(backend)
    epoch, _ = _seed(backend, scope_a)
    store = backend.open(scope_a)
    claimed = _claim(backend, scope_a, epoch)
    store.checkpoints.register(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                               steps=[CheckpointStep("read", "a")], expires_at=NOW + 3600, now=NOW)
    store.admissions.settle(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation, outcome="completed")
    assert store.checkpoints.prune(now=NOW + 6 * 86400) == 0
    assert store.checkpoints.prune(now=NOW + 30 * 86400) == 1
    assert store.checkpoints.plan(admission_id=claimed.admission_id, owner_epoch=epoch, generation=claimed.generation) is None


# ── the boundaries ────────────────────────────────────────────────────────────


def test_malformed_plans_and_fences_are_refused(backend, scope_a):
    _require(backend)
    epoch, _ = _seed(backend, scope_a)
    store = backend.open(scope_a)
    claimed = _claim(backend, scope_a, epoch)
    call = dict(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation, expires_at=NOW + 3600, now=NOW)
    with pytest.raises(AuthorityRefusal) as exc:
        store.checkpoints.register(steps=[], **call)
    assert (exc.value.reason, exc.value.field) == ("invalid_params", "steps")
    with pytest.raises(AuthorityRefusal) as exc:
        store.checkpoints.register(steps=[CheckpointStep("effect", "e", None)], **call)
    assert (exc.value.reason, exc.value.field) == ("invalid_params", "digest")
    with pytest.raises(FenceStale) as exc:
        store.checkpoints.register(steps=[CheckpointStep("read", "a")], **{**call, "epoch": epoch + 1})
    assert exc.value.kind is StaleFenceKind.STALE_EPOCH
    with pytest.raises(FenceStale) as exc:
        store.checkpoints.register(steps=[CheckpointStep("read", "a")], **{**call, "generation": claimed.generation + 1})
    assert exc.value.kind is StaleFenceKind.STALE_GENERATION
    with pytest.raises(AuthorityRefusal) as exc:
        store.checkpoints.plan(admission_id="", owner_epoch=epoch, generation=claimed.generation)
    assert (exc.value.reason, exc.value.field) == ("invalid_params", "admission_id")
    with pytest.raises(AuthorityRefusal) as exc:
        store.checkpoints.resume(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation, readbacks=[(0, b"x")], now=NOW)
    assert (exc.value.reason, exc.value.field) == ("invalid_params", "readbacks")
    assert store.checkpoints.plan(admission_id=claimed.admission_id, owner_epoch=epoch, generation=claimed.generation) is None


def test_metrics_count_plans_steps_and_artifacts(backend, scope_a):
    _require(backend)
    epoch, _ = _seed(backend, scope_a)
    store = backend.open(scope_a)
    assert store.checkpoints.metrics().plans == 0 and store.checkpoints.metrics().steps == 0
    claimed = _claim(backend, scope_a, epoch)
    store.checkpoints.register(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                               steps=[CheckpointStep("read", "a"), CheckpointStep("child", "d-1")], expires_at=NOW + 3600, now=NOW)
    store.checkpoints.record(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation, step=0, value=b"items", now=NOW)
    _complete_child(store, "d-1")
    next_epoch = store.runtime.begin_epoch(instance_id="owner-2")
    assert store.admissions.recover(epoch=next_epoch) == 1
    _resume(store, claimed, next_epoch)
    _resume(store, claimed, next_epoch)
    metrics = store.checkpoints.metrics()
    assert (metrics.plans, metrics.active, metrics.exhausted, metrics.steps) == (1, 1, 0, 2)
    assert (metrics.recovered_steps, metrics.recorded_steps, metrics.open_steps, metrics.attempts) == (2, 0, 0, 0)
    assert metrics.artifact_bytes == len(b"items") + len(json.dumps(CHILD_RESULT).encode())
    # A failed attempt on a live plan is counted, and the bound shows: no counter is a constant.
    other = SessionId("sess-checkpoint-other")  # the first session's FIFO is still fenced by the person's barrier
    store.sessions.create(NewSession(session_id=other, source="contract"))
    store.admissions.admit(epoch=next_epoch, principal_id=PRINCIPAL, session_id=other, request_id="req-2", payload={"input": "again"})
    later = store.admissions.claim(epoch=next_epoch, session_id=other)
    store.checkpoints.register(epoch=next_epoch, admission_id=later.admission_id, generation=later.generation,
                               steps=[CheckpointStep("child", "d-9")], expires_at=NOW + 3600, now=NOW)
    store.coordination.record_delegation_dispatch(
        delegation_id="d-9", origin_session="agent:main:telegram:dm:1:x", origin_ui_session_id="", parent_session_id=other,
        dispatched_at=NOW, owner=OwnerStamp(pid=1, started_at=1), task={}, origin_session_id=other)  # still running
    store.checkpoints.fail(epoch=next_epoch, admission_id=later.admission_id, generation=later.generation, step=0, now=NOW)
    store.checkpoints.fail(epoch=next_epoch, admission_id=later.admission_id, generation=later.generation, step=0, now=NOW)
    spent = store.checkpoints.metrics()
    assert (spent.plans, spent.exhausted, spent.open_steps, spent.attempts) == (2, 1, 1, 2)
    assert spent.recovered_steps == 2 and spent.active == 2


def test_the_epoch_fences_before_any_plan_is_looked_up(backend, scope_a):
    _require(backend)
    epoch, _ = _seed(backend, scope_a)
    store = backend.open(scope_a)
    # A claim that never existed holds no_plan; a stale epoch is refused before even that is learned.
    assert _resume(store, SimpleNamespace(admission_id="no-such-admission", generation=1), epoch) == ResumeOutcome("hold", None, "no_plan")
    with pytest.raises(FenceStale) as exc:
        _resume(store, SimpleNamespace(admission_id="no-such-admission", generation=1), epoch + 1)
    assert exc.value.kind is StaleFenceKind.STALE_EPOCH


def test_a_plan_under_an_unknown_claim_is_never_pruned(backend, scope_a):
    _require(backend)
    epoch, _ = _seed(backend, scope_a)
    store = backend.open(scope_a)
    claimed = _claim(backend, scope_a, epoch)
    store.checkpoints.register(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                               steps=[CheckpointStep("read", "a")], expires_at=NOW + 3600, now=NOW)
    next_epoch = store.runtime.begin_epoch(instance_id="owner-2")
    assert store.admissions.recover(epoch=next_epoch) == 1
    assert store.checkpoints.prune(now=NOW + 365 * 86400) == 0  # however old: the person's barrier keeps it
    assert store.checkpoints.plan(admission_id=claimed.admission_id, owner_epoch=epoch, generation=claimed.generation) is not None


def test_a_read_joins_and_records_behind_an_open_child_in_one_write(backend, scope_a):
    _require(backend)
    epoch, _ = _seed(backend, scope_a)
    store = backend.open(scope_a)
    claimed = _claim(backend, scope_a, epoch)
    store.checkpoints.register(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                               steps=[CheckpointStep("child", "d-1")], expires_at=NOW + 3600, now=NOW)
    _complete_child(store, "d-1", state=None)  # still running
    # A read made while the child runs joins the plan and is recorded at once: it never waits for the child.
    read = CheckpointStep("read", "read_file:0123456789ab")
    recorded = store.checkpoints.record_read(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                             step=read, value=b"contents", now=NOW)
    assert (recorded.step, recorded.state, recorded.digest) == (1, "recorded", hashlib.sha256(b"contents").hexdigest())
    assert [s.name for s in store.checkpoints.plan(admission_id=claimed.admission_id, owner_epoch=epoch, generation=claimed.generation).steps] == ["d-1", read.name]
    # The exact retry replays; another value for the same read conflicts; a non-read step is refused.
    assert store.checkpoints.record_read(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                         step=read, value=b"contents", now=NOW) == recorded
    with pytest.raises(AuthorityRefusal) as exc:
        store.checkpoints.record_read(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                      step=read, value=b"other", now=NOW)
    assert (exc.value.reason, exc.value.field) == ("admission_conflict", "value")
    with pytest.raises(AuthorityRefusal) as exc:
        store.checkpoints.record_read(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                      step=CheckpointStep("child", "d-9"), value=b"x", now=NOW)
    assert (exc.value.reason, exc.value.field) == ("invalid_params", "kind")
    # The lost turn resumes over the read and the completed child alike, in order, and nothing is wedged.
    store.coordination.record_delegation_completion(delegation_id="d-1", state="completed", completed_at=NOW, event={}, result=CHILD_RESULT)
    next_epoch = store.runtime.begin_epoch(instance_id="owner-2")
    assert store.admissions.recover(epoch=next_epoch) == 1
    assert _resume(store, claimed, next_epoch) == ResumeOutcome("progress", 0, None)
    assert _resume(store, claimed, next_epoch) == ResumeOutcome("progress", 1, None)
    assert _resume(store, claimed, next_epoch) == ResumeOutcome("ready", None, None)
    assert [(a.kind, a.value) for a in store.checkpoints.artifacts(admission_id=claimed.admission_id, owner_epoch=epoch, generation=claimed.generation)] == [
        ("child", json.dumps(CHILD_RESULT).encode()), ("read", b"contents")]


def test_an_effect_is_declared_before_it_runs_with_the_digest_of_the_state_it_means_to_leave(backend, scope_a):
    _require(backend)
    epoch, _ = _seed(backend, scope_a)
    store = backend.open(scope_a)
    claimed = _claim(backend, scope_a, epoch)
    store.checkpoints.register(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                               steps=[CheckpointStep("child", "d-1")], expires_at=NOW + 3600, now=NOW)
    _complete_child(store, "d-1")
    # Declared from the caller's intent (the content it is about to write), never from the effect's own report.
    write = CheckpointStep("effect", "write_file:/repo/notes.md", hashlib.sha256(b"# notes\n").hexdigest())
    plan = store.checkpoints.declare_effect(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                            step=write, now=NOW)
    assert [s.name for s in plan.steps] == ["d-1", write.name]
    # The exact retry replays; the same name with another digest conflicts; a read or a digestless step is invalid.
    with counted(store) as counts:
        assert store.checkpoints.declare_effect(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                                step=write, now=NOW) == plan
    assert counts["write"] == 0
    with pytest.raises(AuthorityRefusal) as exc:
        store.checkpoints.declare_effect(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                         step=CheckpointStep("effect", write.name, "0" * 64), now=NOW)
    assert (exc.value.reason, exc.value.field) == ("admission_conflict", "digest")
    for bad, field in ((CheckpointStep("read", "r", "0" * 64), "kind"), (CheckpointStep("effect", "e", None), "digest")):
        with pytest.raises(AuthorityRefusal) as exc:
            store.checkpoints.declare_effect(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                             step=bad, now=NOW)
        assert (exc.value.reason, exc.value.field) == ("invalid_params", field)
    # Lost with the owner: the effect waits for an authoritative readback and is reconciled only by a match.
    next_epoch = store.runtime.begin_epoch(instance_id="owner-2")
    assert store.admissions.recover(epoch=next_epoch) == 1
    assert _resume(store, claimed, next_epoch) == ResumeOutcome("progress", 0, None)
    assert _resume(store, claimed, next_epoch) == ResumeOutcome("hold", 1, "awaiting_readback")
    assert _resume(store, claimed, next_epoch, readbacks={1: b"edited since"}) == ResumeOutcome("hold", 1, "failed")
    assert _resume(store, claimed, next_epoch, readbacks={1: b"# notes\n"}) == ResumeOutcome("progress", 1, None)
    assert _resume(store, claimed, next_epoch) == ResumeOutcome("ready", None, None)
    assert [(a.kind, a.value) for a in store.checkpoints.artifacts(admission_id=claimed.admission_id, owner_epoch=epoch, generation=claimed.generation)] == [
        ("child", json.dumps(CHILD_RESULT).encode()), ("effect", b"# notes\n")]


def counted(store):
    """The SQLite backend's write counter for the handle's store; the reference has no transactions to count."""
    from contextlib import nullcontext

    try:
        from tests.persistence_sqlite.authority._support import counted_transactions
    except ImportError:
        return nullcontext({"write": 0})
    try:
        return counted_transactions(store.holder())
    except AttributeError:
        return nullcontext({"write": 0})
