"""Continuity checkpoints over the admission ledger: the plan a started admission's live claim registers for its turn before it acts, the checkpoint each step records as the owner verifies its artifact, and the bounded, deduplicated resume a later owner runs over both once the claim was lost.

Future-only. Nothing here reads or writes an admission without a plan, so every admission admitted before a plan was registered (all of history) is untouched, and boot recovery never consults these tables. Nothing here changes an admission's status, so an ``unknown`` row stays the person's barrier (``admissions.resolve_unknown``), the FIFO order behind it is the ledger's and every approval is the one the turn already had: a resume never settles, requeues, replays or dispatches.

Identity and provenance. A plan is keyed by the claim that produced it, ``(admission_id, owner_epoch, generation)``, the three a ``ClaimedAdmission`` carries; the row's ``target_session_id`` is its ``scope``. ``register`` is accepted only inside one write where the epoch fence holds and the row is ``started`` under exactly that ``(epoch, generation)``: the live claim holder is the only producer. The registering write reads ``runtime_epoch.instance_id`` into ``producer``, and ``provenance`` is :func:`plan_provenance`: the admission fingerprint of the plan's identity, scope, steps, attempt bound, expiry, producer and registration time. ``resume`` recomputes it over the stored row and holds on any mismatch, so an edited plan (another step list, a longer expiry) is never resumed.

Steps. :class:`CheckpointStep` is ``(kind, name, digest)``: a ``read`` is an investigation artifact the owner read (``digest`` may pin the bytes it must carry), a ``child`` is a delegated child's result (``name`` its delegation id, ``digest`` unset: the delegation ledger's completion supplies it), an ``effect`` is a mutation (``name`` its key, ``digest`` the SHA-256 of the authoritative readback bytes expected after it). A plan holds :data:`CHECKPOINT_PLAN_MAX_STEPS` steps at most with unique ``(kind, name)``.

Progress. ``record`` is the owner's checkpoint: step ``index`` in order, under the live claim, with the verified value (a ``read``'s bytes, an ``effect``'s readback bytes) or, for a ``child``, with nothing (the ledger's ``completed`` row is read inside the write); its exact retry replays, another value conflicts. ``fail`` counts the owner's failed attempt at the next open step (a provider timeout, a failed review); at ``max_attempts`` (:data:`CHECKPOINT_MAX_ATTEMPTS` unless the plan says fewer) the plan is ``exhausted``. ``resume`` is one step per call, in order, under the current epoch: a recorded step verifies by digest (and by its pinned digest), an unrecorded ``child`` recovers from the ledger's completion and an unrecorded ``effect`` only from a readback the caller read from the authoritative system that hashes to the plan's digest; an unrecorded ``read``, a child still running or never dispatched, and an inactive, expired, exhausted or terminal state hold. A hold writes nothing but a definite failure's attempt count; a verified step is written once, under the step's primary key, so a duplicate or concurrent attempt replays it. ``ready`` means every step is verified, not that the turn is accepted, delivered or free to mutate: the artifacts are the recovered values for the continuation a person's resolution lets run.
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
    "CHECKPOINT_VALUE_MAX_BYTES",
    "Artifact",
    "CheckpointKind",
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
#: The largest value a step records or a readback presents.
CHECKPOINT_VALUE_MAX_BYTES = 1_048_576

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
class ResumeOutcome:
    """What one ``resume`` did: ``progress`` recovered ``step``; ``ready`` found every step verified; ``exhausted`` found the plan's attempts spent; ``hold`` moved nothing, for ``reason``: ``no_plan``, ``inactive``, ``expired``, ``published`` (a terminal admission), ``live_owner`` (a claim still started under another epoch), ``provenance``, ``unrecorded``, ``unverified``, ``uncertain`` (a child not completed), ``awaiting_readback`` or ``failed`` (a child that ended otherwise, or a readback that did not match; that call counted an attempt). ``step`` is the step the call recovered or stopped at."""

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


def validate_steps(steps) -> tuple[CheckpointStep, ...]:
    """``steps`` as a tuple of :class:`CheckpointStep`, else ``AuthorityRefusal('invalid_params', field=...)`` naming the
    first fault: the list itself (``steps``), a step's ``kind``, ``name`` or ``digest``, or a ``(kind, name)`` repeated."""
    if not isinstance(steps, (list, tuple)) or not 1 <= len(steps) <= CHECKPOINT_PLAN_MAX_STEPS:
        raise AuthorityRefusal("invalid_params", field="steps")
    seen = set()
    for step in steps:
        kind = getattr(step, "kind", None)
        name = getattr(step, "name", None)
        digest = getattr(step, "digest", None)
        if kind not in _KINDS:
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
    """The continuity checkpoints of the handle's profile; every verb is one transaction or one read."""

    # Writes

    def register(self, *, epoch: int, admission_id: str, generation: int, steps, expires_at: float,
                 max_attempts: int = CHECKPOINT_MAX_ATTEMPTS, now: float | None = None) -> tuple[CheckpointRecord, bool]:
        """Register the live claim's plan; the bool is ``created``.

        Order: ``steps`` (:func:`validate_steps`), ``expires_at`` after ``now`` and ``max_attempts`` within ``1..CHECKPOINT_MAX_ATTEMPTS`` (``invalid_params`` with the field named); epoch (``stale_epoch``); the row (``not_found``); its ``generation`` and the session's (``stale_generation``); the row ``started`` under ``epoch`` (``stale_generation``); then the plan at the claim's identity: the same steps, expiry and bound replay ``(row, False)``, anything else is ``admission_conflict`` naming the field. The new row takes the row's target as ``scope``, the store's ``runtime_epoch.instance_id`` as ``producer`` and :func:`plan_provenance` over both.
        """
        ...

    def record(self, *, epoch: int, admission_id: str, generation: int, step: int, value: bytes | None = None,
               now: float | None = None) -> StepRecord:
        """The owner's checkpoint of ``step``, under the live claim (the fence order of ``register``).

        The step index is within the plan (``invalid_params``); the plan is active and not exhausted (``admission_conflict``, field ``plan``); every earlier step is recorded or recovered (``admission_conflict``, field ``step``). A ``read`` or ``effect`` takes ``value`` (a ``child`` takes none: ``invalid_params``, field ``value``), at most :data:`CHECKPOINT_VALUE_MAX_BYTES`; a recorded step with the same value replays, another value is ``admission_conflict`` (field ``value``); a ``read``'s bytes must carry its pinned digest when it has one and an ``effect``'s readback must carry its digest (field ``digest``). A ``child`` reads the delegation ledger inside the write: a row ``completed`` supplies the result text as the value, anything else is ``admission_conflict`` (field ``ledger``).
        """
        ...

    def fail(self, *, epoch: int, admission_id: str, generation: int, step: int, now: float | None = None) -> CheckpointRecord:
        """Count the live owner's failed attempt at the open ``step``: one more on its row, the plan ``exhausted`` once the count reaches its bound; past the bound nothing is written and the record answers as it is. A step already recorded or recovered is ``admission_conflict`` (field ``step``)."""
        ...

    def revoke(self, *, epoch: int, admission_id: str, generation: int, now: float | None = None) -> CheckpointRecord:
        """End the plan's authority: ``active`` false, one write; the exact retry replays the record without one."""
        ...

    def resume(self, *, epoch: int, admission_id: str, generation: int, readbacks: Mapping[int, bytes] | None = None,
               now: float | None = None) -> ResumeOutcome:
        """Advance the plan one verified step under the current epoch; see the module docstring for the holds. A readback over :data:`CHECKPOINT_VALUE_MAX_BYTES` is ``invalid_params``. The fence order is ``register``'s; the row may be ``started`` under ``epoch`` (the live owner after a lost child response) or ``unknown`` (any current owner after recovery): a ``started`` row under another epoch holds ``live_owner``, a terminal one ``published``, a queued one ``stale_generation``."""
        ...

    # Reads

    def plan(self, *, admission_id: str, generation: int) -> CheckpointRecord | None:
        """The plan at that claim identity, else ``None``."""
        ...

    def artifacts(self, *, admission_id: str, generation: int) -> tuple[Artifact, ...]:
        """The recovered steps' values in step order; nothing for a plan with none or no plan at all."""
        ...
