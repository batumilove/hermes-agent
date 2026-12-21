"""Durable goal continuation dispatch and restart/crash recovery.

Routes goal continuations through the authoritative admission FIFO (``admit_route_wake``)
with a deterministic identity derived from ``(session_id, created_at, turns_used, round)``,
embedded under upstream's goal-round tag so a round coalesces at admission and a stale one
is dropped at execution, falling back to the adapter FIFO when no authority or committed
route envelope exists. Transient failures back off with bounded retries; permanent or
exhausted failures pause the goal with an actionable status notice.
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import suppress
from typing import Any, Optional

from gateway.config import Platform
from gateway.run_watchers_idle import has_buffered_input
from session_rules.automation import goal_round_key
from hermes_cli.goals.continuation import (
    PendingGoalContinuation,
    clear_pending_continuation,
    goal_continuation_identity,
    list_pending_goal_continuations,
    mark_continuation_admitted,
    record_continuation_failure,
)
from hermes_cli.goals.manager import GoalManager
from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger("gateway.run")

_PERMANENT_REFUSAL_REASONS = frozenset(
    {"unauthorized", "forbidden", "invalid_params", "session_closed", "profile_unserved"}
)
_INFLIGHT_ADMISSION_STATES = frozenset({"queued", "started"})


def _coordination_of(runner: Any) -> Optional[Any]:
    try:
        store = getattr(runner, "persistence", None)
    except (AttributeError, RuntimeError):
        store = None
    return getattr(store, "coordination", None) if store is not None else None


async def _fail_and_maybe_notify(
    runner: Any,
    *,
    session_id: str,
    identity: str,
    source: Any,
    error: str,
    permanent: bool,
    now: Optional[float],
) -> str:
    _updated, paused, notice = record_continuation_failure(
        session_id, identity, error, permanent=permanent, now=now
    )
    if paused:
        if notice and source is not None:
            with suppress(Exception):
                await runner._send_goal_status_notice(source, notice)
        return "paused_permanent"
    return "deferred"


async def dispatch_goal_continuation(
    runner: Any,
    *,
    session_entry: Any,
    source: Any,
    mgr: GoalManager,
    pending: PendingGoalContinuation,
    now: Optional[float] = None,
    stop_epoch: Optional[int] = None,
    from_watcher: bool = False,
) -> str:
    """Dispatch one durable goal continuation via authority admission or adapter FIFO."""
    state = mgr.state
    if state is None or not mgr.is_active():
        return "stale"
    expected_id = goal_continuation_identity(session_entry.session_id, state.created_at, state.turns_used, state.round)
    if pending.identity != expected_id:
        return "stale"
    # The goal round this continuation serves: upstream admission identities are round-tagged, so a
    # wake queued for a replaced goal or a new round is coalesced at admission and dropped at execution.
    round_key = goal_round_key(state)

    from agent.estop import check_paused

    if check_paused("goal", logger):
        return "deferred"

    adapter = runner._delivery_adapter_for(source)
    session_key = None
    with suppress(Exception):
        session_key = runner._session_key_for_source(source)

    if from_watcher and session_key:
        running = getattr(runner, "_running_agents", None) or {}
        if session_key in running or has_buffered_input(runner, session_key):
            return "deferred_human_priority"

    coord = _coordination_of(runner)
    if from_watcher and coord is not None and session_key:
        if coord.has_post_response_barrier(session_key, session_entry.session_id):
            if getattr(source, "platform", None) == Platform.TELEGRAM:
                stranded = coord.stranded_telegram_obligation_id(session_key, session_entry.session_id)
                if stranded:
                    return await _fail_and_maybe_notify(
                        runner,
                        session_id=session_entry.session_id,
                        identity=pending.identity,
                        source=source,
                        error=f"stranded Telegram delivery obligation {stranded}",
                        permanent=True,
                        now=now,
                    )
            controller = getattr(runner, "_post_response_controller", None)
            if controller is not None and coord.post_response_finalization_ready(session_key, session_entry.session_id):
                controller.wake()
            return await _fail_and_maybe_notify(
                runner,
                session_id=session_entry.session_id,
                identity=pending.identity,
                source=source,
                error="post-response barrier still active",
                permanent=False,
                now=now,
            )

    from gateway.session_authorities import active_authority
    from gateway.session_automation import AdmissionReplay, admit_route_wake, goal_wake_round

    authority = active_authority(runner)
    if authority is not None and (adapter is not None or getattr(source, "platform", None) == Platform.LOCAL):
        def waiting(row):  # runs inside the ordered admission write
            is_goal, row_round = goal_wake_round(row.request_id)
            # A pre-round (legacy) wake stands for any round: it is the one waiting.
            return (is_goal and session_key and row.principal_id == "automation:" + session_key
                    and (row_round == round_key or (row_round is None and row.payload.get("text") == pending.prompt)))
        replay = AdmissionReplay()
        try:
            admitted = await admit_route_wake(
                runner,
                adapter,
                source,
                pending.prompt,
                "goal-continuation",
                # The durable identity under upstream's round tag: ``goal_wake_round`` reads the round
                # back, and ``_request_id_matches_identity`` still recovers the identity from the tail.
                request_id=f"{round_key}:{pending.identity}",
                coalesce=waiting,
                stop_epoch=stop_epoch,
                replay=replay,
            )
        except Exception as exc:  # health: allow BLE001 -- transient/permanent admission errors must back off or pause cleanly
            permanent = isinstance(exc, AuthorityRefusal) and exc.reason in _PERMANENT_REFUSAL_REASONS
            reason = exc.reason if isinstance(exc, AuthorityRefusal) else f"{type(exc).__name__}: {exc}"
            return await _fail_and_maybe_notify(
                runner,
                session_id=session_entry.session_id,
                identity=pending.identity,
                source=source,
                error=reason,
                permanent=permanent,
                now=now,
            )
        if admitted:
            mark_continuation_admitted(session_entry.session_id, pending.identity)
            return "admitted"

    if adapter is not None and session_key:
        waiting_event = getattr(adapter, "_pending_messages", {}).get(session_key)
        overflow = runner._overflow_queue(session_key) or ()
        if any(runner._is_goal_continuation_event(e) and getattr(e, "_goal_round", None) in (None, round_key)
               for e in (waiting_event, *overflow)):
            return "coalesced"
        event = runner._synthetic_prompt_event(source, pending.prompt)
        event._goal_origin = (session_entry.session_id, state.created_at, state.turns_used, state.round)
        event._goal_round = round_key
        runner._enqueue_fifo(session_key, event, adapter)
        return "enqueued_fifo"

    return await _fail_and_maybe_notify(
        runner,
        session_id=session_entry.session_id,
        identity=pending.identity,
        source=source,
        error="no delivery adapter or session key available",
        permanent=False,
        now=now,
    )


def _request_id_matches_identity(request_id: str, identity: str) -> bool:
    if request_id == identity:
        return True
    try:
        parsed = json.loads(request_id)
    except (ValueError, TypeError):
        return False
    if not (isinstance(parsed, list) and len(parsed) == 3 and isinstance(parsed[2], str)):
        return False
    tail = parsed[2]
    # A round-tagged durable identity ("\<round\>:\<identity\>"), or a bare embedded identity.
    return tail == identity or tail.partition(":")[2] == identity


def _matching_admissions(runner: Any, session_id: str, identity: str) -> Optional[list[Any]]:
    from gateway.session_authorities import active_authority
    from gateway.session_persistence import authority_persistence

    authority = active_authority(runner)
    if authority is None:
        return None
    store = authority_persistence(authority)
    if store is None:
        return None
    owner = authority.logical_owner(session_id)
    rows = store.admissions.list(session_id=owner, pending_only=False)
    return [r for r in rows if _request_id_matches_identity(str(getattr(r, "request_id", "") or ""), identity)]


async def recover_pending_goal_continuations(
    runner: Any,
    *,
    profile: Optional[str] = None,
    now: Optional[float] = None,
) -> list[tuple[str, str]]:
    """Scan active goals with pending continuations in the current profile scope and recover them."""
    now_ts = time.time() if now is None else float(now)
    outcomes: list[tuple[str, str]] = []
    store = getattr(runner, "session_store", None)
    if store is None:
        return outcomes

    for sid, state in list_pending_goal_continuations():
        pending = state.pending_continuation
        if pending is None or now_ts < pending.next_attempt_at:
            continue
        entry = store.lookup_by_session_id(sid)
        if entry is None or getattr(entry, "suspended", False) or getattr(entry, "session_id", None) != sid:
            clear_pending_continuation(sid, pending.identity)
            continue
        source = runner._restored_source(entry)
        if source is None:
            continue
        if profile and not getattr(source, "profile", None):
            source.profile = profile
        adapter = runner._delivery_adapter_for(source)
        if adapter is not None:
            runner._prime_revived_route(adapter, source)

        # Always check authoritative admissions (even when pending.admitted is False) to catch
        # crashes between admit_route_wake commit and mark_continuation_admitted.
        matched = _matching_admissions(runner, sid, pending.identity)
        if matched:
            statuses = {str(getattr(r, "status", "") or "") for r in matched}
            if "unknown" in statuses:
                await _fail_and_maybe_notify(
                    runner,
                    session_id=sid,
                    identity=pending.identity,
                    source=source,
                    error="continuation turn outcome is unknown after interruption or restart",
                    permanent=True,
                    now=now_ts,
                )
                outcomes.append((sid, "paused_unknown_admission"))
                continue
            if statuses & _INFLIGHT_ADMISSION_STATES:
                continue
            if "terminal" in statuses:
                terminal_outcomes = {
                    str(getattr(r, "outcome", "") or "")
                    for r in matched
                    if str(getattr(r, "status", "") or "") == "terminal"
                }
                if "completed" in terminal_outcomes:
                    clear_pending_continuation(sid, pending.identity)
                    outcomes.append((sid, "cleared_terminal"))
                else:
                    outcome_desc = ",".join(sorted(o for o in terminal_outcomes if o)) or "non-completed"
                    await _fail_and_maybe_notify(
                        runner,
                        session_id=sid,
                        identity=pending.identity,
                        source=source,
                        error=f"continuation turn ended with terminal outcome ({outcome_desc})",
                        permanent=True,
                        now=now_ts,
                    )
                    outcomes.append((sid, "paused_terminal_failure"))
                continue

        outcome = await dispatch_goal_continuation(
            runner,
            session_entry=entry,
            source=source,
            mgr=GoalManager(sid),
            pending=pending,
            now=now_ts,
            from_watcher=True,
        )
        outcomes.append((sid, outcome))
    return outcomes


__all__ = [
    "dispatch_goal_continuation",
    "recover_pending_goal_continuations",
]
