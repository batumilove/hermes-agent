"""Seeds the checkpoint tests share: a claimed admission with its registered plan, the delegation ledger rows a
child step verifies against, and the dumps that prove a verb wrote nothing."""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from typing import Any, Optional

from persistence.authority.checkpoints import CheckpointStep
from persistence.authority.coordination import OwnerStamp
from tests.persistence_sqlite.authority._admission_support import EPOCH, admit, claim

#: The session every checkpoint seed admits on.
SESSION = "s1"
#: A wall clock every seed and verb runs at, well inside every plan's expiry.
NOW = 1_800_000_000.0
#: The plans' expiry, an hour after :data:`NOW`.
EXPIRES = NOW + 3600.0
#: The checkpoint tables, for the dumps that prove a verb wrote nothing.
CHECKPOINT_TABLES = ("checkpoint_plans", "checkpoint_steps")
#: The delegation ledger, which a child step reads and no checkpoint verb may write.
LEDGER_TABLES = ("async_delegations",)

#: The result a completed child answers, as the ledger stores it (``json.dumps`` of the redacted result).
CHILD_RESULT = {"answer": "verified", "task_index": 0}


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def read_step(name: str, expected: Optional[bytes] = None) -> CheckpointStep:
    """A ``read`` step over artifact ``name``; ``expected`` pins the digest the recorded value must carry."""
    return CheckpointStep("read", name, None if expected is None else digest(expected))


def child_step(delegation_id: str) -> CheckpointStep:
    return CheckpointStep("child", delegation_id)


def effect_step(key: str, readback: bytes) -> CheckpointStep:
    """An ``effect`` step whose authoritative readback must hash to the recorded digest."""
    return CheckpointStep("effect", key, digest(readback))


def claimed_with_follower(db, epoch: int, *, follower: bool = True) -> dict[str, Any]:
    """A session whose head is claimed and (optionally) a second input queued behind it; the claimed row."""
    db.create_session(SESSION, source="cli")
    admit(db, SESSION, "req-1")
    if follower:
        admit(db, SESSION, "req-2")
    return claim(db, SESSION, epoch=epoch)


#: A routing key as the gateway builds one (``<ns>:<platform>:<chat type>[:<chat>][:<thread>]``): it names a chat
#: route, not a session, so the session a dispatch belongs to is carried by its session ids alone.
ROUTE_KEY = "agent:main:telegram:dm:4242:s1"


def dispatch(store, delegation_id: str, *, state: Optional[str] = None, result: Optional[dict] = None,
             session: str = SESSION, parent: Optional[str] = None, key: str = ROUTE_KEY) -> None:
    """Record a child's dispatch on the delegation ledger as the dispatcher does (``agent/subagents/background.py``:
    the routing key, the session to wake as ``origin_session_id``, the waiting parent) and, with ``state``, its
    completion. ``session`` is the session to wake; ``parent`` the waiting parent (``None`` leaves it unset)."""
    store.coordination.record_delegation_dispatch(
        delegation_id=delegation_id, origin_session=key, origin_ui_session_id="", parent_session_id=parent,
        dispatched_at=NOW, owner=OwnerStamp(pid=4242, started_at=1), task={"goal": "g"}, origin_session_id=session)
    if state is not None:
        complete_child(store, delegation_id, result=result, state=state)


def complete_child(store, delegation_id: str, *, result: Optional[dict], state: str = "completed") -> None:
    """Finish the original dispatch. A second dispatch under its id is an admission conflict."""
    assert store.coordination.record_delegation_completion(
        delegation_id=delegation_id, state=state, completed_at=NOW, event={}, result=result or {}) is not None


def register_plan(db, claimed: dict[str, Any], steps, *, epoch: int = EPOCH, expires: float = EXPIRES, now: float = NOW,
                  **kwargs):
    return db.store.checkpoints.register(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                         steps=steps, expires_at=expires, now=now, **kwargs)


def resume(store, claimed: dict[str, Any], *, epoch: int = EPOCH, readbacks=None, now=NOW):
    return store.checkpoints.resume(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                    readbacks=readbacks, now=now)


def plan_of(store, claimed: dict[str, Any]):
    """The plan produced under the seed's claim (its owner epoch is the seed's)."""
    return store.checkpoints.plan(admission_id=claimed["admission_id"], owner_epoch=EPOCH, generation=claimed["generation"])


def artifacts_of(store, claimed: dict[str, Any]):
    return store.checkpoints.artifacts(admission_id=claimed["admission_id"], owner_epoch=EPOCH, generation=claimed["generation"])


def restart(store, backend, scope_a) -> int:
    """The restart: the store is reopened and a new owner takes the epoch, then boot recovery fences the lost claim."""
    backend.reopen()
    epoch = store.runtime.begin_epoch(instance_id="owner-2")
    assert epoch == EPOCH + 1
    return epoch


def rows(path, sql: str, params=()):
    import sqlite3

    with sqlite3.connect(path) as conn:
        return conn.execute(sql, params).fetchall()


def first_write_barrier(holder, markers) -> None:
    """Before every write the holder runs, ``markers()`` names this caller's marker file and the other resumer's; the
    write waits until the other resumer reached a write of its own, so both passed their read-first precheck first."""
    write = holder._execute_write

    def wrapped(fn, *args, **kwargs):
        mine, theirs = markers()
        Path(mine).write_text("ready")
        deadline = time.monotonic() + 90
        while not Path(theirs).exists():
            assert time.monotonic() < deadline, "the other resumer never reached its write"
            time.sleep(0.01)
        return write(fn, *args, **kwargs)

    holder._execute_write = wrapped


def expiring_write(holder, monkeypatch, expires_at: float):
    """The holder's writes open with the clock at NOW and move it past ``expires_at`` once the transaction is open, so
    a verb that sampled the clock before the write would act on an expired plan inside it. Returns the entries log."""
    clock, entered = [NOW], []
    monkeypatch.setattr(time, "time", lambda: clock[0])
    write = holder._execute_write

    def expiring(fn, *args, **kwargs):
        def body(conn):
            entered.append(True)
            clock[0] = expires_at + 1
            return fn(conn)
        return write(body, *args, **kwargs)

    holder._execute_write = expiring
    return entered
