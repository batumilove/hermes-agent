"""Concurrency contracts for the SessionDB recall reader."""

import threading

from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.conversation.usage import TokenCounts, UsageDelta
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder


def test_session_search_dedicated_reader_does_not_convoy_writer(tmp_path):
    """A paused FTS read must not hold the writer connection's Python lock."""
    store = open_persistence(profile_scope(home=tmp_path))
    holder = raw_holder(store)
    release_search = threading.Event()
    search_started = threading.Event()
    writer_done = threading.Event()
    search_rows = []
    search_errors = []
    writer_errors = []

    try:
        store.sessions.create(NewSession(session_id="recall-session", source="cli", model="test"))
        for index in range(200):
            store.messages.append(
                "recall-session",
                NewMessage(role="user", content=f"dedicated recall reader marker {index}"),
            )

        # The production runtime uses the split reader when WAL is available.
        # Force that capability here because the test runner may deliberately
        # downgrade vulnerable system SQLite builds to DELETE journaling.
        with holder._lock:
            assert holder._conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
            holder._wal_active = True
        assert store.search.search_messages('"dedicated recall reader"', limit=5)

        def pause_search() -> int:
            search_started.set()
            release_search.wait(timeout=5)
            return 0

        def run_search() -> None:
            try:
                # Borrow through the bounded pool contract.  Calling
                # _get_read_conn() directly no longer reserves that connection
                # for the current thread; _read_ctx() owns checkout and return.
                with holder._read_ctx() as conn:
                    assert conn is not None
                    conn.set_progress_handler(pause_search, 1)
                    try:
                        search_rows.extend(
                            conn.execute(
                                "SELECT rowid FROM messages_fts "
                                "WHERE messages_fts MATCH ? LIMIT 20",
                                ('"dedicated recall reader"',),
                            ).fetchall()
                        )
                    finally:
                        conn.set_progress_handler(None, 0)
            except BaseException as exc:
                search_errors.append(exc)

        def run_writer() -> None:
            try:
                store.usage.queue_usage(
                    "recall-session", UsageDelta(tokens=TokenCounts(input_tokens=1, output_tokens=1))
                )
                assert store.usage.flush_usage(timeout=2)
            except BaseException as exc:  # surfaced in the main test thread
                writer_errors.append(exc)
            finally:
                writer_done.set()

        search_thread = threading.Thread(target=run_search)
        search_thread.start()
        assert search_started.wait(timeout=2), "FTS query did not enter SQLite"

        writer_thread = threading.Thread(target=run_writer)
        writer_thread.start()
        assert writer_done.wait(timeout=1), (
            "writer was convoyed behind the paused recall query"
        )
        assert writer_errors == []
        session = store.sessions.get("recall-session")
        assert (session.input_tokens, session.output_tokens) == (1, 1)

        release_search.set()
        search_thread.join(timeout=5)
        writer_thread.join(timeout=5)
        assert not search_thread.is_alive()
        assert not writer_thread.is_alive()
        assert search_errors == []
        assert search_rows
    finally:
        release_search.set()
        store.close()
