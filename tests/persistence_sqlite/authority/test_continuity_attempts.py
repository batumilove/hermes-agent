"""A child that ended in a definite failure counts one attempt at its step in its claim's plan, through the same
per-profile seam the dispatch path uses, and the completion path reaches it after the ledger holds the failure."""

from __future__ import annotations
from tests.persistence_sqlite.authority._admission_support import EPOCH
from tests.persistence_sqlite.authority._checkpoint_support import (
    CHILD_RESULT, SESSION, claimed_with_follower, dispatch, restart, rows)
from tests.persistence_sqlite.authority._support import dump
from tests.persistence_sqlite.authority.test_checkpoint_continuity import _claims, _dispatch_record

EVERY_TABLE = ("session_admissions", "checkpoint_plans", "checkpoint_steps", "async_delegations")


def _plan_with_a_child(seeded):
    from gateway.session_continuity import child_dispatched, set_dispatch_hook

    path, store, claimed = seeded(lambda db, epoch: claimed_with_follower(db, epoch, follower=False))
    child_dispatched(store, EPOCH, _claims(claimed), _dispatch_record("d-1"))
    set_dispatch_hook("home-fail", store, EPOCH, _claims(claimed))
    return path, store, claimed


def test_a_definite_failure_counts_once_and_exhausts_at_the_bound(seeded):
    from agent.continuity_attempts import child_failed

    try:
        path, store, claimed = _plan_with_a_child(seeded)
        record = {**_dispatch_record("d-1"), "_home": "home-fail"}
        dispatch(store, "d-1", state="error", result={"error": "provider timeout"})
        assert child_failed(record, "error") == "counted"
        assert rows(path, "SELECT attempts FROM checkpoint_steps WHERE step=0") == [(1,)]
        assert child_failed(record, "stalled") == "exhausted"
        assert rows(path, "SELECT attempts FROM checkpoint_steps WHERE step=0") == [(2,)]
        assert store.checkpoints.plan(admission_id=claimed["admission_id"], owner_epoch=EPOCH,
                                      generation=claimed["generation"]).exhausted is True
        # Past the bound nothing more is counted and the admission never moved.
        assert child_failed(record, "error") == "exhausted"
        assert rows(path, "SELECT attempts FROM checkpoint_steps WHERE step=0") == [(2,)]
        assert store.admissions.get(admission_id=claimed["admission_id"]).status == "started"
    finally:
        from gateway.session_continuity import set_dispatch_hook

        set_dispatch_hook(None)


def test_only_a_definite_failure_and_only_a_live_claim_count(seeded, backend, scope_a):
    from agent.continuity_attempts import child_failed
    from gateway.session_continuity import set_dispatch_hook

    try:
        path, store, _claimed = _plan_with_a_child(seeded)
        before = dump(path, EVERY_TABLE)
        # A completion, an interruption, a still-unknown end: nothing to count.
        for status in ("completed", "interrupted", "unknown", "running"):
            assert child_failed({**_dispatch_record("d-1"), "_home": "home-fail"}, status) is None
        # No owner for the record's profile, no live claim for its session, no step for its id: nothing.
        assert child_failed({**_dispatch_record("d-1"), "_home": "elsewhere"}, "error") is None
        assert child_failed({**_dispatch_record("d-1", session="other"), "_home": "home-fail"}, "error") is None
        assert child_failed({**_dispatch_record("d-none"), "_home": "home-fail"}, "error") is None
        assert dump(path, EVERY_TABLE) == before
        # A claim the restart lost is the ledger's to refuse, logged and never forced.
        epoch = restart(store, backend, scope_a)
        assert store.admissions.recover(epoch=epoch) == 1
        lost = dump(path, EVERY_TABLE)
        assert child_failed({**_dispatch_record("d-1"), "_home": "home-fail"}, "error") is None
        assert dump(path, EVERY_TABLE) == lost
    finally:
        set_dispatch_hook(None)
    assert child_failed({**_dispatch_record("d-1"), "_home": "home-fail"}, "error") is None  # seam cleared


def test_the_completion_path_counts_a_failed_child_after_the_ledger_holds_it(monkeypatch):
    from agent.subagents import background
    from gateway.session_continuity import set_dispatch_hook

    calls = []
    monkeypatch.setattr(background, "_persist_completion", lambda event, result, delivery="pending": calls.append(("ledger", event["status"])))
    monkeypatch.setattr("agent.continuity_attempts.child_failed", lambda record, status, now=None: calls.append(("counted", status)))
    try:
        background._push_completion_event({**_dispatch_record("d-1"), "_home": "h", "dispatched_at": 1.0}, {"error": "x", "summary": None}, "error")
        background._push_completion_event({**_dispatch_record("d-1"), "_home": "h", "dispatched_at": 1.0}, {"summary": "ok"}, "completed")
    finally:
        set_dispatch_hook(None)
    # The ledger write comes first and the attempt follows every completion with its status; the function itself
    # counts a definite failure only (the cases above).
    assert calls == [("ledger", "error"), ("counted", "error"), ("ledger", "completed"), ("counted", "completed")]
