"""Tests for the store holder read-path split (pooled read-only connections).

The gateway shares ONE store holder across every agent, so recall/browse reads
used to queue behind writer flushes on self._lock: a measured production
convoy (a 0.2s FTS query stretched to 112s while 6-8 concurrent turns
flushed tool results). These tests pin the new contract: reads run on a
read-only connection borrowed from a bounded pool under WAL, never touch
self._lock, and fall back to the legacy locked path when WAL or the read
connection is missing.
"""

import sqlite3
import threading

import pytest

from persistence.sqlite.conversation._store.routing_origins import SessionRetainedMixin
from persistence.authority.coordination import HandoffState, HandoffStatus
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.messages import (
    append_message, get_ancestor_display_prefix, get_messages, get_messages_around, get_messages_as_conversation,
    get_resume_conversations,
)
from persistence.sqlite.conversation._store.search import get_anchored_view, search_messages
from persistence.sqlite.conversation._store.sessions import (
    clear_session_activity_labels, create_session, end_session, get_session,
)
from persistence.sqlite.conversation._store.titles import get_next_title_in_lineage, set_session_title
from tests.persistence_sqlite.core._lent_store import lent_store


@pytest.fixture()
def db(tmp_path):
    d = StoreHolder(tmp_path / "state.db")
    create_session(d, "s1", "cli", model="m")
    append_message(d, "s1", role="user", content="hello graphiti world")
    append_message(d, "s1", role="assistant", content="the neo4j daemon is healthy")
    yield d
    d.close()


@pytest.mark.requires_wal
def test_concurrent_read_checkouts_are_distinct_and_returned(db):
    """Concurrent borrowers get distinct connections and return permits."""
    conns = {}
    failures = []
    borrowed = threading.Barrier(2)

    def grab(key):
        try:
            with db._read_ctx() as conn:
                assert conn is not None
                conns[key] = conn
                borrowed.wait(timeout=5.0)
        except BaseException as exc:
            failures.append(exc)

    t1 = threading.Thread(target=grab, args=(1,))
    t2 = threading.Thread(target=grab, args=(2,))
    t1.start(); t2.start(); t1.join(timeout=5.0); t2.join(timeout=5.0)
    assert not t1.is_alive() and not t2.is_alive()
    assert not failures
    assert conns[1] is not conns[2]
    assert db._read_pool.qsize() == 2


@pytest.mark.requires_wal
def test_activity_label_cleanup_does_not_convoy_on_writer_connection(tmp_path):
    """The cleanup eligibility read must use the isolated read path.

    A long statement on the shared writer connection must not stall a no-op
    activity-label cleanup.  Sharing that connection across gateway threads is
    also unsafe in pysqlite's statement/cache layer under concurrent traffic.
    """
    db_path = tmp_path / "activity.db"
    seed = sqlite3.connect(db_path)
    try:
        assert seed.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
    finally:
        seed.close()

    db = StoreHolder(db_path=db_path)
    create_session(db, session_id="s1", source="cli", model="m")
    assert db._conn is not None
    writer_started = threading.Event()
    release_writer = threading.Event()
    cleanup_done = threading.Event()
    failures = []

    def hold_writer_connection():
        writer_started.set()
        if not release_writer.wait(timeout=5.0):
            raise TimeoutError("test did not release writer connection")
        return 1

    db._conn.create_function("hold_writer_connection", 0, hold_writer_connection)

    def writer():
        try:
            db._conn.execute("SELECT hold_writer_connection()").fetchone()
        except BaseException as exc:
            failures.append(exc)

    def cleanup():
        try:
            clear_session_activity_labels(db, "s1")
        except BaseException as exc:
            failures.append(exc)
        finally:
            cleanup_done.set()

    writer_thread = threading.Thread(target=writer)
    cleanup_thread = threading.Thread(target=cleanup)
    try:
        writer_thread.start()
        assert writer_started.wait(timeout=2.0), "writer statement did not start"
        cleanup_thread.start()

        completed_while_writer_busy = cleanup_done.wait(timeout=0.5)
        release_writer.set()
        writer_thread.join(timeout=5.0)
        cleanup_thread.join(timeout=5.0)

        assert not writer_thread.is_alive() and not cleanup_thread.is_alive()
        assert not failures
        assert completed_while_writer_busy, "cleanup used the shared writer connection"
    finally:
        release_writer.set()
        writer_thread.join(timeout=5.0)
        cleanup_thread.join(timeout=5.0)
        db.close()



@pytest.mark.requires_wal
def test_reads_do_not_take_writer_lock(db):
    """Reads must complete while another thread holds self._lock."""
    set_session_title(db, "s1", "writer-lock-lineage")
    lent_store(db).routing.record_session_peer(
        "s1",
        source="cli",
        session_key="agent:main:cli:local:s1",
        chat_id="s1",
        chat_type="local",
        display_name="CLI session",
    )
    acquired = db._lock.acquire()
    assert acquired
    try:
        done = {}

        def reader():
            done["session"] = get_session(db, "s1")
            done["search"] = search_messages(db, "graphiti", limit=10)
            done["messages"] = get_messages(db, "s1")
            done["next_title"] = get_next_title_in_lineage(db, "writer-lock-lineage")
            done["routing_origins"] = SessionRetainedMixin.list_gateway_routing_origins(
                db, platform="cli", active_only=False
            )

        t = threading.Thread(target=reader)
        t.start()
        t.join(timeout=5.0)
        assert not t.is_alive(), "read path blocked on writer lock"
        assert done["session"]["id"] == "s1"
        assert any("graphiti" in (m.get("snippet") or "") for m in done["search"])
        assert len(done["messages"]) == 2
        assert done["next_title"] == "writer-lock-lineage #2"
        assert done["routing_origins"][0]["chat_id"] == "s1"
    finally:
        db._lock.release()




@pytest.mark.requires_wal
def test_background_state_reads_never_touch_shared_writer(db):
    """Background pollers must not race transcript writes on ``_conn``."""
    coordination = lent_store(db).coordination
    coordination.try_acquire_compression_lock(session_id="s1", holder="holder", ttl_seconds=60)
    assert coordination.request_handoff(session_id="s1", platform="telegram") is True
    # Open this thread's read connection before poisoning the shared writer.
    assert db._get_read_conn() is not None

    writer = db._conn

    class PoisonWriter:
        def execute(self, *_args, **_kwargs):
            raise AssertionError("read touched shared writer connection")

    db._conn = PoisonWriter()
    try:
        assert coordination.get_compression_lock_holder(session_id="s1") == "holder"
        clear_session_activity_labels(db, "s1")
        assert coordination.get_handoff(session_id="s1") == HandoffState(
            state=HandoffStatus.PENDING,
            platform="telegram",
            error=None,
        )
        assert [row.session_id for row in coordination.list_pending_handoffs()] == ["s1"]
    finally:
        db._conn = writer


def test_read_your_writes(db):
    """A fresh committed write must be visible to the read connection."""
    append_message(db, "s1", role="user", content="zanzibar checkpoint")
    rows = search_messages(db, "zanzibar", limit=5)
    assert rows, "committed write invisible to read connection"




def test_non_wal_uses_locked_path(db):
    db._wal_active = False
    assert db._get_read_conn() is None
    # And queries still work via the legacy path.
    assert get_session(db, "s1")["id"] == "s1"


@pytest.mark.requires_wal
def test_read_conn_open_failure_marks_thread(db, monkeypatch, tmp_path):
    """A failed read-conn open must not retry per query; fallback still works."""
    import sqlite3 as _sqlite3

    calls = {"n": 0}
    real_connect = _sqlite3.connect

    def failing_connect(*a, **k):
        if a and isinstance(a[0], str) and a[0].startswith("file:") and "mode=ro" in a[0]:
            calls["n"] += 1
            raise _sqlite3.OperationalError("simulated open failure")
        return real_connect(*a, **k)

    fresh = StoreHolder(tmp_path / "state2.db")
    try:
        create_session(fresh, "x", "cli", model="m")
        monkeypatch.setattr("persistence.sqlite._holder.sqlite3.connect", failing_connect)
        assert get_session(fresh, "x")["id"] == "x"
        assert get_session(fresh, "x")["id"] == "x"
        assert calls["n"] == 1, "open failure should be remembered per thread"
    finally:
        fresh.close()


@pytest.mark.requires_wal
def test_anchored_view_and_around_use_read_path(db):
    msgs = get_messages(db, "s1")
    anchor = msgs[0]["id"]
    db._lock.acquire()
    try:
        done = {}

        def reader():
            done["around"] = get_messages_around(db, "s1", anchor, window=2)
            done["view"] = get_anchored_view(db, "s1", anchor, window=2, bookend=1)

        t = threading.Thread(target=reader)
        t.start(); t.join(timeout=5.0)
        assert not t.is_alive(), "anchored reads blocked on writer lock"
        assert done["around"]["window"]
        assert done["view"]["window"]
    finally:
        db._lock.release()


@pytest.mark.requires_wal
def test_session_resume_reads_do_not_take_writer_lock(db):
    """session.resume's three read paths must not convoy behind writer flushes.

    get_messages_as_conversation / get_resume_conversations /
    get_ancestor_display_prefix are the hottest reads in the file: every
    resume across the gateway, CLI, and ACP adapter goes through one of
    them: so they must use the same per-thread read-only connection as
    get_messages, not the legacy self._lock path.
    """
    create_session(db, "parent1", "cli", model="m")
    append_message(db, "parent1", role="user", content="parent turn")
    append_message(db, "parent1", role="assistant", content="parent reply")
    # A real rotation stamps the parent end_reason='compression' (publish_compression_child);
    # without the stamp this is an unverified parent link no production writer creates.
    end_session(db, "parent1", "compression")
    create_session(db, "child1", "cli", model="m", parent_session_id="parent1")
    append_message(db, "child1", role="user", content="child turn")
    append_message(db, "child1", role="assistant", content="child reply")

    db._lock.acquire()
    try:
        done = {}

        def reader():
            done["conversation"] = get_messages_as_conversation(db, "s1")
            done["resume"] = get_resume_conversations(db, "child1")
            done["ancestor_prefix"] = get_ancestor_display_prefix(db, "child1")

        t = threading.Thread(target=reader)
        t.start(); t.join(timeout=5.0)
        assert not t.is_alive(), "session resume reads blocked on writer lock"
        assert len(done["conversation"]) == 2
        model_history, display_history = done["resume"]
        assert len(model_history) == 2
        assert len(display_history) == 4
        assert len(done["ancestor_prefix"]) == 2
    finally:
        db._lock.release()
