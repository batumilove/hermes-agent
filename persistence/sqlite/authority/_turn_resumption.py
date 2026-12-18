"""Recovery leases only span an outstanding model request. A completed request, approval,
tool dispatch or settlement is never itself a licence to run the original prompt again.
"""

from __future__ import annotations

import hashlib
import json
import time

from persistence.authority.checkpoints import (
    CHECKPOINT_MAX_ATTEMPTS,
    CHECKPOINT_RETENTION_SECONDS,
)
from persistence.core.errors import AuthorityRefusal

from .._backend import SQLiteStore
from ._runtime import _epoch, _session, refused


def _binding(row, artifacts=()):
    """Include routing fields omitted by retry matching."""
    values = [
        row[key]
        for key in (
            "principal_id",
            "target_session_id",
            "request_id",
            "intent",
            "payload_json",
            "payload_digest",
        )
    ]
    values.extend(
        (a.step, a.kind, a.name, hashlib.sha256(a.value).hexdigest()) for a in artifacts
    )
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def _evidence(conn, admission_id, owner, generation):
    from persistence.authority.checkpoints import Artifact
    from .checkpoints import _plan, _steps, decode_steps

    plan = _plan(conn, admission_id, owner, generation)
    if plan is None:
        return ()
    steps = decode_steps(plan["steps_json"])
    states = _steps(conn, admission_id, owner, generation)
    if not steps or any(
        i not in states
        or states[i]["state"] != "recovered"
        or not isinstance(states[i]["value"], bytes)
        for i in range(len(steps))
    ):
        raise AuthorityRefusal("admission_conflict")
    return tuple(
        Artifact(i, step.kind, step.name, states[i]["value"])
        for i, step in enumerate(steps)
    )


class TurnResumption:
    """Optional SQLite capability. All decisions and the queued transition share a write lock."""

    _store: SQLiteStore

    def model_wait(self, *, epoch, admission_id, generation, waiting, children=0):
        from .checkpoints import _live_claim

        def write(conn):
            row = _live_claim(conn, epoch, admission_id, generation)
            if not waiting:
                conn.execute(
                    "DELETE FROM model_waits WHERE admission_id=? AND owner_epoch=? AND generation=? "
                    "AND consumed=0",
                    (admission_id, epoch, generation),
                )
                return
            conn.execute(
                "INSERT INTO model_waits(admission_id,owner_epoch,generation,opened,children,payload_digest) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(admission_id,generation) DO NOTHING",
                (admission_id, epoch, generation, time.time(), children, _binding(row)),
            )

        with refused():
            self._store.holder()._execute_write(write)

    def prevent_resumption(self, *, epoch, admission_id, generation):
        """A requested stop wins even when the model request starts a moment later."""
        from .checkpoints import _live_claim

        def write(conn):
            try:
                row = _live_claim(conn, epoch, admission_id, generation)
            except AuthorityRefusal as exc:
                if exc.reason in {"stale_generation", "not_found"}:
                    return
                raise
            conn.execute(
                "INSERT INTO model_waits(admission_id,owner_epoch,generation,opened,children,payload_digest,consumed) "
                "VALUES(?,?,?,?,?,?,2) ON CONFLICT(admission_id,generation) DO UPDATE SET consumed=2",
                (admission_id, epoch, generation, time.time(), 0, _binding(row)),
            )

        with refused():
            self._store.holder()._execute_write(write)

    def resume_model_wait(self, *, epoch, admission_id, generation):
        from .checkpoints import (
            _advance,
            _claim,
            _plan,
            _RECOVER_SQL,
            _step,
            decode_steps,
        )
        from ..workers._runtime_workers import worker_states

        def write(conn):
            _epoch(conn, epoch)
            wait = conn.execute(
                "SELECT * FROM model_waits WHERE admission_id=? AND generation=? AND consumed=0",
                (admission_id, generation),
            ).fetchone()
            if wait is None:
                return False
            row = _claim(conn, epoch, admission_id, generation)
            sid = row["target_session_id"]
            owner = row["owner_epoch"]
            now = time.time()
            if (
                row["status"] != "unknown"
                or row["intent"] != "queue"
                or owner == epoch
                or owner != wait["owner_epoch"]
                or _binding(row) != wait["payload_digest"]
                or not 0 <= now - wait["opened"] <= CHECKPOINT_RETENTION_SECONDS
                or _session(conn, sid)["runtime_generation"] != generation
                or worker_states(conn, sid)
            ):
                return False
            if conn.execute(
                "SELECT 1 FROM session_admissions WHERE target_session_id=? AND admission_id!=? "
                "AND (status IN ('unknown','started') OR (owner_epoch=? AND generation=?)) LIMIT 1",
                (sid, admission_id, owner, generation),
            ).fetchone():
                return False
            count = conn.execute(
                "SELECT COUNT(*) FROM model_waits WHERE admission_id=? AND consumed=1",
                (admission_id,),
            ).fetchone()[0]
            if count >= CHECKPOINT_MAX_ATTEMPTS:
                return False
            plan = _plan(conn, admission_id, owner, generation)
            if plan is not None:
                steps = decode_steps(plan["steps_json"])
                if not steps or any(s.kind == "effect" for s in steps):
                    return False
                for _ in range(len(steps) + 1):
                    outcome, action = _advance(
                        conn,
                        epoch=epoch,
                        admission_id=admission_id,
                        generation=generation,
                        readbacks=None,
                        now=now,
                    )
                    if action is None or action[0] != "recover":
                        break
                    _, index, source, value, digest = action
                    conn.execute(
                        _RECOVER_SQL,
                        (admission_id, source, generation, index, value, digest, now),
                    )
                if outcome.status != "ready":
                    return False
                # Generic continuity may skip a missing read. Automatic execution may not.
                for index in range(len(steps)):
                    state = _step(conn, admission_id, owner, generation, index)
                    if state is None or state["state"] != "recovered":
                        return False
                if sum(s.kind == "child" for s in steps) != wait["children"]:
                    return False
            elif wait["children"]:
                return False
            # Keep the sequence, identity, payload, principal and original route. The ordinary
            # queue enforces current authorization, holds and a fresh generation on claim.
            conn.execute(
                "UPDATE model_waits SET consumed=1,payload_digest=? WHERE admission_id=? AND generation=?",
                (
                    _binding(row, _evidence(conn, admission_id, owner, generation)),
                    admission_id,
                    generation,
                ),
            )
            changed = conn.execute(
                "UPDATE session_admissions SET status='queued',generation=NULL "
                "WHERE admission_id=? AND status='unknown' AND generation=? AND owner_epoch=?",
                (admission_id, generation, owner),
            )
            if changed.rowcount != 1:
                raise AuthorityRefusal("stale_generation")
            return True

        with refused():
            return self._store.holder()._execute_write(write)

    def resumed_evidence(self, *, epoch, admission_id, generation):
        from .checkpoints import _live_claim

        with refused(), self._store.holder()._read_ctx() as conn:
            row = _live_claim(conn, epoch, admission_id, generation)
            previous = conn.execute(
                "SELECT * FROM model_waits WHERE admission_id=? AND consumed=1 ORDER BY generation",
                (admission_id,),
            ).fetchall()
            now = time.time()
            evidence = []
            for wait in previous:
                artifacts = _evidence(
                    conn, admission_id, wait["owner_epoch"], wait["generation"]
                )
                evidence.append(artifacts)
                if (
                    _binding(row, artifacts) != wait["payload_digest"]
                    or not 0 <= now - wait["opened"] <= CHECKPOINT_RETENTION_SECONDS
                ):
                    raise AuthorityRefusal("admission_conflict")
            return tuple(evidence)
