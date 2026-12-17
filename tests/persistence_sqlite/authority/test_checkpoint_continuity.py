"""The checkpoint authority in the turn path: a child dispatched under a live claim joins that claim's plan, boot
recovery advances every lost claim's plan over its verified evidence without moving its admission, and the next turn
can read what was recovered. Pure functions over the store handle and the authority's claim map."""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from persistence import UnknownExecution
from tests.persistence_sqlite.authority._admission_support import EPOCH, admit, claim, settle
from tests.persistence_sqlite.authority._checkpoint_support import (
    CHECKPOINT_TABLES, CHILD_RESULT, SESSION, child_step, claimed_with_follower, dispatch, effect_step, register_plan, restart, rows)
from tests.persistence_sqlite.authority._support import AUTHORITY_TABLES, counted_transactions, dump

EVERY_TABLE = AUTHORITY_TABLES + CHECKPOINT_TABLES + ("async_delegations",)
CHILD_BYTES = json.dumps(CHILD_RESULT).encode()


def _claims(claimed, session: str = SESSION):
    """The authority's claim map for one live claim on ``session``."""
    return {session: (claimed["admission_id"], claimed["generation"])}


def _dispatch_record(delegation_id: str, session: str = SESSION) -> dict:
    """The record ``delegate_task`` persists, reduced to the fields the continuity hook reads."""
    return {"delegation_id": delegation_id, "parent_session_id": session, "origin_session_id": session,
            "session_key": f"agent:main:telegram:dm:1:{session}"}


# ── a child joins its claim's plan ────────────────────────────────────────────


def test_a_dispatch_under_a_live_claim_registers_then_extends_its_plan(seeded):
    _path, store, claimed = seeded(lambda db, epoch: claimed_with_follower(db, epoch, follower=False))
    from gateway.session_continuity import PLAN_TTL_SECONDS, child_dispatched

    admission_id, generation = claimed["admission_id"], claimed["generation"]
    with counted_transactions(store.holder()) as counts:
        assert child_dispatched(store, EPOCH, _claims(claimed), _dispatch_record("d-1")) == "registered"
    assert counts["write"] == 1
    plan = store.checkpoints.plan(admission_id=admission_id, owner_epoch=EPOCH, generation=generation)
    assert (plan.steps, plan.scope, plan.expires_at - plan.registered_at) == (
        (child_step("d-1"),), SESSION, pytest.approx(PLAN_TTL_SECONDS))
    # A second child dispatched while the first runs extends the plan in order.
    assert child_dispatched(store, EPOCH, _claims(claimed), _dispatch_record("d-2")) == "extended"
    assert [step.name for step in store.checkpoints.plan(admission_id=admission_id, owner_epoch=EPOCH, generation=generation).steps] == ["d-1", "d-2"]
    # A delegation already in the plan is not a second step: refused, logged, nothing written.
    assert child_dispatched(store, EPOCH, _claims(claimed), _dispatch_record("d-1")) is None
    assert [step.name for step in store.checkpoints.plan(admission_id=admission_id, owner_epoch=EPOCH, generation=generation).steps] == ["d-1", "d-2"]
    assert store.admissions.get(admission_id=admission_id).status == "started"


def test_a_dispatch_without_a_live_claim_writes_nothing(seeded, backend, scope_a, caplog):
    path, store, claimed = seeded(lambda db, epoch: claimed_with_follower(db, epoch, follower=False))
    from gateway.session_continuity import child_dispatched

    admission_id, generation = claimed["admission_id"], claimed["generation"]
    # A session the authority holds no claim for (a CLI turn, a served secondary's): not admitted, no plan.
    assert child_dispatched(store, EPOCH, {}, _dispatch_record("d-1")) is None
    assert child_dispatched(store, EPOCH, _claims(claimed), _dispatch_record("d-1", session="other-session")) is None
    # A claim the restart already lost is refused by the ledger's fence and logged, never forced.
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    before = dump(path, EVERY_TABLE)
    with caplog.at_level("WARNING"):
        assert child_dispatched(store, epoch, _claims(claimed), _dispatch_record("d-1")) is None
    assert "stale_generation" in caplog.text
    assert dump(path, EVERY_TABLE) == before
    assert store.checkpoints.plan(admission_id=admission_id, owner_epoch=EPOCH, generation=generation) is None


def test_sibling_dispatches_at_once_each_land_exactly_once(seeded):
    path, store, claimed = seeded(lambda db, epoch: claimed_with_follower(db, epoch, follower=False))
    from gateway.session_continuity import child_dispatched

    admission_id, generation = claimed["admission_id"], claimed["generation"]
    claims, outcomes, errors = _claims(claimed), [], []
    start = threading.Barrier(5)

    def dispatching(index):
        try:
            start.wait()
            outcomes.append(child_dispatched(store, EPOCH, claims, _dispatch_record(f"d-{index}")))
        except Exception as exc:  # health: allow BLE001 -- re-raised in the main thread
            errors.append(exc)

    threads = [threading.Thread(target=dispatching, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    start.wait()
    for thread in threads:
        thread.join(timeout=60)
        assert not thread.is_alive()
    assert not errors, errors
    assert sorted(outcomes) == ["extended"] * 3 + ["registered"]
    plan = store.checkpoints.plan(admission_id=admission_id, owner_epoch=EPOCH, generation=generation)
    assert sorted(step.name for step in plan.steps) == [f"d-{i}" for i in range(4)]
    assert rows(path, "SELECT COUNT(*) FROM checkpoint_plans") == [(1,)]


# ── boot recovery ─────────────────────────────────────────────────────────────


def _lost_turn(db, epoch, session: str, request_id: str, children, *, plan=True):
    """A claimed turn on ``session`` whose children completed (or still run) before the owner was lost:
    ``children`` maps a delegation id to ``(ledger state, result)``."""
    db.create_session(session, source="cli")
    admit(db, session, request_id)
    claimed = claim(db, session, epoch=epoch)
    if plan:
        from gateway.session_continuity import child_dispatched

        for delegation_id in children:
            child_dispatched(db.store, epoch, _claims(claimed, session), _dispatch_record(delegation_id, session))
    for delegation_id, (state, result) in children.items():
        dispatch(db.store, delegation_id, state=state, result=result, session=session)
    return claimed


def test_boot_recovery_advances_every_lost_claims_plan_and_moves_no_admission(seeded, backend, scope_a):
    def seed(db, epoch):
        ready = _lost_turn(db, epoch, SESSION, "req-1", {"d-1": ("completed", CHILD_RESULT), "d-2": ("completed", {"answer": "second"})})
        waiting = _lost_turn(db, epoch, "s2", "req-2", {"d-3": ("running", None)})
        bare = _lost_turn(db, epoch, "s3", "req-3", {}, plan=False)
        return {"ready": ready, "waiting": waiting, "bare": bare}

    path, store, v = seeded(seed)
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 3
    from gateway.session_continuity import resume_recovered_plans

    before = dump(path, EVERY_TABLE)
    counts = resume_recovered_plans(store, epoch)
    # Each plan advanced one step per call until it held or was ready; the claim without a plan counted once.
    assert counts == {"progress": 2, "ready": 1, "uncertain": 1, "no_plan": 1}
    # Only the checkpoint tables moved: every admission stays the person's barrier.
    after = dump(path, EVERY_TABLE)
    assert {table: after[table] for table in AUTHORITY_TABLES + ("async_delegations",)} == {
        table: before[table] for table in AUTHORITY_TABLES + ("async_delegations",)}
    for claimed in v.values():
        assert store.admissions.get(admission_id=claimed["admission_id"]).status == "unknown"
    with pytest.raises(UnknownExecution):
        store.admissions.claim(epoch=epoch, session_id=SESSION)
    artifacts = store.checkpoints.artifacts(admission_id=v["ready"]["admission_id"], owner_epoch=EPOCH, generation=v["ready"]["generation"])
    assert [(a.kind, a.name, a.value) for a in artifacts] == [
        ("child", "d-1", CHILD_BYTES), ("child", "d-2", json.dumps({"answer": "second"}).encode())]
    assert store.checkpoints.artifacts(admission_id=v["waiting"]["admission_id"], owner_epoch=EPOCH, generation=v["waiting"]["generation"]) == ()
    # The pass is idempotent: nothing left to advance, nothing written.
    with counted_transactions(store.holder()) as transactions:
        assert resume_recovered_plans(store, epoch) == {"ready": 1, "uncertain": 1, "no_plan": 1}
    assert transactions["write"] == 0


# ── what the next turn reads ──────────────────────────────────────────────────


def test_recovered_artifacts_lists_a_sessions_lost_turns_newest_first(seeded, backend, scope_a):
    def seed(db, epoch):
        # A turn that published its answer has no artifact to hand on: its plan is terminal and never recovered.
        published = _lost_turn(db, epoch, SESSION, "req-1", {"d-1": ("completed", CHILD_RESULT)})
        settle(db, published, outcome="completed", result={"answer": 1})
        lost = _lost_turn(db, epoch, SESSION, "req-2", {"d-2": ("completed", {"answer": "second"})})
        _lost_turn(db, epoch, "other", "req-9", {"d-9": ("completed", CHILD_RESULT)})
        return {"published": published, "lost": lost}

    _path, store, v = seeded(seed)
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 2  # the lost turn on SESSION and the other session's
    from gateway.session_continuity import recovered_artifacts, resume_recovered_plans

    resume_recovered_plans(store, epoch)
    found = recovered_artifacts(store, SESSION)
    assert [(record.admission_id, record.status, [(a.name, a.value) for a in artifacts]) for record, artifacts in found] == [
        (v["lost"]["admission_id"], "unknown", [("d-2", json.dumps({"answer": "second"}).encode())])]
    assert recovered_artifacts(store, "never-had-a-plan") == []
    # The person's Discard settles the lost turn; its evidence stays to hand on to the next message.
    store.admissions.resolve_unknown(epoch=epoch, admission_id=v["lost"]["admission_id"], generation=v["lost"]["generation"])
    [(record, artifacts)] = recovered_artifacts(store, SESSION)
    assert (record.admission_id, record.status, record.outcome) == (v["lost"]["admission_id"], "terminal", "interrupted")
    assert [a.value for a in artifacts] == [json.dumps({"answer": "second"}).encode()]


# ── the dispatch seam ─────────────────────────────────────────────────────────


def test_the_dispatch_seam_routes_a_record_to_its_own_profile_and_never_raises(seeded, caplog):
    _path, store, claimed = seeded(lambda db, epoch: claimed_with_follower(db, epoch, follower=False))
    from gateway import session_continuity
    from gateway.session_continuity import dispatch_persisted, set_dispatch_hook

    try:
        set_dispatch_hook("home-a", store, EPOCH, _claims(claimed))
        set_dispatch_hook("home-b", object(), EPOCH, {})  # a served secondary: its own owner entry, no live claim
        # A record from a profile nobody registered, and one the secondary would refuse: neither raises.
        dispatch_persisted({**_dispatch_record("d-none"), "_home": "home-z"})
        dispatch_persisted({**_dispatch_record("d-0"), "_home": "home-b"})
        assert store.checkpoints.plan(admission_id=claimed["admission_id"], owner_epoch=EPOCH, generation=claimed["generation"]) is None
        dispatch_persisted({**_dispatch_record("d-1"), "_home": "home-a"})
        plan = store.checkpoints.plan(admission_id=claimed["admission_id"], owner_epoch=EPOCH, generation=claimed["generation"])
        assert [step.name for step in plan.steps] == ["d-1"]
        # An owner whose store fails under it is logged, never raised into the dispatch.
        set_dispatch_hook("home-c", None, EPOCH, {"s9": ("x", 1)})
        with caplog.at_level("WARNING"):
            dispatch_persisted({**_dispatch_record("d-9", session="s9"), "_home": "home-c"})
        assert "Continuity dispatch hook failed" in caplog.text
    finally:
        set_dispatch_hook(None)
    dispatch_persisted({**_dispatch_record("d-2"), "_home": "home-a"})  # cleared: nothing lands
    assert [step.name for step in store.checkpoints.plan(admission_id=claimed["admission_id"], owner_epoch=EPOCH,
                                                          generation=claimed["generation"]).steps] == ["d-1"]
    assert session_continuity._owners == {}


def test_delegate_task_calls_the_seam_after_the_ledger_holds_the_dispatch(monkeypatch):
    from agent.subagents import background
    from gateway.session_continuity import dispatch_persisted, set_dispatch_hook

    seen = []
    set_dispatch_hook("home-seam", None, 1, {"s1": ("a", 1)})
    from gateway import session_continuity

    monkeypatch.setattr(session_continuity, "dispatch_persisted", lambda record: seen.append("seam"))
    monkeypatch.setattr(background, "require_ledger_owner", lambda: None)
    @contextmanager
    def ledger():
        yield SimpleNamespace(coordination=SimpleNamespace(record_delegation_dispatch=lambda **kw: seen.append(("ledger", kw["delegation_id"]))))

    monkeypatch.setattr(background, "_ledger", ledger)
    monkeypatch.setattr(background, "_prune_durable_records", lambda: None)
    try:
        background._persist_dispatch({"delegation_id": "d-1", "parent_session_id": "s1", "origin_session_id": "s1",
                                      "dispatched_at": 1.0, "_home": "home-seam"})
    finally:
        set_dispatch_hook(None)
    assert seen == [("ledger", "d-1"), "seam"]  # the ledger write happens first; the seam never raised


def test_boot_recovery_reconciles_an_effect_only_through_the_readers_authoritative_readback(seeded, backend, scope_a):
    from persistence.authority.checkpoints import CheckpointStep
    from gateway.session_continuity import resume_recovered_plans

    def seed(db, epoch):
        db.create_session(SESSION, source="cli")
        admit(db, SESSION, "req-1")
        claimed = claim(db, SESSION, epoch=epoch)
        register_plan(db, claimed, [effect_step("PR-407", b"merged")])
        return claimed

    _path, store, claimed = seeded(seed)
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    # Without a reader the effect holds: nothing is repeated and nothing is assumed.
    assert resume_recovered_plans(store, epoch) == {"awaiting_readback": 1}
    assert _artifacts(store, claimed) == ()
    # A reader that disagrees with the plan's digest counts an attempt, never a success.
    assert resume_recovered_plans(store, epoch, readbacks_for=lambda record, plan: {0: b"open"}) == {"failed": 1}
    assert _artifacts(store, claimed) == ()
    # The authoritative readback that matches the plan reconciles the effect without repeating it.
    assert resume_recovered_plans(store, epoch, readbacks_for=lambda record, plan: {0: b"merged"}) == {"progress": 1, "ready": 1}
    assert [(a.kind, a.value) for a in _artifacts(store, claimed)] == [("effect", b"merged")]


def _artifacts(store, claimed):
    return store.checkpoints.artifacts(admission_id=claimed["admission_id"], owner_epoch=EPOCH, generation=claimed["generation"])


def test_boot_resumes_unattended_plans_first_and_never_defers_them(seeded, backend, scope_a):
    from persistence.authority.vocabulary import CRON_PRINCIPAL_ID
    from gateway.session_continuity import resume_recovered_plans

    def seed(db, epoch):
        persons = _lost_turn(db, epoch, SESSION, "req-1", {"d-1": ("completed", CHILD_RESULT)})
        db.create_session("cron", source="cli")
        admit(db, "cron", "req-2", principal_id=CRON_PRINCIPAL_ID)
        cron = claim(db, "cron", epoch=epoch)
        from gateway.session_continuity import child_dispatched

        child_dispatched(db.store, epoch, _claims(cron, "cron"), _dispatch_record("d-2", "cron"))
        dispatch(db.store, "d-2", state="completed", result={"answer": "nightly"}, session="cron")
        return {"persons": persons, "cron": cron}

    _path, store, v = seeded(seed)
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 2
    # With no budget at all the automation turn's plan still advances (boot settles it next); the person's waits.
    assert resume_recovered_plans(store, epoch, budget_seconds=0) == {"progress": 1, "ready": 1, "deferred": 1}
    assert [a.value for a in store.checkpoints.artifacts(admission_id=v["cron"]["admission_id"], owner_epoch=EPOCH,
                                                         generation=v["cron"]["generation"])] == [json.dumps({"answer": "nightly"}).encode()]
    assert store.checkpoints.artifacts(admission_id=v["persons"]["admission_id"], owner_epoch=EPOCH,
                                       generation=v["persons"]["generation"]) == ()
    # The person's turn is resumed before their Discard settles it, or by the next boot with a budget.
    assert resume_recovered_plans(store, epoch) == {"progress": 1, "ready": 2}  # the cron plan answers ready again
