"""A plan registered under a claim that was lost resumes one verified step per call after the restart: a recorded read
by its digest, a child by the delegation ledger's completion from the plan's own session, an effect only against the
authoritative readback. The admission stays ``unknown`` until a person resolves it, the FIFO behind it keeps its order,
nothing is dispatched, settled or repeated, and two resumers that both passed their precheck advance each step once."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import sqlite3
import threading
import time
from contextlib import contextmanager
from collections.abc import Mapping
from pathlib import Path

import pytest

from persistence import AuthorityRefusal, FenceStale, UnknownExecution
from persistence.authority.checkpoints import CHECKPOINT_VALUE_MAX_BYTES, ResumeOutcome
from persistence.core.errors import StaleFenceKind
from tests.persistence_sqlite.authority._admission_support import EPOCH, InjectedFailure, failing_write
from tests.persistence_sqlite.authority._checkpoint_support import (
    CHECKPOINT_TABLES, CHILD_RESULT, EXPIRES, LEDGER_TABLES, NOW, SESSION, artifacts_of, child_step, claimed_with_follower,
    complete_child, dispatch, effect_step, expiring_write, first_write_barrier, plan_of, read_step, register_plan, resume, restart, rows)
from tests.persistence_sqlite.authority._support import AUTHORITY_TABLES, counted_transactions, dump

EVERY_TABLE = AUTHORITY_TABLES + CHECKPOINT_TABLES + LEDGER_TABLES
#: A read-first decision costs two read contexts: the snapshot lease and the decision's own read inside it.
PRECHECK = {"read": 2}
CHILD_BYTES = json.dumps(CHILD_RESULT).encode()


def _resume_all(store, claimed, *, epoch, readbacks=None):
    """Resume until the plan stops moving; the outcomes in order."""
    outcomes = []
    for _ in range(8):
        outcome = resume(store, claimed, epoch=epoch, readbacks=readbacks)
        outcomes.append(outcome)
        if outcome.status != "progress":
            break
    return outcomes


def _steps(path):
    return rows(path, "SELECT step, state FROM checkpoint_steps ORDER BY step")


# ── the restart ───────────────────────────────────────────────────────────────


def test_restart_resumes_one_verified_step_per_call_and_keeps_the_barrier(seeded, backend, scope_a):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch)
        plan, created = register_plan(db, claimed, [read_step("inventory"), child_step("d-1"), effect_step("PR-407", b"merged")])
        assert (created, plan.active, plan.exhausted, plan.scope, plan.producer) == (True, True, False, SESSION, "owner")
        # The owner read the inventory and recorded it, the child completed, then the process was lost.
        db.store.checkpoints.record(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                    step=0, value=b"items", now=NOW)
        dispatch(db.store, "d-1", state="completed", result=CHILD_RESULT)
        return claimed

    path, store, claimed = seeded(seed)
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    before = dump(path, EVERY_TABLE)
    admission_id, generation = claimed["admission_id"], claimed["generation"]
    # Step 0: the recorded read verifies by its digest. Step 1: the ledger's completion is the child's result.
    assert resume(store, claimed, epoch=epoch) == ResumeOutcome("progress", 0, None)
    assert resume(store, claimed, epoch=epoch) == ResumeOutcome("progress", 1, None)
    # Step 2 is an effect: it reconciles only against an authoritative readback, never by repeating it.
    assert resume(store, claimed, epoch=epoch) == ResumeOutcome("hold", 2, "awaiting_readback")
    assert _steps(path) == [(0, "recovered"), (1, "recovered")]
    assert resume(store, claimed, epoch=epoch, readbacks={2: b"merged"}) == ResumeOutcome("progress", 2, None)
    assert resume(store, claimed, epoch=epoch, readbacks={2: b"merged"}) == ResumeOutcome("ready", None, None)
    # The barrier, the FIFO and every approval are the ledger's: only the checkpoint tables moved.
    after = dump(path, EVERY_TABLE)
    assert {table: after[table] for table in AUTHORITY_TABLES + LEDGER_TABLES} == {
        table: before[table] for table in AUTHORITY_TABLES + LEDGER_TABLES}
    assert store.admissions.get(admission_id=admission_id).status == "unknown"
    with pytest.raises(UnknownExecution):
        store.admissions.claim(epoch=epoch, session_id=SESSION)
    artifacts = artifacts_of(store, claimed)
    assert [(a.step, a.kind, a.name, a.value) for a in artifacts] == [
        (0, "read", "inventory", b"items"), (1, "child", "d-1", CHILD_BYTES), (2, "effect", "PR-407", b"merged")]
    # A ready plan replays without a write, and the delegation ledger saw one dispatch only.
    with counted_transactions(store.holder()) as counts:
        assert resume(store, claimed, epoch=epoch, readbacks={2: b"merged"}) == ResumeOutcome("ready", None, None)
    assert counts == {"write": 0} | PRECHECK
    assert rows(path, "SELECT COUNT(*) FROM async_delegations") == [(1,)]
    # The person's resolution is untouched: Discard settles the lost turn and the follower claims in FIFO order.
    store.admissions.resolve_unknown(epoch=epoch, admission_id=admission_id, generation=generation, notice="lost")
    follower = store.admissions.claim(epoch=epoch, session_id=SESSION)
    assert (follower.request_id, follower.status) == ("req-2", "started")


def _owner_after_first_checkpoint(path: str, profile_dir: str, name: str, admission_id: str, generation: int,
                                  signal: str) -> None:
    """The lost owner: registers its plan, records its first checkpoint, signals and waits to be killed."""
    from persistence import ProfileScope
    from persistence.sqlite import SQLiteBackend

    scope = ProfileScope(profile_dir=Path(profile_dir), name=name)
    store = SQLiteBackend({scope.hermes_home_key: Path(path)}).open(scope)
    checkpoints = store.checkpoints
    checkpoints.register(epoch=EPOCH, admission_id=admission_id, generation=generation,
                         steps=[read_step("inventory"), child_step("d-1")], expires_at=EXPIRES, now=NOW)
    checkpoints.record(epoch=EPOCH, admission_id=admission_id, generation=generation, step=0, value=b"items", now=NOW)
    Path(signal).write_text("recorded")
    time.sleep(600)  # health: allow HX013 -- the child holds its claim until the parent kills it


def test_process_killed_after_its_first_checkpoint_resumes_exactly_once(seeded, scope_a, tmp_path):
    path, store, claimed = seeded(lambda db, epoch: claimed_with_follower(db, epoch, follower=False))
    signal = tmp_path / "checkpoint-signal"
    child = multiprocessing.get_context("spawn").Process(target=_owner_after_first_checkpoint, args=(
        str(path), str(scope_a.profile_dir), scope_a.name, claimed["admission_id"], claimed["generation"], str(signal)))
    child.start()
    try:
        deadline = time.monotonic() + 120
        while not signal.exists():
            assert child.is_alive(), "the owner exited before recording its checkpoint"
            assert time.monotonic() < deadline, "the owner never recorded its checkpoint"
            time.sleep(0.05)
    finally:
        child.kill()
        child.join(timeout=30)
    # The kill left one plan and one recorded step: no partial write, nothing recovered.
    assert rows(path, "SELECT COUNT(*) FROM checkpoint_plans") == [(1,)]
    assert _steps(path) == [(0, "recorded")]
    assert store.admissions.get(admission_id=claimed["admission_id"]).status == "started"
    epoch = store.runtime.begin_epoch(instance_id="owner-2")
    assert store.admissions.recover(epoch=epoch) == 1
    dispatch(store, "d-1", state="completed", result=CHILD_RESULT)
    assert _resume_all(store, claimed, epoch=epoch) == [
        ResumeOutcome("progress", 0, None), ResumeOutcome("progress", 1, None), ResumeOutcome("ready", None, None)]
    assert _steps(path) == [(0, "recovered"), (1, "recovered")]
    assert rows(path, "SELECT COUNT(*) FROM async_delegations") == [(1,)]


def test_reopen_keeps_one_ready_plan_and_its_artifacts(seeded, backend, scope_a):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [read_step("inventory")])
        db.store.checkpoints.record(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                    step=0, value=b"items", now=NOW)
        return claimed

    path, store, claimed = seeded(seed)
    assert resume(store, claimed) == ResumeOutcome("progress", 0, None)
    assert resume(store, claimed) == ResumeOutcome("ready", None, None)
    before = dump(path, EVERY_TABLE)
    backend.reopen()
    assert plan_of(store, claimed).steps == (read_step("inventory"),)
    assert [a.value for a in artifacts_of(store, claimed)] == [b"items"]
    assert resume(store, claimed) == ResumeOutcome("ready", None, None)
    assert dump(path, EVERY_TABLE) == before


# ── children ──────────────────────────────────────────────────────────────────


def test_lost_child_response_records_the_ledger_result_without_a_second_dispatch(seeded):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [child_step("d-1"), child_step("d-none")])
        dispatch(db.store, "d-1")  # running: its answer never reached the owner
        return claimed

    path, store, claimed = seeded(seed)
    admission_id, generation = claimed["admission_id"], claimed["generation"]
    # Running or never dispatched: nothing is certain, so nothing is recorded and nothing is repeated.
    assert resume(store, claimed) == ResumeOutcome("hold", 0, "uncertain")
    assert _steps(path) == []
    complete_child(store, "d-1", result=CHILD_RESULT)
    # The live owner recovers the verified completion itself; the ledger's result text is the artifact.
    recorded = store.checkpoints.record(epoch=EPOCH, admission_id=admission_id, generation=generation, step=0, now=NOW)
    assert (recorded.state, recorded.digest) == ("recorded", hashlib.sha256(CHILD_BYTES).hexdigest())
    assert resume(store, claimed) == ResumeOutcome("progress", 0, None)
    assert resume(store, claimed) == ResumeOutcome("hold", 1, "uncertain")
    assert rows(path, "SELECT COUNT(*) FROM async_delegations") == [(1,)]
    # A recorded child replays; another delegation for the same step is a conflict.
    assert store.checkpoints.record(epoch=EPOCH, admission_id=admission_id, generation=generation, step=0, now=NOW).state == "recovered"
    assert store.admissions.get(admission_id=admission_id).status == "started"


@pytest.mark.parametrize("foreign", [
    {"session": "other-session", "key": "unrelated"},
    {"session": "", "parent": None},
    {"session": "other-session", "key": "agent:main:telegram:dm:4242:s1"},
    None,
])
def test_only_a_child_dispatched_for_this_session_can_resume_the_plan(seeded, backend, scope_a, foreign):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [child_step("d-origin"), child_step("d-parent"), child_step("d-both")])
        return claimed

    path, store, claimed = seeded(seed)
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    # A completed delegation with a planned id but another session's: not this plan's child, so uncertain. A routing
    # key ending in the plan's session id is a chat route, not a binding, and a dispatch with no session id at all
    # is ambiguous.
    if foreign is not None:
        dispatch(store, "d-origin", state="completed", result=CHILD_RESULT, **foreign)
        before = dump(path, EVERY_TABLE)
        assert resume(store, claimed, epoch=epoch) == ResumeOutcome("hold", 0, "uncertain"), foreign
        assert dump(path, EVERY_TABLE) == before
        return
    # The plan's own session recovers its child by the session to wake, by the waiting parent alone, or by both.
    dispatch(store, "d-origin", state="completed", result=CHILD_RESULT, session=SESSION)
    dispatch(store, "d-parent", state="completed", result=CHILD_RESULT, session="", parent=SESSION)
    dispatch(store, "d-both", state="completed", result=CHILD_RESULT, session=SESSION, parent=SESSION)
    assert _resume_all(store, claimed, epoch=epoch) == [
        ResumeOutcome("progress", 0, None), ResumeOutcome("progress", 1, None), ResumeOutcome("progress", 2, None),
        ResumeOutcome("ready", None, None)]
    assert [a.value for a in artifacts_of(store, claimed)] == [CHILD_BYTES] * 3
    assert rows(path, "SELECT COUNT(*) FROM async_delegations") == [(3,)]


def test_a_shifting_readback_mapping_cannot_slip_past_the_limit(seeded, backend, scope_a):
    class _Shifting(Mapping):
        """A mapping whose ``items`` shows a small value while its items are oversized."""

        def __getitem__(self, key):
            return b"x" * (CHECKPOINT_VALUE_MAX_BYTES + 1)

        def __iter__(self):
            return iter((0,))

        def __len__(self):
            return 1

        def items(self):
            return [(0, b"ok")]

    _path, store, claimed = seeded(lambda db, epoch: claimed_with_follower(db, epoch, follower=False))
    store.checkpoints.register(epoch=EPOCH, admission_id=claimed["admission_id"], generation=claimed["generation"],
                               steps=[effect_step("PR-407", b"merged")], expires_at=EXPIRES, now=NOW)
    with counted_transactions(store.holder()) as counts:
        with pytest.raises(AuthorityRefusal) as exc:
            resume(store, claimed, readbacks=_Shifting())
        assert (exc.value.reason, exc.value.field) == ("invalid_params", "readbacks")
    assert counts == {"write": 0, "read": 0}


def test_an_oversized_child_result_is_not_recovered(seeded, backend, scope_a):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [child_step("d-1")])
        return claimed

    path, store, claimed = seeded(seed)
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    dispatch(store, "d-1", state="completed", result={"answer": "x" * CHECKPOINT_VALUE_MAX_BYTES})
    with counted_transactions(store.holder()) as counts:
        assert resume(store, claimed, epoch=epoch) == ResumeOutcome("hold", 0, "unverified")
    assert counts == {"write": 0} | PRECHECK
    assert _steps(path) == []


def test_failed_review_remediation_is_bounded_and_never_redispatches(seeded, backend, scope_a):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [read_step("inventory"), child_step("review-1")])
        db.store.checkpoints.record(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                    step=0, value=b"items", now=NOW)
        dispatch(db.store, "review-1", state="error", result={"error": "review failed: provider timeout"})
        return claimed

    path, store, claimed = seeded(seed)
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    ledger = dump(path, LEDGER_TABLES)
    assert resume(store, claimed, epoch=epoch) == ResumeOutcome("progress", 0, None)
    assert resume(store, claimed, epoch=epoch) == ResumeOutcome("hold", 1, "failed")
    assert rows(path, "SELECT attempts FROM checkpoint_steps WHERE step=1") == [(1,)]
    assert resume(store, claimed, epoch=epoch) == ResumeOutcome("exhausted", 1, "attempts")
    assert plan_of(store, claimed).exhausted is True
    # Past the bound every resume answers the same step with no write, and the ledger saw one dispatch only.
    with counted_transactions(store.holder()) as counts:
        assert resume(store, claimed, epoch=epoch) == ResumeOutcome("exhausted", 1, "attempts")
    assert counts == {"write": 0} | PRECHECK
    assert dump(path, LEDGER_TABLES) == ledger
    # The barrier holds: the person's Discard still settles the lost turn.
    assert store.admissions.get(admission_id=claimed["admission_id"]).status == "unknown"
    store.admissions.resolve_unknown(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"])
    assert store.admissions.get(admission_id=claimed["admission_id"]).outcome == "interrupted"


def test_provider_timeouts_exhaust_the_live_owners_plan_and_stop_resume(seeded):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [read_step("inventory"), child_step("d-1")])
        db.store.checkpoints.record(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                    step=0, value=b"items", now=NOW)
        dispatch(db.store, "d-1")  # running; every wait on it timed out
        return claimed

    path, store, claimed = seeded(seed)
    admission_id, generation = claimed["admission_id"], claimed["generation"]
    first = store.checkpoints.fail(epoch=EPOCH, admission_id=admission_id, generation=generation, step=1, now=NOW)
    assert first.exhausted is False
    second = store.checkpoints.fail(epoch=EPOCH, admission_id=admission_id, generation=generation, step=1, now=NOW)
    assert second.exhausted is True
    # The live owner's resume stops at the bound (its first unverified child: the read before it is passed over); its claim is untouched.
    assert resume(store, claimed) == ResumeOutcome("exhausted", 1, "attempts")
    assert store.admissions.get(admission_id=admission_id).status == "started"
    # Past the bound a fail counts no third attempt.
    assert store.checkpoints.fail(epoch=EPOCH, admission_id=admission_id, generation=generation, step=1, now=NOW).exhausted
    assert rows(path, "SELECT attempts FROM checkpoint_steps WHERE step=1") == [(2,)]
    # The bound stops automatic work, not the claim: the owner still settles its turn.
    store.admissions.settle(epoch=EPOCH, admission_id=admission_id, generation=generation, outcome="failed")
    assert store.admissions.get(admission_id=admission_id).status == "terminal"


# ── effects ───────────────────────────────────────────────────────────────────


def test_effect_readback_mismatch_counts_an_attempt_and_never_repeats(seeded, backend, scope_a):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [effect_step("PR-407", b"merged")])
        return claimed

    path, store, claimed = seeded(seed)
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    before = dump(path, AUTHORITY_TABLES + LEDGER_TABLES)
    assert resume(store, claimed, epoch=epoch, readbacks={0: b"open"}) == ResumeOutcome("hold", 0, "failed")
    assert resume(store, claimed, epoch=epoch, readbacks={0: b"open"}) == ResumeOutcome("exhausted", 0, "attempts")
    # Even the right readback is not accepted past the bound, and nothing outside the checkpoint tables moved.
    with counted_transactions(store.holder()) as counts:
        assert resume(store, claimed, epoch=epoch, readbacks={0: b"merged"}) == ResumeOutcome("exhausted", 0, "attempts")
    assert counts == {"write": 0} | PRECHECK
    assert dump(path, AUTHORITY_TABLES + LEDGER_TABLES) == before
    assert artifacts_of(store, claimed) == ()


def test_duplicate_attempts_replay_and_a_changed_readback_holds(seeded, backend, scope_a):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [effect_step("PR-407", b"merged")])
        return claimed

    path, store, claimed = seeded(seed)
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    assert resume(store, claimed, epoch=epoch, readbacks={0: b"merged"}) == ResumeOutcome("progress", 0, None)
    before = dump(path, EVERY_TABLE)
    assert resume(store, claimed, epoch=epoch, readbacks={0: b"merged"}) == ResumeOutcome("ready", None, None)
    assert dump(path, EVERY_TABLE) == before
    # Another readback for a recovered step is not the recorded one: held, nothing rewritten.
    assert resume(store, claimed, epoch=epoch, readbacks={0: b"reopened"}) == ResumeOutcome("hold", 0, "unverified")
    assert dump(path, EVERY_TABLE) == before


def test_a_recorded_effect_the_authority_now_contradicts_does_not_advance(seeded):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [effect_step("PR-407", b"merged")])
        db.store.checkpoints.record(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                    step=0, value=b"merged", now=NOW)
        return claimed

    path, store, claimed = seeded(seed)
    before = dump(path, EVERY_TABLE)
    assert resume(store, claimed, readbacks={0: b"pending"}) == ResumeOutcome("hold", 0, "unverified")
    assert dump(path, EVERY_TABLE) == before
    assert resume(store, claimed, readbacks={0: b"merged"}) == ResumeOutcome("progress", 0, None)


def test_readbacks_are_validated_before_any_store_access(seeded):
    _path, store, claimed = seeded(lambda db, epoch: claimed_with_follower(db, epoch, follower=False))
    with counted_transactions(store.holder()) as counts:
        for bad in ({-1: b"x"}, {"0": b"x"}, {0: "text"}, {0: b"x" * (CHECKPOINT_VALUE_MAX_BYTES + 1)}, [(0, b"x")], 7):
            with pytest.raises(AuthorityRefusal) as exc:
                resume(store, claimed, readbacks=bad)
            assert (exc.value.reason, exc.value.field) == ("invalid_params", "readbacks")
        with pytest.raises(AuthorityRefusal) as exc:
            store.checkpoints.resume(epoch=EPOCH, admission_id="", generation=claimed["generation"], now=NOW)
        assert (exc.value.reason, exc.value.field) == ("invalid_params", "admission_id")
        with pytest.raises(AuthorityRefusal) as exc:
            resume(store, claimed, now=float("inf"))
        assert (exc.value.reason, exc.value.field) == ("invalid_params", "now")
    assert counts == {"write": 0, "read": 0}


# ── authority ─────────────────────────────────────────────────────────────────


def test_revoked_plan_holds_and_refuses_further_checkpoints(seeded):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [read_step("inventory")])
        return claimed

    path, store, claimed = seeded(seed)
    admission_id, generation = claimed["admission_id"], claimed["generation"]
    revoked = store.checkpoints.revoke(epoch=EPOCH, admission_id=admission_id, generation=generation, now=NOW)
    assert (revoked.active, revoked.exhausted) == (False, False)
    before = dump(path, EVERY_TABLE)
    assert resume(store, claimed) == ResumeOutcome("hold", None, "inactive")
    with pytest.raises(AuthorityRefusal) as exc:
        store.checkpoints.record(epoch=EPOCH, admission_id=admission_id, generation=generation, step=0, value=b"items", now=NOW)
    assert (exc.value.reason, exc.value.field, exc.value.detail) == ("admission_conflict", "plan", "inactive")
    assert dump(path, EVERY_TABLE) == before
    # Only the current owner revokes, and only the plan's own claim.
    with pytest.raises(FenceStale) as stale:
        store.checkpoints.revoke(epoch=EPOCH + 1, admission_id=admission_id, generation=generation, now=NOW)
    assert stale.value.kind is StaleFenceKind.STALE_EPOCH
    with pytest.raises(FenceStale) as moved:
        store.checkpoints.revoke(epoch=EPOCH, admission_id=admission_id, generation=generation + 1, now=NOW)
    assert moved.value.kind is StaleFenceKind.STALE_GENERATION


def test_expired_plan_holds(seeded):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [read_step("inventory")], expires=NOW - 1, now=NOW - 3)
        db.store.checkpoints.record(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                    step=0, value=b"items", now=NOW - 2)
        return claimed

    path, store, claimed = seeded(seed)
    before = dump(path, EVERY_TABLE)
    with counted_transactions(store.holder()) as counts:
        assert resume(store, claimed) == ResumeOutcome("hold", None, "expired")
    assert counts == {"write": 0} | PRECHECK
    assert dump(path, EVERY_TABLE) == before


def test_a_plan_expiring_between_the_precheck_and_the_write_holds_there(seeded, monkeypatch):
    path, store, claimed = seeded(lambda db, epoch: claimed_with_follower(db, epoch, follower=False))
    store.checkpoints.register(epoch=EPOCH, admission_id=claimed["admission_id"], generation=claimed["generation"],
                               steps=[read_step("inventory")], expires_at=NOW + 3600.0, now=NOW)
    store.checkpoints.record(epoch=EPOCH, admission_id=claimed["admission_id"], generation=claimed["generation"],
                             step=0, value=b"items", now=NOW)
    entered = expiring_write(store.holder(), monkeypatch, NOW + 3600.0)
    before = dump(path, EVERY_TABLE)
    # The precheck saw a live plan; inside the write the clock had moved past its expiry, so the step held there.
    assert store.checkpoints.resume(epoch=EPOCH, admission_id=claimed["admission_id"], generation=claimed["generation"]) == (
        ResumeOutcome("hold", None, "expired"))
    assert entered == [True]
    assert dump(path, EVERY_TABLE) == before


def test_historical_admission_without_a_plan_is_untouched_and_never_read(seeded, backend, scope_a):
    path, store, claimed = seeded(lambda db, epoch: claimed_with_follower(db, epoch))
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    before = dump(path, EVERY_TABLE)
    admission_id, generation = claimed["admission_id"], claimed["generation"]
    statements = []
    holder = store.holder()
    read = holder._read_ctx

    @contextmanager
    def traced_read(*args, **kwargs):
        with read(*args, **kwargs) as conn:  # the snapshot's pooled lease is None without WAL; the decision's read is traced
            if conn is None:
                yield None
                return
            conn.set_trace_callback(statements.append)
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)

    holder._read_ctx = traced_read
    assert resume(store, claimed, epoch=epoch) == ResumeOutcome("hold", None, "no_plan")
    # The epoch fence and the plan's absence are all it learned: no admission row, no tombstone.
    assert any("runtime_epoch" in sql for sql in statements)
    assert any("checkpoint_plans" in sql for sql in statements)
    assert not any("session_admissions" in sql or "state_meta" in sql for sql in statements), statements
    assert store.checkpoints.plan(admission_id=admission_id, owner_epoch=EPOCH, generation=generation) is None
    assert artifacts_of(store, claimed) == ()
    assert dump(path, EVERY_TABLE) == before


def test_already_published_result_holds_and_is_never_resumed(seeded, backend, scope_a):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [read_step("inventory")])
        db.store.checkpoints.record(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                    step=0, value=b"items", now=NOW)
        return claimed

    path, store, claimed = seeded(seed)
    admission_id, generation = claimed["admission_id"], claimed["generation"]
    store.admissions.settle(epoch=EPOCH, admission_id=admission_id, generation=generation, outcome="completed", result={"answer": 42})
    assert resume(store, claimed) == ResumeOutcome("hold", None, "published")
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 0
    before = dump(path, EVERY_TABLE)
    assert resume(store, claimed, epoch=epoch) == ResumeOutcome("hold", None, "published")
    assert dump(path, EVERY_TABLE) == before
    assert store.admissions.settled_result(admission_id=admission_id).result == {"answer": 42}


def test_tampered_plan_is_held(seeded):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [read_step("inventory")])
        db.store.checkpoints.record(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                    step=0, value=b"items", now=NOW)
        return claimed

    path, store, claimed = seeded(seed)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE checkpoint_plans SET expires_at=expires_at+86400")
    with counted_transactions(store.holder()) as counts:
        assert resume(store, claimed) == ResumeOutcome("hold", None, "provenance")
    assert counts == {"write": 0} | PRECHECK
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE checkpoint_plans SET steps_json=?, expires_at=expires_at-86400",
                     (json.dumps([["read", "inventory", None], ["child", "smuggled", None]]),))
    assert resume(store, claimed) == ResumeOutcome("hold", None, "provenance")
    # Each malformed shape on its own: not JSON, not a list, a two-field row, an unhashable field, a repeated step,
    # a child with a digest — every one holds as provenance with nothing written and reads as no plan.
    for text in ("{not json", json.dumps({"a": 1}), json.dumps([["read", "inventory"]]),
                 json.dumps([["read", ["inventory"], None]]),
                 json.dumps([["read", "inventory", None], ["read", "inventory", None]]), json.dumps([["child", "d", "0" * 64]])):
        with sqlite3.connect(path) as conn:
            conn.execute("UPDATE checkpoint_plans SET steps_json=?", (text,))
        with counted_transactions(store.holder()) as counts:
            assert resume(store, claimed) == ResumeOutcome("hold", None, "provenance"), text
        assert counts == {"write": 0} | PRECHECK, text
        assert plan_of(store, claimed) is None, text
        assert artifacts_of(store, claimed) == (), text
    assert _steps(path) == [(0, "recorded")]


def test_an_unrecorded_read_is_lost_not_redone_and_never_bars_the_children_behind_it(seeded, backend, scope_a):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [read_step("inventory"), child_step("d-1"), read_step("orders"), child_step("d-2")])
        dispatch(db.store, "d-1", state="completed", result=CHILD_RESULT)
        dispatch(db.store, "d-2", state="completed", result={"answer": "second"})
        return claimed

    path, store, claimed = seeded(seed)
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    # The reads nobody recorded hold nothing: each child behind them is recovered, and the plan is ready without them.
    assert resume(store, claimed, epoch=epoch) == ResumeOutcome("progress", 1, None)
    assert resume(store, claimed, epoch=epoch) == ResumeOutcome("progress", 3, None)
    assert resume(store, claimed, epoch=epoch) == ResumeOutcome("ready", None, None)
    assert [(a.step, a.kind) for a in artifacts_of(store, claimed)] == [(1, "child"), (3, "child")]
    assert _steps(path) == [(1, "recovered"), (3, "recovered")]


def test_a_started_claim_of_another_owner_is_left_alone(seeded, backend, scope_a):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [read_step("inventory")])
        db.store.checkpoints.record(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                    step=0, value=b"items", now=NOW)
        return claimed

    path, store, claimed = seeded(seed)
    admission_id, generation = claimed["admission_id"], claimed["generation"]
    epoch = restart(store, backend, scope_a)  # the takeover, before boot recovery fenced the claim
    before = dump(path, EVERY_TABLE)
    assert resume(store, claimed, epoch=epoch) == ResumeOutcome("hold", None, "live_owner")
    # The live owner's plan is not the new owner's to revoke either.
    with pytest.raises(FenceStale) as live:
        store.checkpoints.revoke(epoch=epoch, admission_id=admission_id, generation=generation, now=NOW)
    assert live.value.kind is StaleFenceKind.STALE_GENERATION
    assert dump(path, EVERY_TABLE) == before
    # The lost owner's epoch is fenced, and the plan's claim is the only one resumed: another generation is no plan
    # of this admission's at all, so nothing of the admission is read for it either.
    with pytest.raises(FenceStale):
        resume(store, claimed, epoch=EPOCH)
    with pytest.raises(FenceStale):
        store.checkpoints.record(epoch=EPOCH, admission_id=admission_id, generation=generation, step=1, value=b"x", now=NOW)
    with counted_transactions(store.holder()) as counts:
        assert store.checkpoints.resume(epoch=epoch, admission_id=admission_id, generation=generation + 1, now=NOW) == (
            ResumeOutcome("hold", None, "no_plan"))
    assert counts == {"write": 0} | PRECHECK


def test_resume_is_one_write_and_rolls_back(seeded, backend, scope_a):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, claimed, [read_step("a"), read_step("b")])
        for step, value in enumerate((b"one", b"two")):
            db.store.checkpoints.record(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                        step=step, value=value, now=NOW)
        return claimed

    path, store, claimed = seeded(seed)
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    with counted_transactions(store.holder()) as counts:
        assert resume(store, claimed, epoch=epoch) == ResumeOutcome("progress", 0, None)
    assert counts == {"write": 1} | PRECHECK
    before = dump(path, EVERY_TABLE)
    with failing_write(store.holder()):
        with pytest.raises(InjectedFailure):
            resume(store, claimed, epoch=epoch)
    assert dump(path, EVERY_TABLE) == before
    assert _steps(path) == [(0, "recovered"), (1, "recorded")]
    # The refused write left the step open: the next resume takes it.
    assert resume(store, claimed, epoch=epoch) == ResumeOutcome("progress", 1, None)


# ── concurrency ───────────────────────────────────────────────────────────────


def _concurrent_seed(db, epoch):
    claimed = claimed_with_follower(db, epoch, follower=False)
    register_plan(db, claimed, [read_step("a"), read_step("b"), child_step("d-1")])
    for step, value in enumerate((b"one", b"two")):
        db.store.checkpoints.record(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                    step=step, value=value, now=NOW)
    dispatch(db.store, "d-1", state="completed", result=CHILD_RESULT)
    return claimed


def test_concurrent_resumers_in_one_process_advance_each_step_once(seeded, backend, scope_a, tmp_path):
    path, store, claimed = seeded(_concurrent_seed)
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    # Both resumers pass their precheck before either enters a write: each then finds the other's step in place.
    markers = {}
    first_write_barrier(store.holder(), lambda: markers[threading.get_ident()])
    start = threading.Barrier(3)
    outcomes, errors = [], []

    def resumer(name):
        markers[threading.get_ident()] = (str(tmp_path / f"{name}.ready"), str(tmp_path / f"{'b' if name == 'a' else 'a'}.ready"))
        try:
            start.wait()
            outcomes.append(_resume_all(store, claimed, epoch=epoch))
        except Exception as exc:  # health: allow BLE001 -- re-raised in the main thread
            errors.append(exc)

    threads = [threading.Thread(target=resumer, args=(name,), name=f"resumer-{name}") for name in ("a", "b")]
    for thread in threads:
        thread.start()
    start.wait()
    for thread in threads:
        thread.join(timeout=120)
        assert not thread.is_alive()
    assert not errors, errors
    assert len(outcomes) == 2
    progressed = sorted(outcome.step for run in outcomes for outcome in run if outcome.status == "progress")
    assert progressed == [0, 1, 2]
    assert _steps(path) == [(0, "recovered"), (1, "recovered"), (2, "recovered")]
    assert rows(path, "SELECT COUNT(*) FROM async_delegations") == [(1,)]


def _resume_loop(path: str, profile_dir: str, name: str, admission_id: str, generation: int, epoch: int, out: str,
                 mine: str, theirs: str) -> None:
    from persistence import ProfileScope
    from persistence.sqlite import SQLiteBackend

    from tests.persistence_sqlite.authority._checkpoint_support import first_write_barrier

    scope = ProfileScope(profile_dir=Path(profile_dir), name=name)
    store = SQLiteBackend({scope.hermes_home_key: Path(path)}).open(scope)
    first_write_barrier(store.holder(), lambda: (mine, theirs))
    outcomes = []
    for _ in range(8):
        outcome = store.checkpoints.resume(epoch=epoch, admission_id=admission_id, generation=generation, now=NOW)
        outcomes.append([outcome.status, outcome.step, outcome.reason])
        if outcome.status != "progress":
            break
    Path(out).write_text(json.dumps(outcomes))


def test_concurrent_resumers_across_processes_advance_each_step_once(seeded, backend, scope_a, tmp_path):
    path, store, claimed = seeded(_concurrent_seed)
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    out = tmp_path / "other-owner-outcomes.json"
    mine, theirs = str(tmp_path / "mine"), str(tmp_path / "theirs")
    first_write_barrier(store.holder(), lambda: (mine, theirs))
    other = multiprocessing.get_context("spawn").Process(target=_resume_loop, args=(
        str(path), str(scope_a.profile_dir), scope_a.name, claimed["admission_id"], claimed["generation"], epoch, str(out),
        theirs, mine))
    other.start()
    try:
        mine = _resume_all(store, claimed, epoch=epoch)
    finally:
        other.join(timeout=180)
    assert other.exitcode == 0, out.read_text() if out.exists() else "the other resumer wrote nothing"
    theirs = [ResumeOutcome(status, step, reason) for status, step, reason in json.loads(out.read_text())]
    progressed = sorted(outcome.step for outcome in mine + theirs if outcome.status == "progress")
    assert progressed == [0, 1, 2]
    assert all(outcome.status in ("progress", "ready") for outcome in mine + theirs)
    assert _steps(path) == [(0, "recovered"), (1, "recovered"), (2, "recovered")]
