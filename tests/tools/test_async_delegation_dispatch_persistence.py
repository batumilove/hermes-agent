"""Dispatch refusal releases capacity; optional retention never vetoes a durable dispatch."""

import sqlite3
import threading
from types import SimpleNamespace

import pytest

from agent.subagents import background as ad
from tests.fixtures.storage_holder import raw_holder
from terminal_backends.process_registry import process_registry


@pytest.fixture(autouse=True)
def clean_dispatch_state():
    ad._reset_for_tests()
    yield
    if ad._executor is not None:
        ad._executor.shutdown(wait=True)
    ad._reset_for_tests()
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()


def dispatch(batch, runner):
    common = dict(context=None, toolsets=None, role="leaf", model=None,
                  session_key="owner", runner=runner, max_async_children=1)
    if batch:
        return ad.dispatch_async_delegation_batch(goals=["work"], **common)
    return ad.dispatch_async_delegation(goal="work", **common)


@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
@pytest.mark.parametrize("remote", [False, True], ids=["local-ledger", "worker-ledger"])
@pytest.mark.parametrize("phase", ["persist", "prepare", "submit"])
def test_presubmission_failure_refuses_work_and_releases_its_slot(monkeypatch, batch, remote, phase):
    persist = ad._persist_dispatch
    called = threading.Event()

    def fail_after_commit(record):
        persist(record)
        raise sqlite3.OperationalError("dispatch storage unavailable")

    remote_rows = {}
    ledger = SimpleNamespace(
        dispatch=lambda record, siblings: remote_rows.update({r["delegation_id"]: r for r in (record, *siblings)}),
        unscheduled=lambda delegation_id: remote_rows.pop(delegation_id),
    )

    def forbidden_connection():
        pytest.fail("a worker dispatch must not open the canonical SQLite ledger")

    def refuse_executor(*_args, **_kwargs):
        raise RuntimeError("executor unavailable")

    with monkeypatch.context() as scoped:
        if remote:
            scoped.setattr(ad, "worker_ledger", lambda: ledger)
            scoped.setattr(ad, "_ledger", forbidden_connection)
        if phase == "persist":
            scoped.setattr(ad, "_persist_dispatch", fail_after_commit)
        else:
            executor = SimpleNamespace(submit=refuse_executor)
            scoped.setattr(ad, "_get_executor", refuse_executor if phase == "prepare" else lambda _workers: executor)
        result = dispatch(batch, lambda: called.set())
    assert result["status"] == "rejected"
    if phase == "persist":
        assert result["reason"] == ad.ADMISSION_FAILED and result["error"] == ad.ADMISSION_ERROR
    assert not called.is_set()
    assert ad.active_count() == 0
    assert ad.list_async_delegations() == []
    if remote:
        # A worker must not withdraw an unconfirmed RPC. Only the owner can reconcile a lost reply.
        assert len(remote_rows) == (1 if phase == "persist" else 0)
    else:
        with ad._ledger() as store, raw_holder(store)._read_ctx() as conn:
            assert conn.execute("SELECT COUNT(*) FROM async_delegations").fetchone()[0] == 0

    retry = dispatch(batch, lambda: {"status": "completed", "summary": "done"})
    assert retry["status"] == "dispatched"
    event = process_registry.completion_queue.get(timeout=5)
    assert event["delegation_id"] == retry["delegation_id"]


@pytest.mark.parametrize("batch", [False, True], ids=["single", "batch"])
def test_pruning_failure_does_not_veto_an_already_persisted_dispatch(monkeypatch, batch):
    def refuse_pruning():
        raise sqlite3.OperationalError("retention database is locked")

    monkeypatch.setattr(ad, "_prune_durable_records", refuse_pruning)
    result = dispatch(batch, lambda: {"status": "completed", "summary": "done"})
    assert result["status"] == "dispatched"
    event = process_registry.completion_queue.get(timeout=5)
    assert event["delegation_id"] == result["delegation_id"]
    assert ad.get_durable_delegation(result["delegation_id"])["state"] == "completed"
