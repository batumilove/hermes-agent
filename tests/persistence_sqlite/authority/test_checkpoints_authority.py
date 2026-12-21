"""The live claim holder is the only producer: ``register`` binds the plan to the started claim under the epoch fence,
``record`` writes each verified checkpoint in order under the same fence, ``fail`` bounds the attempts and ``revoke``
ends the plan's authority. An exact retry replays; anything else conflicts, and nothing is written on a refusal."""

from __future__ import annotations

import hashlib
import json
import time

import pytest

from persistence import AuthorityRefusal, FenceStale
from persistence.authority.checkpoints import (
    CHECKPOINT_MAX_ATTEMPTS, CHECKPOINT_PLAN_MAX_STEPS, CHECKPOINT_VALUE_MAX_BYTES, CheckpointStep, ResumeOutcome,
    plan_provenance)
from persistence.core.errors import StaleFenceKind
from tests.persistence_sqlite.authority._admission_support import EPOCH, InjectedFailure, admit, claim, failing_write, settle
from tests.persistence_sqlite.authority._checkpoint_support import (
    CHECKPOINT_TABLES, CHILD_RESULT, EXPIRES, LEDGER_TABLES, NOW, SESSION, child_step, claimed_with_follower, complete_child, dispatch,
    effect_step, expiring_write, read_step, register_plan, restart, rows)
from tests.persistence_sqlite.authority._support import AUTHORITY_TABLES, counted_transactions, dump

EVERY_TABLE = AUTHORITY_TABLES + CHECKPOINT_TABLES + LEDGER_TABLES
#: A read-first decision costs two read contexts: the snapshot lease and the decision's own read inside it.
PRECHECK = {"read": 2}
CHILD_BYTES = json.dumps(CHILD_RESULT).encode()


def _one_claim(db, epoch):
    return claimed_with_follower(db, epoch, follower=False)


def _one_claim_with_plan(steps):
    def seed(db, epoch):
        claimed = _one_claim(db, epoch)
        register_plan(db, claimed, steps)
        return claimed
    return seed


def _register(store, claimed, **changes):
    call = dict(epoch=EPOCH, admission_id=claimed["admission_id"], generation=claimed["generation"],
                steps=[read_step("inventory")], expires_at=EXPIRES, now=NOW) | changes
    return store.checkpoints.register(**call)


def _plan(store, claimed, **changes):
    return store.checkpoints.plan(**(dict(admission_id=claimed["admission_id"], owner_epoch=EPOCH,
                                          generation=claimed["generation"]) | changes))


# ── register ──────────────────────────────────────────────────────────────────


def test_register_binds_the_plan_to_the_live_claim(seeded):
    def seed(db, epoch):
        claimed = _one_claim(db, epoch)
        steps = [read_step("inventory"), child_step("d-1"), effect_step("PR-407", b"merged")]
        plan, created = register_plan(db, claimed, steps)
        assert (created, plan.admission_id, plan.owner_epoch, plan.generation, plan.scope) == (
            True, claimed["admission_id"], epoch, claimed["generation"], SESSION)
        assert (plan.steps, plan.max_attempts, plan.expires_at, plan.registered_at) == (tuple(steps), 2, EXPIRES, NOW)
        assert (plan.active, plan.exhausted, plan.producer) == (True, False, "owner")
        # Provenance is the digest of everything the plan claims, bound to the producer that registered it.
        assert plan.provenance == plan_provenance(
            admission_id=claimed["admission_id"], owner_epoch=epoch, generation=claimed["generation"], scope=SESSION,
            steps=tuple(steps), max_attempts=2, expires_at=EXPIRES, producer="owner", registered_at=NOW)
        return claimed

    _path, store, claimed = seeded(seed)
    assert _plan(store, claimed).provenance
    # The plan is a row of its own beside the admission it was produced under; the admission did not move.
    assert store.admissions.get(admission_id=claimed["admission_id"]).status == "started"
    with store.holder()._read_ctx() as conn:
        assert conn.execute("SELECT COUNT(*) FROM checkpoint_plans").fetchone()[0] == 1


def test_register_is_one_write_and_rolls_back(seeded):
    path, store, claimed = seeded(_one_claim)
    before = dump(path, EVERY_TABLE)
    with failing_write(store.holder()):
        with pytest.raises(InjectedFailure):
            _register(store, claimed)
    assert dump(path, EVERY_TABLE) == before
    with counted_transactions(store.holder()) as counts:
        _register(store, claimed)
    assert counts == {"write": 1} | PRECHECK
    assert _plan(store, claimed) is not None


def test_register_replays_exactly_and_conflicts_otherwise(seeded):
    _path, store, claimed = seeded(_one_claim)
    first, created = _register(store, claimed)
    assert created is True
    with counted_transactions(store.holder()) as counts:
        again, created = _register(store, claimed, now=NOW + 1)
    assert (created, again) == (False, first)
    assert counts == {"write": 0} | PRECHECK
    for change in ({"steps": [read_step("other")]}, {"expires_at": EXPIRES + 1}, {"max_attempts": 1}):
        with pytest.raises(AuthorityRefusal) as exc:
            _register(store, claimed, **change)
        assert (exc.value.reason, exc.value.field) == ("admission_conflict", next(iter(change)))


def test_register_replay_requires_the_live_claim(seeded):
    _path, store, claimed = seeded(_one_claim)
    _register(store, claimed)
    # The owner's own settlement failed: the row is unknown under the same epoch, so even its exact retry is refused.
    assert store.admissions.mark_unknown(epoch=EPOCH, admission_id=claimed["admission_id"], generation=claimed["generation"]) == "unknown"
    with pytest.raises(FenceStale) as exc:
        _register(store, claimed)
    assert exc.value.kind is StaleFenceKind.STALE_GENERATION


@pytest.mark.parametrize("change, field", [
    ({"steps": []}, "steps"),
    ({"steps": [read_step(f"s{i}") for i in range(CHECKPOINT_PLAN_MAX_STEPS + 1)]}, "steps"),
    ({"steps": [read_step("a"), read_step("a")]}, "steps"),
    ({"steps": [CheckpointStep("terminal", "rm -rf", None)]}, "kind"),
    ({"steps": [CheckpointStep("read", "", None)]}, "name"),
    ({"steps": [CheckpointStep("read", "x" * 300, None)]}, "name"),
    ({"steps": [CheckpointStep("read", "a", "not-hex")]}, "digest"),
    ({"steps": [CheckpointStep("child", "d-1", "0" * 64)]}, "digest"),
    ({"steps": [CheckpointStep("effect", "PR-407", None)]}, "digest"),
    ({"expires_at": NOW}, "expires_at"),
    ({"expires_at": float("nan")}, "expires_at"),
    ({"max_attempts": 0}, "max_attempts"),
    ({"max_attempts": CHECKPOINT_MAX_ATTEMPTS + 1}, "max_attempts"),
    ({"admission_id": ""}, "admission_id"),
    ({"admission_id": 42}, "admission_id"),
])
def test_register_refuses_malformed_plans(seeded, change, field):
    _path, store, claimed = seeded(_one_claim)
    with pytest.raises(AuthorityRefusal) as exc:
        _register(store, claimed, **change)
    assert (exc.value.reason, exc.value.field) == ("invalid_params", field)
    assert _plan(store, claimed) is None


def test_register_requires_the_live_claim(seeded, backend, scope_a):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch)
        return {"claimed": claimed, "follower": db.store.admissions.find(principal_id="p", session_id=SESSION, request_id="req-2")}
    _path, store, v = seeded(seed)
    claimed, follower = v["claimed"], v["follower"]
    # A queued row, another generation and a stale epoch are refused before anything is written.
    with pytest.raises(FenceStale) as queued:
        _register(store, {"admission_id": follower.admission_id, "generation": claimed["generation"]})
    assert queued.value.kind is StaleFenceKind.STALE_GENERATION
    with pytest.raises(FenceStale) as moved:
        _register(store, claimed, generation=claimed["generation"] + 1)
    assert moved.value.kind is StaleFenceKind.STALE_GENERATION
    with pytest.raises(FenceStale) as stale:
        _register(store, claimed, epoch=EPOCH + 1)
    assert stale.value.kind is StaleFenceKind.STALE_EPOCH
    with pytest.raises(AuthorityRefusal) as missing:
        _register(store, {"admission_id": "no-such-admission", "generation": 1})
    assert missing.value.reason == "not_found"
    assert _plan(store, claimed) is None
    # After the restart the lost claim is nobody's to register under.
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    with pytest.raises(FenceStale) as lost:
        _register(store, claimed, epoch=epoch)
    assert lost.value.kind is StaleFenceKind.STALE_GENERATION


def test_register_reads_the_clock_inside_each_transaction(seeded, monkeypatch):
    _path, store, claimed = seeded(_one_claim)
    entered = expiring_write(store.holder(), monkeypatch, NOW + 3600.0)  # the plan expires once the write is open
    with pytest.raises(AuthorityRefusal) as exc:
        _register(store, claimed, expires_at=NOW + 3600.0, now=None)
    assert (exc.value.reason, exc.value.field) == ("invalid_params", "expires_at")
    assert entered == [True]
    assert _plan(store, claimed) is None


# ── record ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("foreign", [True, False])
def test_record_refuses_a_foreign_or_oversized_child_result(seeded, foreign):
    _, store, claimed = seeded(_one_claim_with_plan([child_step("d-1")]))
    dispatch(store, "d-1", session="other-session" if foreign else SESSION, state="completed",
             result=CHILD_RESULT if foreign else {"answer": "x" * CHECKPOINT_VALUE_MAX_BYTES})
    with pytest.raises(AuthorityRefusal) as exc:
        store.checkpoints.record(epoch=EPOCH, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                 step=0, now=NOW)
    assert (exc.value.reason, exc.value.field) == ("admission_conflict", "ledger")
    if foreign:
        assert exc.value.detail == "delegation d-1 is not bound to the plan's session"


def test_record_writes_verified_checkpoints_in_order_under_the_live_claim(seeded, backend, scope_a):
    _path, store, claimed = seeded(_one_claim_with_plan([read_step("inventory", b"items"), child_step("d-1")]))
    admission_id, generation = claimed["admission_id"], claimed["generation"]

    def record(step, value=None, **changes):
        return store.checkpoints.record(**(dict(epoch=EPOCH, admission_id=admission_id, generation=generation, step=step,
                                                value=value, now=NOW) | changes))

    # A child's checkpoint waits for the children before it (the ledger answers for the read before it: a read's
    # value is its own and never holds the step behind it), and a wrong or too large value is refused.
    with pytest.raises(AuthorityRefusal) as exc:
        record(1)
    assert (exc.value.reason, exc.value.field) == ("admission_conflict", "ledger")
    with pytest.raises(AuthorityRefusal) as exc:
        record(0, b"other")
    assert (exc.value.reason, exc.value.field) == ("admission_conflict", "digest")
    with pytest.raises(AuthorityRefusal) as exc:
        record(0, b"x" * (CHECKPOINT_VALUE_MAX_BYTES + 1))
    assert exc.value.reason == "invalid_params"
    assert store.holder()._read_one("SELECT COUNT(*) FROM checkpoint_steps")[0] == 0
    # The verified read is one write; its exact retry replays without one.
    with counted_transactions(store.holder()) as counts:
        first = record(0, b"items")
    assert (first.step, first.kind, first.name, first.state, first.digest, first.attempts) == (
        0, "read", "inventory", "recorded", hashlib.sha256(b"items").hexdigest(), 0)
    assert counts == {"write": 1} | PRECHECK
    with counted_transactions(store.holder()) as counts:
        assert record(0, b"items") == first
    assert counts == {"write": 0} | PRECHECK
    with pytest.raises(AuthorityRefusal) as exc:
        record(0, b"another")
    assert (exc.value.reason, exc.value.field) == ("admission_conflict", "value")
    # A child records only what the delegation ledger completed from the plan's own session.
    dispatch(store, "d-1")
    with pytest.raises(AuthorityRefusal) as exc:
        record(1)
    assert (exc.value.reason, exc.value.field) == ("admission_conflict", "ledger")
    complete_child(store, "d-1", result=CHILD_RESULT)
    recorded = record(1)
    assert (recorded.state, recorded.digest) == ("recorded", hashlib.sha256(CHILD_BYTES).hexdigest())
    # A read takes a value and a child takes none.
    with pytest.raises(AuthorityRefusal) as exc:
        record(1, b"items")
    assert (exc.value.reason, exc.value.field) == ("invalid_params", "value")
    # After the restart the lost claim is fenced: the old epoch is stale and the new one holds no claim.
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    with pytest.raises(FenceStale) as stale:
        record(1)
    assert stale.value.kind is StaleFenceKind.STALE_EPOCH
    with pytest.raises(FenceStale) as lost:
        record(1, epoch=epoch)
    assert lost.value.kind is StaleFenceKind.STALE_GENERATION


def test_record_rolls_back_with_the_ledger_read(seeded):
    path, store, claimed = seeded(_one_claim_with_plan([child_step("d-1")]))
    dispatch(store, "d-1", state="completed", result=CHILD_RESULT)
    before = dump(path, EVERY_TABLE)
    with failing_write(store.holder()):
        with pytest.raises(InjectedFailure):
            store.checkpoints.record(epoch=EPOCH, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                     step=0, now=NOW)
    assert dump(path, EVERY_TABLE) == before


def test_record_and_fail_refuse_an_expired_plan(seeded):
    def seed(db, epoch):
        claimed = _one_claim(db, epoch)
        register_plan(db, claimed, [read_step("inventory")], expires=NOW + 10, now=NOW)
        return claimed
    _path, store, claimed = seeded(seed)
    admission_id, generation = claimed["admission_id"], claimed["generation"]
    for call in (lambda: store.checkpoints.record(epoch=EPOCH, admission_id=admission_id, generation=generation, step=0,
                                                  value=b"items", now=NOW + 11),
                 lambda: store.checkpoints.fail(epoch=EPOCH, admission_id=admission_id, generation=generation, step=0,
                                                now=NOW + 11)):
        with pytest.raises(AuthorityRefusal) as exc:
            call()
        assert (exc.value.reason, exc.value.field, exc.value.detail) == ("admission_conflict", "plan", "expired")
    assert store.holder()._read_one("SELECT COUNT(*) FROM checkpoint_steps")[0] == 0


# ── fail ──────────────────────────────────────────────────────────────────────


def test_fail_counts_attempts_per_step_and_exhausts_at_the_bound(seeded):
    def seed(db, epoch):
        claimed = _one_claim(db, epoch)
        register_plan(db, claimed, [read_step("a"), read_step("b"), read_step("c")], max_attempts=CHECKPOINT_MAX_ATTEMPTS)
        for step, value in enumerate((b"one", b"two")):
            db.store.checkpoints.record(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                        step=step, value=value, now=NOW)
        return claimed

    _path, store, claimed = seeded(seed)
    admission_id, generation = claimed["admission_id"], claimed["generation"]

    def fail(step, **changes):
        return store.checkpoints.fail(**(dict(epoch=EPOCH, admission_id=admission_id, generation=generation, step=step,
                                              now=NOW) | changes))

    with pytest.raises(AuthorityRefusal) as exc:
        fail(0)
    assert (exc.value.reason, exc.value.field) == ("admission_conflict", "step")
    with pytest.raises(AuthorityRefusal) as exc:
        fail(3)
    assert exc.value.reason == "invalid_params"
    first = fail(2)
    assert (first.exhausted, first.active) == (False, True)
    assert store.holder()._read_one("SELECT attempts FROM checkpoint_steps WHERE step=2")[0] == 1
    second = fail(2)
    assert (second.exhausted, second.active) == (True, True)
    assert store.holder()._read_one("SELECT attempts FROM checkpoint_steps WHERE step=2")[0] == CHECKPOINT_MAX_ATTEMPTS
    with counted_transactions(store.holder()) as counts:
        assert fail(2).exhausted is True
    assert counts == {"write": 0} | PRECHECK
    # The bound closes the plan to the owner too: no further checkpoint lands on an exhausted plan.
    with pytest.raises(AuthorityRefusal) as exc:
        store.checkpoints.record(epoch=EPOCH, admission_id=admission_id, generation=generation, step=2, value=b"three", now=NOW)
    assert (exc.value.reason, exc.value.field, exc.value.detail) == ("admission_conflict", "plan", "exhausted")


def test_fail_takes_only_the_next_open_step(seeded):
    _path, store, claimed = seeded(_one_claim_with_plan([child_step("d-1"), child_step("d-2")]))
    admission_id, generation = claimed["admission_id"], claimed["generation"]
    # Step one with the child before it untouched is not the next open step (a read before it would not block it).
    with pytest.raises(AuthorityRefusal) as exc:
        store.checkpoints.fail(epoch=EPOCH, admission_id=admission_id, generation=generation, step=1, now=NOW)
    assert (exc.value.reason, exc.value.field) == ("admission_conflict", "step")
    assert store.holder()._read_one("SELECT COUNT(*) FROM checkpoint_steps")[0] == 0


# ── extend ────────────────────────────────────────────────────────────────────


def _extend(store, claimed, steps, **changes):
    return store.checkpoints.extend(**(dict(epoch=EPOCH, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                            steps=steps, now=NOW) | changes))


def test_extend_appends_to_the_live_plan_and_the_resume_crosses_the_new_steps(seeded, backend, scope_a):
    def seed(db, epoch):
        claimed = _one_claim(db, epoch)
        plan, _created = register_plan(db, claimed, [child_step("d-1")])
        return claimed, plan

    path, store, (claimed, plan) = seeded(seed)
    admission_id, generation = claimed["admission_id"], claimed["generation"]
    # A second child is dispatched while the first still runs: the plan grows in order, nothing is recorded yet.
    dispatch(store, "d-1")
    with counted_transactions(store.holder()) as counts:
        grown = _extend(store, claimed, [child_step("d-2"), read_step("inventory")])
    assert counts == {"write": 1} | PRECHECK
    assert [step.name for step in grown.steps] == ["d-1", "d-2", "inventory"]
    assert (grown.registered_at, grown.producer, grown.expires_at) == (plan.registered_at, plan.producer, plan.expires_at)
    # Provenance is recomputed over the whole plan: the resume below proves it still verifies.
    assert grown.provenance != plan.provenance
    assert grown.provenance == plan_provenance(
        admission_id=admission_id, owner_epoch=EPOCH, generation=generation, scope=SESSION, steps=grown.steps,
        max_attempts=2, expires_at=EXPIRES, producer="owner", registered_at=plan.registered_at)
    # The exact retry replays without a write.
    with counted_transactions(store.holder()) as counts:
        assert _extend(store, claimed, [child_step("d-2"), read_step("inventory")]) == grown
    assert counts == {"write": 0} | PRECHECK
    # Both children complete and the owner is lost: the restart recovers each step by its own evidence.
    complete_child(store, "d-1", result=CHILD_RESULT)
    dispatch(store, "d-2", state="completed", result={"answer": "second", "task_index": 1})
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    outcomes = []
    for _ in range(5):
        outcome = store.checkpoints.resume(epoch=epoch, admission_id=admission_id, generation=generation, now=NOW)
        outcomes.append(outcome)
        if outcome.status != "progress":
            break
    # The read nobody recorded is lost, not redone and not a bar: the plan is ready without it.
    assert outcomes == [ResumeOutcome("progress", 0, None), ResumeOutcome("progress", 1, None), ResumeOutcome("ready", None, None)]
    assert [a.kind for a in store.checkpoints.artifacts(admission_id=admission_id, owner_epoch=EPOCH, generation=generation)] == ["child", "child"]
    # An edited appended step no longer carries the plan's provenance.
    import sqlite3
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE checkpoint_plans SET steps_json=?", (json.dumps([["child", "d-1", None], ["child", "d-9", None]]),))
    assert store.checkpoints.resume(epoch=epoch, admission_id=admission_id, generation=generation, now=NOW) == ResumeOutcome("hold", None, "provenance")


def test_extend_refuses_what_register_would(seeded, backend, scope_a):
    _path, store, claimed = seeded(_one_claim_with_plan([read_step("a"), read_step("b")]))
    admission_id, generation = claimed["admission_id"], claimed["generation"]
    # Nothing to append, a malformed step, or more steps than a plan may hold.
    for steps, field in (([], "steps"), ([CheckpointStep("terminal", "rm", None)], "kind"),
                         ([read_step(f"n{i}") for i in range(CHECKPOINT_PLAN_MAX_STEPS)], "steps")):
        with pytest.raises(AuthorityRefusal) as exc:
            _extend(store, claimed, steps)
        assert (exc.value.reason, exc.value.field) == ("invalid_params", field), steps
    # A (kind, name) the plan already holds is a conflict, not a second step (a list that is the plan's own tail is
    # the retry of the append that produced it, and replays).
    with pytest.raises(AuthorityRefusal) as exc:
        _extend(store, claimed, [read_step("a")])
    assert (exc.value.reason, exc.value.field) == ("admission_conflict", "steps")
    # A row that is not a live claim (queued behind the plan's), a stale epoch, another generation.
    other = store.admissions.admit(epoch=EPOCH, principal_id="p2", session_id=SESSION, request_id="req-2",
                                   payload={"text": "req-2"})[0]
    with pytest.raises(FenceStale) as queued:
        _extend(store, {"admission_id": other.admission_id, "generation": other.generation}, [read_step("x")])
    assert queued.value.kind is StaleFenceKind.STALE_GENERATION
    with pytest.raises(FenceStale) as stale:
        _extend(store, claimed, [read_step("x")], epoch=EPOCH + 1)
    assert stale.value.kind is StaleFenceKind.STALE_EPOCH
    with pytest.raises(FenceStale) as moved:
        _extend(store, {"admission_id": claimed["admission_id"], "generation": generation + 1}, [read_step("x")])
    assert moved.value.kind is StaleFenceKind.STALE_GENERATION
    # An inactive plan takes nothing more.
    store.checkpoints.revoke(epoch=EPOCH, admission_id=admission_id, generation=generation, now=NOW)
    with pytest.raises(AuthorityRefusal) as exc:
        _extend(store, claimed, [read_step("x")])
    assert (exc.value.reason, exc.value.field, exc.value.detail) == ("admission_conflict", "plan", "inactive")


def test_extend_on_a_live_claim_without_a_plan_is_not_found(seeded):
    _path, store, claimed = seeded(_one_claim)
    with pytest.raises(AuthorityRefusal) as exc:
        _extend(store, claimed, [read_step("x")])
    assert (exc.value.reason, exc.value.field) == ("not_found", "plan")


def test_extend_requires_the_live_claim(seeded, backend, scope_a):
    _path, store, claimed = seeded(_one_claim_with_plan([read_step("a")]))
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    with pytest.raises(FenceStale) as lost:
        _extend(store, claimed, [read_step("x")], epoch=epoch)
    assert lost.value.kind is StaleFenceKind.STALE_GENERATION


# ── revoke ────────────────────────────────────────────────────────────────────


def test_revoke_is_one_write_and_replays(seeded):
    _path, store, claimed = seeded(_one_claim)
    _register(store, claimed)
    with counted_transactions(store.holder()) as counts:
        revoked = store.checkpoints.revoke(epoch=EPOCH, admission_id=claimed["admission_id"], generation=claimed["generation"], now=NOW)
    assert (revoked.active, revoked.exhausted) == (False, False)
    assert counts == {"write": 1} | PRECHECK
    with counted_transactions(store.holder()) as counts:
        assert store.checkpoints.revoke(epoch=EPOCH, admission_id=claimed["admission_id"], generation=claimed["generation"], now=NOW) == revoked
    assert counts == {"write": 0} | PRECHECK
    with pytest.raises(FenceStale) as moved:
        store.checkpoints.revoke(epoch=EPOCH, admission_id=claimed["admission_id"], generation=claimed["generation"] + 1, now=NOW)
    assert moved.value.kind is StaleFenceKind.STALE_GENERATION


# ── reads ─────────────────────────────────────────────────────────────────────


def test_plan_and_artifact_reads_are_scoped_to_the_full_claim(seeded):
    def seed(db, epoch):
        claimed = claimed_with_follower(db, epoch)
        register_plan(db, claimed, [read_step("inventory")])
        return claimed
    _path, store, claimed = seeded(seed)
    admission_id, generation = claimed["admission_id"], claimed["generation"]
    follower = store.admissions.find(principal_id="p", session_id=SESSION, request_id="req-2")
    # The same admission and generation under another owner epoch is another claim's plan, never this one's.
    assert store.checkpoints.plan(admission_id=follower.admission_id, owner_epoch=EPOCH, generation=follower.generation) is None
    assert store.checkpoints.plan(admission_id=admission_id, owner_epoch=EPOCH + 1, generation=generation) is None
    assert store.checkpoints.plan(admission_id=admission_id, owner_epoch=EPOCH, generation=generation + 1) is None
    assert store.checkpoints.artifacts(admission_id=admission_id, owner_epoch=EPOCH, generation=generation) == ()
    store.checkpoints.record(epoch=EPOCH, admission_id=admission_id, generation=generation, step=0, value=b"items", now=NOW)
    # A recorded step is the owner's claim, not yet a recovered artifact; one resume verifies it, the next finds it ready.
    assert store.checkpoints.artifacts(admission_id=admission_id, owner_epoch=EPOCH, generation=generation) == ()
    call = dict(epoch=EPOCH, admission_id=admission_id, generation=generation, now=NOW)
    assert store.checkpoints.resume(**call).status == "progress"
    assert store.checkpoints.resume(**call).status == "ready"
    artifacts = store.checkpoints.artifacts(admission_id=admission_id, owner_epoch=EPOCH, generation=generation)
    assert [(a.step, a.kind, a.name, a.value) for a in artifacts] == [(0, "read", "inventory", b"items")]
    assert store.checkpoints.artifacts(admission_id=admission_id, owner_epoch=EPOCH + 1, generation=generation) == ()


def test_a_plan_whose_stored_steps_no_longer_decode_reads_as_none(seeded):
    import sqlite3

    path, store, claimed = seeded(_one_claim)
    _register(store, claimed)
    for text in ("not json", json.dumps({"steps": []}), json.dumps([]), json.dumps([["read", "a"]]),
                 json.dumps([["read", ["a"], None]]), json.dumps([["read", "a", None], ["read", "a", None]]),
                 json.dumps([["terminal", "a", None]])):
        with sqlite3.connect(path) as conn:
            conn.execute("UPDATE checkpoint_plans SET steps_json=?", (text,))
        assert _plan(store, claimed) is None, text
        assert store.checkpoints.artifacts(admission_id=claimed["admission_id"], owner_epoch=EPOCH,
                                           generation=claimed["generation"]) == (), text


def test_reads_refuse_a_malformed_admission_id(seeded):
    _path, store, _claimed = seeded(_one_claim)
    with counted_transactions(store.holder()) as counts:
        for bad in ("", 42, None):
            for read in (lambda: store.checkpoints.plan(admission_id=bad, owner_epoch=EPOCH, generation=1),
                         lambda: store.checkpoints.artifacts(admission_id=bad, owner_epoch=EPOCH, generation=1)):
                with pytest.raises(AuthorityRefusal) as exc:
                    read()
                assert (exc.value.reason, exc.value.field) == ("invalid_params", "admission_id"), bad
    assert counts == {"write": 0, "read": 0}


# ── retention ─────────────────────────────────────────────────────────────────


def test_prune_drops_only_the_plans_of_terminal_or_retired_admissions_past_retention(seeded):
    def seed(db, epoch):
        settled = claimed_with_follower(db, epoch, follower=False)
        register_plan(db, settled, [read_step("a")])
        db.store.checkpoints.record(epoch=epoch, admission_id=settled["admission_id"], generation=settled["generation"],
                                    step=0, value=b"one", now=NOW)
        settle(db, settled, result={"answer": 1})
        db.create_session("s2", source="cli")
        admit(db, "s2", "req-2")
        lost = claim(db, "s2", epoch=epoch)
        register_plan(db, lost, [read_step("b")])
        db.store.checkpoints.record(epoch=epoch, admission_id=lost["admission_id"], generation=lost["generation"],
                                    step=0, value=b"two", now=NOW)
        db.create_session("s3", source="cli")
        admit(db, "s3", "req-3")
        retired = claim(db, "s3", epoch=epoch)
        register_plan(db, retired, [read_step("c")])
        settle(db, retired, result={"answer": 3})
        db.delete_session("s3")  # its admission rows are gone; the plan is orphaned
        return {"settled": settled, "lost": lost, "retired": retired}

    path, store, v = seeded(seed)
    # Within the horizon nothing goes: a terminal plan's artifacts are still the next turn's to reuse.
    assert store.checkpoints.prune(now=NOW + 6 * 86400) == 0
    assert rows(path, "SELECT COUNT(*) FROM checkpoint_plans")[0][0] == 3
    # Past it, the terminal and the retired admissions' plans go with their steps; the lost claim's plan, the
    # person's barrier, stays however old it is.
    with counted_transactions(store.holder()) as counts:
        assert store.checkpoints.prune(now=NOW + 30 * 86400) == 2
    assert counts == {"write": 1, "read": 0}
    assert rows(path, "SELECT admission_id FROM checkpoint_plans") == [(v["lost"]["admission_id"],)]
    assert rows(path, "SELECT admission_id, step FROM checkpoint_steps") == [(v["lost"]["admission_id"], 0)]
    assert store.checkpoints.plan(admission_id=v["lost"]["admission_id"], owner_epoch=EPOCH, generation=v["lost"]["generation"])
    # Idempotent, and the admission rows themselves were never touched.
    assert store.checkpoints.prune(now=NOW + 30 * 86400) == 0
    assert store.admissions.get(admission_id=v["settled"]["admission_id"]).status == "terminal"
    assert store.admissions.get(admission_id=v["lost"]["admission_id"]).status == "started"
