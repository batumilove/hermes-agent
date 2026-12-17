"""A managed worker's ``delegation.dispatch`` joins its claim's continuity plan as the classic in-process dispatch does
(agent/subagents/background.py): the owner-side ledger handler calls here once the ledger holds the dispatch."""

from __future__ import annotations

import logging
from typing import Any, Mapping

__all__ = ["join_plan"]

logger = logging.getLogger(__name__)


def join_plan(store, payload: Mapping[str, Any]) -> None:
    """Let a ``delegation.dispatch`` payload the ledger just accepted for *store* join its claim's plan: the record
    the dispatch hook reads (gateway/session_continuity.py), keyed by the store's home key so the profile's owner is
    found whatever home the thread's context names. Never raises into the worker's RPC: a refused or failed checkpoint
    is logged."""
    from gateway.session_continuity import dispatch_persisted
    try:
        dispatch_persisted({
            "delegation_id": payload["delegation_id"], "parent_session_id": payload["parent_session_id"],
            "origin_session_id": payload["origin_session_id"], "session_key": payload["session_key"],
            "dispatched_at": payload["dispatched_at"], "_home": store.scope.hermes_home_key})
    except Exception:  # health: allow BLE001 -- a checkpoint may not veto a committed dispatch
        logger.warning("Continuity dispatch hook failed for a worker delegation", exc_info=True)
