import json
from unittest.mock import MagicMock, patch

from gateway.channel_directory import _build_from_sessions_db


def test_database_discovery_uses_routing_only_projection():
    db = MagicMock()
    db.sessions.list_gateway_routing_origins.return_value = [{
        "origin_json": json.dumps({"chat_id": "123", "chat_name": "Alice"}),
        "chat_id": "123",
        "thread_id": None,
        "display_name": "Alice",
        "chat_type": "dm",
    }]

    reader = MagicMock()
    reader.__enter__.return_value = db
    with patch("persistence_assembly.open_persistence_reader", return_value=reader):
        entries = _build_from_sessions_db("telegram")

    db.sessions.list_gateway_routing_origins.assert_called_once_with(
        platform="telegram", active_only=False
    )
    db.sessions.list_gateway_sessions.assert_not_called()
    reader.__exit__.assert_called_once_with(None, None, None)
    assert entries == [{
        "id": "123",
        "name": "Alice",
        "type": "dm",
        "thread_id": None,
    }]
