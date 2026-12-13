"""Delivery recovery, claim rollback and post-response barrier contracts."""

import json
import sqlite3

import pytest

import gateway.delivery_ledger as dl
from persistence.authority.coordination import OwnerStamp
from persistence.sqlite.gateway import _delivery_ledger
from tests.persistence_sqlite.authority.conftest import NOW
from tests.persistence_sqlite.authority.test_coordination_obligations import (
    DEAD_PID, LIVE, _ready, dead_owners, mine, ob,
)
from tests.persistence_sqlite.conftest import store_for

pytestmark = pytest.mark.usefixtures("clock")


def _add_response_action(store, oid, *, key="conversation", lineage="lineage"):
    from persistence.sqlite.authority.post_response import SessionPostResponseMixin
    def _do(conn):
        conn.execute("""CREATE TABLE IF NOT EXISTS gateway_post_response_actions (
            obligation_id TEXT NOT NULL REFERENCES delivery_obligations(obligation_id) ON DELETE CASCADE,
            ordinal INTEGER NOT NULL, action_key TEXT NOT NULL UNIQUE, action_kind TEXT NOT NULL,
            session_key_hash TEXT NOT NULL, session_lineage_hash TEXT NOT NULL,
            session_identifier_payload TEXT NOT NULL, payload_json TEXT NOT NULL,
            state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL, updated_at REAL NOT NULL,
            PRIMARY KEY (obligation_id, ordinal))""")
        conn.execute("""INSERT INTO gateway_post_response_actions
            (obligation_id, ordinal, action_key, action_kind, session_key_hash, session_lineage_hash,
             session_identifier_payload, payload_json, state, created_at, updated_at)
            VALUES (?, 0, ?, 'finalize_turn', ?, ?, ?, '{}', 'pending', ?, ?)""",
            (oid, oid + ":action", SessionPostResponseMixin._post_response_hash(key),
             SessionPostResponseMixin._post_response_hash(lineage), key, NOW, NOW))
    store.holder()._execute_write(_do)


def test_strict_metadata_and_exact_claim_survive_recovery_and_rollback(backend, scope_a):
    coord = _ready(backend, scope_a, [])
    metadata = {"thread_id": "9", "strict_topic": True}
    coord.record_delivery_obligation(
        obligation_id="strict", session_key="k", platform="telegram", chat_id="42", thread_id="9",
        content="scheduled reply", owner=OwnerStamp(pid=DEAD_PID, started_at=11), routing_metadata=metadata)
    claim, = coord.sweep_recoverable_obligations(
        now=NOW, owner=LIVE, dead_owners=dead_owners(coord), include_recovery_context=True)
    assert claim.routing_metadata == metadata
    assert coord.transition_delivery_obligation(
        obligation_id="strict", state="attempting", owner=LIVE, expected_attempts=claim.attempts)
    assert not coord.transition_delivery_obligation(
        obligation_id="strict", state="delivered", owner=LIVE, expected_attempts=claim.attempts + 1)
    assert not coord.transition_delivery_obligation(
        obligation_id="strict", state="delivered", owner=OwnerStamp(pid=LIVE.pid, started_at=-1),
        expected_attempts=claim.attempts)
    assert coord.release_recoverable_obligation_claims([dl._claimed_dict(claim)], owner=LIVE) == 1
    row, = coord.list_delivery_obligations()
    assert (row["state"], row["attempts"], row["owner_pid"], row["owner_started_at"]) == ("pending", 0, DEAD_PID, 11)
    assert json.loads(row["routing_metadata"]) == metadata
    replay, = coord.sweep_recoverable_obligations(
        now=NOW, owner=LIVE, dead_owners=dead_owners(coord), include_recovery_context=True)
    assert coord.transition_delivery_obligation(
        obligation_id="strict", state="delivered", owner=LIVE, expected_attempts=replay.attempts)
    assert coord.release_recoverable_obligation_claims([dl._claimed_dict(claim)], owner=LIVE) == 0
    assert coord.list_delivery_obligations()[0]["state"] == "delivered"


def test_scoped_rollback_releases_other_stores_even_when_one_is_unavailable(backend, scope_a, scope_b, monkeypatch):
    from contextlib import contextmanager
    from persistence import StoreUnavailable
    first = _ready(backend, scope_a, [ob("same")])
    second = _ready(backend, scope_b, [ob("same")])
    a, = first.sweep_recoverable_obligations(
        now=NOW, owner=LIVE, dead_owners=dead_owners(first), include_recovery_context=True)
    b, = second.sweep_recoverable_obligations(
        now=NOW, owner=LIVE, dead_owners=dead_owners(second), include_recovery_context=True)
    paths = [store_for(scope_a), store_for(scope_b)]
    claims = [dl._claimed_dict(a, db_path=paths[0]), dl._claimed_dict(b, db_path=paths[1])]
    @contextmanager
    def _store(*, db_path=None):
        if db_path == paths[0]:
            raise StoreUnavailable("first profile unavailable")
        assert db_path == paths[1]
        yield backend.open(scope_b)
    monkeypatch.setattr(dl, "_store", _store)
    monkeypatch.setattr(dl, "_owner_stamp", lambda: (LIVE.pid, LIVE.started_at))
    with pytest.raises(StoreUnavailable):
        dl.release_recoverable_claims(claims)
    assert first.list_delivery_obligations()[0]["attempts"] == 1
    row = second.list_delivery_obligations()[0]
    assert (row["state"], row["attempts"], row["owner_pid"]) == ("pending", 0, DEAD_PID)


@pytest.mark.parametrize("warm", [False, True])
def test_short_patience_refuses_before_the_competing_writer_releases(backend, scope_a, warm):
    from concurrent.futures import ThreadPoolExecutor
    from persistence import StoreContention
    store = backend.open(scope_a)
    store.holder()
    if warm:
        store.coordination.list_obligation_owners()
    blocker = sqlite3.connect(store_for(scope_a), isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            store.coordination.record_delivery_obligation, obligation_id="n", session_key="k",
            platform="telegram", chat_id="1", thread_id=None, content="x", owner=LIVE, patience_s=0.1)
        try:
            with pytest.raises(StoreContention):
                future.result(timeout=2.0)
            assert blocker.in_transaction
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()


def test_unfinished_barriers_survive_rerecord_retention_and_row_cap(backend, scope_a, monkeypatch):
    store = backend.open(scope_a)
    coord = _ready(backend, scope_a, [mine("keep", state="delivered", updated_at=NOW - 1_000_000),
                                      mine("old", state="delivered", updated_at=NOW - 1_000_000)])
    _add_response_action(store, "keep")
    coord.prune_delivery_obligations(now=NOW)
    assert [r["obligation_id"] for r in coord.list_delivery_obligations()] == ["keep"]
    monkeypatch.setattr(_delivery_ledger, "OBLIGATION_MAX_ROWS", 1)
    for oid in ("keep", "new"):
        coord.record_delivery_obligation(obligation_id=oid, session_key="k", platform="telegram", chat_id="1",
                                         thread_id=None, content="x", owner=LIVE)
    rows = coord.list_delivery_obligations()
    assert [r["obligation_id"] for r in rows] == ["keep"]
    with store.holder()._read_ctx() as conn:
        assert conn.execute("SELECT state FROM gateway_post_response_actions").fetchone()[0] == "pending"
    coord.mark_obligation_failed(obligation_id="keep", error="temporary refusal")
    retry, = coord.list_runtime_retry_candidates("telegram", owner=LIVE)
    assert retry.initial_attempt_counted is True
    assert dl._receipt_retry_deadline(retry) == NOW + 30
    from dataclasses import replace
    assert dl._receipt_retry_deadline(replace(retry, attempts=2)) is None


def test_barrier_predicates_use_the_bound_store_and_terminal_delivery(backend, scope_a, scope_b):
    first = backend.open(scope_a)
    second = backend.open(scope_b)
    _ready(backend, scope_a, [mine("barrier")])
    _ready(backend, scope_b, [mine("other")])
    _add_response_action(first, "barrier")
    _add_response_action(second, "other", key="different", lineage="unrelated")
    assert first.coordination.has_post_response_barrier("conversation", "lineage")
    assert not second.coordination.has_post_response_barrier("conversation", "lineage")
    assert not first.coordination.post_response_finalization_ready("conversation", "lineage")
    first.coordination.mark_obligation_delivered(obligation_id="barrier")
    assert first.coordination.post_response_finalization_ready("conversation", "lineage")
    assert first.coordination.has_post_response_barrier("conversation", "lineage")
    first.holder()._execute_write(lambda conn: conn.execute("UPDATE gateway_post_response_actions SET state='done'"))
    assert not first.coordination.has_post_response_barrier("conversation", "lineage")


def test_failed_record_does_not_claim_an_uncertain_final_was_saved(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from gateway.platforms.base_delivery_ledger import ledger_attempted, record_final_obligation
    adapter = SimpleNamespace(typed_command_prefix="/")
    event = SimpleNamespace(text="hello", source=SimpleNamespace(platform="slack", chat_id="1"))
    adapter._final_delivery_adapter = lambda source: adapter
    adapter._final_delivery_metadata = lambda source, metadata: metadata
    adapter._record_delivery_obligation = lambda *args, **kwargs: record_final_obligation(adapter, *args, **kwargs)
    monkeypatch.setattr(dl, "ledger_enabled", lambda: True)
    def fail_record(**kwargs):
        raise RuntimeError("store unavailable")
    monkeypatch.setattr(dl, "record_obligation", fail_record)
    assert asyncio.run(ledger_attempted(adapter, event, "k", "answer", "uncertain")) is False
