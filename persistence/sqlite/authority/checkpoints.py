"""``CheckpointRepository`` on SQLite: the bound profile's continuity checkpoints in ``checkpoint_plans`` and
``checkpoint_steps``. Every write verb reads first (an exact retry or a spent plan answers without a write) and then
runs the same checks again inside its one transaction, the clock read in each, where the admission row it names is the
fence; the delegation ledger a ``child`` step verifies against is read on the same connection."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from typing import Any

from persistence.authority.checkpoints import (
    CHECKPOINT_MAX_ATTEMPTS, CHECKPOINT_PLAN_MAX_STEPS, CHECKPOINT_RETENTION_SECONDS, CHECKPOINT_VALUE_MAX_BYTES, Artifact,
    CheckpointMetrics, CheckpointRecord, CheckpointStep, ResumeOutcome,
    StepRecord, decode_steps, plan_provenance, validate_steps, value_digest)
from persistence.core.canonical import canonical_dumps
from persistence.core.errors import AuthorityRefusal

from .._backend import SQLiteStore, register_repository
from ._turn_resumption import TurnResumption
from ._runtime import _admission, _epoch, _session, refused

__all__ = ["SQLiteCheckpointRepository"]

_PLAN_KEY = "admission_id=? AND owner_epoch=? AND generation=?"
_STEP_KEY = f"{_PLAN_KEY} AND step=?"
_LEDGER_SQL = ("SELECT state, result_json, origin_session, origin_session_id, parent_session_id "
               "FROM async_delegations WHERE delegation_id=?")
_RECOVER_SQL = (
    "INSERT INTO checkpoint_steps(admission_id,owner_epoch,generation,step,state,value,digest,attempts,updated_at) "
    "VALUES(?,?,?,?,'recovered',?,?,0,?) ON CONFLICT(admission_id,owner_epoch,generation,step) DO UPDATE SET "
    "state='recovered',value=excluded.value,digest=excluded.digest,updated_at=excluded.updated_at "
    "WHERE checkpoint_steps.state!='recovered'")
_ATTEMPT_SQL = (
    "INSERT INTO checkpoint_steps(admission_id,owner_epoch,generation,step,state,attempts,updated_at) "
    "VALUES(?,?,?,?,'open',1,?) ON CONFLICT(admission_id,owner_epoch,generation,step) DO UPDATE SET "
    "attempts=checkpoint_steps.attempts+1,updated_at=excluded.updated_at WHERE checkpoint_steps.state='open'")


def _clock(now) -> float:
    """The verb's clock: the wall clock when the caller gave none; a finite positive number otherwise."""
    value = time.time() if now is None else now
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise AuthorityRefusal("invalid_params", field="now")
    return float(value)


def _given(now) -> None:
    """A caller's clock is validated before the store is touched; unset, it is read inside each transaction instead."""
    if now is not None:
        _clock(now)


def _admission_id(admission_id) -> str:
    if not isinstance(admission_id, str) or not admission_id or len(admission_id) > 1024:
        raise AuthorityRefusal("invalid_params", field="admission_id")
    return admission_id


def _readbacks(readbacks) -> dict[int, bytes] | None:
    """The caller's readbacks as a snapshot, validated after the copy: step indices (non-negative ints) to bytes within
    the limit. Only the snapshot reaches a transaction, so a mapping that changes between reads cannot slip a value
    past the check."""
    if readbacks is None:
        return None
    if not isinstance(readbacks, Mapping):
        raise AuthorityRefusal("invalid_params", field="readbacks")
    snapshot = dict(readbacks)
    for index, readback in snapshot.items():
        if type(index) is not int or index < 0 or not isinstance(readback, bytes) or len(readback) > CHECKPOINT_VALUE_MAX_BYTES:
            raise AuthorityRefusal("invalid_params", field="readbacks")
    return snapshot


def _claim(conn, epoch: int, admission_id: str, generation: int):
    """The admission row at the caller's epoch and generation: the fence order of ``register``."""
    _epoch(conn, epoch)
    row = _admission(conn, admission_id)
    if type(generation) is not int or row["generation"] != generation:
        raise AuthorityRefusal("stale_generation")
    return row


def _live_claim(conn, epoch: int, admission_id: str, generation: int):
    """The admission row ``started`` under ``(epoch, generation)`` with its session at that generation: the only
    claim that registers, checkpoints or counts a failure."""
    row = _claim(conn, epoch, admission_id, generation)
    if row["status"] != "started" or row["owner_epoch"] != epoch:
        raise AuthorityRefusal("stale_generation")
    if _session(conn, row["target_session_id"])["runtime_generation"] != generation:
        raise AuthorityRefusal("stale_generation")
    return row


def _plan(conn, admission_id: str, owner_epoch: int, generation: int):
    return conn.execute(f"SELECT * FROM checkpoint_plans WHERE {_PLAN_KEY}", (admission_id, owner_epoch, generation)).fetchone()


def _any_plan(conn, admission_id: str, generation: int) -> bool:
    return conn.execute("SELECT 1 FROM checkpoint_plans WHERE admission_id=? AND generation=? LIMIT 1",
                        (admission_id, generation)).fetchone() is not None


def _step(conn, admission_id: str, owner_epoch: int, generation: int, step: int):
    return conn.execute(f"SELECT * FROM checkpoint_steps WHERE {_STEP_KEY}", (admission_id, owner_epoch, generation, step)).fetchone()


def _steps(conn, admission_id: str, owner_epoch: int, generation: int) -> dict[int, Any]:
    return {row["step"]: row for row in conn.execute(
        f"SELECT * FROM checkpoint_steps WHERE {_PLAN_KEY}", (admission_id, owner_epoch, generation))}


def _open_before(states, planned, step: int) -> int | None:
    """The first ``child`` or ``effect`` step before ``step`` still open (a step never touched has no row), else
    ``None``: the ordering rule is theirs, and only a ``child`` or ``effect`` answers it. A ``read``'s value is its
    own, so a read neither waits for what stands before it nor holds anything behind it."""
    for index in range(step):
        state = states.get(index)
        if planned[index].kind != "read" and (state is None or state["state"] == "open"):
            return index
    return None


def _record(plan) -> CheckpointRecord | None:
    """The plan's record, ``None`` when its stored steps no longer decode."""
    steps = decode_steps(plan["steps_json"])
    if steps is None:
        return None
    return CheckpointRecord(admission_id=plan["admission_id"], owner_epoch=plan["owner_epoch"], generation=plan["generation"],
                            scope=plan["scope"], steps=steps, max_attempts=plan["max_attempts"], expires_at=plan["expires_at"],
                            active=bool(plan["active"]), exhausted=bool(plan["exhausted"]), producer=plan["producer"],
                            provenance=plan["provenance"], registered_at=plan["registered_at"])


def _step_record(plan, index: int, state) -> StepRecord:
    step = (decode_steps(plan["steps_json"]) or ())[index]
    return StepRecord(step=index, kind=step.kind, name=step.name, state=state["state"], digest=state["digest"],
                      attempts=state["attempts"], updated_at=state["updated_at"])


def _provenance(plan) -> str | None:
    """The provenance digest recomputed over the stored row; ``None`` when the row no longer decodes."""
    record = _record(plan)
    if record is None:
        return None
    return plan_provenance(admission_id=record.admission_id, owner_epoch=record.owner_epoch, generation=record.generation,
                           scope=record.scope, steps=record.steps, max_attempts=record.max_attempts,
                           expires_at=record.expires_at, producer=record.producer, registered_at=record.registered_at)


def _verified(state, step: CheckpointStep) -> bool:
    """A recorded or recovered step still carries the bytes it was verified by, and the plan's pin when it has one."""
    value = state["value"]
    return (isinstance(value, bytes) and state["digest"] == value_digest(value)
            and (step.digest is None or state["digest"] == step.digest))


def _conflict(field: str, detail: str | None = None) -> AuthorityRefusal:
    return AuthorityRefusal("admission_conflict", field=field, detail=detail)


_LINEAGE_SQL = (
    "WITH RECURSIVE up(id, depth) AS (SELECT ?, 0 UNION SELECT s.parent_session_id, up.depth + 1 FROM sessions s "
    "JOIN up ON s.id = up.id WHERE s.parent_session_id IS NOT NULL AND s.parent_session_id != '' AND up.depth < 100) "
    "SELECT 1 FROM up WHERE id = ? LIMIT 1")


def _bound(conn, row, scope: str) -> bool:
    """The delegation belongs to the plan's session by a durable identity: its origin session id or its parent session
    id is the plan's scope, or that session descends from it through the compression lineage (an agent runs on the
    lineage's tip; the claim and the plan are keyed by the root). A routing key
    (``<ns>:<platform>:<chat type>:<chat>:<thread>...``) names a chat route, not a session, so a key alone never binds
    and such a dispatch is ambiguous."""
    if scope in (row["origin_session_id"], row["parent_session_id"]):
        return True
    session = row["parent_session_id"] or row["origin_session_id"]
    return bool(session) and conn.execute(_LINEAGE_SQL, (session, scope)).fetchone() is not None


def _ledger_bytes(row) -> bytes | None:
    """The completed child's result as the ledger stored it; ``None`` over the value limit."""
    value = (row["result_json"] or "").encode("utf-8")
    return value if len(value) <= CHECKPOINT_VALUE_MAX_BYTES else None


def _ledger_value(conn, delegation_id: str, scope: str) -> bytes:
    """The completed child's result for a ``record``: a row ``completed``, bound to the plan's session and within the
    limit; anything else is not a result this plan may checkpoint."""
    row = conn.execute(_LEDGER_SQL, (delegation_id,)).fetchone()
    if row is None or row["state"] != "completed":
        raise _conflict("ledger", None if row is None else f"delegation {delegation_id} is {row['state']}")
    if not _bound(conn, row, scope):
        raise _conflict("ledger", f"delegation {delegation_id} is not bound to the plan's session")
    value = _ledger_bytes(row)
    if value is None:
        raise _conflict("ledger", f"delegation {delegation_id} result is over the limit")
    return value


def _decided(holder, decide, now):
    """The read-first decision under one read snapshot (``transcript_read_snapshot``): one generation for every
    statement, or ``None`` when the snapshot did not hold, so the caller's write re-decides under its own transaction.
    ``decide(conn, clock)`` answers the record to replay or the outcome to hold, or ``None`` when a write must run."""
    with holder.transcript_read_snapshot() as snapshot:
        with holder._read_ctx() as conn:
            found = decide(conn, _clock(now))
        if found is None or not snapshot():
            return None
        return found


def _presented(readbacks, index: int, value) -> bool:
    """A readback presented for a step that differs from the stored bytes: the authoritative system disagrees."""
    return readbacks is not None and index in readbacks and readbacks[index] != value


def _resume_standing(conn, *, epoch: int, admission_id: str, generation: int, now: float):
    """The fences and the plan's standing for a ``resume``: ``(plan, steps, states, outcome)``, ``outcome`` set when
    the answer is a hold with nothing to write. The epoch fence and the plan's existence come before any admission
    row is read; a plan that is inactive, exhausted or expired answers here; provenance is checked before any step
    is read."""
    _epoch(conn, epoch)
    if type(generation) is not int:
        raise AuthorityRefusal("stale_generation")
    if not _any_plan(conn, admission_id, generation):
        return None, None, None, ResumeOutcome("hold", None, "no_plan")
    row = _claim(conn, epoch, admission_id, generation)
    if row["status"] == "terminal":
        return None, None, None, ResumeOutcome("hold", None, "published")
    if row["status"] == "queued":
        raise AuthorityRefusal("stale_generation")
    if row["status"] == "started" and row["owner_epoch"] != epoch:
        return None, None, None, ResumeOutcome("hold", None, "live_owner")
    plan = _plan(conn, admission_id, row["owner_epoch"], generation)
    if plan is None:
        return None, None, None, ResumeOutcome("hold", None, "no_plan")
    steps = decode_steps(plan["steps_json"])
    if steps is None or _provenance(plan) != plan["provenance"]:
        return None, None, None, ResumeOutcome("hold", None, "provenance")
    if not plan["active"]:
        return None, None, None, ResumeOutcome("hold", None, "inactive")
    states = _steps(conn, admission_id, plan["owner_epoch"], generation)
    if plan["exhausted"]:
        first_open = next((i for i, step in enumerate(steps) if step.kind != "read"
                           and (i not in states or states[i]["state"] != "recovered")), None)
        return None, None, None, ResumeOutcome("exhausted", first_open, "attempts")
    if plan["expires_at"] <= now:
        return None, None, None, ResumeOutcome("hold", None, "expired")
    return plan, steps, states, None


def _advance(conn, *, epoch: int, admission_id: str, generation: int, readbacks, now: float):
    """Where the plan stands and the one write, if any, that moves it: ``(outcome, action)``, ``action`` ``None``
    (nothing to write), ``("recover", step, owner_epoch, value, digest)`` or ``("attempt", step, owner_epoch)``.
    The standing (:func:`_resume_standing`) comes first; then the first step not yet recovered decides. Every check
    runs on ``conn``, so the read-first call and the write's re-run see the same rows."""
    plan, steps, states, outcome = _resume_standing(conn, epoch=epoch, admission_id=admission_id, generation=generation, now=now)
    if outcome is not None:
        return outcome, None
    owner_epoch, scope = plan["owner_epoch"], plan["scope"]
    for index, step in enumerate(steps):
        state = states.get(index)
        if state is not None and state["state"] in ("recorded", "recovered"):
            if _presented(readbacks, index, state["value"]) or not _verified(state, step):
                return ResumeOutcome("hold", index, "unverified"), None
            if state["state"] == "recovered":
                continue
            return ResumeOutcome("progress", index, None), ("recover", index, owner_epoch, state["value"], state["digest"])
        if step.kind == "read":
            continue  # a read nobody recorded is lost, never redone here and never a bar for the steps behind it
        if step.kind == "child":
            ledger = conn.execute(_LEDGER_SQL, (step.name,)).fetchone()
            if ledger is None or ledger["state"] == "running" or not _bound(conn, ledger, scope):
                return ResumeOutcome("hold", index, "uncertain"), None
            if ledger["state"] != "completed":
                return ResumeOutcome("hold", index, "failed"), ("attempt", index, owner_epoch)
            value = _ledger_bytes(ledger)
            if value is None:
                return ResumeOutcome("hold", index, "unverified"), None
            return ResumeOutcome("progress", index, None), ("recover", index, owner_epoch, value, value_digest(value))
        readback = None if readbacks is None else readbacks.get(index)
        if readback is None:
            return ResumeOutcome("hold", index, "awaiting_readback"), None
        if value_digest(readback) != step.digest:
            return ResumeOutcome("hold", index, "failed"), ("attempt", index, owner_epoch)
        return ResumeOutcome("progress", index, None), ("recover", index, owner_epoch, readback, step.digest)
    return ResumeOutcome("ready", None, None), None


class SQLiteCheckpointRepository(TurnResumption):
    """The continuity checkpoints of the bound profile's ``state.db``."""

    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    # Writes

    def register(self, *, epoch: int, admission_id: str, generation: int, steps, expires_at: float,
                 max_attempts: int = CHECKPOINT_MAX_ATTEMPTS, now: float | None = None) -> tuple[CheckpointRecord, bool]:
        planned = validate_steps(steps)
        _admission_id(admission_id)
        _given(now)
        if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)) or not math.isfinite(expires_at) or expires_at <= 0:
            raise AuthorityRefusal("invalid_params", field="expires_at")
        if type(max_attempts) is not int or not 1 <= max_attempts <= CHECKPOINT_MAX_ATTEMPTS:
            raise AuthorityRefusal("invalid_params", field="max_attempts")
        steps_text = canonical_dumps([[step.kind, step.name, step.digest] for step in planned])
        holder = self._store.holder()

        def replay(plan) -> CheckpointRecord | None:
            """The exact retry's record, a conflict naming the first difference, or ``None`` when no plan is stored."""
            if plan is None:
                return None
            for field, stored, given in (("steps", plan["steps_json"], steps_text), ("expires_at", plan["expires_at"], expires_at),
                                         ("max_attempts", plan["max_attempts"], max_attempts)):
                if stored != given:
                    raise _conflict(field)
            return _record(plan)

        def write(conn):
            clock = _clock(now)
            if expires_at <= clock:
                raise AuthorityRefusal("invalid_params", field="expires_at")
            row = _live_claim(conn, epoch, admission_id, generation)
            found = replay(_plan(conn, admission_id, epoch, generation))
            if found is not None:
                return found, False
            producer = conn.execute("SELECT instance_id FROM runtime_epoch WHERE singleton=1").fetchone()[0]
            provenance = plan_provenance(admission_id=admission_id, owner_epoch=epoch, generation=generation,
                                         scope=row["target_session_id"], steps=planned, max_attempts=max_attempts,
                                         expires_at=float(expires_at), producer=producer, registered_at=clock)
            conn.execute("INSERT INTO checkpoint_plans(admission_id,owner_epoch,generation,scope,steps_json,max_attempts,"
                         "expires_at,active,exhausted,producer,provenance,registered_at) VALUES(?,?,?,?,?,?,?,1,0,?,?,?)",
                         (admission_id, epoch, generation, row["target_session_id"], steps_text, max_attempts,
                          float(expires_at), producer, provenance, clock))
            return _record(_plan(conn, admission_id, epoch, generation)), True

        def decide(conn, clock):
            if expires_at <= clock:
                raise AuthorityRefusal("invalid_params", field="expires_at")
            _live_claim(conn, epoch, admission_id, generation)
            return replay(_plan(conn, admission_id, epoch, generation))

        with refused():
            found = _decided(holder, decide, now)
            if found is not None:
                return found, False
            return holder._execute_write(write)

    def record(self, *, epoch: int, admission_id: str, generation: int, step: int, value: bytes | None = None,
               now: float | None = None) -> StepRecord:
        _admission_id(admission_id)
        _given(now)
        if type(step) is not int or step < 0:
            raise AuthorityRefusal("invalid_params", field="step")
        if value is not None and (not isinstance(value, bytes) or len(value) > CHECKPOINT_VALUE_MAX_BYTES):
            raise AuthorityRefusal("invalid_params", field="value")
        holder = self._store.holder()

        def standing(conn, clock):
            """``(plan, state, kind)`` under the live claim: ``state`` the step's row, ``kind`` ``None`` when the step
            is already recorded or recovered and the given value is the stored one (a child's: the ledger still answers it)."""
            row = _live_claim(conn, epoch, admission_id, generation)
            plan = _plan(conn, admission_id, row["owner_epoch"], generation)
            if plan is None:
                raise AuthorityRefusal("not_found", field="plan")
            if not plan["active"]:
                raise _conflict("plan", "inactive")
            if plan["exhausted"]:
                raise _conflict("plan", "exhausted")
            if plan["expires_at"] <= clock:
                raise _conflict("plan", "expired")
            planned = decode_steps(plan["steps_json"])
            if planned is None:
                raise _conflict("plan", "provenance")
            if step >= len(planned):
                raise AuthorityRefusal("invalid_params", field="step")
            kind = planned[step].kind
            if (kind == "child") != (value is None):
                raise AuthorityRefusal("invalid_params", field="value")
            state = _step(conn, admission_id, plan["owner_epoch"], generation, step)
            if state is not None and state["state"] != "open":
                stored = _ledger_value(conn, planned[step].name, plan["scope"]) if kind == "child" else value
                if stored != state["value"]:
                    raise _conflict("value")
                return plan, state, None
            if kind != "read" and _open_before(_steps(conn, admission_id, plan["owner_epoch"], generation), planned, step) is not None:
                raise _conflict("step")
            return plan, state, kind

        def verified_value(conn, kind, planned, scope) -> tuple[bytes, str]:
            """The step's bytes and their digest, under the plan's pin; a child's bytes are the ledger's completion."""
            if kind == "child":
                bytes_ = _ledger_value(conn, planned[step].name, scope)
            else:
                bytes_ = value or b""  # a read or effect always carries its bytes here (``standing`` refused otherwise)
            digest = value_digest(bytes_)
            if planned[step].digest is not None and digest != planned[step].digest:
                raise _conflict("digest")
            return bytes_, digest

        def write(conn):
            clock = _clock(now)
            plan, state, kind = standing(conn, clock)
            if kind is None:
                return _step_record(plan, step, state)
            planned = decode_steps(plan["steps_json"])
            bytes_, digest = verified_value(conn, kind, planned, plan["scope"])
            conn.execute(
                "INSERT INTO checkpoint_steps(admission_id,owner_epoch,generation,step,state,value,digest,attempts,updated_at) "
                "VALUES(?,?,?,?,'recorded',?,?,0,?) ON CONFLICT(admission_id,owner_epoch,generation,step) DO UPDATE SET "
                "state='recorded',value=excluded.value,digest=excluded.digest,updated_at=excluded.updated_at "
                "WHERE checkpoint_steps.state='open'",
                (admission_id, plan["owner_epoch"], generation, step, bytes_, digest, clock))
            return _step_record(plan, step, _step(conn, admission_id, plan["owner_epoch"], generation, step))

        def decide(conn, clock):
            plan, state, kind = standing(conn, clock)
            return None if kind is not None else _step_record(plan, step, state)

        with refused():
            found = _decided(holder, decide, now)
            if found is not None:
                return found
            return holder._execute_write(write)

    def extend(self, *, epoch: int, admission_id: str, generation: int, steps, now: float | None = None) -> CheckpointRecord:
        appended = validate_steps(steps)
        _admission_id(admission_id)
        _given(now)
        holder = self._store.holder()

        def standing(conn, clock):
            """``(plan, planned)`` under the live claim once the new steps are admitted beside the stored ones (the
            exact retry is admitted as it is): no ``effect``, no repeated ``(kind, name)``, the plan within the step bound."""
            row = _live_claim(conn, epoch, admission_id, generation)
            plan = _plan(conn, admission_id, row["owner_epoch"], generation)
            if plan is None:
                raise AuthorityRefusal("not_found", field="plan")
            if not plan["active"]:
                raise _conflict("plan", "inactive")
            if plan["exhausted"]:
                raise _conflict("plan", "exhausted")
            if plan["expires_at"] <= clock:
                raise _conflict("plan", "expired")
            planned = decode_steps(plan["steps_json"])
            if planned is None:
                raise _conflict("plan", "provenance")
            if planned[-len(appended):] == appended:  # the exact retry: the plan already ends in these steps
                return plan, planned
            if any(step.kind == "effect" for step in appended):
                raise _conflict("kind")
            names = [(step.kind, step.name) for step in planned]
            for step in appended:
                if (step.kind, step.name) in names:
                    raise _conflict("steps")
                names.append((step.kind, step.name))
            return plan, planned

        def write(conn):
            clock = _clock(now)
            plan, planned = standing(conn, clock)
            if planned[-len(appended):] == appended:
                return _record(plan)
            if len(planned) + len(appended) > CHECKPOINT_PLAN_MAX_STEPS:
                raise AuthorityRefusal("invalid_params", field="steps")
            steps_text = canonical_dumps([[step.kind, step.name, step.digest] for step in planned + tuple(appended)])
            provenance = plan_provenance(admission_id=admission_id, owner_epoch=plan["owner_epoch"], generation=generation,
                                         scope=plan["scope"], steps=tuple(planned) + appended, max_attempts=plan["max_attempts"],
                                         expires_at=plan["expires_at"], producer=plan["producer"], registered_at=plan["registered_at"])
            conn.execute(f"UPDATE checkpoint_plans SET steps_json=?,provenance=? WHERE {_PLAN_KEY}",
                         (steps_text, provenance, admission_id, plan["owner_epoch"], generation))
            return _record(_plan(conn, admission_id, plan["owner_epoch"], generation))

        def decide(conn, clock):
            plan, planned = standing(conn, clock)
            return _record(plan) if planned[-len(appended):] == appended else None

        with refused():
            found = _decided(holder, decide, now)
            if found is not None:
                return found
            return holder._execute_write(write)

    def record_read(self, *, epoch: int, admission_id: str, generation: int, step: CheckpointStep, value: bytes,
                    now: float | None = None) -> StepRecord:
        if not isinstance(step, CheckpointStep) or step.kind != "read":
            raise AuthorityRefusal("invalid_params", field="kind")
        validate_steps([step])
        _admission_id(admission_id)
        if not isinstance(value, bytes) or len(value) > CHECKPOINT_VALUE_MAX_BYTES:
            raise AuthorityRefusal("invalid_params", field="value")
        _given(now)
        holder = self._store.holder()

        def standing(conn, clock):
            """``(plan, planned, state)`` under the live claim: the step's index in ``planned`` (appended when absent)
            and its row, a recorded one being the exact retry's replay."""
            row = _live_claim(conn, epoch, admission_id, generation)
            plan = _plan(conn, admission_id, row["owner_epoch"], generation)
            if plan is None:
                raise AuthorityRefusal("not_found", field="plan")
            if not plan["active"]:
                raise _conflict("plan", "inactive")
            if plan["exhausted"]:
                raise _conflict("plan", "exhausted")
            if plan["expires_at"] <= clock:
                raise _conflict("plan", "expired")
            planned = decode_steps(plan["steps_json"])
            if planned is None:
                raise _conflict("plan", "provenance")
            if step not in planned:
                return plan, planned, None, True
            index = planned.index(step)
            state = _step(conn, admission_id, plan["owner_epoch"], generation, index)
            if state is not None and state["state"] != "open" and state["value"] != value:
                raise _conflict("value")
            return plan, planned, state, False

        def write(conn):
            clock = _clock(now)
            plan, planned, state, appended = standing(conn, clock)
            if state is not None and state["state"] != "open":
                return _step_record(plan, planned.index(step), state)
            if len(planned) + int(appended) > CHECKPOINT_PLAN_MAX_STEPS:
                raise AuthorityRefusal("invalid_params", field="steps")
            digest = value_digest(value)
            if step.digest is not None and digest != step.digest:
                raise _conflict("digest")
            if appended:
                planned = planned + (step,)
                steps_text = canonical_dumps([[s.kind, s.name, s.digest] for s in planned])
                provenance = plan_provenance(admission_id=admission_id, owner_epoch=plan["owner_epoch"], generation=generation,
                                             scope=plan["scope"], steps=planned, max_attempts=plan["max_attempts"],
                                             expires_at=plan["expires_at"], producer=plan["producer"], registered_at=plan["registered_at"])
                conn.execute(f"UPDATE checkpoint_plans SET steps_json=?,provenance=? WHERE {_PLAN_KEY}",
                             (steps_text, provenance, admission_id, plan["owner_epoch"], generation))
            index = planned.index(step)
            conn.execute(
                "INSERT INTO checkpoint_steps(admission_id,owner_epoch,generation,step,state,value,digest,attempts,updated_at) "
                "VALUES(?,?,?,?,'recorded',?,?,0,?) ON CONFLICT(admission_id,owner_epoch,generation,step) DO UPDATE SET "
                "state='recorded',value=excluded.value,digest=excluded.digest,updated_at=excluded.updated_at "
                "WHERE checkpoint_steps.state='open'",
                (admission_id, plan["owner_epoch"], generation, index, value, digest, clock))
            return _step_record(_plan(conn, admission_id, plan["owner_epoch"], generation), index,
                                _step(conn, admission_id, plan["owner_epoch"], generation, index))

        def decide(conn, clock):
            plan, planned, state, _appended = standing(conn, clock)
            return None if state is None or state["state"] == "open" else _step_record(plan, planned.index(step), state)

        with refused():
            found = _decided(holder, decide, now)
            if found is not None:
                return found
            return holder._execute_write(write)

    def declare_effect(self, *, epoch: int, admission_id: str, generation: int, step: CheckpointStep,
                       now: float | None = None) -> CheckpointRecord:
        """``extend``'s fence and write for one ``effect`` step with its digest: declared before it runs."""
        if not isinstance(step, CheckpointStep) or step.kind != "effect":
            raise AuthorityRefusal("invalid_params", field="kind")
        if not step.digest:
            raise AuthorityRefusal("invalid_params", field="digest")
        validate_steps([step])
        _admission_id(admission_id)
        _given(now)
        holder = self._store.holder()

        def standing(conn, clock):
            """``(plan, planned)`` under the ``extend`` fence; the exact retry (the plan already holding the step with
            that digest) is admitted as it is, another digest for its name conflicts."""
            row = _live_claim(conn, epoch, admission_id, generation)
            plan = _plan(conn, admission_id, row["owner_epoch"], generation)
            if plan is None:
                raise AuthorityRefusal("not_found", field="plan")
            if not plan["active"]:
                raise _conflict("plan", "inactive")
            if plan["exhausted"]:
                raise _conflict("plan", "exhausted")
            if plan["expires_at"] <= clock:
                raise _conflict("plan", "expired")
            planned = decode_steps(plan["steps_json"])
            if planned is None:
                raise _conflict("plan", "provenance")
            for existing in planned:
                if (existing.kind, existing.name) == (step.kind, step.name):
                    if existing.digest != step.digest:
                        raise _conflict("digest")
                    return plan, planned  # the exact retry: the plan already holds it with that digest
            if len(planned) >= CHECKPOINT_PLAN_MAX_STEPS:
                raise AuthorityRefusal("invalid_params", field="steps")
            return plan, planned

        def decide(conn, clock):
            _plan_, planned = standing(conn, clock)
            return _record(_plan_) if step in planned else None

        def write(conn):
            clock = _clock(now)
            plan, planned = standing(conn, clock)
            if step in planned:
                return _record(plan)
            planned = planned + (step,)
            steps_text = canonical_dumps([[s.kind, s.name, s.digest] for s in planned])
            provenance = plan_provenance(admission_id=admission_id, owner_epoch=plan["owner_epoch"], generation=generation,
                                         scope=plan["scope"], steps=planned, max_attempts=plan["max_attempts"],
                                         expires_at=plan["expires_at"], producer=plan["producer"], registered_at=plan["registered_at"])
            conn.execute(f"UPDATE checkpoint_plans SET steps_json=?,provenance=? WHERE {_PLAN_KEY}",
                         (steps_text, provenance, admission_id, plan["owner_epoch"], generation))
            return _record(_plan(conn, admission_id, plan["owner_epoch"], generation))

        with refused():
            found = _decided(holder, decide, now)
            if found is not None:
                return found
            return holder._execute_write(write)

    def fail(self, *, epoch: int, admission_id: str, generation: int, step: int, now: float | None = None) -> CheckpointRecord:
        _admission_id(admission_id)
        _given(now)
        if type(step) is not int or step < 0:
            raise AuthorityRefusal("invalid_params", field="step")
        holder = self._store.holder()

        def open_step(conn, clock):
            """``(plan, state)`` of the plan's next open ``step`` under the live claim: ``state`` its row, ``None``
            when no attempt touched it yet or the plan's attempts are already spent (``plan`` says which)."""
            row = _live_claim(conn, epoch, admission_id, generation)
            plan = _plan(conn, admission_id, row["owner_epoch"], generation)
            if plan is None:
                raise AuthorityRefusal("not_found", field="plan")
            if not plan["active"]:
                raise _conflict("plan", "inactive")
            if plan["exhausted"]:
                return plan, None
            if plan["expires_at"] <= clock:
                raise _conflict("plan", "expired")
            planned = decode_steps(plan["steps_json"]) or ()
            if step >= len(planned):
                raise AuthorityRefusal("invalid_params", field="step")
            state = _step(conn, admission_id, plan["owner_epoch"], generation, step)
            if state is not None and state["state"] != "open":
                raise _conflict("step")
            if _open_before(_steps(conn, admission_id, plan["owner_epoch"], generation), planned, step) is not None:
                raise _conflict("step")
            return plan, state

        def write(conn):
            clock = _clock(now)
            plan, _state = open_step(conn, clock)
            if plan["exhausted"]:
                return _record(plan)
            conn.execute(_ATTEMPT_SQL, (admission_id, plan["owner_epoch"], generation, step, clock))
            attempts = _step(conn, admission_id, plan["owner_epoch"], generation, step)["attempts"]
            if attempts >= plan["max_attempts"]:
                conn.execute(f"UPDATE checkpoint_plans SET exhausted=1 WHERE {_PLAN_KEY}", (admission_id, plan["owner_epoch"], generation))
            return _record(_plan(conn, admission_id, plan["owner_epoch"], generation))

        def decide(conn, clock):
            plan, _state = open_step(conn, clock)
            return _record(plan) if plan["exhausted"] else None

        with refused():
            found = _decided(holder, decide, now)
            if found is not None:
                return found
            return holder._execute_write(write)

    def revoke(self, *, epoch: int, admission_id: str, generation: int, now: float | None = None) -> CheckpointRecord:
        _admission_id(admission_id)
        _given(now)
        holder = self._store.holder()

        def standing(conn):
            """The plan at the claim the caller may resume: the row ``started`` under ``epoch`` or ``unknown``; the
            record alone once the plan is already inactive."""
            row = _claim(conn, epoch, admission_id, generation)
            if not ((row["status"] == "started" and row["owner_epoch"] == epoch) or row["status"] == "unknown"):
                raise AuthorityRefusal("stale_generation")
            plan = _plan(conn, admission_id, row["owner_epoch"], generation)
            if plan is None:
                raise AuthorityRefusal("not_found", field="plan")
            return plan

        def write(conn):
            plan = standing(conn)
            if not plan["active"]:
                return _record(plan)
            conn.execute(f"UPDATE checkpoint_plans SET active=0 WHERE {_PLAN_KEY} AND active=1",
                         (admission_id, plan["owner_epoch"], generation))
            return _record(_plan(conn, admission_id, plan["owner_epoch"], generation))

        def decide(conn, _clock):
            plan = standing(conn)
            return None if plan["active"] else _record(plan)

        with refused():
            found = _decided(holder, decide, now)
            if found is not None:
                return found
            return holder._execute_write(write)

    def prune(self, *, now: float | None = None) -> int:
        _given(now)

        def write(conn):
            clock = _clock(now)
            horizon = clock - CHECKPOINT_RETENTION_SECONDS
            doomed = conn.execute(
                "SELECT p.admission_id, p.owner_epoch, p.generation FROM checkpoint_plans p "
                "WHERE (p.expires_at <= ? OR p.registered_at <= ?) AND NOT EXISTS ("
                "SELECT 1 FROM session_admissions a WHERE a.admission_id = p.admission_id AND a.status != 'terminal')",
                (horizon, horizon)).fetchall()
            for admission_id, owner_epoch, generation in doomed:
                conn.execute(f"DELETE FROM checkpoint_steps WHERE {_PLAN_KEY}", (admission_id, owner_epoch, generation))
                conn.execute(f"DELETE FROM checkpoint_plans WHERE {_PLAN_KEY}", (admission_id, owner_epoch, generation))
            return len(doomed)

        with refused():
            return self._store.holder()._execute_write(write)

    def resume(self, *, epoch: int, admission_id: str, generation: int, readbacks: Mapping[int, bytes] | None = None,
               now: float | None = None) -> ResumeOutcome:
        _admission_id(admission_id)
        _given(now)
        readbacks = _readbacks(readbacks)
        holder = self._store.holder()

        def write(conn):
            outcome, action = _advance(conn, epoch=epoch, admission_id=admission_id, generation=generation,
                                       readbacks=readbacks, now=_clock(now))
            if action is None:
                return outcome
            if action[0] == "recover":
                _, index, owner_epoch, value, digest = action
                conn.execute(_RECOVER_SQL, (admission_id, owner_epoch, generation, index, value, digest, _clock(now)))
                return outcome
            _, index, owner_epoch = action
            clock = _clock(now)
            conn.execute(_ATTEMPT_SQL, (admission_id, owner_epoch, generation, index, clock))
            attempts = _step(conn, admission_id, owner_epoch, generation, index)["attempts"]
            bound = _plan(conn, admission_id, owner_epoch, generation)["max_attempts"]
            if attempts < bound:
                return ResumeOutcome("hold", index, "failed")
            conn.execute(f"UPDATE checkpoint_plans SET exhausted=1 WHERE {_PLAN_KEY}", (admission_id, owner_epoch, generation))
            return ResumeOutcome("exhausted", index, "attempts")

        def decide(conn, clock):
            outcome, action = _advance(conn, epoch=epoch, admission_id=admission_id, generation=generation,
                                       readbacks=readbacks, now=clock)
            return outcome if action is None else None

        with refused():
            found = _decided(holder, decide, now)
            if found is not None:
                return found
            return holder._execute_write(write)

    # Reads

    def plan(self, *, admission_id: str, owner_epoch: int, generation: int) -> CheckpointRecord | None:
        _admission_id(admission_id)
        with refused():
            with self._store.holder()._read_ctx() as conn:
                row = conn.execute("SELECT * FROM checkpoint_plans WHERE admission_id=? AND owner_epoch=? AND generation=?",
                                   (admission_id, owner_epoch, generation)).fetchone()
        return None if row is None else _record(row)

    def artifacts(self, *, admission_id: str, owner_epoch: int, generation: int) -> tuple[Artifact, ...]:
        _admission_id(admission_id)
        with refused():
            with self._store.holder()._read_ctx() as conn:
                rows = conn.execute(
                    "SELECT s.step, p.steps_json, s.value FROM checkpoint_steps s JOIN checkpoint_plans p "
                    "ON p.admission_id=s.admission_id AND p.owner_epoch=s.owner_epoch AND p.generation=s.generation "
                    "WHERE s.admission_id=? AND s.owner_epoch=? AND s.generation=? AND s.state='recovered' ORDER BY s.step",
                    (admission_id, owner_epoch, generation)).fetchall()
        artifacts = []
        for row in rows:
            steps = decode_steps(row["steps_json"])
            if steps is not None and row["step"] < len(steps):  # a plan whose steps no longer decode has no artifacts
                artifacts.append(Artifact(step=row["step"], kind=steps[row["step"]].kind, name=steps[row["step"]].name,
                                          value=row["value"]))
        return tuple(artifacts)

    def metrics(self) -> CheckpointMetrics:
        with refused():
            with self._store.holder()._read_ctx() as conn:
                plans = conn.execute("SELECT COUNT(*), COALESCE(SUM(active), 0), COALESCE(SUM(exhausted), 0) "
                                     "FROM checkpoint_plans").fetchone()
                steps = conn.execute("SELECT COUNT(*), COALESCE(SUM(state='recovered'), 0), COALESCE(SUM(state='recorded'), 0), "
                                     "COALESCE(SUM(state='open'), 0), COALESCE(SUM(attempts), 0), "
                                     "COALESCE(SUM(LENGTH(value)), 0) FROM checkpoint_steps").fetchone()
        return CheckpointMetrics(plans=plans[0], active=plans[1], exhausted=plans[2], steps=steps[0], recovered_steps=steps[1],
                                 recorded_steps=steps[2], open_steps=steps[3], attempts=steps[4], artifact_bytes=steps[5])


register_repository("checkpoints", SQLiteCheckpointRepository, {"durable_admissions": True})
