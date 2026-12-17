"""Continuity checkpoints over the admission ledger: the plan a started admission's live claim registers for its turn before it acts, the checkpoint each step records as the owner verifies its artifact, and the bounded, deduplicated resume a later owner runs over both once the claim was lost.

Future-only. ``resume`` reads no admission row unless a plan exists at that ``(admission_id, generation)`` (it checks the plan first, right after the epoch fence), so every admission admitted before a plan was registered (all of history) is never even read, and boot recovery never consults these tables. No verb changes an admission's status, so an ``unknown`` row stays the person's barrier (``admissions.resolve_unknown``), the FIFO order behind it is the ledger's and every approval is the one the turn already had: a resume never settles, requeues, replays or dispatches.

Identity and provenance. A plan is keyed by the claim that produced it, ``(admission_id, owner_epoch, generation)``, the three a ``ClaimedAdmission`` carries; the row's ``target_session_id`` is its ``scope``. ``register`` is accepted only inside one write where the epoch fence holds, the row is ``started`` under exactly that ``(epoch, generation)`` and the session's runtime generation is that generation: the live claim holder is the only producer. The registering write reads ``runtime_epoch.instance_id`` into ``producer``, and ``provenance`` is :func:`plan_provenance`: the admission fingerprint of the plan's identity, scope, steps, attempt bound, expiry, producer and registration time. ``resume`` decodes the stored steps and recomputes the digest over the stored row, holding (``provenance``) on a corrupt row or any mismatch. The digest is the ledger's own tamper-evidence (the trust boundary is the store file, as for ``payload_digest``): it refuses an edited plan, not a writer that can rewrite the row and its digest together.

Steps. :class:`CheckpointStep` is ``(kind, name, digest)``: a ``read`` is an investigation artifact the owner read (``digest`` may pin the bytes it must carry), a ``child`` is a delegated child's result (``name`` its delegation id, ``digest`` unset: the delegation ledger's completion supplies it), an ``effect`` is a mutation (``name`` its key, ``digest`` the SHA-256 of the authoritative readback bytes expected after it). A plan holds :data:`CHECKPOINT_PLAN_MAX_STEPS` steps at most with unique ``(kind, name)``.

Progress. ``record`` is the owner's checkpoint: step ``index`` in order, under the live claim, with the verified value (a ``read``'s bytes, an ``effect``'s readback bytes) or, for a ``child``, with nothing (the ledger's ``completed`` row is read inside the write, bound to the plan's session by its origin or parent session id; a routing key names a chat route, not a session, so it never binds); its exact retry replays, another value conflicts. ``extend`` lets the live owner append ``read`` and ``child`` steps it could not name at registration, before the plan is exhausted: never an ``effect`` (a mutation is declared before it runs or not at all), never a repeated ``(kind, name)``, the plan's bound and provenance recomputed over the longer list so a resume verifies the plan as extended. ``fail`` counts the owner's failed attempt at the next open step (a provider timeout, a failed review); at ``max_attempts`` (:data:`CHECKPOINT_MAX_ATTEMPTS` unless the plan says fewer) the plan is ``exhausted`` and no further checkpoint, extension or resume moves it. ``resume`` is one step per call, in order, under the current epoch, the clock read inside each transaction: a recorded step verifies by digest (and by its pinned digest, and against any readback presented for it), an unrecorded ``child`` recovers from the ledger's completion of a delegation bound to the plan's session and an unrecorded ``effect`` only from a readback the caller read from the authoritative system that hashes to the plan's digest; a child still running, never dispatched or dispatched from another session, and an inactive, expired, exhausted or terminal state hold; an unrecorded ``read`` holds nothing: it is lost (the next turn reads again), never redone by the resume and never a bar for the steps behind it, so a turn that read while a child ran still recovers that child. A hold writes nothing but a definite failure's attempt count, which counts the calls that observed the failure (not distinct remediation work); a verified step is written once, under the step's primary key, so a duplicate or concurrent attempt replays it. ``ready`` means every step is verified, not that the turn is accepted, delivered or free to mutate: the artifacts are the recovered values for the continuation a person's resolution lets run.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Literal, Mapping, Protocol, runtime_checkable

from ..core.errors import AuthorityRefusal
from .vocabulary import admission_fingerprint

__all__ = [
    "CHECKPOINT_MAX_ATTEMPTS",
    "CHECKPOINT_PLAN_MAX_STEPS",
    "CHECKPOINT_RETENTION_SECONDS",
    "CHECKPOINT_VALUE_MAX_BYTES",
    "Artifact",
    "CheckpointKind",
    "CheckpointMetrics",
    "CheckpointRecord",
    "CheckpointRepository",
    "CheckpointStep",
    "ResumeOutcome",
    "StepRecord",
    "plan_provenance",
]

#: Steps one plan holds at most: the bound on a resume's progress and on the plan text.
CHECKPOINT_PLAN_MAX_STEPS = 32
#: Failed attempts at a step a plan spends before it is exhausted, unless the plan says fewer.
CHECKPOINT_MAX_ATTEMPTS = 2
#: The largest value a step records, a child's result or a readback presents.
CHECKPOINT_VALUE_MAX_BYTES = 1_048_576
#: How long a plan whose admission is terminal or retired is kept before ``prune`` drops it with its steps: the
#: next turn may still reuse its recovered artifacts.
CHECKPOINT_RETENTION_SECONDS = 7 * 24 * 60 * 60

CheckpointKind = Literal["read", "child", "effect"]
_KINDS = frozenset({"read", "child", "effect"})
_DIGEST = re.compile(r"[a-f0-9]{64}")
_NAME_MAX = 256


@dataclass(frozen=True, slots=True)
class CheckpointStep:
    """One planned step: ``digest`` pins a ``read``'s bytes, is the expected readback of an ``effect`` and is unset for a ``child``."""

    kind: CheckpointKind
    name: str
    digest: str | None = None


@dataclass(frozen=True, slots=True)
class CheckpointRecord:
    """One stored plan: its claim identity, scope, steps, bound and expiry, whether it still carries authority (``active``, false once revoked) and whether its attempts are spent (``exhausted``), the owner instance that registered it and the provenance digest over it all."""

    admission_id: str
    owner_epoch: int
    generation: int
    scope: str
    steps: tuple[CheckpointStep, ...]
    max_attempts: int
    expires_at: float
    active: bool
    exhausted: bool
    producer: str
    provenance: str
    registered_at: float


@dataclass(frozen=True, slots=True)
class StepRecord:
    """One step's state under its plan: ``open`` until the owner records it, ``recorded`` with the owner's verified value, ``recovered`` once a resume verified it; ``attempts`` is the failures spent on an open step. The value itself is read through :class:`Artifact`."""

    step: int
    kind: CheckpointKind
    name: str
    state: Literal["open", "recorded", "recovered"]
    digest: str | None
    attempts: int
    updated_at: float


@dataclass(frozen=True, slots=True)
class Artifact:
    """A recovered step's verified value: a read's bytes, a child's result as the ledger stored it, an effect's readback bytes."""

    step: int
    kind: CheckpointKind
    name: str
    value: bytes


@dataclass(frozen=True, slots=True)
class CheckpointMetrics:
    """The store's continuity checkpoints in aggregate, for acceptance measurement: plans by standing, steps by state
    (``recovered`` are the verified artifacts a later turn may reuse), the attempts spent and the artifact bytes held."""

    plans: int
    active: int
    exhausted: int
    steps: int
    recovered_steps: int
    recorded_steps: int
    open_steps: int
    attempts: int
    artifact_bytes: int


@dataclass(frozen=True, slots=True)
class ResumeOutcome:
    """What one ``resume`` did: ``progress`` recovered ``step``; ``ready`` found every step verified; ``exhausted`` found the plan's attempts spent (``step``: its first unverified one); ``hold`` moved nothing, for ``reason``: ``no_plan``, ``inactive``, ``expired``, ``published`` (a terminal admission), ``live_owner`` (a claim still started under another epoch), ``provenance``, ``unrecorded``, ``unverified`` (a stored value or a presented readback that no longer matches, or an oversized result), ``uncertain`` (a child not completed, never dispatched, or dispatched from another session), ``awaiting_readback`` or ``failed`` (a child that ended otherwise, or a readback that did not match; that call counted an attempt). ``step`` is the step the call recovered or stopped at."""

    status: Literal["hold", "progress", "ready", "exhausted"]
    step: int | None
    reason: str | None


def plan_provenance(*, admission_id: str, owner_epoch: int, generation: int, scope: str, steps: tuple[CheckpointStep, ...],
                    max_attempts: int, expires_at: float, producer: str, registered_at: float) -> str:
    """The provenance digest of a plan: the admission fingerprint over everything the plan claims and the owner
    instance that registered it; ``resume`` recomputes it over the stored row."""
    return admission_fingerprint(canonical_target=f"{admission_id}:{owner_epoch}:{generation}", payload={
        "scope": scope, "steps": [[step.kind, step.name, step.digest] for step in steps], "max_attempts": max_attempts,
        "expires_at": expires_at, "producer": producer, "registered_at": registered_at})


def decode_steps(text: str) -> tuple[CheckpointStep, ...] | None:
    """The steps a stored plan declares, or ``None`` when its text is not the list ``register`` wrote: anything but a
    JSON list of three-field rows (``kind``, ``name``, ``digest``) with the field types ``register`` validates, held
    as provenance."""
    import json

    try:
        rows = json.loads(text)
        if not isinstance(rows, list) or any(not isinstance(row, list) or len(row) != 3 for row in rows):
            return None
        steps = [CheckpointStep(*row) for row in rows]
    except (TypeError, ValueError):  # not JSON
        return None
    try:
        return validate_steps(steps)
    except AuthorityRefusal:
        return None


def validate_steps(steps) -> tuple[CheckpointStep, ...]:
    """``steps`` as a tuple of :class:`CheckpointStep`, else ``AuthorityRefusal('invalid_params', field=...)`` naming the
    first fault: the list itself (``steps``), a step's ``kind``, ``name`` or ``digest`` (their types before anything
    else, so a decoded list or object in a field is refused, never raised on), or a ``(kind, name)`` repeated."""
    if not isinstance(steps, (list, tuple)) or not 1 <= len(steps) <= CHECKPOINT_PLAN_MAX_STEPS:
        raise AuthorityRefusal("invalid_params", field="steps")
    seen = set()
    for step in steps:
        kind = getattr(step, "kind", None)
        name = getattr(step, "name", None)
        digest = getattr(step, "digest", None)
        if not isinstance(kind, str) or kind not in _KINDS:
            raise AuthorityRefusal("invalid_params", field="kind")
        if not isinstance(name, str) or not name.strip() or len(name) > _NAME_MAX:
            raise AuthorityRefusal("invalid_params", field="name")
        pinned = isinstance(digest, str) and _DIGEST.fullmatch(digest)
        if ((kind == "child" and digest is not None) or (kind == "effect" and not pinned)
                or (kind == "read" and digest is not None and not pinned)):
            raise AuthorityRefusal("invalid_params", field="digest")
        if (kind, name) in seen:
            raise AuthorityRefusal("invalid_params", field="steps")
        seen.add((kind, name))
    return tuple(steps)


def value_digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


@runtime_checkable
class CheckpointRepository(Protocol):
    """The continuity checkpoints of the handle's profile; every verb is one transaction or one read. ``now`` is the clock the verb runs at; unset, it is read inside each transaction the verb opens. Every verb names its claim by ``admission_id`` (a non-empty string, ``invalid_params`` otherwise) and ``generation``."""

    # Writes

    def register(self, *, epoch: int, admission_id: str, generation: int, steps, expires_at: float,
                 max_attempts: int = CHECKPOINT_MAX_ATTEMPTS, now: float | None = None) -> tuple[CheckpointRecord, bool]:
        """Register the live claim's plan; the bool is ``created``.

        Order: ``steps`` (:func:`validate_steps`), ``expires_at`` after ``now`` and ``max_attempts`` within ``1..CHECKPOINT_MAX_ATTEMPTS`` (``invalid_params`` with the field named); then, on the read and again inside the write: epoch (``stale_epoch``); the row (``not_found``); its ``generation`` and the session's (``stale_generation``); the row ``started`` under ``epoch`` (``stale_generation``); then the plan at the claim's identity: the same steps, expiry and bound replay ``(row, False)``, anything else is ``admission_conflict`` naming the field. The new row takes the row's target as ``scope``, the store's ``runtime_epoch.instance_id`` as ``producer`` and :func:`plan_provenance` over both.
        """
        ...

    def record(self, *, epoch: int, admission_id: str, generation: int, step: int, value: bytes | None = None,
               now: float | None = None) -> StepRecord:
        """The owner's checkpoint of ``step``, under the live claim (the fence order of ``register``).

        The step index is within the plan (``invalid_params``); the plan is active, unexpired and not exhausted (``admission_conflict``, field ``plan``); every earlier ``child`` or ``effect`` step is recorded or recovered (``admission_conflict``, field ``step``) — a ``read``'s value is its own, so a read is recorded whatever stands before it. A ``read`` or ``effect`` takes ``value`` (a ``child`` takes none: ``invalid_params``, field ``value``), at most :data:`CHECKPOINT_VALUE_MAX_BYTES`; a recorded step with the same value replays, another value is ``admission_conflict`` (field ``value``); a ``read``'s bytes must carry its pinned digest when it has one and an ``effect``'s readback must carry its digest (field ``digest``). A ``child`` reads the delegation ledger inside the write: a row ``completed``, its origin or parent session id the plan's scope and its result within the limit, supplies the result text as the value; anything else (running, another session's, ambiguous or oversized) is ``admission_conflict`` (field ``ledger``).
        """
        ...

    def extend(self, *, epoch: int, admission_id: str, generation: int, steps, now: float | None = None) -> CheckpointRecord:
        """Append ``steps`` to the live claim's plan, under the ``record`` fence: active, unexpired, unexhausted.

        ``steps`` (:func:`validate_steps`) are appended in order; each must be a ``read`` or a ``child`` (an ``effect`` is ``admission_conflict`, field ``kind``) and no ``(kind, name)`` may repeat the plan's or another new one (field ``steps``); the plan may not exceed :data:`CHECKPOINT_PLAN_MAX_STEPS` (``invalid_params``). The exact retry (the plan already ending in those steps) replays the record without a write; anything else replaces the plan's steps and its provenance in one write, keeping the registration time, producer, expiry and bound.
        """
        ...

    def record_read(self, *, epoch: int, admission_id: str, generation: int, step: CheckpointStep, value: bytes,
                    now: float | None = None) -> StepRecord:
        """A ``read`` joins the live claim's plan and is recorded with its ``value`` in one write (the ``record`` fence: active, unexpired, unexhausted).

        The step is found by ``(kind, name)``: absent, it is appended (the plan within :data:`CHECKPOINT_PLAN_MAX_STEPS`, ``invalid_params`` field ``steps``; the provenance recomputed) and recorded; present and open, it is recorded; present and recorded or recovered, the same ``value`` replays and another is ``admission_conflict`` (field ``value``). A read never waits for an earlier open step — it depends on no child — so a plan's later children are never wedged behind a read its owner made while they ran; the resume still walks the steps in order. A step that is not a ``read`` is ``invalid_params`` (field ``kind``); the value's limits and the step's pinned digest are ``record``'s.
        """
        ...

    def declare_effect(self, *, epoch: int, admission_id: str, generation: int, step: CheckpointStep,
                       now: float | None = None) -> CheckpointRecord:
        """Declare an ``effect`` step, with the digest of the state it means to leave, on the live claim's plan before it runs.

        The one way an effect joins a plan after registration (``extend`` refuses effects; the digest is committed from the caller's intent, never from the effect's own report). The ``extend`` fence and rules otherwise: active, unexpired, unexhausted, no repeated ``(kind, name)``, within :data:`CHECKPOINT_PLAN_MAX_STEPS`, the provenance recomputed; a step that is not an ``effect`` or carries no digest is ``invalid_params`` (field ``kind``/``digest``); the exact retry (the plan already holding it with that digest) replays without a write, another digest for the same name is ``admission_conflict`` (field ``digest``).
        """
        ...

    def fail(self, *, epoch: int, admission_id: str, generation: int, step: int, now: float | None = None) -> CheckpointRecord:
        """Count the live owner's failed attempt at the next open ``step`` (every earlier ``child`` or ``effect`` step recorded or recovered, ``admission_conflict`` field ``step``; a step already recorded or recovered likewise): one more on its row, the plan ``exhausted`` once the count reaches its bound; past the bound, or on an inactive or expired plan (``admission_conflict``, field ``plan``), nothing is written. Past the bound the record answers as it is."""
        ...

    def revoke(self, *, epoch: int, admission_id: str, generation: int, now: float | None = None) -> CheckpointRecord:
        """End the plan's authority: ``active`` false, one write, under the same claim fence as ``resume`` (the row ``started`` under ``epoch`` or ``unknown``; otherwise ``stale_generation``); the exact retry replays the record without one."""
        ...

    def prune(self, *, now: float | None = None) -> int:
        """Drop the plans whose admission is terminal or retired (no row, or ``terminal``) and that expired or were registered more than :data:`CHECKPOINT_RETENTION_SECONDS` before ``now``, with their steps; the count dropped, in one write. A plan under a live or ``unknown`` claim is never dropped, however old: the person's barrier keeps it. ``now`` unset reads the clock inside the write."""
        ...

    def resume(self, *, epoch: int, admission_id: str, generation: int, readbacks: Mapping[int, bytes] | None = None,
               now: float | None = None) -> ResumeOutcome:
        """Advance the plan one verified step under the current epoch; see the module docstring for the holds. The epoch fence runs first, then a claim without a plan at that ``(admission_id, generation)`` holds ``no_plan`` before any admission row is read (a generation the claim does not carry is such a claim); a readback over :data:`CHECKPOINT_VALUE_MAX_BYTES`, a mapping whose keys are not step indices, or a non-mapping is ``invalid_params`` (field ``readbacks``). The row may be ``started`` under ``epoch`` (the live owner after a lost child response) or ``unknown`` (any current owner after recovery): a ``started`` row under another epoch holds ``live_owner``, a terminal one ``published``, a queued one ``stale_generation``. Every check runs again inside the write, the clock with it, so a plan expiring between the two holds there with nothing written.
        """
        ...

    # Reads

    def plan(self, *, admission_id: str, owner_epoch: int, generation: int) -> CheckpointRecord | None:
        """The plan at that full claim identity, else ``None`` (no plan, or one whose stored steps no longer decode)."""
        ...

    def artifacts(self, *, admission_id: str, owner_epoch: int, generation: int) -> tuple[Artifact, ...]:
        """The plan's recovered steps' values in step order; nothing for a plan with none or no plan at all."""
        ...

    def metrics(self) -> CheckpointMetrics:
        """The store's plans and steps in aggregate, one read: the acceptance measurements' counters (duplicate actions
        are zero by construction and read from the delegation ledger beside these)."""
        ...
