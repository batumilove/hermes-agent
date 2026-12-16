"""Continuity checkpoints in the turn path (``persistence.authority.checkpoints``): a child dispatched under a live claim joins that claim's plan, boot recovery advances every lost claim's plan over its verified evidence, and the next turn reads what was recovered.

No admission's status moves here: a lost person's turn stays ``unknown`` until their Discard, FIFO and approvals are the ledger's, and nothing is dispatched or repeated. A plan is written only for a session the authority holds a claim for (its claim map: session id -> ``(admission_id, generation)``), so a CLI turn or a served secondary's never gets one, and history never did. Best-effort on the dispatch path: a refused checkpoint is logged, never allowed to veto a committed delegation (#134889-style liveness)."""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from typing import Any, Mapping

from persistence.authority.checkpoints import (
    CHECKPOINT_PLAN_MAX_STEPS, Artifact, CheckpointRecord, CheckpointStep, ResumeOutcome)
from persistence.core.errors import AuthorityRefusal

__all__ = [
    "PLAN_TTL_SECONDS",
    "child_dispatched",
    "recovered_artifacts",
    "resume_recovered_plans",
    "set_dispatch_hook",
]

logger = logging.getLogger(__name__)

#: How long a turn's plan carries authority: a turn that lost its owner longer ago than this is not resumed.
PLAN_TTL_SECONDS = 24 * 60 * 60

_claim_lock = threading.Lock()  # sibling dispatches of one turn register or extend the same plan


def child_dispatched(store, epoch: int, claims: Mapping[str, tuple[str, int]], record: Mapping[str, Any],
                     now: float | None = None) -> str | None:
    """A delegation ``record`` persisted for a session with a live claim joins that claim's plan as a ``child`` step:
    the turn's first dispatch registers the plan (a day's authority), a later one extends it. ``"registered"`` or
    ``"extended"``; ``None`` when the session has no live claim, or the ledger refused (logged), in which case
    nothing was written."""
    claim = claims.get(record.get("parent_session_id")) or claims.get(record.get("origin_session_id"))
    if claim is None:
        return None
    admission_id, generation = claim
    step = CheckpointStep("child", record["delegation_id"])
    with _claim_lock:
        clock = time.time() if now is None else now
        try:
            store.checkpoints.extend(epoch=epoch, admission_id=admission_id, generation=generation, steps=[step], now=clock)
            return "extended"
        except AuthorityRefusal as exc:
            if (exc.reason, exc.field) != ("not_found", "plan"):
                _refused("extend", admission_id, record["delegation_id"], exc)
                return None
        try:
            store.checkpoints.register(epoch=epoch, admission_id=admission_id, generation=generation, steps=[step],
                                       expires_at=clock + PLAN_TTL_SECONDS, now=clock)
            return "registered"
        except AuthorityRefusal:  # a sibling registered the plan first: the step extends it instead
            try:
                store.checkpoints.extend(epoch=epoch, admission_id=admission_id, generation=generation, steps=[step], now=clock)
                return "extended"
            except AuthorityRefusal as again:
                _refused("extend", admission_id, record["delegation_id"], again)
                return None


def _refused(verb: str, admission_id: str, delegation_id: str, exc: AuthorityRefusal) -> None:
    logger.warning("Continuity checkpoint %s refused for admission %s (delegation %s): %s%s%s", verb, admission_id,
                   delegation_id, exc.reason, f" field={exc.field}" if exc.field else "", f" ({exc.detail})" if exc.detail else "")


def resume_recovered_plans(store, epoch: int, now: float | None = None, readbacks_for: Callable[[Any, CheckpointRecord], Mapping[int, bytes] | None] | None = None) -> dict[str, int]:
    """Boot recovery, right after ``admissions.recover`` fenced lost turns ``unknown`` and before unattended ones
    settle: every plan under an ``unknown`` claim advances one verified step per call until it holds or is ready,
    so a lost turn's completed children become artifacts before anything settles its admission. ``readbacks_for`` is
    the owner's authoritative readback reader for ``effect`` steps (``(admission record, plan)`` -> step index to the
    bytes the mutated system shows now); without one every effect step holds ``awaiting_readback`` and nothing is
    repeated. Counts the outcomes by status (a hold by its reason). Synchronous; runs off the owner loop."""
    counts: Counter[str] = Counter()
    for record in store.admissions.list_unknown():
        readbacks = None
        if readbacks_for is not None:
            plan = store.checkpoints.plan(admission_id=record.admission_id, owner_epoch=record.owner_epoch, generation=record.generation)
            readbacks = None if plan is None else readbacks_for(record, plan)
        for _ in range(CHECKPOINT_PLAN_MAX_STEPS):
            try:
                outcome = store.checkpoints.resume(epoch=epoch, admission_id=record.admission_id,
                                                   generation=record.generation, now=now, readbacks=readbacks)
            except AuthorityRefusal as exc:
                logger.warning("Continuity resume refused for admission %s: %s", record.admission_id, exc.reason)
                break
            counts[outcome.reason if outcome.status == "hold" else outcome.status] += 1
            if outcome.status != "progress":
                break
    if counts:
        logger.info("Continuity plans resumed at boot: %s", dict(counts))
    return dict(counts)


def recovered_artifacts(store, session_id: str) -> list[tuple[Any, tuple[Artifact, ...]]]:
    """What the session's lost turns left verified: each ``unknown`` admission of ``session_id`` that has a plan with
    recovered artifacts, and each the person already discarded or the owner settled ``failed`` (the turns whose next
    message continues them), newest first, as ``(admission record, artifacts)``. A turn that published its answer has
    nothing to hand on: its results are in the transcript."""
    found = []
    for record in store.admissions.list(session_id=session_id, pending_only=False):
        if not (record.status == "unknown" or (record.status == "terminal" and record.outcome in ("interrupted", "failed"))):
            continue
        plan: CheckpointRecord | None = store.checkpoints.plan(admission_id=record.admission_id, owner_epoch=record.owner_epoch,
                                                               generation=record.generation)
        if plan is None:
            continue
        artifacts = store.checkpoints.artifacts(admission_id=record.admission_id, owner_epoch=record.owner_epoch,
                                                generation=record.generation)
        if artifacts:
            found.append((record, artifacts))
    return found


# ── the dispatch seam ─────────────────────────────────────────────────────────

_owners: dict[str, tuple[Any, int, Mapping[str, tuple[str, int]]]] = {}  # profile home key -> (store, epoch, claims)


def set_dispatch_hook(profile_key: str | None, store=None, epoch: int = 0, claims: Mapping[str, tuple[str, int]] | None = None) -> None:
    """Let a persisted delegation join its claim's plan under one owner profile: ``profile_key`` is the home key the
    dispatch record carries (``_home``), ``claims`` the authority's claim map. Called per profile (a served secondary
    boots beside the launch authority); ``profile_key=None`` clears every owner (tests, shutdown)."""
    global _owners
    if profile_key is None:
        _owners = {}
        return
    _owners = {**_owners, profile_key: (store, epoch, {} if claims is None else claims)}


def dispatch_persisted(record: Mapping[str, Any]) -> None:
    """Called by ``delegate_task`` after the ledger holds a dispatch; never raises into the dispatch. The record's
    ``_home`` picks the owner profile whose claim map may hold its session."""
    owner = _owners.get(record.get("_home"))
    if owner is None:
        return
    store, epoch, claims = owner
    try:
        child_dispatched(store, epoch, claims, record)
    except Exception:  # health: allow BLE001 -- a checkpoint may not veto a committed dispatch
        logger.warning("Continuity dispatch hook failed", exc_info=True)
