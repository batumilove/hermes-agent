"""Continuity checkpoints in the turn path (``persistence.authority.checkpoints``): a child dispatched under a live claim joins that claim's plan, boot recovery advances every lost claim's plan over its verified evidence, and the next turn reads what was recovered.

No admission's status moves here: a lost person's turn stays ``unknown`` until their Discard, FIFO and approvals are the ledger's, and nothing is dispatched or repeated. A plan is written only for a session the authority holds a claim for (its claim map: logical session id -> ``(admission_id, generation)``), so a CLI turn or a served secondary's never gets one, and history never did. A dispatch names the physical session its agent ran on (a compression lineage's tip); the owner's resolver maps it to the lineage root the claim is keyed by. Best-effort on both paths: a refused or failed checkpoint is logged, never allowed to veto a committed delegation or to hold up boot."""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections import Counter
from typing import Any, Callable, Mapping

from persistence.authority.checkpoints import (
    CHECKPOINT_PLAN_MAX_STEPS, CHECKPOINT_RETENTION_SECONDS, CHECKPOINT_VALUE_MAX_BYTES, Artifact, CheckpointRecord,
    CheckpointStep)
from persistence.core.errors import AuthorityRefusal

__all__ = [
    "BOOT_BUDGET_SECONDS",
    "PLAN_TTL_SECONDS",
    "child_dispatched",
    "clear_dispatch_hook",
    "continuity_at_boot",
    "effect_readbacks",
    "log_continuity_metrics",
    "recovered_artifacts",
    "resume_admission_plan",
    "resume_recovered_plans",
    "set_dispatch_hook",
]

logger = logging.getLogger(__name__)

#: How long a turn's plan carries authority: as long as a plan is retained, so a restart days later still resumes it.
PLAN_TTL_SECONDS = CHECKPOINT_RETENTION_SECONDS
#: The most the boot pass spends advancing plans before boot goes on (the rest waits for the next boot).
BOOT_BUDGET_SECONDS = 10.0
_LOCK_WAIT_SECONDS = 5.0

_claim_lock = threading.Lock()  # the seam's lock for callers that name no owner: sibling dispatches of one turn register or extend the same plan


def child_dispatched(store, epoch: int, claims: Mapping[str, tuple[str, int]], record: Mapping[str, Any],
                     resolve: Callable[[str], str] = lambda session_id: session_id, now: float | None = None,
                     lock: threading.Lock | None = None) -> str | None:
    """A delegation ``record`` persisted for a session with a live claim joins that claim's plan as a ``child`` step:
    the turn's first dispatch registers the plan (``PLAN_TTL_SECONDS`` of authority), a later one extends it.
    ``resolve`` maps the record's physical session (``parent_session_id``, else ``origin_session_id``) to the lineage
    root the claim map is keyed by; ``lock`` is the owner profile's seam lock (sibling dispatches and reads of that
    profile alone serialise on it). ``"registered"`` or ``"extended"``; ``None`` when the session has no live claim,
    the seam's lock could not be taken in time, or the ledger refused (logged), in which case nothing was written."""
    session_id = record.get("parent_session_id") or record.get("origin_session_id")
    if not session_id:
        return None
    claim = claims.get(resolve(session_id))
    if claim is None:
        return None
    admission_id, generation = claim
    step = CheckpointStep("child", record["delegation_id"])
    lock = _claim_lock if lock is None else lock
    if not lock.acquire(timeout=_LOCK_WAIT_SECONDS):
        logger.warning("Continuity plan busy: delegation %s not recorded in admission %s's plan", record["delegation_id"], admission_id)
        return None
    try:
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
    finally:
        lock.release()


def _refused(verb: str, admission_id: str, delegation_id: str, exc: AuthorityRefusal) -> None:
    logger.warning("Continuity checkpoint %s refused for admission %s (delegation %s): %s%s%s", verb, admission_id,
                   delegation_id, exc.reason, f" field={exc.field}" if exc.field else "", f" ({exc.detail})" if exc.detail else "")


def resume_admission_plan(store, epoch: int, admission_id: str, generation: int, now: float | None = None,
                          readbacks_for: Callable[[Any, CheckpointRecord], Mapping[int, bytes] | None] | None = None,
                          counts: Counter | None = None) -> dict[str, int]:
    """Advance one ``unknown`` claim's plan one verified step per call until it holds or is ready (its ``readbacks_for``
    as in :func:`resume_recovered_plans`): what boot does for every lost turn and the owner does for one turn right
    before its resolution settles it. The outcomes counted by status (a hold by its reason); a refusal counts once
    and ends that plan's advance."""
    counts = Counter() if counts is None else counts
    try:
        readbacks = None
        if readbacks_for is not None:
            record = store.admissions.get(admission_id=admission_id)  # the plan is keyed by the claim's own epoch
            plan = None if record is None else store.checkpoints.plan(
                admission_id=admission_id, owner_epoch=record.owner_epoch, generation=generation)
            readbacks = None if plan is None else readbacks_for(record, plan)
        for _ in range(CHECKPOINT_PLAN_MAX_STEPS):
            outcome = store.checkpoints.resume(epoch=epoch, admission_id=admission_id, generation=generation,
                                               now=now, readbacks=readbacks)
            counts[outcome.reason if outcome.status == "hold" else outcome.status] += 1
            if outcome.status != "progress":
                break
    except Exception:  # health: allow BLE001 -- one plan's refusal ends its own advance, not the pass
        logger.warning("Continuity resume refused for admission %s", admission_id, exc_info=True)
        counts["refused"] += 1
    return dict(counts)


def resume_recovered_plans(store, epoch: int, now: float | None = None,
                           readbacks_for: Callable[[Any, CheckpointRecord], Mapping[int, bytes] | None] | None = None,
                           budget_seconds: float = BOOT_BUDGET_SECONDS) -> dict[str, int]:
    """Boot recovery, right after ``admissions.recover`` fenced lost turns ``unknown`` and before unattended ones
    settle: every plan under an ``unknown`` claim advances over its verified evidence
    (:func:`resume_admission_plan`), so a lost turn's completed children become artifacts before anything settles its
    admission. Unattended admissions go first and are never skipped: boot settles them next, and once terminal their
    plan is held ``published`` for good. A person's lost turn is skipped once ``budget_seconds`` is spent (counted
    ``deferred``): it waits for the person's Discard, which resumes it before settling. A store failure is logged
    and ends the pass: boot goes on. Synchronous; off the owner loop."""
    counts: Counter[str] = Counter()
    deadline = time.monotonic() + budget_seconds
    try:
        unknown = store.admissions.list_unknown()
    except Exception:  # health: allow BLE001 -- recovery must not hold up boot
        logger.warning("Continuity plans not resumed at boot: the store refused", exc_info=True)
        return {}
    unattended = _unattended_flags(unknown)
    for record in sorted(unknown, key=lambda record: 0 if unattended[record.admission_id] else 1):
        if time.monotonic() > deadline and not unattended[record.admission_id]:
            counts["deferred"] += 1
            continue
        resume_admission_plan(store, epoch, record.admission_id, record.generation, now=now, readbacks_for=readbacks_for,
                              counts=counts)
    if counts.get("deferred"):
        logger.info("Continuity resume budget spent: %d lost turns' plans wait for their Discard", counts["deferred"])
    if counts:
        logger.info("Continuity plans resumed at boot: %s", dict(counts))
    return dict(counts)


def effect_readbacks(record, plan: CheckpointRecord, *, root: str | None = None) -> dict[int, bytes] | None:
    """The authoritative readbacks for the plan's effects, keyed by step index; ``None`` when the plan declares none.

    ``write_file:<target>``: the bytes the on-disk target holds now, as the file tools' own writer would have left the
    declared content (line endings and a byte-order mark aside); a target that is missing presents the empty bytes — a
    definite absence the resume counts as an attempt — while one that is unreadable, oversized or not absolute on this
    host (a container's, a user's device) is not presented, so its step holds. ``cron_create:<name>`` and
    ``cron_remove:<name>``: the profile's cron store read back through ``cron.jobs`` — a present job presents its name's
    projection, an absent one the empty bytes — so a create reconciles only a job that stands and a remove only a store
    without it; a store that cannot be read presents nothing. The reader vouches for nothing: it presents the mutated
    system, and the resume reconciles only a digest that equals the declared one."""
    import os

    from agent.continuity_effects import CRON_CREATE_PREFIX, CRON_REMOVE_PREFIX, EFFECT_PREFIX, cron_projection

    readbacks: dict[int, bytes] = {}
    cron_names: set[str] | None = None
    for index, step in enumerate(plan.steps):
        if step.kind != "effect":
            continue
        if step.name.startswith(EFFECT_PREFIX):
            target = step.name[len(EFFECT_PREFIX):]
            if not os.path.isabs(target):
                continue
            try:
                if os.path.getsize(target) > CHECKPOINT_VALUE_MAX_BYTES:
                    continue
                with open(target, "rb") as handle:
                    raw = handle.read()
            except FileNotFoundError:
                readbacks[index] = b""  # the write did not land (or was undone): a definite absence, counted as an attempt
                continue
            except OSError:
                continue
            readbacks[index] = _as_declared(raw, step.digest)
        elif step.name.startswith((CRON_CREATE_PREFIX, CRON_REMOVE_PREFIX)):
            if cron_names is None:
                cron_names = _cron_job_names()
            if cron_names is None:
                continue
            prefix = CRON_CREATE_PREFIX if step.name.startswith(CRON_CREATE_PREFIX) else CRON_REMOVE_PREFIX
            name, present = step.name[len(prefix):], step.name[len(prefix):] in cron_names
            if prefix == CRON_CREATE_PREFIX:  # landed: the job stands (its projection); not landed: the empty bytes
                readbacks[index] = cron_projection(name) if present else b""
            else:  # landed: the store without the job (the empty bytes); not landed: the job still stands
                readbacks[index] = b"" if not present else cron_projection(name)
    return readbacks or None


def _cron_job_names() -> set[str] | None:
    """The names of the jobs in the profile's cron store as ``cron.jobs`` reads it under the current home; ``None`` when
    the store cannot be read, so every cron effect holds rather than answers from a guess."""
    try:
        from cron.jobs import load_jobs

        return {str(job.get("name")) for job in load_jobs() if job.get("name")}
    except Exception:  # health: allow BLE001 -- an unreadable store presents nothing
        logger.info("Continuity cron readbacks not read: the cron store could not be loaded", exc_info=True)
        return None


def _as_declared(raw: bytes, digest: str | None) -> bytes:
    """The file's bytes as the declared content: the raw bytes when their SHA-256 is the declared digest, else the
    writer's normalisations of them in turn (a byte-order mark dropped, CRLF as LF, both) when one of those matches —
    so a write the writer re-encoded reconciles as the content the caller meant to leave. None matching: the raw bytes,
    and the resume counts the mismatch as an attempt."""
    if digest is None:
        return raw
    candidates = [raw, raw.lstrip(b"\xef\xbb\xbf"), raw.replace(b"\r\n", b"\n"), raw.lstrip(b"\xef\xbb\xbf").replace(b"\r\n", b"\n")]
    for candidate in candidates:
        if hashlib.sha256(candidate).hexdigest() == digest:
            return candidate
    return raw


def _unattended_flags(records) -> dict[str, bool]:
    """Which of the ``unknown`` records no person submitted (``gateway.session_unattended_unknown.is_unattended``);
    a record that cannot be read as an admission row counts as a person's."""
    from gateway.session_authority import admission_row
    from gateway.session_unattended_unknown import is_unattended

    flags = {}
    for record in records:
        try:
            flags[record.admission_id] = is_unattended(admission_row(record))
        except Exception:  # health: allow BLE001 -- an unreadable row keeps the person's barrier's treatment
            flags[record.admission_id] = False
    return flags


def recovered_artifacts(store, session_id: str, after_seq: int = 0) -> list[tuple[Any, tuple[Artifact, ...]]]:
    """What the session's lost turns left verified: each ``unknown`` admission of ``session_id`` that has a plan with
    recovered artifacts, and each the person already discarded or the owner settled ``failed`` (the turns whose next
    message continues them), newest first, as ``(admission record, artifacts)``; only admissions after ``after_seq``
    are read at all (a caller's watermark). A turn that published its answer has nothing to hand on: its results are
    in the transcript."""
    found = []
    for record in store.admissions.list(session_id=session_id, pending_only=False):
        if record.seq <= after_seq or not (
                record.status == "unknown" or (record.status == "terminal" and record.outcome in ("interrupted", "failed"))):
            continue
        plan: CheckpointRecord | None = store.checkpoints.plan(admission_id=record.admission_id, owner_epoch=record.owner_epoch,
                                                               generation=record.generation)
        if plan is None:
            continue
        artifacts = store.checkpoints.artifacts(admission_id=record.admission_id, owner_epoch=record.owner_epoch,
                                                generation=record.generation)
        if artifacts:
            found.append((record, artifacts))
    found.sort(key=lambda pair: pair[0].seq, reverse=True)
    return found


# ── boot ──────────────────────────────────────────────────────────────────────


def log_continuity_metrics(persistence) -> None:
    """The store's continuity checkpoints in aggregate, once per boot, for the acceptance measurements read off the
    boot log beside the resume pass's own outcome counts."""
    metrics = persistence.checkpoints.metrics()
    logger.info("Continuity checkpoints: %d plans (%d active, %d exhausted), %d steps (%d recovered, %d recorded, "
                "%d open), %d attempts, %d artifact bytes", metrics.plans, metrics.active, metrics.exhausted, metrics.steps,
                metrics.recovered_steps, metrics.recorded_steps, metrics.open_steps, metrics.attempts, metrics.artifact_bytes)


async def continuity_at_boot(step, *args, **kwargs) -> None:
    """One continuity step at boot (the resume pass, the retention prune, the metrics log): off the loop, and a
    refusal or failure of the store is logged and never holds up boot — the checkpoint authority is beside the
    ledger, never in front of it."""
    import asyncio

    try:
        await asyncio.to_thread(step, *args, **kwargs)
    except Exception:  # health: allow BLE001 -- boot goes on; the next boot retries
        logger.warning("Continuity step %s failed at boot", getattr(step, "__name__", "prune"), exc_info=True)


# ── the dispatch seam ─────────────────────────────────────────────────────────

_owners: dict[str, tuple[Any, int, Mapping[str, tuple[str, int]], Callable[[str], str], threading.Lock]] = {}
"""Profile home key -> (store, epoch, claims, resolve, lock): the owner profile a dispatch record's ``_home`` names."""


def set_dispatch_hook(profile_key: str | None, store=None, epoch: int = 0,
                      claims: Mapping[str, tuple[str, int]] | None = None,
                      resolve: Callable[[str], str] = lambda session_id: session_id) -> None:
    """Let a persisted delegation join its claim's plan under one owner profile: ``profile_key`` is the home key the
    dispatch record carries (``_home``), ``claims`` the authority's claim map (kept by reference, so it stays live),
    ``resolve`` maps a dispatch's physical session to the claim map's lineage root. Called per profile (a served
    secondary boots beside the launch authority); ``profile_key=None`` clears every owner (tests, shutdown)."""
    global _owners
    if profile_key is None:
        _owners = {}
        return
    lock = _owners[profile_key][4] if profile_key in _owners else threading.Lock()  # stable across a profile's re-registration
    _owners = {**_owners, profile_key: (store, epoch, {} if claims is None else claims, resolve, lock)}


def clear_dispatch_hook(profile_key: str) -> None:
    """Forget one profile's owner when it is unserved: its retired authority's claim map and handle go with it."""
    global _owners
    _owners = {key: owner for key, owner in _owners.items() if key != profile_key}


def dispatch_persisted(record: Mapping[str, Any]) -> None:
    """Called by ``delegate_task`` after the ledger holds a dispatch; never raises into the dispatch. The record's
    ``_home`` picks the owner profile whose claim map may hold its session."""
    owner = _owners.get(record.get("_home"))
    if owner is None:
        return
    store, epoch, claims, resolve, lock = owner
    try:
        child_dispatched(store, epoch, claims, record, resolve, lock=lock)
    except Exception:  # health: allow BLE001 -- a checkpoint may not veto a committed dispatch
        logger.warning("Continuity dispatch hook failed", exc_info=True)
