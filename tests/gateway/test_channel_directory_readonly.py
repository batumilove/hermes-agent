"""P0-C: the channel-directory housekeeping reader must be read-only.

Inventory (t_00e4c7d2 §2a #4 / §5 rec 2): ``_build_from_sessions_db`` opens a
WRITABLE SessionDB every 5 minutes per connected platform to do SELECT-only
work (``list_gateway_routing_origins``). Each close then runs
``PRAGMA wal_checkpoint(PASSIVE)`` against the hot state.db 12–24×/hour —
avoidable write-lock traffic under backup-I/O contention, plus a wasteful
writable construction (schema probe, writability preflight) for a pure read.

Contract pinned here: the discovery reader attaches ``read_only=True`` so it
takes no write lock and never checkpoints at close, while preserving the
routing projection and the existing close-on-exit behavior.
"""

import json
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from gateway.channel_directory import _build_from_sessions_db


class TestBuildFromSessionsDbReadOnly:
    def test_opens_session_db_read_only(self, tmp_path, monkeypatch):
        """SELECT-only discovery must attach with read_only=True."""
        from persistence_assembly import open_persistence, open_persistence_reader, profile_scope

        monkeypatch.setattr("gateway.channel_directory.get_hermes_home", lambda: tmp_path)
        with open_persistence(profile_scope(home=tmp_path)) as writer:
            writer.sessions.list_gateway_routing_origins()
        observations = []

        @contextmanager
        def observe_reader(target):
            with open_persistence_reader(target) as reader:
                close = MagicMock(wraps=reader.close)
                monkeypatch.setattr(reader, "close", close)
                observations.append((reader.read_only, close))
                yield reader

        with patch(
            "persistence_assembly.open_persistence_reader", side_effect=observe_reader
        ) as open_reader:
            _build_from_sessions_db("telegram")

        open_reader.assert_called_once_with(tmp_path)
        assert [read_only for read_only, _ in observations] == [True], (
            "channel-directory housekeeping reads only — it must open the "
            "storage reader read_only so close() never runs a PASSIVE checkpoint "
            "against the hot state.db 12–24x/hour"
        )
        observations[0][1].assert_called_once_with()

    def test_read_only_open_failure_falls_back_to_empty(self):
        """A read-only attach can fail when state.db does not exist yet (fresh
        install). The housekeeping reader must degrade to an empty directory,
        not raise into the 5-minute tick."""
        with patch(
            "persistence_assembly.open_persistence_reader", side_effect=sqlite_error()
        ):
            entries = _build_from_sessions_db("telegram")

        assert entries == []


class TestBuildFromSessionsDbEndToEnd:
    """Real state.db under tmp HERMES_HOME: proves the read-only attach can
    actually serve the routing projection against a live WAL database — the
    exact shape the 5-minute housekeeping tick runs.
    """

    def test_read_only_attach_serves_routing_projection(self, tmp_path, monkeypatch):
        from persistence.conversation.sessions import NewSession
        from persistence_assembly import open_persistence, profile_scope

        monkeypatch.setattr("gateway.channel_directory.get_hermes_home", lambda: tmp_path)

        # Seed a real database with one gateway routing row.
        writer = open_persistence(profile_scope(home=tmp_path))
        try:
            writer.sessions.create(NewSession(
                session_id="sess-1",
                source="telegram",
                chat_id="123",
                display_name="Alice",
                chat_type="dm",
            ))
            writer.routing.record_session_peer(
                "sess-1",
                source="telegram",
                session_key="telegram:123",
                chat_id="123",
                chat_type="dm",
                display_name="Alice",
                origin_json=json.dumps(
                    {"chat_id": "123", "chat_name": "Alice", "platform": "telegram"}
                ),
            )
        finally:
            writer.close()

        # The housekeeping reader must see the row through a read-only attach.
        entries = _build_from_sessions_db("telegram")

        assert entries == [
            {"id": "123", "name": "Alice", "type": "dm", "thread_id": None}
        ]


def sqlite_error():
    import sqlite3

    return sqlite3.OperationalError("unable to open database file")
