"""Behavioral contract for delta reconciliation of gateway routing snapshots."""

from __future__ import annotations

import json
from contextlib import contextmanager

from persistence_assembly import Persistence, open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder


def _row(store: Persistence, scope: str, key: str):
    with raw_holder(store)._read_ctx() as conn:
        return conn.execute(
            "SELECT entry_json, updated_at FROM gateway_routing "
            "WHERE scope = ? AND session_key = ?",
            (scope, key),
        ).fetchone()


@contextmanager
def _routing_changes(store):
    """Observe rows actually mutated by either per-key SQL or a batched UPSERT."""
    holder = raw_holder(store)
    changes = []
    with holder._lock:
        conn = holder._conn
        conn.create_function("record_routing_change", 2, lambda action, key: changes.append((action, key)))
        for action in ("INSERT", "UPDATE", "DELETE"):
            row = "OLD" if action == "DELETE" else "NEW"
            conn.execute(
                f"CREATE TEMP TRIGGER routing_change_{action} AFTER {action} ON main.gateway_routing "
                f"BEGIN SELECT record_routing_change('{action}', {row}.session_key); END"
            )
    try:
        yield changes
    finally:
        with holder._lock:
            for action in ("INSERT", "UPDATE", "DELETE"):
                conn.execute(f"DROP TRIGGER routing_change_{action}")
            conn.create_function("record_routing_change", 2, None)


def test_identical_snapshot_performs_no_routing_dml(tmp_path):
    store = open_persistence(profile_scope(home=tmp_path))
    try:
        entries = {
            "route-a": json.dumps({"session_id": "a"}),
            "route-b": json.dumps({"session_id": "b"}),
        }
        store.routing.replace_routing_entries(entries, routing_scope="gateway", reason="seed")

        with _routing_changes(store) as routing_dml:
            store.routing.replace_routing_entries(
                entries, routing_scope="gateway", reason="identical"
            )
        assert routing_dml == []
    finally:
        store.close()


def test_snapshot_reconcile_writes_only_changed_keys(tmp_path):
    store = open_persistence(profile_scope(home=tmp_path))
    try:
        before = {
            "unchanged": json.dumps({"session_id": "keep"}),
            "changed": json.dumps({"session_id": "old"}),
            "stale": json.dumps({"session_id": "remove"}),
        }
        store.routing.replace_routing_entries(before, routing_scope="gateway", reason="seed")
        unchanged_timestamp = _row(store, "gateway", "unchanged")["updated_at"]

        with _routing_changes(store) as routing_dml:
            after = {
                "unchanged": before["unchanged"],
                "changed": json.dumps({"session_id": "new"}),
                "added": json.dumps({"session_id": "add"}),
            }
            store.routing.replace_routing_entries(
                after, routing_scope="gateway", reason="structural_change"
            )

        assert store.routing.load_routing_entries(routing_scope="gateway") == after
        assert _row(store, "gateway", "unchanged")["updated_at"] == unchanged_timestamp

        assert [key for action, key in routing_dml if action == "DELETE"] == ["stale"]
        assert sorted(key for action, key in routing_dml if action in ("INSERT", "UPDATE")) == ["added", "changed"]
        assert all(key != "unchanged" for _, key in routing_dml)
    finally:
        store.close()


def test_empty_snapshot_removes_only_requested_scope(tmp_path):
    store = open_persistence(profile_scope(home=tmp_path))
    try:
        store.routing.replace_routing_entries(
            {"route-a": json.dumps({"session_id": "a"})}, routing_scope="gateway-a"
        )
        store.routing.replace_routing_entries(
            {"route-b": json.dumps({"session_id": "b"})}, routing_scope="gateway-b"
        )

        store.routing.replace_routing_entries({}, routing_scope="gateway-a", reason="reset")

        assert store.routing.load_routing_entries(routing_scope="gateway-a") == {}
        assert store.routing.load_routing_entries(routing_scope="gateway-b") == {
            "route-b": json.dumps({"session_id": "b"})
        }
    finally:
        store.close()
