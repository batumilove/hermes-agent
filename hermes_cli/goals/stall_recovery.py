"""Conservative stalled-goal detection (dry-run audit) and safe bounded recovery.

Every check fails closed on ambiguity: corrupt state, route mismatch, outstanding delivery
obligations or post-response barriers, active turn/compression leases, unknown admissions,
unconfirmed side effects, or epoch/generation drift between two live samples all refuse
recovery. External viewer probes alone do not observe adapter FIFOs and therefore yield
``DRY_RUN_CANDIDATE`` rather than ``RECOVERABLE``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional

from hermes_cli.goals.manager import (
    CONTINUATION_PROMPT_TEMPLATE,
    CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE,
    CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE,
    GoalState,
    _meta_key,
    _render_extra_criteria,
)

logger = logging.getLogger(__name__)

DEFAULT_IDLE_THRESHOLD_SECONDS = 15 * 60.0
DEFAULT_MAX_RECOVERY_ATTEMPTS = 3
DEFAULT_RECOVERY_COOLDOWN_SECONDS = 15 * 60.0
_TERMINAL_DELIVERY_STATES = frozenset({"delivered", "abandoned", "expired", "done", "cancelled"})
_ACTIVE_ADMISSION_STATES = frozenset({"queued", "started", "claimed", "running"})
_ACTIVE_HANDOFF_STATES = frozenset({"pending", "running", "claimed"})
_UNCONFIRMED_EFFECT_DISPOSITIONS = frozenset({"unknown", "unconfirmed", "ambiguous"})


class StallDisposition(str, Enum):
    RECOVERABLE = "recoverable"
    DRY_RUN_CANDIDATE = "dry_run_candidate"
    SKIP = "skip"
    FAIL_CLOSED = "fail_closed"


class RecoveryStatus(str, Enum):
    DRY_RUN = "dry_run"
    RECOVERED = "recovered"
    REFUSED = "refused"
    COOLDOWN = "cooldown"
    BUDGET_EXHAUSTED = "budget_exhausted"


@dataclass(frozen=True)
class LiveSessionSample:
    """One viewer or in-process authority snapshot of a session."""

    stored_session_id: Optional[str]
    running: bool
    pending: tuple[Any, ...]
    queue_held: bool
    authority_epoch: Optional[int]
    execution_generation: Optional[int]


@dataclass(frozen=True)
class GoalSample:
    """Combined persisted goal fingerprint + live authority snapshot."""

    status: str
    created_at: float
    turns_used: int
    max_turns: int
    last_verdict: Optional[str]
    last_turn_at: float
    goal_digest: str
    live: LiveSessionSample


@dataclass(frozen=True)
class StallAuditRecord:
    """Structured dry-run classification of one ``goal:<session_id>`` row."""

    session_id: str
    session_key: Optional[str]
    disposition: StallDisposition
    reasons: tuple[str, ...]
    turns_used: int = 0
    max_turns: int = 0
    idle_seconds: Optional[float] = None
    sample_1: Optional[GoalSample] = None
    sample_2: Optional[GoalSample] = None


@dataclass(frozen=True)
class RecoveryOutcome:
    """Result of one guarded bounded recovery attempt."""

    session_id: str
    status: RecoveryStatus
    reason: str
    request_id: Optional[str] = None
    attempt: int = 0


def _goal_digest(goal_text: str) -> str:
    return hashlib.sha256(goal_text.encode("utf-8", errors="replace")).hexdigest()[:16]


def _goal_fingerprint(state: GoalState) -> tuple[Any, ...]:
    return (state.status, state.created_at, state.turns_used, state.last_turn_at, _goal_digest(state.goal))


def _has_active_wait(state: GoalState, now: float) -> bool:
    if state.waiting_on_pid or state.waiting_on_session or state.waiting_on_delegations > 0:
        return True
    if state.waiting_until and state.waiting_until > now:
        return True
    return bool(state.blocker_verify_pending)


def _check_goal_state(state: GoalState, now: float, idle_threshold_s: float) -> Optional[tuple[StallDisposition, str]]:
    if state.status != "active":
        return StallDisposition.SKIP, f"status_{state.status}"
    if state.last_verdict != "continue":
        verdict = state.last_verdict or "none"
        return StallDisposition.SKIP, f"verdict_{verdict}"
    if state.turns_used >= state.max_turns:
        return StallDisposition.SKIP, "budget_exhausted"
    if _has_active_wait(state, now):
        return StallDisposition.SKIP, "waiting_on_barrier"
    if state.last_turn_at <= 0 or (now - state.last_turn_at) < idle_threshold_s:
        return StallDisposition.SKIP, "not_idle_enough"
    return None


def _latest_user_timestamp_and_side_effects(store: Any, session_id: str) -> tuple[Optional[float], bool]:
    from persistence.conversation.messages import TranscriptRead

    rows = store.messages.read_transcript(str(session_id), TranscriptRead(limit=50, latest=True))
    latest: Optional[float] = None
    unconfirmed_effect = False
    for row in rows or ():
        effect_disp = getattr(row, "effect_disposition", None)
        if effect_disp is None and isinstance(row, dict):
            effect_disp = row.get("effect_disposition")
        if str(effect_disp or "").lower() in _UNCONFIRMED_EFFECT_DISPOSITIONS:
            unconfirmed_effect = True
        evidence_ok = getattr(row, "side_effect_evidence_succeeded", None)
        if evidence_ok is None and isinstance(row, dict):
            evidence_ok = row.get("side_effect_evidence_succeeded")
        if evidence_ok is False:
            unconfirmed_effect = True
        role = getattr(row, "role", None)
        if role is None and isinstance(row, dict):
            role = row.get("role")
        if role != "user":
            continue
        ts = getattr(row, "timestamp", None)
        if ts is None and isinstance(row, dict):
            ts = row.get("timestamp")
        if isinstance(ts, (int, float)):
            latest = max(latest, float(ts)) if latest is not None else float(ts)
    return latest, unconfirmed_effect


def _has_unconfirmed_side_effect(session_row: Any) -> bool:
    meta = getattr(session_row, "metadata", None)
    if not isinstance(meta, dict):
        return False
    return bool(meta.get("unconfirmed_side_effect") or meta.get("pending_external_effect"))


def _check_persistence_barriers(
    store: Any, session_id: str, session_key: str, owner_id: str
) -> Optional[tuple[StallDisposition, str]]:
    from persistence.core.identity import SessionId

    coord = store.coordination
    if coord.has_post_response_barrier(session_key, session_id):
        return StallDisposition.FAIL_CLOSED, "outstanding_delivery_or_barrier"
    if coord.stranded_telegram_obligation_id(session_key, session_id):
        return StallDisposition.FAIL_CLOSED, "outstanding_delivery_or_barrier"
    for ob in coord.list_delivery_obligations(limit=100):
        if ob.get("session_key") == session_key and str(ob.get("state") or "") not in _TERMINAL_DELIVERY_STATES:
            return StallDisposition.FAIL_CLOSED, "outstanding_delivery_or_barrier"
    sid = SessionId(session_id)
    if sid in coord.list_active_turn_lease_ids() or session_id in coord.list_active_turn_lease_ids():
        return StallDisposition.FAIL_CLOSED, "active_lease_or_lock"
    if coord.get_compression_lock_holder(session_id=sid):
        return StallDisposition.FAIL_CLOSED, "active_lease_or_lock"
    handoff = coord.get_handoff(session_id=sid)
    handoff_state = getattr(handoff, "state", None) if handoff is not None else None
    if handoff_state is None and handoff is not None:
        handoff_state = getattr(handoff, "status", None)
    if handoff is not None and str(handoff_state or "") in _ACTIVE_HANDOFF_STATES:
        return StallDisposition.FAIL_CLOSED, "active_lease_or_lock"
    return _check_admissions(store, session_id, owner_id)


def _check_admissions(store: Any, session_id: str, owner_id: str) -> Optional[tuple[StallDisposition, str]]:
    for row in store.admissions.list_unknown():
        target = getattr(row, "target_session_id", None) or getattr(row, "session_id", None)
        if str(target or "") in {session_id, owner_id}:
            return StallDisposition.FAIL_CLOSED, "unknown_admission"
    for row in store.admissions.list(session_id=owner_id, pending_only=False):
        status = str(getattr(row, "status", "") or "")
        if status == "unknown":
            return StallDisposition.FAIL_CLOSED, "unknown_admission"
        if status in _ACTIVE_ADMISSION_STATES:
            return StallDisposition.SKIP, "pending_or_running_admission"
    return None


def _sample_live_once(
    store: Any, session_id: str, live_probe: Callable[[], LiveSessionSample]
) -> tuple[Optional[GoalSample], Optional[str]]:
    raw = store.state_meta.get(_meta_key(session_id))
    if not raw:
        return None, "goal_changed_between_samples"
    try:
        state = GoalState.from_json(raw)
    except (ValueError, TypeError, KeyError):
        return None, "corrupt_goal_state"
    try:
        live = live_probe()
    except Exception:  # health: allow BLE001 -- arbitrary viewer/authority probe failure must fail closed
        logger.debug("stalled-goal live probe failed for %s", session_id, exc_info=True)
        return None, "live_probe_error"
    return (
        GoalSample(
            status=state.status,
            created_at=state.created_at,
            turns_used=state.turns_used,
            max_turns=state.max_turns,
            last_verdict=state.last_verdict,
            last_turn_at=state.last_turn_at,
            goal_digest=_goal_digest(state.goal),
            live=live,
        ),
        None,
    )


def _validate_two_samples(
    session_id: str, s1: GoalSample, s2: GoalSample
) -> Optional[tuple[StallDisposition, str]]:
    for sample in (s1, s2):
        live = sample.live
        if live.stored_session_id != session_id:
            return StallDisposition.FAIL_CLOSED, "stored_session_id_mismatch"
        if live.running:
            return StallDisposition.SKIP, "session_running"
        if live.pending:
            return StallDisposition.SKIP, "pending_admissions"
        if live.queue_held:
            return StallDisposition.FAIL_CLOSED, "queue_held"
        if live.authority_epoch is None or live.execution_generation is None:
            return StallDisposition.FAIL_CLOSED, "missing_authority_epoch_or_generation"
    if (s1.status, s1.created_at, s1.turns_used, s1.last_turn_at, s1.goal_digest) != (
        s2.status,
        s2.created_at,
        s2.turns_used,
        s2.last_turn_at,
        s2.goal_digest,
    ):
        return StallDisposition.FAIL_CLOSED, "goal_changed_between_samples"
    if (
        s1.live.authority_epoch != s2.live.authority_epoch
        or s1.live.execution_generation != s2.live.execution_generation
    ):
        return StallDisposition.FAIL_CLOSED, "unstable_between_samples"
    return None


def classify_stalled_goal(
    *,
    store: Any,
    session_id: str,
    route_entry: Any,
    live_probe: Callable[[], LiveSessionSample],
    adapter_fifo_probe: Optional[Callable[[], bool]] = None,
    now: Optional[float] = None,
    idle_threshold_s: float = DEFAULT_IDLE_THRESHOLD_SECONDS,
) -> StallAuditRecord:
    """Classify one persisted ``goal:<session_id>`` row conservatively (read-only, fail-closed)."""
    from persistence.core.identity import SessionId

    now_ts = time.time() if now is None else float(now)
    session_key = getattr(route_entry, "session_key", None) if route_entry is not None else None

    def _result(
        disp: StallDisposition,
        reason: str = "",
        *,
        turns: int = 0,
        max_turns: int = 0,
        idle_s: Optional[float] = None,
        s1: Optional[GoalSample] = None,
        s2: Optional[GoalSample] = None,
    ) -> StallAuditRecord:
        return StallAuditRecord(
            session_id=session_id,
            session_key=session_key,
            disposition=disp,
            reasons=(reason,) if reason else (),
            turns_used=turns,
            max_turns=max_turns,
            idle_seconds=idle_s,
            sample_1=s1,
            sample_2=s2,
        )

    raw = store.state_meta.get(_meta_key(session_id))
    if not raw:
        return _result(StallDisposition.SKIP, "goal_missing")
    try:
        state = GoalState.from_json(raw)
    except (ValueError, TypeError, KeyError):
        return _result(StallDisposition.FAIL_CLOSED, "corrupt_goal_state")

    idle_s = (now_ts - state.last_turn_at) if state.last_turn_at > 0 else None
    goal_issue = _check_goal_state(state, now_ts, idle_threshold_s)
    if goal_issue is not None:
        return _result(goal_issue[0], goal_issue[1], turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s)

    try:
        session_row = store.sessions.get(SessionId(session_id))
    except Exception:  # health: allow BLE001 -- fail-closed audit boundary on store read error
        logger.debug("stalled-goal session lookup failed for %s", session_id, exc_info=True)
        return _result(StallDisposition.FAIL_CLOSED, "session_lookup_error", turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s)
    if session_row is None or getattr(session_row, "ended_at", None) is not None:
        return _result(StallDisposition.SKIP, "session_closed_or_missing", turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s)
    if _has_unconfirmed_side_effect(session_row):
        return _result(StallDisposition.FAIL_CLOSED, "unconfirmed_side_effect", turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s)

    try:
        latest_user_ts, unconfirmed_effect = _latest_user_timestamp_and_side_effects(store, session_id)
    except Exception:  # health: allow BLE001 -- fail-closed audit boundary on transcript read error
        logger.debug("stalled-goal transcript read failed for %s", session_id, exc_info=True)
        return _result(StallDisposition.FAIL_CLOSED, "transcript_read_error", turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s)
    if unconfirmed_effect:
        return _result(StallDisposition.FAIL_CLOSED, "unconfirmed_side_effect", turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s)
    if latest_user_ts is not None and latest_user_ts > state.last_turn_at:
        return _result(StallDisposition.SKIP, "newer_user_input", turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s)

    if route_entry is None or getattr(route_entry, "suspended", False) or not session_key:
        return _result(StallDisposition.FAIL_CLOSED, "route_missing_or_suspended", turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s)
    if getattr(route_entry, "session_id", None) != session_id:
        return _result(StallDisposition.FAIL_CLOSED, "route_session_mismatch", turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s)

    try:
        owner_id = str(store.lineage.conversation_root(session_id) or session_id)
        barrier_issue = _check_persistence_barriers(store, session_id, session_key, owner_id)
    except Exception:  # health: allow BLE001 -- fail-closed audit boundary on persistence barrier check
        logger.debug("stalled-goal persistence check failed for %s", session_id, exc_info=True)
        return _result(StallDisposition.FAIL_CLOSED, "persistence_check_error", turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s)
    if barrier_issue is not None:
        return _result(barrier_issue[0], barrier_issue[1], turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s)

    s1, err1 = _sample_live_once(store, session_id, live_probe)
    if err1 or s1 is None:
        return _result(StallDisposition.FAIL_CLOSED, err1 or "live_probe_error", turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s)
    s2, err2 = _sample_live_once(store, session_id, live_probe)
    if err2 or s2 is None:
        return _result(StallDisposition.FAIL_CLOSED, err2 or "live_probe_error", turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s, s1=s1)
    sample_issue = _validate_two_samples(session_id, s1, s2)
    if sample_issue is not None:
        return _result(sample_issue[0], sample_issue[1], turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s, s1=s1, s2=s2)

    if adapter_fifo_probe is None:
        return _result(StallDisposition.DRY_RUN_CANDIDATE, "adapter_fifo_unobserved", turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s, s1=s1, s2=s2)
    try:
        fifo_empty = bool(adapter_fifo_probe())
    except Exception:  # health: allow BLE001 -- fail-closed audit boundary on adapter FIFO probe
        logger.debug("stalled-goal adapter FIFO probe failed for %s", session_id, exc_info=True)
        return _result(StallDisposition.FAIL_CLOSED, "adapter_fifo_probe_error", turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s, s1=s1, s2=s2)
    if not fifo_empty:
        return _result(StallDisposition.SKIP, "adapter_fifo_not_empty", turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s, s1=s1, s2=s2)
    return _result(StallDisposition.RECOVERABLE, turns=state.turns_used, max_turns=state.max_turns, idle_s=idle_s, s1=s1, s2=s2)


def audit_stalled_goals(
    *,
    store: Any,
    route_lookup: Callable[[str], Any],
    live_probe_for: Callable[[str], Callable[[], LiveSessionSample]],
    adapter_fifo_probe_for: Optional[Callable[[str], Callable[[], bool]]] = None,
    now: Optional[float] = None,
    idle_threshold_s: float = DEFAULT_IDLE_THRESHOLD_SECONDS,
) -> list[StallAuditRecord]:
    """Read-only dry-run audit over every ``goal:<session_id>`` entry in *store*."""
    records: list[StallAuditRecord] = []
    for entry in store.state_meta.list_prefix("goal:"):
        key = entry.key if hasattr(entry, "key") else entry[0]
        sid = key[len("goal:") :]
        if not sid:
            continue
        route_entry = route_lookup(sid)
        skey = getattr(route_entry, "session_key", None) if route_entry is not None else None
        fifo_probe = adapter_fifo_probe_for(skey) if (adapter_fifo_probe_for is not None and skey) else None
        records.append(
            classify_stalled_goal(
                store=store,
                session_id=sid,
                route_entry=route_entry,
                live_probe=live_probe_for(sid),
                adapter_fifo_probe=fifo_probe,
                now=now,
                idle_threshold_s=idle_threshold_s,
            )
        )
    return records


async def probe_live_session_via_viewer(
    home: Path,
    session_id: str,
    *,
    expected_profile_id: Optional[str] = None,
) -> LiveSessionSample:
    """Read-only viewer probe via ``discover_gateway_endpoint(home)`` + ``session.resume(omit_messages=True)``."""
    from hermes_cli.gateway_client import connect_gateway
    from hermes_cli.gateway_runtime import discover_gateway_endpoint

    discovered = discover_gateway_endpoint(home)
    endpoint = getattr(discovered, "endpoint", None)
    if endpoint is None:
        raise RuntimeError(f"no live gateway endpoint discovered for {home}")
    if expected_profile_id is not None and getattr(endpoint, "profile_id", None) != expected_profile_id:
        raise RuntimeError(
            f"gateway endpoint profile mismatch: expected {expected_profile_id!r}, got {getattr(endpoint, 'profile_id', None)!r}"
        )
    async with connect_gateway(endpoint=endpoint) as client:
        reply = await client.call("session.resume", {"session_id": session_id, "omit_messages": True})
    if not isinstance(reply, dict):
        raise RuntimeError("unexpected non-dict session.resume reply")
    return LiveSessionSample(
        stored_session_id=reply.get("stored_session_id"),
        running=bool(reply.get("running")),
        pending=tuple(reply.get("pending") or ()),
        queue_held=bool(reply.get("queue_held")),
        authority_epoch=reply.get("authority_epoch"),
        execution_generation=reply.get("execution_generation"),
    )


def _continuation_prompt_for(state: GoalState) -> str:
    if state.has_contract():
        contract_block = state.contract.render_block()
        if state.subgoals:
            contract_block = f"{contract_block}\n{_render_extra_criteria(state.subgoals)}"
        return CONTINUATION_PROMPT_WITH_CONTRACT_TEMPLATE.format(goal=state.goal, contract_block=contract_block)
    if state.subgoals:
        return CONTINUATION_PROMPT_WITH_SUBGOALS_TEMPLATE.format(
            goal=state.goal, subgoals_block=state.render_subgoals_block()
        )
    return CONTINUATION_PROMPT_TEMPLATE.format(goal=state.goal)


def recover_stalled_goal(
    *,
    store: Any,
    record: StallAuditRecord,
    admit_fn: Callable[[str, str], Any],
    dry_run: bool = True,
    now: Optional[float] = None,
    max_attempts: int = DEFAULT_MAX_RECOVERY_ATTEMPTS,
    cooldown_seconds: float = DEFAULT_RECOVERY_COOLDOWN_SECONDS,
) -> RecoveryOutcome:
    """Safely recover a single ``RECOVERABLE`` stalled goal with CAS + bounded retries."""
    if record.disposition is not StallDisposition.RECOVERABLE:
        return RecoveryOutcome(
            session_id=record.session_id,
            status=RecoveryStatus.REFUSED,
            reason=f"disposition={record.disposition.value}: {','.join(record.reasons)}",
        )
    if dry_run:
        return RecoveryOutcome(
            session_id=record.session_id,
            status=RecoveryStatus.DRY_RUN,
            reason="dry_run enabled; no admission performed",
        )
    from agent.estop import check_paused

    if check_paused("goal_recovery", logger):
        return RecoveryOutcome(
            session_id=record.session_id,
            status=RecoveryStatus.REFUSED,
            reason="estop paused",
        )

    now_ts = time.time() if now is None else float(now)
    raw = store.state_meta.get(_meta_key(record.session_id))
    if not raw:
        return RecoveryOutcome(session_id=record.session_id, status=RecoveryStatus.REFUSED, reason="goal_missing")
    try:
        state = GoalState.from_json(raw)
    except (ValueError, TypeError, KeyError):
        return RecoveryOutcome(session_id=record.session_id, status=RecoveryStatus.REFUSED, reason="corrupt_goal_state")
    if (
        record.sample_2 is None
        or _goal_fingerprint(state)
        != (
            record.sample_2.status,
            record.sample_2.created_at,
            record.sample_2.turns_used,
            record.sample_2.last_turn_at,
            record.sample_2.goal_digest,
        )
    ):
        return RecoveryOutcome(
            session_id=record.session_id,
            status=RecoveryStatus.REFUSED,
            reason="goal_changed_before_recovery",
        )

    origin_tag = f"{state.created_at:.6f}:{state.turns_used}"
    try:
        goal_payload = json.loads(raw)
    except (ValueError, TypeError):
        return RecoveryOutcome(session_id=record.session_id, status=RecoveryStatus.REFUSED, reason="corrupt_goal_state")
    if not isinstance(goal_payload, dict):
        return RecoveryOutcome(session_id=record.session_id, status=RecoveryStatus.REFUSED, reason="corrupt_goal_state")

    prev_rec = goal_payload.get("_stall_recovery")
    prev = prev_rec if isinstance(prev_rec, dict) else {}
    if prev.get("origin") != origin_tag:
        attempts, last_at = 0, 0.0
    else:
        attempts = int(prev.get("attempts") or 0)
        last_at = float(prev.get("last_attempt_at") or 0.0)

    if attempts >= max_attempts:
        return RecoveryOutcome(
            session_id=record.session_id,
            status=RecoveryStatus.BUDGET_EXHAUSTED,
            reason=f"recovery attempts exhausted ({attempts}/{max_attempts})",
            attempt=attempts,
        )
    if last_at > 0 and (now_ts - last_at) < cooldown_seconds:
        return RecoveryOutcome(
            session_id=record.session_id,
            status=RecoveryStatus.COOLDOWN,
            reason=f"cooldown active ({int(cooldown_seconds - (now_ts - last_at))}s remaining)",
            attempt=attempts,
        )

    next_attempt = attempts + 1
    request_id = f"goal-recovery:{record.session_id}:{origin_tag}:{next_attempt}"
    goal_payload["_stall_recovery"] = {
        "origin": origin_tag,
        "attempts": next_attempt,
        "last_attempt_at": now_ts,
        "request_id": request_id,
    }
    updated_raw = json.dumps(goal_payload, ensure_ascii=False)
    # Atomic CAS against the existing goal:<session_id> row: works on attempt 1 in SQLite
    # and rejects if the goal itself was paused, cleared, or replaced concurrently.
    if not store.state_meta.replace(_meta_key(record.session_id), raw, updated_raw):
        return RecoveryOutcome(
            session_id=record.session_id,
            status=RecoveryStatus.REFUSED,
            reason="concurrent_recovery_race",
            attempt=attempts,
        )

    prompt = _continuation_prompt_for(state)
    admit_fn(request_id, prompt)
    return RecoveryOutcome(
        session_id=record.session_id,
        status=RecoveryStatus.RECOVERED,
        reason="stalled goal recovery admitted",
        request_id=request_id,
        attempt=next_attempt,
    )


__all__ = [
    "DEFAULT_IDLE_THRESHOLD_SECONDS",
    "DEFAULT_MAX_RECOVERY_ATTEMPTS",
    "DEFAULT_RECOVERY_COOLDOWN_SECONDS",
    "GoalSample",
    "LiveSessionSample",
    "RecoveryOutcome",
    "RecoveryStatus",
    "StallAuditRecord",
    "StallDisposition",
    "audit_stalled_goals",
    "classify_stalled_goal",
    "probe_live_session_via_viewer",
    "recover_stalled_goal",
]
