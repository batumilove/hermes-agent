"""Resolve the live Relay scope that owns a compaction mark for a session."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent import relay_runtime

    RelayTarget = tuple[
        relay_runtime.RelayRuntime, relay_runtime.RelaySession, Any, Any, relay_runtime.RelayTurnContext | None,
    ]


def turn_target(session_id: str) -> RelayTarget | None:
    from agent import relay_runtime

    turn = relay_runtime.active_turn(session_id)
    host = turn.lease.live_runtime() if turn is not None else None
    session = turn.lease.session if turn is not None else None
    if turn is None or host is None or session is None:
        return None
    with turn.logical_llm_lock:
        context = turn.idle_logical_llm_contexts.get("primary")
        if context is None:
            context = next((value for key, value in turn.logical_llm_contexts.items()
                            if turn.logical_llm_roles.get(key) == "primary"), turn.context)
    return host, session, turn.handle or session.handle, context, turn


def session_target(session_id: str) -> RelayTarget | None:
    from agent import relay_runtime

    host = relay_runtime.HOST_REGISTRY.for_profile(create=False)
    session = host.get_session(session_id) if isinstance(host, relay_runtime.RelayRuntime) else None
    if not isinstance(host, relay_runtime.RelayRuntime) or session is None or session.handle is None:
        return None
    return host, session, session.handle, None, None


def resolve_target(session_id: str, turn_session_id: str | None = None) -> RelayTarget | None:
    """``(host, session, parent handle, native context, turn)`` for ``session_id``: its live turn, then
    its session scope, then the live turn of ``turn_session_id``, the session the compacting agent's turn
    started in.

    A rotating commit moves the agent to a child session that has no Relay scope until the next turn opens
    one, so a later rotation in the same turn is marked on that turn. When the child already has a scope,
    that scope owns the next LLM starts for the child and keeps the mark. Concurrent turns have
    independent native contexts, so a compaction marks the owning turn without refreshing another turn's
    history."""
    from agent import relay_runtime

    if not session_id or not relay_runtime.relay_instrumentation_enabled():
        return None
    return (turn_target(session_id) or session_target(session_id)
            or (turn_target(turn_session_id) if turn_session_id else None))


