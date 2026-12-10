"""Retained fork session and routing contracts on the upstream domain APIs.

The other contracts this module once carried moved to the store's repositories: the routing delta
reconciliation to ``SQLiteRoutingRepository.replace_routing_entries`` / ``delete_routing_entries``, and the
title, rewind, activity and model-route reads to the session, message and usage repositories."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional


if TYPE_CHECKING:
    from persistence.sqlite._holder import StoreHolder


class SessionRetainedMixin:
    def list_gateway_routing_origins(
        self: StoreHolder,
        *,
        platform: Optional[str] = None,
        active_only: bool = True,
    ) -> list[dict[str, Any]]:
        """List only routing fields from the newest gateway session per key.

        Channel-directory discovery does not need prompts, messages, token
        totals, activity timestamps, or ordering.  Keep this projection narrow
        so periodic discovery does not pay the cost of a full session listing.
        Gateway platform names are normalized lowercase before exact matching so
        SQLite can use the source index without wrapping the column in LOWER().
        """
        query = """
            SELECT origin_json, chat_id, thread_id, display_name, chat_type
            FROM sessions
            WHERE (session_key, started_at) IN (
                SELECT session_key, MAX(started_at)
                FROM sessions
                WHERE session_key IS NOT NULL
                GROUP BY session_key
            )
        """
        params: list = []
        if platform:
            query += " AND source = ?"
            params.append(platform.lower())
        if active_only:
            query += " AND ended_at IS NULL"
        with self._read_ctx() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]
