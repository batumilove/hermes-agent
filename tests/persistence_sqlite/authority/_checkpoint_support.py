"""Seeds the checkpoint tests share: a claimed admission with its registered plan, the delegation ledger rows a
child step verifies against, and the dumps that prove a verb wrote nothing."""

from __future__ import annotations

import hashlib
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


def dispatch(store, delegation_id: str, *, state: Optional[str] = None, result: Optional[dict] = None,
             origin_session: str = SESSION) -> None:
    """Record a child's dispatch on the delegation ledger and, with ``state``, its completion."""
    store.coordination.record_delegation_dispatch(
        delegation_id=delegation_id, origin_session=origin_session, origin_ui_session_id="", parent_session_id=None,
        dispatched_at=NOW, owner=OwnerStamp(pid=4242, started_at=1), task={"goal": "g"})
    if state is not None:
        store.coordination.record_delegation_completion(
            delegation_id=delegation_id, state=state, completed_at=NOW, event={}, result=result or {})


def register_plan(db, claimed: dict[str, Any], steps, *, epoch: int = EPOCH, expires: float = EXPIRES, now: float = NOW,
                  **kwargs):
    return db.store.checkpoints.register(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                         steps=steps, expires_at=expires, now=now, **kwargs)


def resume(store, claimed: dict[str, Any], *, epoch: int = EPOCH, readbacks=None):
    return store.checkpoints.resume(epoch=epoch, admission_id=claimed["admission_id"], generation=claimed["generation"],
                                    readbacks=readbacks, now=NOW)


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
