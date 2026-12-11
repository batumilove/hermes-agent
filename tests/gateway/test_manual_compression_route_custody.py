"""Manual compression publishes its child only while it owns the original route."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import AsyncSessionStore, SessionSource, SessionStore
from gateway.slash_commands_session import GatewaySessionCommandsMixin
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_session


@pytest.mark.parametrize("newer_owner", [False, True])
def test_manual_compression_uses_owned_point_rebind(tmp_path, monkeypatch, newer_owner):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())
    source = SessionSource(platform=Platform.LOCAL, chat_id="local", chat_type="dm", user_id="user")
    entry = store.get_or_create_session(source)
    parent, child, newer = entry.session_id, "compressed-child", "newer-route"
    db = store.persistence
    for session_id in (parent, child, newer):
        seed_session(db, session_id, "local")
    messages = [{"role": "assistant", "content": "compressed summary"}]
    persist = store.persist_rotated_compression_child

    def persist_and_interleave(parent_id, child_id, rows):
        persisted = persist(parent_id, child_id, rows)
        if newer_owner:
            assert store.rebind_session_id(entry.session_key, parent, newer)
        return persisted

    monkeypatch.setattr(store, "persist_rotated_compression_child", persist_and_interleave)
    reconciliations = []
    replace = db.routing.replace_routing_entries

    def record_reconciliation(*args, **kwargs):
        reconciliations.append(True)
        return replace(*args, **kwargs)

    monkeypatch.setattr(db.routing, "replace_routing_entries", record_reconciliation)
    runner = SimpleNamespace(async_session_store=AsyncSessionStore(store), _sync_telegram_topic_binding=MagicMock())
    agent = SimpleNamespace(session_id=child)
    try:
        operation = GatewaySessionCommandsMixin._persist_manual_compression(runner, agent, entry, source, messages)
        if newer_owner:
            with pytest.raises(RuntimeError, match="binding changed"):
                asyncio.run(operation)
        else:
            asyncio.run(operation)
        expected = newer if newer_owner else child
        assert entry.session_id == expected
        rows = db.routing.load_routing_entries(routing_scope=store._routing_scope())
        assert json.loads(rows[entry.session_key])["session_id"] == expected
        mirror = json.loads((tmp_path / "sessions" / "sessions.json").read_text(encoding="utf-8"))
        assert mirror[entry.session_key]["session_id"] == expected
        assert reconciliations == []
        assert [row["content"] for row in transcript_rows(db, child)] == ["compressed summary"]
        assert runner._sync_telegram_topic_binding.call_count == (0 if newer_owner else 1)
    finally:
        store.close_all_db_handles()


@pytest.mark.parametrize("persist_raises", [False, True])
def test_rebind_publishes_only_after_off_lock_commit(tmp_path, monkeypatch, persist_raises):
    import hermes_constants
    from persistence.core import io_guard

    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: tmp_path)
    store = SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", user_id="user")
    entry = store.get_or_create_session(source)
    parent, child = entry.session_id, entry.session_id + "_child"

    def fail_persist(*_args, **_kwargs):
        assert entry.session_id == parent
        raise RuntimeError("injected rebind persistence failure")

    if persist_raises:
        monkeypatch.setattr(store, "_persist_routing_data", fail_persist)
    previous_mode = io_guard.set_mode("raise")
    try:
        if persist_raises:
            with pytest.raises(RuntimeError, match="injected rebind persistence failure"):
                store.rebind_session_id(entry.session_key, parent, child)
        else:
            assert store.rebind_session_id(entry.session_key, parent, child)
        expected = parent if persist_raises else child
        assert entry.session_id == expected
        rows = store.persistence.routing.load_routing_entries(routing_scope=store._routing_scope())
        assert json.loads(rows[entry.session_key])["session_id"] == expected
        mirror = json.loads((tmp_path / "sessions" / "sessions.json").read_text(encoding="utf-8"))
        assert mirror[entry.session_key]["session_id"] == expected
        assert store._pending_routing_generations == set()
    finally:
        io_guard.set_mode(previous_mode)
        store.close_all_db_handles()


@pytest.mark.parametrize("failure_phase", ["snapshot", "revision", "register", "persist"])
def test_rebind_restores_candidate_bookkeeping_on_exception(tmp_path, monkeypatch, failure_phase):
    import hermes_constants

    monkeypatch.setattr(hermes_constants, "get_hermes_home", lambda: tmp_path)
    store = SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="456", user_id="user")
    entry = store.get_or_create_session(source)
    parent, child = entry.session_id, entry.session_id + "_child"
    generation = store._routing_generation
    full_generation = store._last_full_snapshot_generation
    had_revisions = hasattr(store, "_key_revisions")
    revisions = dict(getattr(store, "_key_revisions", {}))
    pending = set(store._pending_routing_generations)
    seam = {
        "snapshot": "_routing_data_locked",
        "revision": "_bump_key_revision_locked",
        "register": "_register_pending_routing_generation",
        "persist": "_persist_routing_data",
    }[failure_phase]
    original = getattr(store, seam)

    def fail(*args, **kwargs):
        assert entry.session_id == parent
        if failure_phase in {"revision", "register"}:
            original(*args, **kwargs)
        raise RuntimeError("injected candidate failure")

    monkeypatch.setattr(store, seam, fail)
    try:
        with pytest.raises(RuntimeError, match="injected candidate failure"):
            store.rebind_session_id(entry.session_key, parent, child)
        assert entry.session_id == parent
        assert store._routing_generation == generation
        assert store._last_full_snapshot_generation == full_generation
        assert hasattr(store, "_key_revisions") == had_revisions
        assert getattr(store, "_key_revisions", {}) == revisions
        assert store._pending_routing_generations == pending
        durable = store.load_durable_routing_entry(entry.session_key)
        assert durable["session_id"] == parent
    finally:
        store.close_all_db_handles()
