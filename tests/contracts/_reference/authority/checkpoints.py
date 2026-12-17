"""Reference implementation of ``CheckpointRepository`` in memory, every verb implemented over the authority's own
admission rows and the scope store's delegation ledger, in the shape ``persistence.authority.checkpoints`` contracts.

Reference limits: the read-first/write-again split is meaningless under the backend-wide lock, so each verb is one
atomic step over the committed state; the provenance digest, the bound and the clock rules are the contract's, and a
child's value is the ledger result encoded as the durable ledger stores it (``json.dumps``).
"""

from __future__ import annotations

import json
import math
import time
from typing import Any, Mapping

from persistence.authority.checkpoints import (
    CHECKPOINT_MAX_ATTEMPTS, CHECKPOINT_PLAN_MAX_STEPS, CHECKPOINT_RETENTION_SECONDS, CHECKPOINT_VALUE_MAX_BYTES,
    Artifact, CheckpointMetrics, CheckpointRecord, CheckpointStep, ResumeOutcome, StepRecord, decode_steps, plan_provenance, validate_steps,
    value_digest)
from persistence.core.errors import AuthorityRefusal, StaleFenceKind

from .._authority import AuthorityState, authority_state
from ..backend import register_repository
from . import admissions_rows as rows

__all__ = ["InMemoryCheckpointRepository"]


def _clock(now) -> float:
    value = time.time() if now is None else now
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise AuthorityRefusal("invalid_params", field="now")
    return float(value)


def _admission_id(admission_id) -> str:
    if not isinstance(admission_id, str) or not admission_id or len(admission_id) > 1024:
        raise AuthorityRefusal("invalid_params", field="admission_id")
    return admission_id


def _readbacks(readbacks) -> dict[int, bytes] | None:
    if readbacks is None:
        return None
    if not isinstance(readbacks, Mapping):
        raise AuthorityRefusal("invalid_params", field="readbacks")
    snapshot = dict(readbacks)
    for index, readback in snapshot.items():
        if type(index) is not int or index < 0 or not isinstance(readback, bytes) or len(readback) > CHECKPOINT_VALUE_MAX_BYTES:
            raise AuthorityRefusal("invalid_params", field="readbacks")
    return snapshot


def _conflict(field: str, detail: str | None = None) -> AuthorityRefusal:
    return AuthorityRefusal("admission_conflict", field=field, detail=detail)


def _record(plan) -> CheckpointRecord | None:
    steps = decode_steps(json.dumps(plan["steps"]))
    if steps is None:
        return None
    return CheckpointRecord(admission_id=plan["admission_id"], owner_epoch=plan["owner_epoch"], generation=plan["generation"],
                            scope=plan["scope"], steps=steps, max_attempts=plan["max_attempts"], expires_at=plan["expires_at"],
                            active=plan["active"], exhausted=plan["exhausted"], producer=plan["producer"],
                            provenance=plan["provenance"], registered_at=plan["registered_at"])


def _step_record(plan, index: int, state) -> StepRecord:
    kind, name, _digest = plan["steps"][index]
    return StepRecord(step=index, kind=kind, name=name, state=state["state"], digest=state["digest"], attempts=state["attempts"],
                      updated_at=state["updated_at"])


def _verified(state, kind: str, name: str, digest: str | None) -> bool:
    value = state["value"]
    return (isinstance(value, bytes) and state["digest"] == value_digest(value) and (digest is None or state["digest"] == digest))


def _presented(readbacks, index: int, value) -> bool:
    return readbacks is not None and index in readbacks and readbacks[index] != value


class InMemoryCheckpointRepository:
    """See ``persistence.authority.checkpoints.CheckpointRepository`` for the contract each method implements."""

    def __init__(self, backend: Any) -> None:
        self._backend = backend

    def _state(self) -> AuthorityState:
        return authority_state(self._backend, self._backend.scope)

    def _plans(self) -> dict[tuple, dict[str, Any]]:
        return self._backend.scope_store(self._backend.scope).setdefault("checkpoint_plans", {})

    def _steps(self) -> dict[tuple, dict[int, dict[str, Any]]]:
        return self._backend.scope_store(self._backend.scope).setdefault("checkpoint_steps", {})

    def _ledger(self) -> dict[str, dict[str, Any]]:
        return self._backend.scope_store(self._backend.scope).setdefault("async_delegations", {})

    # The fences

    def _claim(self, authority, epoch: int, admission_id: str, generation: int) -> dict[str, Any]:
        """The admission row at the caller's epoch and generation (the fence order of ``register``)."""
        self._state().require_epoch(authority, epoch)
        row = rows.admission(authority, admission_id)
        if type(generation) is not int or row.get("generation") != generation:
            raise rows.stale("admission", admission_id)
        return row

    def _live_claim(self, authority, epoch: int, admission_id: str, generation: int) -> dict[str, Any]:
        """The admission row ``started`` under ``(epoch, generation)`` with its session at that generation."""
        row = self._claim(authority, epoch, admission_id, generation)
        if row["status"] != "started" or row["owner_epoch"] != epoch:
            raise rows.stale("admission", admission_id)
        rows.require_session(self._backend.scope_store(self._backend.scope), row["target_session_id"])
        session = authority["sessions"].get(row["target_session_id"], {"generation": 0})
        if session["generation"] != generation:
            raise rows.stale("admission", admission_id)
        return row

    def _plan(self, admission_id: str, owner_epoch: int, generation: int) -> dict[str, Any] | None:
        return self._plans().get((admission_id, owner_epoch, generation))

    def _step(self, admission_id: str, owner_epoch: int, generation: int, step: int) -> dict[str, Any] | None:
        return self._steps().get((admission_id, owner_epoch, generation), {}).get(step)

    def _open_before(self, admission_id: str, owner_epoch: int, generation: int, planned, step: int) -> int | None:
        """The first ``child`` or ``effect`` step before ``step`` still open, else ``None``: the ordering rule is
        theirs; a ``read``'s value is its own."""
        table = self._steps().get((admission_id, owner_epoch, generation), {})
        for index in range(step):
            if planned[index].kind != "read" and (table.get(index) or {}).get("state") in (None, "open"):
                return index
        return None

    def _bound(self, row, scope: str) -> bool:
        """The delegation's session is the plan's scope or descends from it through the compression lineage."""
        if scope in (row["origin_session_id"], row["parent_session_id"]):
            return True
        session = row["parent_session_id"] or row["origin_session_id"]
        sessions = self._backend.scope_store(self._backend.scope).get("sessions", {})
        seen = set()
        while session and session not in seen and len(seen) < 100:
            if session == scope:
                return True
            seen.add(session)
            session = (sessions.get(session) or {}).get("parent_session_id")
        return False

    def _ledger_value(self, delegation_id: str, scope: str) -> bytes:
        row = self._ledger().get(delegation_id)
        if row is None or row["state"] != "completed":
            raise _conflict("ledger", None if row is None else f"delegation {delegation_id} is {row['state']}")
        if not self._bound(row, scope):
            raise _conflict("ledger", f"delegation {delegation_id} is not bound to the plan's session")
        value = (json.dumps(row["result"]) if row["result"] is not None else "").encode("utf-8")
        if len(value) > CHECKPOINT_VALUE_MAX_BYTES:
            raise _conflict("ledger", f"delegation {delegation_id} result is over the limit")
        return value

    # Writes

    def register(self, *, epoch: int, admission_id: str, generation: int, steps, expires_at: float,
                 max_attempts: int = CHECKPOINT_MAX_ATTEMPTS, now: float | None = None) -> tuple[CheckpointRecord, bool]:
        planned = validate_steps(steps)
        _admission_id(admission_id)
        _clock(now)
        if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)) or not math.isfinite(expires_at) or expires_at <= 0:
            raise AuthorityRefusal("invalid_params", field="expires_at")
        if type(max_attempts) is not int or not 1 <= max_attempts <= CHECKPOINT_MAX_ATTEMPTS:
            raise AuthorityRefusal("invalid_params", field="max_attempts")
        authority = self._state().snapshot
        clock = _clock(now)
        if expires_at <= clock:
            raise AuthorityRefusal("invalid_params", field="expires_at")
        row = self._live_claim(authority, epoch, admission_id, generation)
        steps_text = json.dumps([[step.kind, step.name, step.digest] for step in planned])
        found = self._plan(admission_id, epoch, generation)
        if found is not None:
            for field, stored, given in (("steps", json.dumps(found["steps"]), steps_text), ("expires_at", found["expires_at"], expires_at),
                                         ("max_attempts", found["max_attempts"], max_attempts)):
                if stored != given:
                    raise _conflict(field)
            return _record(found), False
        scope = row["target_session_id"]
        plan = {"admission_id": admission_id, "owner_epoch": epoch, "generation": generation, "scope": scope,
                "steps": [[step.kind, step.name, step.digest] for step in planned], "max_attempts": max_attempts,
                "expires_at": float(expires_at), "active": True, "exhausted": False, "producer": authority["instance_id"],
                "registered_at": clock}
        plan["provenance"] = plan_provenance(admission_id=admission_id, owner_epoch=epoch, generation=generation, scope=scope,
                                             steps=planned, max_attempts=max_attempts, expires_at=float(expires_at),
                                             producer=plan["producer"], registered_at=clock)
        self._plans()[(admission_id, epoch, generation)] = plan
        return _record(plan), True

    def record(self, *, epoch: int, admission_id: str, generation: int, step: int, value: bytes | None = None,
               now: float | None = None) -> StepRecord:
        _admission_id(admission_id)
        _clock(now)
        if type(step) is not int or step < 0:
            raise AuthorityRefusal("invalid_params", field="step")
        if value is not None and (not isinstance(value, bytes) or len(value) > CHECKPOINT_VALUE_MAX_BYTES):
            raise AuthorityRefusal("invalid_params", field="value")
        clock = _clock(now)
        plan, state, kind = self._standing(epoch, admission_id, generation, step, value, clock)
        if kind is None:
            return _step_record(plan, step, state)
        kind_name, name, pinned = plan["steps"][step]
        bytes_ = self._ledger_value(name, plan["scope"]) if kind_name == "child" else value
        digest = value_digest(bytes_)
        if pinned is not None and digest != pinned:
            raise _conflict("digest")
        fresh = state is None or state["state"] == "open"
        stored = {"step": step, "state": "recorded", "value": bytes_, "digest": digest,
                  "attempts": 0 if fresh else state["attempts"], "updated_at": clock}
        self._steps().setdefault((admission_id, plan["owner_epoch"], generation), {})[step] = stored
        return _step_record(plan, step, stored)

    def _standing(self, epoch, admission_id, generation, step, value, clock):
        """``(plan, step row, kind)`` under the live claim; the row (and ``kind`` ``None``) when the step is already
        recorded or recovered and the given value is the stored one."""
        authority = self._state().snapshot
        row = self._live_claim(authority, epoch, admission_id, generation)
        plan = self._plan(admission_id, row["owner_epoch"], generation)
        if plan is None:
            raise AuthorityRefusal("not_found", field="plan")
        if not plan["active"]:
            raise _conflict("plan", "inactive")
        if plan["exhausted"]:
            raise _conflict("plan", "exhausted")
        if plan["expires_at"] <= clock:
            raise _conflict("plan", "expired")
        planned = decode_steps(json.dumps(plan["steps"]))
        if planned is None:
            raise _conflict("plan", "provenance")
        if step >= len(planned):
            raise AuthorityRefusal("invalid_params", field="step")
        kind = planned[step].kind
        if (kind == "child") != (value is None):
            raise AuthorityRefusal("invalid_params", field="value")
        state = self._step(admission_id, plan["owner_epoch"], generation, step)
        if state is not None and state["state"] != "open":
            stored = self._ledger_value(planned[step].name, plan["scope"]) if kind == "child" else value
            if stored != state["value"]:
                raise _conflict("value")
            return plan, state, None
        if kind != "read" and self._open_before(admission_id, plan["owner_epoch"], generation, planned, step) is not None:
            raise _conflict("step")
        return plan, state, kind

    def extend(self, *, epoch: int, admission_id: str, generation: int, steps, now: float | None = None) -> CheckpointRecord:
        appended = validate_steps(steps)
        _admission_id(admission_id)
        clock = _clock(now)
        authority = self._state().snapshot
        row = self._live_claim(authority, epoch, admission_id, generation)
        plan = self._plan(admission_id, row["owner_epoch"], generation)
        if plan is None:
            raise AuthorityRefusal("not_found", field="plan")
        if not plan["active"]:
            raise _conflict("plan", "inactive")
        if plan["exhausted"]:
            raise _conflict("plan", "exhausted")
        if plan["expires_at"] <= clock:
            raise _conflict("plan", "expired")
        planned = decode_steps(json.dumps(plan["steps"]))
        if planned is None:
            raise _conflict("plan", "provenance")
        if plan["steps"][-len(appended):] == [[step.kind, step.name, step.digest] for step in appended]:
            return _record(plan)  # the exact retry: the plan already ends in these steps
        if any(step.kind == "effect" for step in appended):
            raise _conflict("kind")
        names = [(step.kind, step.name) for step in planned]
        for step in appended:
            if (step.kind, step.name) in names:
                raise _conflict("steps")
            names.append((step.kind, step.name))
        if len(planned) + len(appended) > CHECKPOINT_PLAN_MAX_STEPS:
            raise AuthorityRefusal("invalid_params", field="steps")
        plan["steps"] = plan["steps"] + [[step.kind, step.name, step.digest] for step in appended]
        plan["provenance"] = plan_provenance(admission_id=admission_id, owner_epoch=plan["owner_epoch"], generation=generation,
                                             scope=plan["scope"], steps=tuple(planned) + appended, max_attempts=plan["max_attempts"],
                                             expires_at=plan["expires_at"], producer=plan["producer"], registered_at=plan["registered_at"])
        return _record(plan)

    def record_read(self, *, epoch: int, admission_id: str, generation: int, step: CheckpointStep, value: bytes,
                    now: float | None = None) -> StepRecord:
        if not isinstance(step, CheckpointStep) or step.kind != "read":
            raise AuthorityRefusal("invalid_params", field="kind")
        validate_steps([step])
        _admission_id(admission_id)
        if not isinstance(value, bytes) or len(value) > CHECKPOINT_VALUE_MAX_BYTES:
            raise AuthorityRefusal("invalid_params", field="value")
        clock = _clock(now)
        authority = self._state().snapshot
        row = self._live_claim(authority, epoch, admission_id, generation)
        plan = self._plan(admission_id, row["owner_epoch"], generation)
        if plan is None:
            raise AuthorityRefusal("not_found", field="plan")
        if not plan["active"]:
            raise _conflict("plan", "inactive")
        if plan["exhausted"]:
            raise _conflict("plan", "exhausted")
        if plan["expires_at"] <= clock:
            raise _conflict("plan", "expired")
        planned = decode_steps(json.dumps(plan["steps"]))
        if planned is None:
            raise _conflict("plan", "provenance")
        row_steps = [list(steps) for steps in plan["steps"]]
        if [step.kind, step.name, step.digest] not in row_steps:
            if len(planned) + 1 > CHECKPOINT_PLAN_MAX_STEPS:
                raise AuthorityRefusal("invalid_params", field="steps")
            row_steps.append([step.kind, step.name, step.digest])
        index = row_steps.index([step.kind, step.name, step.digest])
        table = self._steps().setdefault((admission_id, plan["owner_epoch"], generation), {})
        state = table.get(index)
        if state is not None and state["state"] != "open":
            if state["value"] != value:
                raise _conflict("value")
            return _step_record(plan, index, state)
        digest = value_digest(value)
        if step.digest is not None and digest != step.digest:
            raise _conflict("digest")
        plan["steps"] = row_steps
        plan["provenance"] = plan_provenance(admission_id=admission_id, owner_epoch=plan["owner_epoch"], generation=generation,
                                             scope=plan["scope"], steps=decode_steps(json.dumps(row_steps)), max_attempts=plan["max_attempts"],
                                             expires_at=plan["expires_at"], producer=plan["producer"], registered_at=plan["registered_at"])
        table[index] = {"step": index, "state": "recorded", "value": value, "digest": digest, "attempts": state["attempts"] if state else 0,
                        "updated_at": clock}
        return _step_record(plan, index, table[index])

    def declare_effect(self, *, epoch: int, admission_id: str, generation: int, step: CheckpointStep,
                       now: float | None = None) -> CheckpointRecord:
        if not isinstance(step, CheckpointStep) or step.kind != "effect":
            raise AuthorityRefusal("invalid_params", field="kind")
        if not step.digest:
            raise AuthorityRefusal("invalid_params", field="digest")
        validate_steps([step])
        _admission_id(admission_id)
        clock = _clock(now)
        authority = self._state().snapshot
        row = self._live_claim(authority, epoch, admission_id, generation)
        plan = self._plan(admission_id, row["owner_epoch"], generation)
        if plan is None:
            raise AuthorityRefusal("not_found", field="plan")
        if not plan["active"]:
            raise _conflict("plan", "inactive")
        if plan["exhausted"]:
            raise _conflict("plan", "exhausted")
        if plan["expires_at"] <= clock:
            raise _conflict("plan", "expired")
        planned = decode_steps(json.dumps(plan["steps"]))
        if planned is None:
            raise _conflict("plan", "provenance")
        for existing in planned:
            if (existing.kind, existing.name) == (step.kind, step.name):
                if existing.digest != step.digest:
                    raise _conflict("digest")
                return _record(plan)
        if len(planned) >= CHECKPOINT_PLAN_MAX_STEPS:
            raise AuthorityRefusal("invalid_params", field="steps")
        plan["steps"] = plan["steps"] + [[step.kind, step.name, step.digest]]
        plan["provenance"] = plan_provenance(admission_id=admission_id, owner_epoch=plan["owner_epoch"], generation=generation,
                                             scope=plan["scope"], steps=planned + (step,), max_attempts=plan["max_attempts"],
                                             expires_at=plan["expires_at"], producer=plan["producer"], registered_at=plan["registered_at"])
        return _record(plan)

    def fail(self, *, epoch: int, admission_id: str, generation: int, step: int, now: float | None = None) -> CheckpointRecord:
        _admission_id(admission_id)
        if type(step) is not int or step < 0:
            raise AuthorityRefusal("invalid_params", field="step")
        clock = _clock(now)
        authority = self._state().snapshot
        row = self._live_claim(authority, epoch, admission_id, generation)
        plan = self._plan(admission_id, row["owner_epoch"], generation)
        if plan is None:
            raise AuthorityRefusal("not_found", field="plan")
        if not plan["active"]:
            raise _conflict("plan", "inactive")
        if plan["exhausted"]:
            return _record(plan)
        if plan["expires_at"] <= clock:
            raise _conflict("plan", "expired")
        planned = decode_steps(json.dumps(plan["steps"])) or ()
        if step >= len(planned):
            raise AuthorityRefusal("invalid_params", field="step")
        table = self._steps().setdefault((admission_id, plan["owner_epoch"], generation), {})
        state = table.get(step)
        if state is not None and state["state"] != "open":
            raise _conflict("step")
        if self._open_before(admission_id, plan["owner_epoch"], generation, planned, step) is not None:
            raise _conflict("step")
        attempts = (state["attempts"] if state else 0) + 1
        table[step] = {"step": step, "state": "open", "value": None, "digest": None, "attempts": attempts, "updated_at": clock}
        if attempts >= plan["max_attempts"]:
            plan["exhausted"] = True
        return _record(plan)

    def revoke(self, *, epoch: int, admission_id: str, generation: int, now: float | None = None) -> CheckpointRecord:
        _admission_id(admission_id)
        _clock(now)
        authority = self._state().snapshot
        row = self._claim(authority, epoch, admission_id, generation)
        if not ((row["status"] == "started" and row["owner_epoch"] == epoch) or row["status"] == "unknown"):
            raise rows.stale("admission", admission_id)
        plan = self._plan(admission_id, row["owner_epoch"], generation)
        if plan is None:
            raise AuthorityRefusal("not_found", field="plan")
        plan["active"] = False
        return _record(plan)

    def prune(self, *, now: float | None = None) -> int:
        clock = _clock(now)
        authority = self._state().snapshot
        horizon = clock - CHECKPOINT_RETENTION_SECONDS
        doomed = []
        for key, plan in self._plans().items():
            if plan["expires_at"] > horizon and plan["registered_at"] > horizon:
                continue
            live = authority["admissions"].get(rows._bound_id(plan["admission_id"]))
            if live is None or live["status"] == "terminal":
                doomed.append(key)
        for key in doomed:
            del self._plans()[key]
            self._steps().pop(key, None)
        return len(doomed)

    def _resume_standing(self, authority, epoch: int, admission_id: str, generation: int, clock: float):
        """The fences and the plan's standing for a ``resume``: ``(plan, steps, table, outcome)``, ``outcome`` set when
        the answer is a hold with nothing to write, in the order the SQLite repository checks them."""
        self._state().require_epoch(authority, epoch)
        if type(generation) is not int:
            raise rows.stale("admission", admission_id)
        if not any(key[0] == admission_id and key[2] == generation for key in self._plans()):
            return None, None, None, ResumeOutcome("hold", None, "no_plan")
        row = self._claim(authority, epoch, admission_id, generation)
        if row["status"] == "terminal":
            return None, None, None, ResumeOutcome("hold", None, "published")
        if row["status"] == "queued":
            raise rows.stale("admission", admission_id)
        if row["status"] == "started" and row["owner_epoch"] != epoch:
            return None, None, None, ResumeOutcome("hold", None, "live_owner")
        plan = self._plan(admission_id, row["owner_epoch"], generation)
        if plan is None:
            return None, None, None, ResumeOutcome("hold", None, "no_plan")
        steps = decode_steps(json.dumps(plan["steps"]))
        if steps is None or _provenance_of(plan) != plan["provenance"]:
            return None, None, None, ResumeOutcome("hold", None, "provenance")
        if not plan["active"]:
            return None, None, None, ResumeOutcome("hold", None, "inactive")
        table = self._steps().setdefault((admission_id, plan["owner_epoch"], generation), {})
        if plan["exhausted"]:
            first_open = next((i for i, step in enumerate(steps) if step.kind != "read"
                               and (table.get(i) or {}).get("state") != "recovered"), None)
            return None, None, None, ResumeOutcome("exhausted", first_open, "attempts")
        if plan["expires_at"] <= clock:
            return None, None, None, ResumeOutcome("hold", None, "expired")
        return plan, steps, table, None

    def resume(self, *, epoch: int, admission_id: str, generation: int, readbacks: Mapping[int, bytes] | None = None,
               now: float | None = None) -> ResumeOutcome:
        _admission_id(admission_id)
        readbacks = _readbacks(readbacks)
        clock = _clock(now)
        plan, steps, table, outcome = self._resume_standing(self._state().snapshot, epoch, admission_id, generation, clock)
        if outcome is not None:
            return outcome
        for index, step in enumerate(steps):
            state = table.get(index)
            if state is not None and state["state"] in ("recorded", "recovered"):
                if _presented(readbacks, index, state["value"]) or not _verified(state, step.kind, step.name, step.digest):
                    return ResumeOutcome("hold", index, "unverified")
                if state["state"] == "recovered":
                    continue
                state.update(state="recovered", updated_at=clock)
                return ResumeOutcome("progress", index, None)
            if step.kind == "read":
                continue  # a read nobody recorded is lost, never redone here and never a bar for the steps behind it
            if step.kind == "child":
                ledger = self._ledger().get(step.name)
                if ledger is None or ledger["state"] == "running" or not self._bound(ledger, plan["scope"]):
                    return ResumeOutcome("hold", index, "uncertain")
                if ledger["state"] != "completed":
                    return self._attempt(plan, table, index, clock)
                value = (json.dumps(ledger["result"]) if ledger["result"] is not None else "").encode("utf-8")
                if len(value) > CHECKPOINT_VALUE_MAX_BYTES:
                    return ResumeOutcome("hold", index, "unverified")
                digest = value_digest(value)
            else:
                readback = None if readbacks is None else readbacks.get(index)
                if readback is None:
                    return ResumeOutcome("hold", index, "awaiting_readback")
                if value_digest(readback) != step.digest:
                    return self._attempt(plan, table, index, clock)
                value, digest = readback, step.digest
            state = table.get(index) or {"step": index, "state": "open", "value": None, "digest": None, "attempts": 0}
            table[index] = state
            state.update(state="recovered", value=value, digest=digest, updated_at=clock)
            return ResumeOutcome("progress", index, None)
        return ResumeOutcome("ready", None, None)

    def _attempt(self, plan, table, index, clock) -> ResumeOutcome:
        """Count the observing call's attempt on the step's open row: the plan exhausts at its bound."""
        state = table.get(index) or {"step": index, "state": "open", "value": None, "digest": None, "attempts": 0}
        table[index] = state
        state.update(attempts=state["attempts"] + 1, updated_at=clock)
        if state["attempts"] < plan["max_attempts"]:
            return ResumeOutcome("hold", index, "failed")
        plan["exhausted"] = True
        return ResumeOutcome("exhausted", index, "attempts")

    # Reads

    def plan(self, *, admission_id: str, owner_epoch: int, generation: int) -> CheckpointRecord | None:
        _admission_id(admission_id)
        plan = self._plan(admission_id, owner_epoch, generation)
        return None if plan is None else _record(plan)

    def artifacts(self, *, admission_id: str, owner_epoch: int, generation: int) -> tuple[Artifact, ...]:
        _admission_id(admission_id)
        plan = self._plan(admission_id, owner_epoch, generation)
        if plan is None:
            return ()
        steps = decode_steps(json.dumps(plan["steps"]))
        if steps is None:
            return ()
        return tuple(Artifact(step=index, kind=steps[index].kind, name=steps[index].name, value=state["value"])
                     for index, state in sorted(self._steps().get((admission_id, owner_epoch, generation), {}).items())
                     if state["state"] == "recovered" and index < len(steps))

    def metrics(self) -> CheckpointMetrics:
        plans = list(self._plans().values())
        states = [state for table in self._steps().values() for state in table.values()]
        return CheckpointMetrics(
            plans=len(plans), active=sum(1 for plan in plans if plan["active"]), exhausted=sum(1 for plan in plans if plan["exhausted"]),
            steps=len(states), recovered_steps=sum(1 for state in states if state["state"] == "recovered"),
            recorded_steps=sum(1 for state in states if state["state"] == "recorded"),
            open_steps=sum(1 for state in states if state["state"] == "open"), attempts=sum(state["attempts"] for state in states),
            artifact_bytes=sum(len(state["value"]) for state in states if isinstance(state["value"], bytes)))


def _provenance_of(plan) -> str | None:
    record = _record(plan)
    if record is None:
        return None
    return plan_provenance(admission_id=record.admission_id, owner_epoch=record.owner_epoch, generation=record.generation,
                           scope=record.scope, steps=record.steps, max_attempts=record.max_attempts, expires_at=record.expires_at,
                           producer=record.producer, registered_at=record.registered_at)


register_repository(
    "checkpoints",
    InMemoryCheckpointRepository,
    {"durable_admissions": True},
)
