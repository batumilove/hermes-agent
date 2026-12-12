"""Queued transcript writers share fsync but keep their own outcomes."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from persistence import SessionRowMissing
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from tests.waiting import wait_until


def _append(store, sid):
    return store.messages.append_batch(sid, [NewMessage(role="user", content=sid)])


def test_queued_appends_share_commit_and_isolate_invalid_sessions(backend, scope_a):
    store = backend.open(scope_a)
    holder = store.holder()
    for sid in ("a", "b"):
        store.sessions.create(NewSession(session_id=sid, source="cli"))
    admission = holder._write_admission()
    statements = []
    holder._conn.set_trace_callback(statements.append)
    try:
        with ThreadPoolExecutor(3) as pool:
            token = admission.acquire()
            try:
                writes = []
                for sid in ("a", "missing", "b"):
                    writes.append(pool.submit(_append, store, sid))
                    wait_until(lambda: admission.stats()["waiting"] == len(writes))
                assert not any(job.done() for job in writes)
            finally:
                token.release()
            assert writes[0].result().inserted == writes[2].result().inserted == 1
            with pytest.raises(SessionRowMissing):
                writes[1].result()
    finally:
        holder._conn.set_trace_callback(None)
    assert statements.count("COMMIT") == 1
    for sid in ("a", "b"):
        assert [row.content for row in store.messages.read_transcript(sid)] == [sid]


def test_queued_appends_cannot_cross_a_non_append_write(backend, scope_a):
    store = backend.open(scope_a)
    holder = store.holder()
    store.sessions.create(NewSession(session_id="s", source="cli"))
    admission = holder._write_admission()
    with ThreadPoolExecutor(3) as pool:
        token = admission.acquire()
        try:
            first = pool.submit(_append, store, "s")
            wait_until(lambda: admission.stats()["waiting"] == 1)
            middle = pool.submit(holder._execute_write, lambda conn: conn.execute(
                "SELECT count(*) FROM messages WHERE session_id='s'").fetchone()[0])
            wait_until(lambda: admission.stats()["waiting"] == 2)
            last = pool.submit(_append, store, "s")
            wait_until(lambda: admission.stats()["waiting"] == 3)
        finally:
            token.release()
        assert first.result().inserted == last.result().inserted == 1
        assert middle.result() == 1
    assert len(store.messages.read_transcript("s")) == 2


def test_failed_commit_rejects_every_group_member_without_leaking_rows(backend, scope_a):
    import sqlite3
    from persistence import PersistenceError

    store = backend.open(scope_a)
    holder = store.holder()
    store.sessions.create(NewSession(session_id="s", source="cli"))
    admission = holder._write_admission()

    def deny_commit(action, name, *_):
        if action == sqlite3.SQLITE_TRANSACTION and name == "COMMIT":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    holder._conn.set_authorizer(deny_commit)
    try:
        with ThreadPoolExecutor(2) as pool:
            token = admission.acquire()
            try:
                jobs = [pool.submit(_append, store, "s") for _ in range(2)]
                wait_until(lambda: admission.stats()["waiting"] == 2)
            finally:
                token.release()
            for job in jobs:
                with pytest.raises(PersistenceError):
                    job.result(timeout=5)
    finally:
        holder._conn.set_authorizer(None)
    assert not store.messages.read_transcript("s")
    assert _append(store, "s").inserted == 1
    assert len(store.messages.read_transcript("s")) == 1
