"""Dropping the routes of retired sessions (``fence_retired_routes``) removes only the rows whose key's namespace is
fenced for the id their entry names, in every routing scope, and leaves every other row byte for byte: its payload
(well-formed or not, even empty) and its timestamp. Routes published after the fence write survive; a later save
of a fenced route is skipped."""

from __future__ import annotations

import json

import pytest

TS = 1699999980.0
DROP = '{"session_id":"drop"}'


def _seed(store, rows) -> None:
    store.holder()._write_sql("INSERT INTO gateway_routing VALUES (?, ?, ?, ?)", rows, many=True)


def _rows(store) -> list[tuple]:
    return [tuple(row) for row in store.holder()._read_all("SELECT * FROM gateway_routing ORDER BY scope, session_key")]


@pytest.mark.parametrize("payload", ['{"session_id":"keep"}', "[]", "0", "null", '"text"', "{"])
def test_delete_keeps_survivor_payload_and_timestamp(backend, scope_a, payload):
    store = backend.open(scope_a)
    _seed(store, [("one", "agent:one:a:drop", DROP, TS), ("one", "agent:one:a:keep", payload, TS),
                  ("one", "agent:two:a:drop", DROP, TS), ("two", "agent:one:b:drop", DROP, TS)])
    store.routing.fence_retired_routes({"drop"}, namespace="one")
    assert _rows(store) == [("one", "agent:one:a:keep", payload, TS), ("one", "agent:two:a:drop", DROP, TS)]


def test_delete_keeps_entries_published_after_the_fence(backend, scope_a):
    store = backend.open(scope_a)
    store.routing.upsert_routing_entry("agent:one:a:drop", DROP, routing_scope="one")
    store.routing.fence_retired_routes(["drop"], namespace="one")
    store.routing.upsert_routing_entry("agent:one:a:new", json.dumps({"session_id": "new"}), routing_scope="one")
    store.routing.upsert_routing_entry("agent:one:a:drop", DROP, routing_scope="one")
    assert store.routing.load_routing_entries(routing_scope="one") == {"agent:one:a:new": '{"session_id": "new"}'}


def test_delete_keeps_an_empty_survivor(backend, scope_a):
    # An empty entry names no session (the legacy loader reads it as no target), so the fence keeps it as stored.
    store = backend.open(scope_a)
    _seed(store, [("one", "agent:one:a:drop", DROP, TS), ("one", "agent:one:a:keep", "", TS)])
    store.routing.fence_retired_routes(["drop"], namespace="one")
    assert _rows(store) == [("one", "agent:one:a:keep", "", TS)]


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
