"""Routing generation ordering, exact deletions and content-free write diagnostics."""

import json

from persistence.core.errors import StoreUnavailable
from tests.persistence_sqlite.gateway.test_routing_delete import DROP, TS, _rows, _seed
from tests.persistence_sqlite.gateway.test_routing_replace_delta import SCOPE


def test_exact_delete_does_not_rewrite_survivors_or_other_scopes(backend, scope_a):
    store = backend.open(scope_a)
    _seed(store, [("one", "drop", DROP, TS), ("one", "keep", "{}", TS), ("two", "drop", DROP, TS)])
    assert store.routing.delete_routing_entries(["drop", "drop", "absent"], routing_scope="one", reason="prune") == 1
    assert _rows(store) == [("one", "keep", "{}", TS), ("two", "drop", DROP, TS)]
    assert store.routing.delete_routing_entries([], routing_scope="two") == 0
    assert _rows(store) == [("one", "keep", "{}", TS), ("two", "drop", DROP, TS)]


def test_structural_delta_logs_content_free_reason_and_item_count(backend, scope_a, monkeypatch, caplog):
    import logging
    store = backend.open(scope_a)
    monkeypatch.setattr(store.holder(), "_SLOW_WRITE_WARN_S", 0.0, raising=False)
    with caplog.at_level(logging.WARNING, logger="hermes_state"):
        store.routing.replace_routing_entries({"private-key": DROP}, routing_scope="one", reason="prune_old_entries")
        assert store.routing.delete_routing_entries(["private-key"], routing_scope="one", reason="exact_prune") == 1
    messages = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Routing write latency:")]
    assert len(messages) == 2
    assert "operation=replace_routing_entries reason=prune_old_entries items=1" in messages[0]
    assert "operation=delete_routing_entries reason=exact_prune items=1" in messages[1]
    assert all("private-key" not in message and DROP not in message for message in messages)


def _routing_writer(store, tmp_path):
    from gateway.session_persistence import SessionPersistenceMixin
    from gateway.session_retained import SessionRetainedMixin
    class Writer(SessionPersistenceMixin, SessionRetainedMixin):
        _routing_persistence = store

        def __init__(self):
            self.sessions_dir = tmp_path / "sessions"
            self.sessions_dir.mkdir()
            self._routing_db_loaded = True
            self._write_sessions_json = True

        def _lazy(self, name, factory):
            if not hasattr(self, name):
                setattr(self, name, factory())
            return getattr(self, name)

        def _routing_scope(self):
            return SCOPE
    return Writer()


def test_structural_point_does_not_supersede_a_pending_snapshot_deletion(backend, scope_a, tmp_path):
    store = backend.open(scope_a)
    writer = _routing_writer(store, tmp_path)
    stale, fresh = "stale", "fresh"
    original = {stale: {"session_id": "gone"}, fresh: {"session_id": "live", "v": 1}}
    assert writer._persist_routing_data(original.copy(), 1)
    writer._register_pending_routing_generation(2)
    deletion = {fresh: {"session_id": "live", "v": 1}}
    point = {fresh: {"session_id": "live", "v": 2}}
    assert writer._persist_routing_data(point, 3, point_key=fresh, reason="point")
    assert writer._persist_routing_data(deletion, 2, reason="delayed_deletion")
    assert {k: json.loads(v) for k, v in store.routing.load_routing_entries(routing_scope=SCOPE).items()} == point
    assert writer._pending_routing_generations == set()


def test_failed_full_save_retries_same_generation_and_keeps_newer_mirror(backend, scope_a, tmp_path, monkeypatch):
    store = backend.open(scope_a)
    writer = _routing_writer(store, tmp_path)
    original = {"key": {"session_id": "live", "v": 1}}
    newer = {"key": {"session_id": "live", "v": 2}}
    assert writer._persist_routing_data(original.copy(), 1)
    real_replace = type(store.routing).replace_routing_entries

    def fail_replace(*args, **kwargs):
        raise StoreUnavailable("temporarily unavailable")
    monkeypatch.setattr(type(store.routing), "replace_routing_entries", fail_replace)
    assert writer._persist_routing_data(newer.copy(), 3) is False
    assert writer._persisted_routing_generation == 1
    # The older snapshot may not regress the mirror even though state.db needs a retry.
    assert writer._persist_routing_data(original.copy(), 2)
    mirror = json.loads((writer.sessions_dir / "sessions.json").read_text())
    assert mirror["key"] == newer["key"]
    monkeypatch.setattr(type(store.routing), "replace_routing_entries", real_replace)
    assert writer._persist_routing_data(newer.copy(), 3)
    assert json.loads(store.routing.load_routing_entries(routing_scope=SCOPE)["key"]) == newer["key"]
    assert writer._pending_routing_generations == set()


def test_structural_point_requires_a_committed_primary_write(backend, scope_a, tmp_path, monkeypatch):
    store = backend.open(scope_a)
    writer = _routing_writer(store, tmp_path)
    original = {"key": {"session_id": "original"}}
    assert writer._persist_routing_data(original.copy(), 1)
    def fail(*args, **kwargs):
        raise StoreUnavailable("temporarily unavailable")
    monkeypatch.setattr(type(store.routing), "upsert_routing_entry", fail)
    monkeypatch.setattr(type(store.routing), "replace_routing_entries", fail)
    assert writer._persist_routing_data(
        {"key": {"session_id": "replacement"}}, 2, point_key="key", require_state_db=True) is False
    assert json.loads(store.routing.load_routing_entries(routing_scope=SCOPE)["key"]) == original["key"]
    mirror = json.loads((writer.sessions_dir / "sessions.json").read_text())
    assert mirror["key"] == original["key"]
