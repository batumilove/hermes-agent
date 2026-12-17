"""Bounded failure accounting for a turn's continuity plan (``gateway.session_continuity``): a child that ended in a definite failure — its run errored or stalled, a provider timeout included — counts one attempt at its step, so once the plan's bound is spent no further automatic resume moves it. The claim is resolved through the same per-profile seam the dispatch path uses (the record's ``_home`` picks the owner, the owner's resolver maps its physical session to the claim map's lineage root), and only the plan's next open step counts: a failure behind an earlier open step is the resume's to count from the ledger, as a read recorded ahead of it never is. Best-effort: a refusal is logged at info and never raised into the completion path."""

from __future__ import annotations

import logging
from typing import Any, Mapping

from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger(__name__)

__all__ = ["FAILED_STATUSES", "child_failed"]

#: The completions that are a definite failure; ``interrupted`` is the person's stop and ``unknown`` is not definite.
FAILED_STATUSES = frozenset({"error", "stalled"})


def child_failed(record: Mapping[str, Any], status: str, now: float | None = None) -> str | None:
    """Count ``status`` against the child's step in its claim's plan: ``"counted"``, ``"exhausted"`` once the plan's
    bound is spent, or ``None`` when there is nothing to count (not a definite failure, no owner profile, no live
    claim, no plan or step, or a refusal — logged)."""
    if status not in FAILED_STATUSES:
        return None
    from gateway.session_continuity import _owners

    owner = _owners.get(record.get("_home"))
    if owner is None:
        return None
    store, epoch, claims, resolve, _lock = owner
    session_id = record.get("parent_session_id") or record.get("origin_session_id")
    claim = claims.get(resolve(session_id)) if session_id else None
    if claim is None:
        return None
    admission_id, generation = claim
    try:
        plan = store.checkpoints.plan(admission_id=admission_id, owner_epoch=epoch, generation=generation)
        if plan is None:
            return None
        step = next((index for index, planned in enumerate(plan.steps)
                     if planned.kind == "child" and planned.name == record["delegation_id"]), None)
        if step is None:
            return None
        outcome = store.checkpoints.fail(epoch=epoch, admission_id=admission_id, generation=generation, step=step, now=now)
        return "exhausted" if outcome.exhausted else "counted"
    except AuthorityRefusal as exc:  # the ledger's own refusal (a step not next, a claim just lost) is expected
        logger.info("Continuity attempt not counted for delegation %s: %s%s%s", record.get("delegation_id"), exc.reason,
                    f" field={exc.field}" if exc.field else "", f" ({exc.detail})" if exc.detail else "")
        return None
    except Exception:  # health: allow BLE001 -- a checkpoint may not raise into the completion path
        logger.warning("Continuity attempt not counted for delegation %s", record.get("delegation_id"), exc_info=True)
        return None
