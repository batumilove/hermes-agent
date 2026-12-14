"""Atomic final delivery and ordered durable post-response actions."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from persistence.authority.coordination import FinalDeliveryBarrier, PostResponseAction
from typing import Any, Optional

logger = logging.getLogger("hermes_state")
_FINALIZABLE_DELIVERY = """(d.state='delivered' OR
    (d.state='abandoned' AND d.last_error IN ('chat not found','bot blocked')))"""

# A terminal transition of a claimed action: only the claim that still owns the row, at the attempt it claimed.
_CLAIMED_ACTION = """UPDATE gateway_post_response_actions
   SET state=?, owner_pid=NULL, owner_started_at=NULL,
       next_retry_at=?, last_error=?, updated_at=?
   WHERE action_key=? AND state='running' AND owner_pid IS ?
     AND owner_started_at IS ? AND attempts=?"""


class SessionPostResponseMixin:
    """The post-response verbs, held once for two hosts: ``StoreHolder`` runs them on its own writer and reader,
    ``SQLiteCoordinationRepository`` on the store's holder with failures translated. Each host supplies the two
    hooks every verb runs on, ``_post_response_write`` and ``_post_response_read``."""

    _POST_RESPONSE_MAX_ATTEMPTS = 3

    _POST_RESPONSE_RETRY_BASE_SECONDS = 1.0

    _POST_RESPONSE_RETRY_MAX_SECONDS = 60.0

    _POST_RESPONSE_SCAN_PAGE_SIZE = 100

    _POST_RESPONSE_SCAN_CAP = 2_000

    def _post_response_write(
        self, fn: Callable[[sqlite3.Connection], Any], *,
        operation: Optional[str] = None, items: Optional[int] = None,
    ) -> Any:
        raise NotImplementedError

    def _post_response_read(self) -> AbstractContextManager[sqlite3.Connection]:
        raise NotImplementedError

    @staticmethod
    def _post_response_hash(value: str) -> str:
        return hashlib.sha256(str(value).encode("utf-8", "replace")).hexdigest()

    @classmethod
    def _post_response_action_key(
        cls,
        obligation_id: str,
        ordinal: int,
        action_kind: str,
        payload_json: str,
    ) -> str:
        identity = "\x1f".join(
            (str(obligation_id), str(ordinal), action_kind, payload_json)
        )
        return hashlib.sha256(identity.encode("utf-8", "replace")).hexdigest()

    @staticmethod
    def _post_response_owner_stamp() -> tuple[int, Optional[int]]:
        pid = os.getpid()
        try:
            from gateway.status import get_process_start_time

            return pid, get_process_start_time(pid)
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, OverflowError):
            return pid, None

    @staticmethod
    def _post_response_owner_alive(pid: Any, started_at: Any) -> bool:
        """Use the delivery-ledger pid/start-time policy without importing it."""
        if not pid:
            return False
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return False
        try:
            from gateway.status import get_process_start_time

            current_started_at = get_process_start_time(pid)
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, OverflowError):
            current_started_at = None
        try:
            from gateway.status import _pid_exists

            if current_started_at is None:
                return bool(_pid_exists(pid))
            # A matching incarnation can already be a zombie awaiting its parent's reap.
            return (started_at is None or int(current_started_at) == int(started_at)) and _pid_exists(pid)
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, OverflowError):
            # A failed liveness probe or a malformed historical start stamp must
            # never steal a live action.
            return True

    @staticmethod
    def _post_response_error_token(error: Any) -> Optional[str]:
        """Return a stable diagnostic token without retaining raw failures.

        Action rows can predate reliable lineage payloads.  Partial redaction
        therefore cannot prove that an arbitrary exception is safe to retain.
        """
        text = str(error or "")
        if not text:
            return None
        return "sha256:" + hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()

    @staticmethod
    def _post_response_action_from_row(row: sqlite3.Row) -> PostResponseAction:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError, json.JSONDecodeError):
            payload = None
        return PostResponseAction(
            obligation_id=str(row["obligation_id"]),
            ordinal=int(row["ordinal"]),
            action_key=str(row["action_key"]),
            action_kind=str(row["action_kind"]),
            session_key_hash=str(row["session_key_hash"]),
            session_lineage_hash=str(row["session_lineage_hash"]),
            session_identifier=str(row["session_identifier_payload"]),
            payload=payload,
            state=str(row["state"]),
            attempts=int(row["attempts"]),
            owner_pid=row["owner_pid"],
            owner_started_at=row["owner_started_at"],
            next_retry_at=row["next_retry_at"],
            claim_attempt=int(row["attempts"]),
        )

    def create_final_delivery_and_barrier(
        self,
        *,
        obligation_id: str,
        session_key: str,
        platform: str,
        chat_id: str,
        thread_id: Optional[str],
        content: str,
        actions: list[dict[str, Any]],
        session_lineage: Optional[str] = None,
        adapter_profile: Optional[str] = None,
        routing_metadata: Optional[dict[str, Any]] = None,
    ) -> FinalDeliveryBarrier:
        """Atomically persist a final-delivery receipt and ordered actions.

        Identities are deterministic and inserts never replace an existing
        row. Retrying after a crash therefore cannot reset attempts, state,
        or ownership that a worker has already advanced.
        """
        from agent.redact import redact_sensitive_text

        content = redact_sensitive_text(content)
        lineage = str(session_lineage if session_lineage is not None else session_key)
        session_identifier = str(session_key)
        action_rows = []
        for ordinal, action in enumerate(actions):
            if not isinstance(action, dict):
                raise ValueError("post-response action must be a mapping")
            action_kind = str(action.get("action_kind", action.get("kind", "")))
            if not action_kind:
                raise ValueError("post-response action kind must not be empty")
            payload_json = json.dumps(
                action.get("payload", {}),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            action_rows.append(
                (
                    ordinal,
                    self._post_response_action_key(
                        obligation_id, ordinal, action_kind, payload_json
                    ),
                    action_kind,
                    payload_json,
                )
            )
        now = time.time()
        session_key_hash = SessionPostResponseMixin._post_response_hash(session_identifier)
        lineage_hash = SessionPostResponseMixin._post_response_hash(lineage)
        owner_pid, owner_started_at = self._post_response_owner_stamp()

        def _do(conn):
            # Validate a retry as a complete immutable receipt, not merely an
            # identity hit. Returning success for a changed final response
            # would falsely tell the caller that its barrier is durable.
            existing = conn.execute(
                """SELECT session_key, platform, chat_id, thread_id, content, adapter_profile, routing_metadata
                   FROM delivery_obligations WHERE obligation_id=?""",
                (obligation_id,),
            ).fetchone()
            expected_obligation = (
                session_identifier,
                str(platform),
                str(chat_id),
                str(thread_id) if thread_id is not None else None,
                str(content),
                adapter_profile,
            )
            if existing is not None:
                if tuple(existing)[:-1] != expected_obligation or json.loads(existing[-1] or "{}") != (routing_metadata or {}):
                    raise ValueError(
                        "existing delivery obligation does not match retry"
                    )
                actual_actions = conn.execute(
                    """SELECT ordinal, action_key, action_kind, payload_json,
                              session_key_hash, session_lineage_hash,
                              session_identifier_payload, session_lineage_payload
                       FROM gateway_post_response_actions
                       WHERE obligation_id=? ORDER BY ordinal""",
                    (obligation_id,),
                ).fetchall()
                expected_actions = [
                    (
                        ordinal,
                        action_key,
                        action_kind,
                        payload_json,
                        session_key_hash,
                        lineage_hash,
                        session_identifier,
                        lineage,
                    )
                    for ordinal, action_key, action_kind, payload_json in action_rows
                ]
                if [tuple(row) for row in actual_actions] != expected_actions:
                    raise ValueError(
                        "existing post-response action set does not match retry"
                    )
                return FinalDeliveryBarrier(
                    obligation_id=str(obligation_id),
                    action_keys=tuple(row[1] for row in action_rows),
                )

            action_keys = set()
            for _ordinal, action_key, _action_kind, _payload_json in action_rows:
                if (
                    action_key in action_keys
                    or conn.execute(
                        "SELECT 1 FROM gateway_post_response_actions WHERE action_key=?",
                        (action_key,),
                    ).fetchone()
                    is not None
                ):
                    raise ValueError("post-response action identity collision")
                action_keys.add(action_key)

            conn.execute(
                """INSERT INTO delivery_obligations
                   (obligation_id, session_key, platform, chat_id, thread_id,
                    content, state, attempts, created_at, updated_at,
                    owner_pid, owner_started_at, adapter_profile, routing_metadata)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?, ?, ?)""",
                (
                    obligation_id,
                    session_identifier,
                    platform,
                    str(chat_id),
                    str(thread_id) if thread_id is not None else None,
                    content,
                    now,
                    now,
                    owner_pid,
                    owner_started_at,
                    adapter_profile,
                    json.dumps(routing_metadata, sort_keys=True) if routing_metadata else None,
                ),
            )
            for ordinal, action_key, action_kind, payload_json in action_rows:
                conn.execute(
                    """INSERT INTO gateway_post_response_actions
                       (obligation_id, ordinal, action_key, action_kind,
                        session_key_hash, session_lineage_hash, session_identifier_payload,
                        session_lineage_payload, payload_json, state, attempts,
                        created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)""",
                    (
                        obligation_id,
                        ordinal,
                        action_key,
                        action_kind,
                        session_key_hash,
                        lineage_hash,
                        session_identifier,
                        lineage,
                        payload_json,
                        now,
                        now,
                    ),
                )
            return FinalDeliveryBarrier(
                obligation_id=str(obligation_id),
                action_keys=tuple(row[1] for row in action_rows),
            )

        # One callback means exactly one BEGIN IMMEDIATE/commit pair.
        return self._post_response_write(
            _do,
            operation="create_final_delivery_and_barrier",
            items=len(action_rows) + 1,
        )

    def has_post_response_barrier(
        self, session_key: str, session_lineage: Optional[str] = None
    ) -> bool:
        lineage = str(session_lineage if session_lineage is not None else session_key)
        session_key_hash = SessionPostResponseMixin._post_response_hash(str(session_key))
        lineage_hash = SessionPostResponseMixin._post_response_hash(lineage)
        with self._post_response_read() as conn:
            row = conn.execute(
                """SELECT 1 FROM gateway_post_response_actions
                   WHERE (session_key_hash = ? OR session_lineage_hash = ?)
                     AND state != 'done' LIMIT 1""",
                (session_key_hash, lineage_hash),
            ).fetchone()
        return row is not None

    def stranded_telegram_obligation_id(self, session_key: str, session_lineage: str) -> Optional[str]:
        """Return one exact blocked receipt for operator correlation, without changing it."""
        with self._post_response_read() as conn:
            row = conn.execute(
                """SELECT d.obligation_id FROM gateway_post_response_actions AS a
                   JOIN delivery_obligations AS d ON d.obligation_id=a.obligation_id
                   WHERE (a.session_key_hash=? OR a.session_lineage_hash=?)
                     AND a.action_kind='finalize_turn' AND a.state='pending'
                     AND d.platform='telegram' AND d.state='abandoned'
                     AND d.last_error IN ('send_path_degraded', 'operator_retry_outcome_uncertain',
                                          'recovery_send_cancelled')
                   ORDER BY d.created_at, d.obligation_id LIMIT 1""",
                (SessionPostResponseMixin._post_response_hash(session_key), SessionPostResponseMixin._post_response_hash(session_lineage)),
            ).fetchone()
        return str(row[0]) if row is not None else None

    def mark_final_delivery_attempting(self, obligation_id: str) -> bool:
        """Prove the exact precommitted obligation crossed the send boundary."""

        def _do(conn):
            cursor = conn.execute(
                """UPDATE delivery_obligations SET state='attempting', updated_at=?,
                   attempts=attempts+1, last_error=NULL WHERE obligation_id=?
                   AND state='pending'""",
                (time.time(), str(obligation_id)),
            )
            return cursor.rowcount == 1

        return bool(
            self._post_response_write(_do, operation="mark_final_delivery_attempting")
        )

    def post_response_finalization_ready(self, session_key: str, session_lineage: str) -> bool:
        """Whether every unfinished barrier has a terminal delivery outcome."""
        with self._post_response_read() as conn:
            row = conn.execute(
                """SELECT 1 FROM gateway_post_response_actions AS a
                   JOIN delivery_obligations AS d ON d.obligation_id=a.obligation_id
                   WHERE (a.session_key_hash=? OR a.session_lineage_hash=?)
                     AND a.state != 'done' AND NOT """ + _FINALIZABLE_DELIVERY + " LIMIT 1",
                (SessionPostResponseMixin._post_response_hash(session_key),
                 SessionPostResponseMixin._post_response_hash(session_lineage)),
            ).fetchone()
        return row is None

    def settle_final_delivery(
        self, obligation_id: str, *, delivered: bool, error: str = "",
        operational_error: Optional[str] = None, expected_attempts: Optional[int] = None,
    ) -> bool:
        """Record final platform delivery outcome on this SessionDB receipt."""
        token = "sha256:" + hashlib.sha256(str(error or "").encode("utf-8", "replace")).hexdigest()
        if operational_error in {"send_path_degraded", "chat not found", "bot blocked"}:
            token = operational_error
        elif operational_error is not None and operational_error.startswith("flood_control:"):
            try:
                delay = float(operational_error.split(":", 1)[1])
            except (ValueError, TypeError):
                delay = math.nan
            if math.isfinite(delay) and 0 < delay <= 900:
                token = f"flood_control:{delay:g}"
        terminal_state = "abandoned" if token in {"chat not found", "bot blocked"} else "failed"
        owner_pid, owner_started_at = self._post_response_owner_stamp()

        def _do(conn):
            guard = "" if expected_attempts is None else " AND attempts=?"
            params = (
                "delivered" if delivered else terminal_state, time.time(),
                None if delivered else token, str(obligation_id), owner_pid, owner_started_at,
            )
            if expected_attempts is not None:
                params += (expected_attempts,)
            cursor = conn.execute(
                """UPDATE delivery_obligations SET state=?, updated_at=?, last_error=?
                   WHERE obligation_id=? AND state='attempting'
                     AND owner_pid IS ? AND owner_started_at IS ?""" + guard,
                params,
            )
            return cursor.rowcount == 1

        return bool(self._post_response_write(_do, operation="settle_final_delivery"))

    def is_final_delivery_delivered(self, obligation_id: str) -> bool:
        """Return whether a final-delivery receipt is confirmed delivered.

        ``failed`` is deliberately not final for post-response finalization:
        the delivery ledger retries it on startup, while the active-turn
        barrier prevents a later turn from overtaking the owed response.
        ``abandoned`` likewise remains fail-closed; the ledger retains that
        receipt while its barrier exists so the retained active token has a
        durable, inspectable explanation.
        """
        with self._post_response_read() as conn:
            row = conn.execute(
                "SELECT state FROM delivery_obligations WHERE obligation_id=?",
                (str(obligation_id),),
            ).fetchone()
        return row is not None and row["state"] == "delivered"

    def is_final_delivery_finalizable(self, obligation_id: str) -> bool:
        """Delivered, or explicitly refused by a permanently unavailable target."""
        with self._post_response_read() as conn:
            return conn.execute(
                "SELECT 1 FROM delivery_obligations AS d WHERE obligation_id=? AND "
                + _FINALIZABLE_DELIVERY, (str(obligation_id),),
            ).fetchone() is not None

    def _scan_ready_actions(
        self, conn: sqlite3.Connection, now: float, limit: int, label: str,
        accept: Callable[[sqlite3.Row], bool],
    ) -> None:
        """Offer due, reclaimable actions to ``accept`` in scan order until it has taken ``limit``.

        Pages past live running owners, so reclaim candidates never consume the bounded scan before
        due fresh or retry work; ``accept`` answers whether it took the row.
        """
        scanned, taken, cursor = 0, 0, None
        while scanned < self._POST_RESPONSE_SCAN_CAP and taken < limit:
            page_size = min(self._POST_RESPONSE_SCAN_PAGE_SIZE, self._POST_RESPONSE_SCAN_CAP - scanned)
            rows = _post_response_candidate_page(conn, now, cursor, page_size)
            if not rows:
                break
            scanned += len(rows)
            for row in rows:
                cursor = (
                    0 if row["state"] in {"pending", "failed"} else 1,
                    str(row["obligation_id"]),
                    int(row["ordinal"]),
                )
                if row["state"] == "running" and self._post_response_owner_alive(
                    row["owner_pid"], row["owner_started_at"]
                ):
                    continue
                if accept(row):
                    taken += 1
                    if taken >= limit:
                        break
            if len(rows) < page_size:
                break
        if scanned >= self._POST_RESPONSE_SCAN_CAP and taken < limit:
            logger.warning(
                "post-response %s scan saturated bounded cap (%d)", label, self._POST_RESPONSE_SCAN_CAP
            )

    def _list_ready_post_response_actions(
        self, *, limit: int, now: float, label: str
    ) -> list[PostResponseAction]:
        ready: list[PostResponseAction] = []

        def _offer(row: sqlite3.Row) -> bool:
            ready.append(self._post_response_action_from_row(row))
            return True

        with self._post_response_read() as conn:
            self._scan_ready_actions(conn, now, limit, label, _offer)
        return ready

    def list_ready_post_response_actions(
        self, *, limit: int = 20, now: Optional[float] = None
    ) -> list[PostResponseAction]:
        """Return a bounded, non-mutating view of actions eligible to claim."""
        now = time.time() if now is None else float(now)
        limit = max(0, min(int(limit), 100))
        if not limit:
            return []
        return self._list_ready_post_response_actions(limit=limit, now=now, label="ready")

    def claim_ready_post_response_actions(
        self,
        *,
        limit: int = 20,
        now: Optional[float] = None,
        max_attempts: int = _POST_RESPONSE_MAX_ATTEMPTS,
    ) -> list[PostResponseAction]:
        """Claim due ordered actions, reclaiming only dead/stale owners."""
        now = time.time() if now is None else float(now)
        limit = max(0, min(int(limit), 100))
        if not limit:
            return []
        max_attempts = max(1, int(max_attempts))
        # The worker polls every registered store once a second. A read-only peek keeps an idle
        # pass off the writer: BEGIN IMMEDIATE there counted as a write (periodic WAL checkpoints)
        # and contended with the store's live turn writes. The claim's own CAS settles any race
        # with a claimant that took the row between the peek and the write.
        if not self._list_ready_post_response_actions(limit=1, now=now, label="claim"):
            return []
        owner_pid, owner_started_at = self._post_response_owner_stamp()

        def _do(conn):
            claimed: list[PostResponseAction] = []

            def _claim(row: sqlite3.Row) -> bool:
                state, prior_pid, prior_started_at = str(row["state"]), row["owner_pid"], row["owner_started_at"]
                if int(row["attempts"]) >= max_attempts:
                    conn.execute(
                        """UPDATE gateway_post_response_actions
                           SET state='blocked', owner_pid=NULL, owner_started_at=NULL,
                               next_retry_at=NULL, updated_at=?
                           WHERE action_key=? AND state=? AND owner_pid IS ?
                             AND owner_started_at IS ?""",
                        (now, row["action_key"], state, prior_pid, prior_started_at),
                    )
                    return False
                update = conn.execute(
                    """UPDATE gateway_post_response_actions
                       SET state='running', owner_pid=?, owner_started_at=?,
                           attempts=attempts+1, next_retry_at=NULL, last_error=NULL,
                           updated_at=?
                       WHERE action_key=? AND state=? AND owner_pid IS ?
                         AND owner_started_at IS ?""",
                    (owner_pid, owner_started_at, now, row["action_key"], state, prior_pid, prior_started_at),
                )
                if not update.rowcount:
                    return False
                fresh = conn.execute(
                    "SELECT * FROM gateway_post_response_actions WHERE action_key=?",
                    (row["action_key"],),
                ).fetchone()
                claimed.append(self._post_response_action_from_row(fresh))
                return True

            self._scan_ready_actions(conn, now, limit, "claim", _claim)
            return claimed

        return self._post_response_write(
            _do, operation="claim_ready_post_response_actions", items=limit
        )

    def _claimed_action_guard(
        self, claimed_attempt: int, owner_pid: Optional[int], owner_started_at: Optional[int],
        now: Optional[float],
    ) -> tuple[int, int, Optional[int], float]:
        """The running claim a terminal transition may settle: this process's stamp unless named."""
        if owner_pid is None:
            owner_pid, owner_started_at = self._post_response_owner_stamp()
        return int(claimed_attempt), owner_pid, owner_started_at, time.time() if now is None else float(now)

    def complete_post_response_action(
        self,
        action_key: str,
        *,
        claimed_attempt: int,
        owner_pid: Optional[int] = None,
        owner_started_at: Optional[int] = None,
        now: Optional[float] = None,
    ) -> bool:
        claimed_attempt, owner_pid, owner_started_at, now = self._claimed_action_guard(
            claimed_attempt, owner_pid, owner_started_at, now)

        def _do(conn):
            cursor = conn.execute(
                _CLAIMED_ACTION,
                ("done", None, None, now, action_key, owner_pid, owner_started_at, claimed_attempt),
            )
            return cursor.rowcount == 1

        return bool(self._post_response_write(_do, operation="complete_post_response_action"))

    def fail_post_response_action(
        self,
        action_key: str,
        *,
        claimed_attempt: int,
        owner_pid: Optional[int] = None,
        owner_started_at: Optional[int] = None,
        error: Any = "",
        now: Optional[float] = None,
        max_attempts: int = _POST_RESPONSE_MAX_ATTEMPTS,
    ) -> bool:
        claimed_attempt, owner_pid, owner_started_at, now = self._claimed_action_guard(
            claimed_attempt, owner_pid, owner_started_at, now)
        max_attempts = max(1, int(max_attempts))

        def _do(conn):
            row = conn.execute(
                """SELECT attempts FROM gateway_post_response_actions
                   WHERE action_key=? AND state='running' AND owner_pid IS ?
                     AND owner_started_at IS ? AND attempts=?""",
                (action_key, owner_pid, owner_started_at, claimed_attempt),
            ).fetchone()
            if row is None:
                return False
            attempts = int(row["attempts"])
            terminal = attempts >= max_attempts
            next_retry_at = None
            if not terminal:
                # Legacy/corrupt rows can carry arbitrarily large attempt counts.
                # Clamp before exponentiation: waiting past the capped retry delay
                # has no meaning, and overflowing here would strand the owned row
                # in ``running``.
                retry_exponent = min(max(0, attempts - 1), 60)
                delay = min(
                    self._POST_RESPONSE_RETRY_MAX_SECONDS,
                    self._POST_RESPONSE_RETRY_BASE_SECONDS * (2**retry_exponent),
                )
                next_retry_at = now + delay
            cursor = conn.execute(
                _CLAIMED_ACTION,
                (
                    "blocked" if terminal else "failed",
                    next_retry_at,
                    self._post_response_error_token(error),
                    now,
                    action_key,
                    owner_pid,
                    owner_started_at,
                    claimed_attempt,
                ),
            )
            return cursor.rowcount == 1

        return bool(self._post_response_write(_do, operation="fail_post_response_action"))

    def get_post_response_barrier_diagnostics(
        self, obligation_id: str
    ) -> list[dict[str, Any]]:
        """Return operational status without session identifiers or payloads."""
        with self._post_response_read() as conn:
            rows = conn.execute(
                """SELECT obligation_id, ordinal, action_kind, state, attempts, last_error
                   FROM gateway_post_response_actions
                   WHERE obligation_id=? ORDER BY ordinal""",
                (str(obligation_id),),
            ).fetchall()
        return [dict(row) for row in rows]


def _post_response_candidate_page(
    conn: sqlite3.Connection,
    now: float,
    cursor: Optional[tuple[int, str, int]],
    page_size: int,
) -> list[sqlite3.Row]:
    """One bounded page of claimable actions, shared by readiness and claim.

    Earlier unfinished actions block their successors. Finalization requires
    delivery or definitive target abandonment. Due work precedes reclaim candidates.
    """
    cursor_sql = ""
    params: list[Any] = [now]
    if cursor is not None:
        priority, obligation_id, ordinal = cursor
        cursor_sql = """
             AND (CASE WHEN a.state IN ('pending', 'failed') THEN 0 ELSE 1 END > ?
                  OR (CASE WHEN a.state IN ('pending', 'failed') THEN 0 ELSE 1 END = ?
                      AND (a.obligation_id > ?
                           OR (a.obligation_id = ? AND a.ordinal > ?))))"""
        params.extend(
            (priority, priority, obligation_id, obligation_id, ordinal)
        )
    params.append(page_size)
    return conn.execute(
        """SELECT a.* FROM gateway_post_response_actions AS a
           WHERE NOT EXISTS (
               SELECT 1 FROM gateway_post_response_actions AS earlier
               WHERE earlier.obligation_id = a.obligation_id
                 AND earlier.ordinal < a.ordinal AND earlier.state != 'done'
           )
             -- Delivery must finish, or a definitive dead target must be
             -- abandoned, before finalization releases the admission barrier.
             -- Failed/attempting/pending receipts remain eligible for
             -- ledger recovery, while earlier non-final actions can
             -- still drain in ordinal order.
             AND (a.action_kind != 'finalize_turn' OR EXISTS (
                  SELECT 1 FROM delivery_obligations AS d
                  WHERE d.obligation_id=a.obligation_id
                    AND """ + _FINALIZABLE_DELIVERY + """
             ))
             AND (a.state = 'running'
                  OR (a.state IN ('pending', 'failed')
                      AND (a.next_retry_at IS NULL OR a.next_retry_at <= ?)))
           -- Keep live running reclaim candidates from consuming the
           -- scan before due fresh/retry work. The NOT EXISTS predicate
           -- above continues to enforce ordinal barriers.
           """
        + cursor_sql
        + """
           ORDER BY CASE WHEN a.state IN ('pending', 'failed') THEN 0 ELSE 1 END,
                    a.obligation_id, a.ordinal
           LIMIT ?""",
        params,
    ).fetchall()


def _heal_gateway_post_response_action_state(cursor: sqlite3.Cursor) -> None:
    """Bring an older action table to the declared shape (``blocked`` state, ``session_lineage_payload``).

    This shape repair is unconditional: an interrupted rollout may have
    an old table despite an already-current schema_version value. The rebuilt
    table and its indexes are the declared DDL, so a healed store and a fresh
    one share one definition.
    """
    row = cursor.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' "
        "AND name='gateway_post_response_actions'"
    ).fetchone()
    if row is None:
        return
    table_sql = (row["sql"] if isinstance(row, sqlite3.Row) else row[0]) or ""
    has_lineage_payload = any(
        column[1] == "session_lineage_payload"
        for column in cursor.execute("PRAGMA table_info(gateway_post_response_actions)")
    )
    if "'blocked'" in table_sql and has_lineage_payload:
        return
    lineage_payload = "session_lineage_payload" if has_lineage_payload else "''"
    if cursor.execute(
        """SELECT 1 FROM gateway_post_response_actions AS a
           LEFT JOIN delivery_obligations AS d ON d.obligation_id=a.obligation_id
           WHERE d.obligation_id IS NULL LIMIT 1"""
    ).fetchone() is not None:
        raise sqlite3.IntegrityError(
            "cannot migrate post-response actions with orphan obligations"
        )
    conn = cursor.connection
    # PRAGMA foreign_keys is a no-op inside a transaction. Refuse to
    # perform a table rebuild in that case rather than pretend its FK-off
    # window exists, because a failed mid-rebuild must roll back to the
    # original table rather than leave a renamed-table artifact.
    if conn.in_transaction:
        raise sqlite3.OperationalError(
            "cannot migrate post-response actions inside an active transaction"
        )
    foreign_keys_were_enabled = bool(
        cursor.execute("PRAGMA foreign_keys").fetchone()[0]
    )
    cursor.execute("PRAGMA foreign_keys=OFF")
    if cursor.execute("PRAGMA foreign_keys").fetchone()[0] != 0:
        raise sqlite3.OperationalError(
            "could not disable foreign-key enforcement for post-response migration"
        )
    try:
        cursor.execute("BEGIN IMMEDIATE")
        cursor.execute(
            "ALTER TABLE gateway_post_response_actions "
            "RENAME TO gateway_post_response_actions_legacy"
        )
        cursor.execute(_GATEWAY_POST_RESPONSE_ACTIONS_DDL)
        cursor.execute(
            f"""INSERT INTO gateway_post_response_actions (
                   obligation_id, ordinal, action_key, action_kind,
                   session_key_hash, session_lineage_hash,
                   session_identifier_payload, session_lineage_payload,
                   payload_json, state, owner_pid, owner_started_at,
                   attempts, created_at, updated_at, next_retry_at, last_error
               )
               SELECT obligation_id, ordinal, action_key, action_kind,
                      session_key_hash, session_lineage_hash,
                      session_identifier_payload,
                      {lineage_payload}, payload_json, state,
                      owner_pid, owner_started_at, attempts, created_at,
                      updated_at, next_retry_at, last_error
               FROM gateway_post_response_actions_legacy"""
        )
        cursor.execute("DROP TABLE gateway_post_response_actions_legacy")
        # The renamed table kept the declared index names on it: they can only
        # be created for the rebuilt table once it is gone.
        for statement in _GATEWAY_POST_RESPONSE_INDEXES:
            cursor.execute(statement)
        # Check the rebuilt child before making the table replacement
        # durable.  An unscoped check here would turn unrelated historical
        # corruption into an irreversible migration failure.
        if cursor.execute(
            "PRAGMA foreign_key_check(gateway_post_response_actions)"
        ).fetchone() is not None:
            raise sqlite3.IntegrityError(
                "post-response action migration left foreign-key violations"
            )
        cursor.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            cursor.execute("ROLLBACK")
        raise
    finally:
        if conn.in_transaction:
            cursor.execute("ROLLBACK")
        cursor.execute(
            "PRAGMA foreign_keys=" + ("ON" if foreign_keys_were_enabled else "OFF")
        )
    if foreign_keys_were_enabled and cursor.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise sqlite3.OperationalError(
            "could not restore foreign-key enforcement after post-response migration"
        )


_GATEWAY_POST_RESPONSE_ACTIONS_DDL = """CREATE TABLE IF NOT EXISTS gateway_post_response_actions (
    obligation_id TEXT NOT NULL REFERENCES delivery_obligations(obligation_id)
        ON DELETE CASCADE,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    action_key TEXT NOT NULL UNIQUE,
    action_kind TEXT NOT NULL CHECK (length(action_kind) > 0),
    session_key_hash TEXT NOT NULL,
    session_lineage_hash TEXT NOT NULL,
    session_identifier_payload TEXT NOT NULL,
    -- Private operational value used solely to redact failures. The default
    -- lets declarative reconciliation add it to pre-phase-1 action rows.
    session_lineage_payload TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'done', 'failed', 'blocked')),
    owner_pid INTEGER,
    owner_started_at INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    next_retry_at REAL,
    last_error TEXT,
    PRIMARY KEY (obligation_id, ordinal)
)"""

_GATEWAY_POST_RESPONSE_INDEXES = (
    """CREATE INDEX IF NOT EXISTS idx_gateway_post_response_actions_ready
    ON gateway_post_response_actions(state, next_retry_at, obligation_id, ordinal)""",
    """CREATE INDEX IF NOT EXISTS idx_gateway_post_response_actions_barrier
    ON gateway_post_response_actions(session_lineage_hash, state)""",
    """CREATE INDEX IF NOT EXISTS idx_gateway_post_response_actions_session_barrier
    ON gateway_post_response_actions(session_key_hash, state)""",
    """CREATE INDEX IF NOT EXISTS idx_gateway_post_response_actions_owner
    ON gateway_post_response_actions(state, owner_pid, owner_started_at)""",
)


def _create_gateway_post_response_tables(conn: sqlite3.Connection) -> None:
    """The declared action table and its indexes, one statement each (``delivery_obligations`` must exist).

    Shared by the writable open and the recovery destination; a caller may hold a transaction, which
    ``executescript`` would commit.
    """
    conn.execute(_GATEWAY_POST_RESPONSE_ACTIONS_DDL)
    for statement in _GATEWAY_POST_RESPONSE_INDEXES:
        conn.execute(statement)


def ensure_gateway_post_response_schema(cursor: sqlite3.Cursor) -> None:
    """Bring a store's post-response barrier tables to the current shape on its writer.

    Runs outside any transaction, once per writable open, as the base schema once did on every store.
    ``delivery_obligations`` is the delivery ledger's own lazily created table and the action rows
    reference it, so its step runs first.
    """
    from persistence.sqlite.gateway._delivery_ledger import _ensure_obligations_table

    conn = cursor.connection
    _ensure_obligations_table(conn)
    _create_gateway_post_response_tables(conn)
    _heal_gateway_post_response_action_state(cursor)
