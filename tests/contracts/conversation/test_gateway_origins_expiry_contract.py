"""Gateway origin discovery selects the latest routing rows before filtering."""

import json

from persistence import SessionId
from persistence.conversation.sessions import NewSession


def test_routing_origin_projection_keeps_ties_and_filters_after_selection(backend, scope_a, scope_b):
    store = backend.open(scope_a)
    rows = [
        {"id": "old", "source": "telegram", "session_key": "shared", "started_at": 100},
        {"id": "new", "source": "slack", "session_key": "shared", "started_at": 200, "ended_at": 201},
        {"id": "tie-a", "source": "telegram", "session_key": "ties", "started_at": 300,
         "origin_json": json.dumps({"nested": {"name": "channel"}}), "chat_id": "42", "thread_id": "7",
         "display_name": "Channel", "chat_type": "group"},
        {"id": "tie-b", "source": "telegram", "session_key": "ties", "started_at": 300, "chat_id": "43"},
        {"id": "local", "source": "cli", "started_at": 400},
    ]
    assert store.maintenance.import_sessions([{**row, "messages": []} for row in rows]).imported == len(rows)
    for row in rows:
        store.sessions.create(NewSession(
            session_id=SessionId(row["id"]), source=row["source"], session_key=row.get("session_key"),
            chat_id=row.get("chat_id"), thread_id=row.get("thread_id"), display_name=row.get("display_name"),
            chat_type=row.get("chat_type"), origin=json.loads(row["origin_json"]) if "origin_json" in row else None,
        ))
    origins = store.sessions.list_gateway_routing_origins(platform="TELEGRAM")
    assert {row["chat_id"] for row in origins} == {"42", "43"}
    channel = next(row for row in origins if row["chat_id"] == "42")
    assert channel == {"origin_json": rows[2]["origin_json"], "chat_id": "42", "thread_id": "7",
                       "display_name": "Channel", "chat_type": "group"}
    channel["chat_id"] = "mutated"
    assert {row["chat_id"] for row in store.sessions.list_gateway_routing_origins(platform="telegram")} == {"42", "43"}
    assert store.sessions.list_gateway_routing_origins(platform="slack") == ()
    assert len(store.sessions.list_gateway_routing_origins(platform="SLACK", active_only=False)) == 1
    assert backend.open(scope_b).sessions.list_gateway_routing_origins() == ()


def test_expiry_finalization_is_idempotent_and_profile_bound(backend, scope_a, scope_b):
    sessions = backend.open(scope_a).sessions
    other = backend.open(scope_b).sessions
    sid = SessionId("expiring")
    assert not sessions.set_expiry_finalized(sid)
    assert not sessions.set_expiry_finalized(SessionId(""))
    sessions.create(NewSession(session_id=sid, source="telegram"))
    other.create(NewSession(session_id=sid, source="telegram"))
    assert sessions.set_expiry_finalized(sid)
    assert not sessions.set_expiry_finalized(sid)
    assert sessions.get(sid).expiry_finalized
    assert not other.get(sid).expiry_finalized
