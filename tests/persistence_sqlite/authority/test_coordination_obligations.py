"""The SQLite delivery-obligation verbs' transaction shape: the sweeps take owners and deadlines as data and claim only
rows unchanged since the caller's read, opening no connection and probing no process inside the transaction; every
ledger verb reaches the writer with the ledger's 10 s patience; and the table step runs once per writer connection
outside any transaction.
"""

from __future__ import annotations

import os
import json
import sqlite3
from typing import Any, Callable

import pytest

import gateway.delivery_ledger as dl
from persistence.authority.coordination import OwnerStamp, RecordedOwner, RetryDue
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.gateway import _delivery_ledger
from tests.contracts.authority.test_coordination import dead_pid
from tests.persistence_sqlite.authority.conftest import NOW
from tests.persistence_sqlite.authority.test_coordination_delegations import _forbid_probes_and_connections, dump
from tests.persistence_sqlite.conftest import store_for

pytestmark = pytest.mark.usefixtures("clock")

TABLES = ("delivery_obligations",)
LIVE = OwnerStamp(pid=os.getpid(), started_at=dl._start_time(os.getpid()))
DEAD_PID = dead_pid()
_COLUMNS = ("obligation_id", "session_key", "platform", "chat_id", "thread_id", "content", "state", "attempts",
            "created_at", "updated_at", "owner_pid", "owner_started_at", "last_error", "adapter_profile")


def ob(obligation_id: str, **values: Any) -> dict[str, Any]:
    """A pending row of a dead owner on telegram, unless ``values`` say otherwise."""
    base = {"obligation_id": obligation_id, "session_key": f"agent:main:telegram:dm:{obligation_id}",
            "platform": "telegram", "chat_id": "42", "thread_id": None, "content": f"reply {obligation_id}",
            "state": "pending", "attempts": 0, "created_at": NOW - 600, "updated_at": NOW - 600,
            "owner_pid": DEAD_PID, "owner_started_at": 11, "last_error": None, "adapter_profile": "default"}
    base.update(values)
    return base


def mine(obligation_id: str, **values: Any) -> dict[str, Any]:
    return ob(obligation_id, owner_pid=LIVE.pid, owner_started_at=LIVE.started_at, **values)


def seed_rows(path, rows: list[dict[str, Any]], *, table: bool = True) -> None:
    StoreHolder(path).close()
    if not table:
        return
    with sqlite3.connect(path) as conn:
        _delivery_ledger._ensure_obligations_table(conn)
        conn.executemany(f"INSERT INTO delivery_obligations ({', '.join(_COLUMNS)}) VALUES "
                         f"({', '.join('?' for _ in _COLUMNS)})", [tuple(r[c] for c in _COLUMNS) for r in rows])


def dead_owners(coord) -> frozenset[RecordedOwner]:
    """The caller's probe over the recorded owners, outside any transaction."""
    return frozenset(o for o in coord.list_obligation_owners() if not dl._owner_alive(o.pid, o.started_at))


def due_rows(coord, platform: str, profile=None) -> list[RetryDue]:
    """The runtime helper's deadlines over the candidate read, rows that are never due dropped."""
    due = []
    for c in coord.list_runtime_retry_candidates(platform, profile=profile, owner=LIVE):
        not_before = dl.retry_not_before(c.updated_at, c.last_error, c.attempts)
        if not_before is not None:
            due.append(RetryDue(obligation_id=c.obligation_id, updated_at=c.updated_at, last_error=c.last_error,
                                attempts=c.attempts, not_before=not_before))
    return due


# ── transaction shape ─────────────────────────────────────────────────────────

def _ready(backend, scope, rows):
    seed_rows(store_for(scope), rows)
    coord = backend.open(scope).coordination
    coord.list_obligation_owners()  # open the writer and a pooled reader before the forbidden window
    coord.mark_obligation_delivered(obligation_id="warm")
    return coord


def test_recoverable_sweep_takes_owners_as_data_and_skips_rows_changed_since_the_read(backend, scope_a, monkeypatch, clock):
    coord = _ready(backend, scope_a, [ob("a"), ob("b"), mine("live")])
    dead = dead_owners(coord)
    assert dead == {RecordedOwner(pid=DEAD_PID, started_at=11)}
    # A live gateway records ``b`` again after the probe: the row now names a live owner and is left alone.
    coord.record_delivery_obligation(obligation_id="b", session_key="k", platform="telegram", chat_id="42", thread_id=None,
                                     content="again", owner=LIVE)
    _forbid_probes_and_connections(monkeypatch)
    claimed = coord.sweep_recoverable_obligations(now=NOW, owner=LIVE, dead_owners=dead)
    monkeypatch.undo()
    assert [c.obligation_id for c in claimed] == ["a"]
    assert coord.list_owned_failed_obligations(owner=LIVE) == ()


def test_runtime_sweep_takes_deadlines_as_data_and_skips_rows_changed_since_the_read(backend, scope_a, monkeypatch, clock):
    coord = _ready(backend, scope_a, [mine("x", state="failed", last_error="send_path_degraded"),
                                      mine("y", state="failed", last_error="send_path_degraded")])
    due = due_rows(coord, "telegram")
    assert [d.obligation_id for d in due] == ["x", "y"]
    clock.now += 1
    coord.mark_obligation_failed(obligation_id="y", error="flood_control:30")  # rejected again after the read
    _forbid_probes_and_connections(monkeypatch)
    claimed = coord.sweep_failed_obligations_for_runtime("telegram", now=NOW + 1, owner=LIVE, due=due)
    monkeypatch.undo()
    assert [c.obligation_id for c in claimed] == ["x"]
    assert [(r.last_error, r.attempts) for r in coord.list_owned_failed_obligations(owner=LIVE)] == [("flood_control:30", 0)]


LEDGER_WRITES: dict[str, Callable[[Any], Any]] = {
    "record_delivery_obligation": lambda c: c.record_delivery_obligation(
        obligation_id="n", session_key="k", platform="telegram", chat_id="1", thread_id=None, content="x", owner=LIVE),
    "record_crash_left_reply": lambda c: c.record_crash_left_reply(
        obligation_id="n", session_key="k", platform="telegram", chat_id="1", thread_id=None, content="x", since=NOW),
    "mark_obligation_attempting": lambda c: c.mark_obligation_attempting(obligation_id="a"),
    "mark_obligation_delivered": lambda c: c.mark_obligation_delivered(obligation_id="a"),
    "mark_obligation_failed": lambda c: c.mark_obligation_failed(obligation_id="a", error="x"),
    "release_runtime_obligation_claim": lambda c: c.release_runtime_obligation_claim(obligation_id="a", owner=LIVE),
    "sweep_recoverable_obligations": lambda c: c.sweep_recoverable_obligations(owner=LIVE, dead_owners=frozenset()),
    "sweep_failed_obligations_for_runtime": lambda c: c.sweep_failed_obligations_for_runtime("telegram", owner=LIVE, due=[]),
}
LEDGER_READS: dict[str, Callable[[Any], Any]] = {
    "list_owned_failed_obligations": lambda c: c.list_owned_failed_obligations(owner=LIVE),
    "list_obligation_owners": lambda c: c.list_obligation_owners(),
    "list_runtime_retry_candidates": lambda c: c.list_runtime_retry_candidates("telegram", owner=LIVE),
}


def _record_patience(monkeypatch) -> tuple[list[Any], list[Any]]:
    writes: list[Any] = []
    reads: list[Any] = []
    execute_write, read_ctx = StoreHolder._execute_write, StoreHolder._read_ctx_with_timeout

    def spy_write(self, fn, patience_s=None):
        writes.append(patience_s)
        return execute_write(self, fn, patience_s=patience_s)

    def spy_read(self, busy_timeout_s):
        reads.append(busy_timeout_s)
        return read_ctx(self, busy_timeout_s)
    monkeypatch.setattr(StoreHolder, "_execute_write", spy_write)
    monkeypatch.setattr(StoreHolder, "_read_ctx_with_timeout", spy_read)
    return writes, reads


@pytest.mark.parametrize("verb", sorted(LEDGER_WRITES))
def test_ledger_writes_reach_the_writer_with_ten_second_patience(backend, scope_a, monkeypatch, verb):
    coord = _ready(backend, scope_a, [mine("a", state="attempting")])
    writes, _ = _record_patience(monkeypatch)
    LEDGER_WRITES[verb](coord)
    assert writes == [10.0]


@pytest.mark.parametrize("verb", sorted(LEDGER_READS))
def test_ledger_reads_wait_ten_seconds_for_the_lock(backend, scope_a, monkeypatch, verb):
    coord = _ready(backend, scope_a, [mine("a", state="failed")])
    writes, reads = _record_patience(monkeypatch)
    LEDGER_READS[verb](coord)
    assert (writes, reads) == ([], [10.0])


def test_a_read_on_a_store_without_the_table_creates_it_outside_any_write_then_reads(backend, scope_a, monkeypatch):
    seed_rows(store_for(scope_a), [], table=False)
    coord = backend.open(scope_a).coordination
    writes, reads = _record_patience(monkeypatch)
    assert coord.list_obligation_owners() == frozenset()
    assert (writes, reads) == ([], [10.0])
    assert "delivery_obligations" in dump(store_for(scope_a), TABLES)


def test_pending_obligation_sessions_probe_creates_no_table_and_keeps_handle_wait(backend, scope_a, monkeypatch):
    store = backend.open(scope_a)
    store.ready()
    # Simulate a restored database after the store's schema bootstrap.
    with sqlite3.connect(store_for(scope_a)) as conn:
        conn.execute("DROP TABLE IF EXISTS delivery_obligations")
    conn.close()
    coord = store.coordination
    writes, reads = _record_patience(monkeypatch)
    assert coord.list_pending_obligation_sessions() == frozenset()
    assert (writes, reads) == ([], [])
    assert "delivery_obligations" not in dump(store_for(scope_a), TABLES)


def test_the_table_step_runs_once_per_writer_connection_outside_any_transaction(backend, scope_a, monkeypatch):
    """As main's gateway/delivery_ledger.py ran ``_initialize_schema`` on connect, before any transaction."""
    seed_rows(store_for(scope_a), [], table=False)
    step, runs = _delivery_ledger._ensure_obligations_table, []

    def spy(conn):
        runs.append(conn.in_transaction)
        step(conn)
    monkeypatch.setattr(_delivery_ledger, "_ensure_obligations_table", spy)
    coord = backend.open(scope_a).coordination
    coord.record_delivery_obligation(obligation_id="o", session_key="k", platform="telegram", chat_id="1", thread_id=None,
                                     content="x", owner=LIVE)
    coord.mark_obligation_failed(obligation_id="o", error="boom")
    assert [row.platform for row in coord.list_owned_failed_obligations(owner=LIVE)] == ["telegram"]
    assert backend.open(scope_a).coordination.list_obligation_owners() == {RecordedOwner(pid=LIVE.pid, started_at=LIVE.started_at)}
    assert runs == [False]


def test_a_new_writer_connection_runs_the_table_step_again(backend, scope_a):
    """A file restored in place without the table comes back on a new writer connection, which runs the step again,
    as each connection main's gateway/delivery_ledger.py opened did."""
    store = backend.open(scope_a)
    store.coordination.record_delivery_obligation(obligation_id="a", session_key="k", platform="telegram", chat_id="1",
                                                  thread_id=None, content="x", owner=LIVE)
    with sqlite3.connect(store_for(scope_a)) as conn:
        conn.execute("DROP TABLE delivery_obligations")
    conn.close()
    holder = store.holder()
    with holder._lock:
        holder._close_connection_quietly(holder._conn)
        holder._conn = None
    store.coordination.record_delivery_obligation(obligation_id="b", session_key="k", platform="telegram", chat_id="1",
                                                  thread_id=None, content="y", owner=LIVE)
    assert store.coordination.list_obligation_owners() == {RecordedOwner(pid=LIVE.pid, started_at=LIVE.started_at)}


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
