"""Durable pending goal continuation state and CAS persistence helpers.

A continuation record is written atomically inside ``GoalState`` when the judge (or gate)
decides to continue, using a deterministic identity derived from
``(session_id, created_at, turns_used)``. Restart/crash recovery uses compare-and-set
(``state_meta.replace``) so concurrent pause, clear, replacement, or newer turns always win.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import asdict, dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)

DEFAULT_CONTINUATION_MAX_ATTEMPTS = 8
_MAX_BACKOFF_SECONDS = 60.0
_BASE_BACKOFF_SECONDS = 2.0


def goal_continuation_identity(session_id: str, created_at: float, turns_used: int, round_number: int = 0) -> str:
    """Stable deterministic admission identity for one goal continuation boundary."""
    # Preserve outstanding IDs from before rounds existed. Budget resets
    # reuse turn numbers, so subsequent rounds need their own namespace.
    base = f"goal-cont:{session_id}:{float(created_at):.6f}:{int(turns_used)}"
    return f"{base}:r{round_number}" if round_number else base


def durable_goal_round(session_id: str, state: Any) -> str:
    """Group turns within a round. Rotating the session invalidates the old wake."""
    return goal_continuation_identity(session_id, state.created_at, 0, state.round)


def durable_round_from_identity(identity: str) -> str:
    """Normalize only the turn counter, preserving session, creation time and budget round."""
    return re.sub(r':\d+(:r\d+)?$', r':0\1', identity)


@dataclass
class PendingGoalContinuation:
    """Durable handoff persisted inside ``GoalState`` until admitted and settled."""

    identity: str
    prompt: str
    created_at: float = 0.0
    attempts: int = 0
    max_attempts: int = DEFAULT_CONTINUATION_MAX_ATTEMPTS
    next_attempt_at: float = 0.0
    last_error: Optional[str] = None
    admitted: bool = False
    coalesced_request_id: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[dict[str, Any]]) -> Optional[PendingGoalContinuation]:
        if not isinstance(data, dict):
            return None
        identity = str(data.get("identity") or "").strip()
        prompt = str(data.get("prompt") or "")
        if not identity or not prompt:
            return None
        return cls(
            identity=identity,
            prompt=prompt,
            created_at=float(data.get("created_at") or 0.0),
            attempts=int(data.get("attempts") or 0),
            max_attempts=max(1, int(data.get("max_attempts") or DEFAULT_CONTINUATION_MAX_ATTEMPTS)),
            next_attempt_at=float(data.get("next_attempt_at") or 0.0),
            last_error=(str(data["last_error"]) if data.get("last_error") is not None else None),
            admitted=bool(data.get("admitted")),
            coalesced_request_id=data.get("coalesced_request_id"),
        )


def _cas_update_pending(
    session_id: str,
    identity: str,
    mutator: Any,
    *,
    db: Optional[Any] = None,
) -> tuple[bool, Any]:
    """Compare-and-set update on ``goal:<session_id>`` iff active and matching *identity*."""
    from hermes_cli.goals.manager import GoalState, _get_session_db, _meta_key

    store = db if db is not None else _get_session_db()
    if store is None:
        return False, None
    key = _meta_key(session_id)
    for _ in range(3):
        raw = store.state_meta.get(key)
        if not raw:
            return False, None
        try:
            state = GoalState.from_json(raw)
        except (ValueError, TypeError, KeyError):
            return False, None
        pending = state.pending_continuation
        if state.status != "active" or pending is None or pending.identity != identity:
            return False, None
        result = mutator(state, pending)
        if store.state_meta.replace(key, raw, state.to_json()):
            return True, result
    return False, None


def mark_continuation_admitted(
    session_id: str, identity: str, *, coalesced_request_id: Optional[str] = None, db: Optional[Any] = None,
) -> bool:
    """Record that *identity* was durably committed to the session authority FIFO."""

    def _mutate(_state: Any, pending: PendingGoalContinuation) -> None:
        pending.admitted = True
        pending.coalesced_request_id = coalesced_request_id
        pending.last_error = None

    ok, _ = _cas_update_pending(session_id, identity, _mutate, db=db)
    return ok


def clear_pending_continuation(session_id: str, identity: str, *, db: Optional[Any] = None) -> bool:
    """Clear a settled or stale pending continuation iff *identity* still matches."""

    def _mutate(state: Any, _pending: PendingGoalContinuation) -> None:
        state.pending_continuation = None

    ok, _ = _cas_update_pending(session_id, identity, _mutate, db=db)
    return ok


def record_continuation_failure(
    session_id: str,
    identity: str,
    error: str,
    *,
    permanent: bool = False,
    now: Optional[float] = None,
    db: Optional[Any] = None,
) -> tuple[bool, bool, Optional[str]]:
    """Record a transient or permanent continuation failure via CAS.

    Returns ``(updated, paused_permanently, actionable_notice)``.
    """
    now_ts = time.time() if now is None else float(now)
    clean_err = (str(error or "unknown error").strip() or "unknown error")[:300]

    def _mutate(state: Any, pending: PendingGoalContinuation) -> tuple[bool, Optional[str]]:
        pending.attempts += 1
        pending.last_error = clean_err
        if permanent or pending.attempts >= pending.max_attempts:
            state.status = "paused"
            state.paused_reason = f"goal continuation failed ({pending.attempts}/{pending.max_attempts}): {clean_err}"
            state.pending_continuation = None
            notice = (
                f"⏸ Goal paused — automatic continuation failed ({clean_err}). "
                "Inspect the session and use /goal resume once resolved, or /goal clear to stop."
            )
            return True, notice
        delay = min(_MAX_BACKOFF_SECONDS, _BASE_BACKOFF_SECONDS * (2 ** min(pending.attempts - 1, 6)))
        pending.next_attempt_at = now_ts + delay
        return False, None

    ok, result = _cas_update_pending(session_id, identity, _mutate, db=db)
    if not ok or result is None:
        return False, False, None
    paused, notice = result
    return True, paused, notice


def list_pending_goal_continuations(db: Optional[Any] = None) -> list[tuple[str, Any]]:
    """All active ``goal:<session_id>`` rows carrying a ``pending_continuation``."""
    from hermes_cli.goals.manager import GoalState, _get_session_db

    store = db if db is not None else _get_session_db()
    if store is None:
        return []
    out: list[tuple[str, Any]] = []
    for entry in store.state_meta.list_prefix("goal:"):
        key, raw = (entry.key, entry.value) if hasattr(entry, "key") else entry
        sid = key[len("goal:") :]
        if not sid or not raw:
            continue
        try:
            state = GoalState.from_json(raw)
        except (ValueError, TypeError, KeyError):
            continue
        if state.status == "active" and state.pending_continuation is not None:
            out.append((sid, state))
    return out


def store_has_pending_goal_continuation(store: Any) -> bool:
    """Fast idle-gate check: True if any active goal has a pending continuation."""
    return bool(list_pending_goal_continuations(db=store))


__all__ = [
    "DEFAULT_CONTINUATION_MAX_ATTEMPTS",
    "PendingGoalContinuation",
    "clear_pending_continuation",
    "goal_continuation_identity",
    "list_pending_goal_continuations",
    "mark_continuation_admitted",
    "record_continuation_failure",
    "store_has_pending_goal_continuation",
]
