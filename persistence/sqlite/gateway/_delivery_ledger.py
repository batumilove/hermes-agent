"""The delivery-obligation verbs of the SQLite ``CoordinationRepository``: the ``delivery_obligations`` rows of the
bound profile's ``state.db``, each verb one transaction on the store's writer.

The ledger creates its own table: before a verb's transaction, the table step runs on the store's writer outside any
transaction, once per writer connection. The sweeps take the owner probe as data and claim each row guarded on its
previous owner stamp."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any, Callable, Optional, TypeVar

from persistence.authority.coordination import (
    OBLIGATION_FLOOD_MARKER, OBLIGATION_MAX_ATTEMPTS, OBLIGATION_MAX_ROWS, OBLIGATION_RECONNECTED_MARKER,
    OBLIGATION_RETENTION_SECONDS, OBLIGATION_STALE_AFTER_SECONDS, ClaimedObligation, FailedObligationRow, OwnerStamp,
    RecordedOwner, RetryCandidate, RetryDue, flood_not_before, is_crash_left_duplicate, is_flood_error,
    is_peer_wait,
)
from sqlite_support import add_column_if_missing

from .._backend import translated

__all__ = ["LEDGER_PATIENCE_S", "DeliveryObligationVerbs"]

T = TypeVar("T")

# The lock wait, in seconds, of every write and read on the obligations table.
LEDGER_PATIENCE_S = 10.0


# Creates the obligations table and adds ``adapter_profile`` to a table that predates it.
def _ensure_obligations_table(conn) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS delivery_obligations (
            obligation_id TEXT PRIMARY KEY,
            session_key TEXT NOT NULL,
            platform TEXT NOT NULL,
            chat_id TEXT NOT NULL,
            thread_id TEXT,
            content TEXT NOT NULL,
            state TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            owner_pid INTEGER,
            owner_started_at INTEGER,
            last_error TEXT,
            adapter_profile TEXT,
            routing_metadata TEXT
        )"""
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(delivery_obligations)")}
    if "adapter_profile" not in columns:
        add_column_if_missing(conn, "delivery_obligations", "adapter_profile", "adapter_profile TEXT")
    if "turn_token" not in columns:
        # The active-turn token of the turn whose final reply this row owes; NULL for any other row.
        add_column_if_missing(conn, "delivery_obligations", "turn_token", "turn_token TEXT")
    if "routing_metadata" not in columns:
        add_column_if_missing(conn, "delivery_obligations", "routing_metadata", "routing_metadata TEXT")


# Drops settled rows past retention, then the oldest rows over the row cap, settled ones first.
def _prune_unlocked(conn, now: float) -> None:
    """Retention DELETEs on the caller's open connection; must run inside the caller's transaction."""
    guard = ""
    if _has_response_actions(conn):
        guard = (" AND NOT EXISTS (SELECT 1 FROM gateway_post_response_actions AS a "
                 "WHERE a.obligation_id=delivery_obligations.obligation_id AND a.state!='done')")
    conn.execute(
        """DELETE FROM delivery_obligations
           WHERE state IN ('delivered', 'abandoned') AND updated_at < ?""" + guard,
        (now - OBLIGATION_RETENTION_SECONDS,))
    total = conn.execute("SELECT COUNT(*) FROM delivery_obligations").fetchone()[0]
    if total > OBLIGATION_MAX_ROWS:
        conn.execute(
            """DELETE FROM delivery_obligations WHERE obligation_id IN (
                 SELECT obligation_id FROM delivery_obligations WHERE 1=1""" + guard + """
                 ORDER BY CASE state
                            WHEN 'delivered' THEN 0
                            WHEN 'abandoned' THEN 1
                            ELSE 2
                          END, updated_at ASC
                 LIMIT ?)""", (total - OBLIGATION_MAX_ROWS,))


def _has_response_actions(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='gateway_post_response_actions'").fetchone() is not None


def _initial_attempts_counted(conn) -> set[str]:
    if not _has_response_actions(conn):
        return set()
    return {row[0] for row in conn.execute("SELECT DISTINCT obligation_id FROM gateway_post_response_actions")}


def _recovery_claim(row: ClaimedObligation, metadata, state, owner_pid, owner_started_at,
                    last_error, updated_at, include_context: bool) -> ClaimedObligation:
    if not include_context:
        return row
    return replace(row, routing_metadata=json.loads(metadata or "{}"), prior_state=state,
                   prior_owner=RecordedOwner(pid=owner_pid, started_at=owner_started_at),
                   prior_last_error=last_error, prior_updated_at=updated_at)


def _claimed_row(oid, session_key, platform, chat_id, thread_id, content, attempts, profile, *,
                 needs_marker: bool, runtime: bool = False, flood: bool = False,
                 last_error: Optional[str] = None) -> ClaimedObligation:
    """A claimed row for redelivery. A marked row names its own cause: ``flood`` gets the flood marker at boot or at
    runtime, a ``runtime`` reconnect replay the reconnect marker, and a boot-recovered crash the caller's restart
    marker default (``marker`` None). ``last_error`` is the row's pre-claim error."""
    marker = OBLIGATION_FLOOD_MARKER if flood else (OBLIGATION_RECONNECTED_MARKER if runtime else None)
    return ClaimedObligation(
        obligation_id=oid, session_key=session_key, platform=platform, chat_id=chat_id, thread_id=thread_id,
        content=content, needs_marker=needs_marker, marker=marker if needs_marker and marker else None,
        profile=profile, runtime_recovery=runtime, last_error=last_error or None, attempts=attempts + 1)


def _expected_profile(profile: Optional[str]) -> str:
    return "default" if not profile or profile == "default" else str(profile)


# Starting a fresh send spends an attempt. Settling or restoring its state does not.
_START_ATTEMPT = ("UPDATE delivery_obligations SET state='attempting', attempts=attempts+1, "
                  "updated_at=?, last_error=NULL WHERE obligation_id=? AND state=?")


def _set_obligation_state(conn: sqlite3.Connection, obligation_id: str, state: str, last_error: Optional[str], *,
                          owner: Optional[OwnerStamp] = None,
                          expected_attempts: Optional[int] = None) -> bool:
    sql = "UPDATE delivery_obligations SET state=?, updated_at=?, last_error=? WHERE obligation_id=?"
    params = [state, time.time(), last_error, obligation_id]
    if owner is not None:
        sql += " AND state IN ('pending', 'attempting', 'failed')" if state == "attempting" else " AND state='attempting'"
        sql += " AND owner_pid IS ? AND owner_started_at IS ?"
        params += [owner.pid, owner.started_at]
    if expected_attempts is not None:
        sql += " AND attempts=?"
        params.append(expected_attempts)
    return conn.execute(sql, params).rowcount == 1


class DeliveryObligationVerbs:
    """The obligation verbs; the host class provides ``_ledger_write``, ``_ledger_read``, ``_ledger_probe_read`` and ``_ledger_setup``."""

    _ledger_write: Callable[..., Any]
    _ledger_read: Callable[..., Any]
    _ledger_probe_read: Callable[..., Any]
    _ledger_setup: Callable[..., Any]

    def _obligation_write(self, fn: Callable[[sqlite3.Connection], T], *, patience_s: Optional[float] = None) -> T:
        """``fn(conn)`` through ``_ledger_write``, after the table step."""
        if patience_s is None:
            self._ledger_setup(_ensure_obligations_table)
            return self._ledger_write(fn)
        deadline = time.monotonic() + max(0.0, patience_s)
        self._ledger_setup(_ensure_obligations_table, patience_s=max(0.0, deadline - time.monotonic()))
        return self._ledger_write(fn, patience_s=max(0.0, deadline - time.monotonic()))

    def _obligation_read(self, read: Callable[[sqlite3.Connection], T]) -> T:
        """``read(conn)`` through ``_ledger_read``, after the table step."""
        self._ledger_setup(_ensure_obligations_table)
        return self._ledger_read(read)

    # Records a pending obligation owned by ``owner``, replacing a row with the same id, then prunes.
    def record_delivery_obligation(self, *, obligation_id: str, session_key: str, platform: str, chat_id: str,
                                   thread_id: Optional[str], content: str, adapter_profile: Optional[str] = None,
                                   owner: OwnerStamp, routing_metadata: Optional[Mapping[str, Any]] = None,
                                   patience_s: Optional[float] = None) -> None:
        now, (pid, started) = time.time(), (owner.pid, owner.started_at)
        def _do(conn):
            conn.execute(
                """INSERT INTO delivery_obligations
                   (obligation_id, session_key, platform, chat_id, thread_id,
                    content, state, attempts, created_at, updated_at,
                    owner_pid, owner_started_at, adapter_profile, routing_metadata)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(obligation_id) DO UPDATE SET
                     session_key=excluded.session_key, platform=excluded.platform,
                     chat_id=excluded.chat_id, thread_id=excluded.thread_id,
                     content=excluded.content, state='pending', attempts=0,
                     created_at=excluded.created_at, updated_at=excluded.updated_at,
                     owner_pid=excluded.owner_pid, owner_started_at=excluded.owner_started_at,
                     adapter_profile=excluded.adapter_profile, last_error=NULL,
                     routing_metadata=excluded.routing_metadata""",
                (obligation_id, session_key, platform, str(chat_id), str(thread_id) if thread_id else None,
                 content, now, now, pid, started, str(adapter_profile).strip() if adapter_profile else "default",
                 json.dumps(routing_metadata or {})))
            _prune_unlocked(conn, now)
        with translated():
            self._obligation_write(_do, patience_s=patience_s)

    def record_crash_left_reply(self, *, obligation_id: str, session_key: str, platform: str, chat_id: str,
                                thread_id: Optional[str], content: str, since: float,
                                adapter_profile: Optional[str] = None, turn_token: Optional[str] = None) -> None:
        """Adopt a reply a killed process persisted but never ledgered: unowned and ``attempting``, a no-op when the
        same reply was ledgered since ``since``: by turn token, or by content with or without the runtime footer. The
        look-up and the insert share one writer transaction, so two boots cannot both adopt it."""
        now = time.time()
        def _do(conn):
            ledgered = conn.execute(
                "SELECT content, turn_token FROM delivery_obligations WHERE session_key = ? AND created_at >= ?",
                (session_key, since)).fetchall()
            if any(is_crash_left_duplicate(row_content, row_token, content, turn_token) for row_content, row_token in ledgered):
                return
            conn.execute(
                """INSERT OR IGNORE INTO delivery_obligations
                   (obligation_id, session_key, platform, chat_id, thread_id,
                    content, state, attempts, created_at, updated_at,
                    owner_pid, owner_started_at, adapter_profile)
                   SELECT ?, ?, ?, ?, ?, ?, 'attempting', 0, ?, ?, NULL, NULL, ?""",
                (obligation_id, session_key, platform, str(chat_id), str(thread_id) if thread_id else None,
                 content, now, now, str(adapter_profile).strip() if adapter_profile else "default"))
        with translated():
            self._obligation_write(_do)

    # Sets one row's state and error whatever its owner; the error keeps its first 500 characters.
    def _update_state(self, obligation_id: str, state: str, error: str = "") -> None:
        self.transition_delivery_obligation(obligation_id=obligation_id, state=state, error=error)

    def transition_delivery_obligation(self, *, obligation_id: str, state: str, error: str = "",
                                      owner: Optional[OwnerStamp] = None, expected_attempts: Optional[int] = None,
                                      patience_s: Optional[float] = None) -> bool:
        """Checkpoint or settle one claimed generation without advancing a stale producer's receipt."""
        if state not in {"pending", "attempting", "delivered", "failed", "abandoned"}:
            raise ValueError("invalid delivery state")
        if expected_attempts is not None and owner is None:
            raise ValueError("expected_attempts requires an owner stamp")
        def _do(conn):
            return _set_obligation_state(
                conn, obligation_id, state, error[:500] if error else None,
                owner=owner if expected_attempts is not None else None, expected_attempts=expected_attempts)
        with translated():
            return self._obligation_write(_do, patience_s=patience_s)

    def release_recoverable_obligation_claims(self, claims: Sequence[Mapping[str, Any]], *, owner: OwnerStamp,
                                              patience_s: Optional[float] = None) -> int:
        """Restore exact, unconsumed startup/runtime claims; stale cancellation cannot rewind settlement."""
        if not claims:
            return 0
        def _do(conn):
            released = 0
            for row in claims:
                released += conn.execute(
                    """UPDATE delivery_obligations
                       SET state=?, owner_pid=?, owner_started_at=?, attempts=attempts-?,
                           updated_at=?, last_error=?
                       WHERE obligation_id=? AND owner_pid IS ? AND owner_started_at IS ? AND attempts=?
                         AND state IN ('pending', 'attempting', 'failed')""",
                    (row.get("_prior_state", "pending"), row.get("_prior_owner_pid"),
                     row.get("_prior_owner_started_at"), 0 if row.get("adopted") else 1,
                     row.get("_prior_updated_at", time.time()), row.get("_prior_last_error", row.get("last_error")),
                     row["obligation_id"], owner.pid, owner.started_at, row["attempts"])).rowcount
            return released
        with translated():
            return self._obligation_write(_do, patience_s=patience_s)

    def prune_delivery_obligations(self, *, now: Optional[float] = None,
                                   patience_s: Optional[float] = None) -> None:
        stamp = time.time() if now is None else now
        with translated():
            self._obligation_write(lambda conn: _prune_unlocked(conn, stamp), patience_s=patience_s)

    def list_delivery_obligations(self, *, limit: int = 20) -> tuple[Mapping[str, Any], ...]:
        def _read(conn):
            cursor = conn.execute("SELECT * FROM delivery_obligations ORDER BY updated_at DESC LIMIT ?", (limit,))
            names = [column[0] for column in cursor.description]
            return tuple(dict(zip(names, row)) for row in cursor.fetchall())
        with translated():
            return self._obligation_read(_read)

    def mark_obligation_attempting(self, *, obligation_id: str) -> None:
        self._update_state(obligation_id, "attempting")

    def mark_obligation_delivered(self, *, obligation_id: str) -> None:
        self._update_state(obligation_id, "delivered")

    def mark_obligation_failed(self, *, obligation_id: str, error: str = '') -> None:
        self._update_state(obligation_id, "failed", error=error)

    def mark_obligation_abandoned(self, *, obligation_id: str, error: str = '') -> None:
        self._update_state(obligation_id, "abandoned", error=error)

    def release_runtime_obligation_claim(self, *, obligation_id: str, error: str = '', owner: OwnerStamp) -> bool:
        """Return an unsent runtime claim to ``failed`` without spending an attempt, fail-closed to the exact
        process instance and ``attempting`` state."""
        pid, started = owner.pid, owner.started_at
        if started is None:
            return False
        def _do(conn):
            cursor = conn.execute(
                """UPDATE delivery_obligations
                   SET state='failed', attempts=CASE
                           WHEN attempts > 0 THEN attempts - 1 ELSE 0 END,
                       updated_at=?, last_error=?
                   WHERE obligation_id=? AND state='attempting'
                     AND owner_pid IS ? AND owner_started_at IS ?""",
                (time.time(), error[:500] if error else None, obligation_id, pid, started))
            return bool(cursor.rowcount)
        with translated():
            return self._obligation_write(_do)

    # The caller probes owner liveness and passes the dead owners as ``dead_owners``.
    def sweep_recoverable_obligations(self, *, now: Optional[float] = None,
                                      deliverable_platforms: Optional[frozenset[str]] = None,
                                      deliverable_targets: Optional[frozenset[tuple[str, str]]] = None,
                                      owner: OwnerStamp,
                                      dead_owners: frozenset[RecordedOwner],
                                      include_recovery_context: bool = False) -> tuple[ClaimedObligation, ...]:
        """Claim undelivered rows of dead owners: each claim re-stamps the owner, moves the row to ``attempting`` and
        spends an attempt, guarded on the previous owner stamp. Exhausted or stale rows become ``abandoned``; a
        flood row inside its wait is adopted without spending an attempt, and so is a row waiting for its peer to
        write, whether or not its platform is connected yet; other rows of a platform or target the caller cannot
        send on are left alone."""
        now, (pid, started) = now if now is not None else time.time(), (owner.pid, owner.started_at)
        def _do(conn):
            claimed: list[ClaimedObligation] = []
            rows = conn.execute(
                """SELECT obligation_id, session_key, platform, chat_id, thread_id,
                          content, state, attempts, created_at,
                          owner_pid, owner_started_at, adapter_profile, last_error, updated_at, routing_metadata
                   FROM delivery_obligations
                   WHERE state IN ('pending', 'attempting', 'failed')"""
            ).fetchall()
            for (oid, session_key, platform, chat_id, thread_id, content, state, attempts, created_at,
                 owner_pid, owner_started_at, adapter_profile, last_error, updated_at, routing_metadata) in rows:
                if RecordedOwner(pid=owner_pid, started_at=owner_started_at) not in dead_owners:
                    continue  # a live gateway still owns this row
                if attempts >= OBLIGATION_MAX_ATTEMPTS or (now - created_at) > OBLIGATION_STALE_AFTER_SECONDS:
                    conn.execute(
                        """UPDATE delivery_obligations
                           SET state='abandoned', updated_at=? WHERE obligation_id=?""", (now, oid))
                    continue
                peer_wait = state == "failed" and is_peer_wait(last_error)
                if not peer_wait and (
                        (deliverable_platforms is not None and platform not in deliverable_platforms)
                        or (deliverable_targets is not None
                            and (platform, adapter_profile) not in deliverable_targets)):
                    continue  # no adapter this boot: claiming would spend an attempt on a no-op
                flood_row = state == "failed" and is_flood_error(last_error)
                not_before = flood_not_before(updated_at, last_error) if flood_row else None
                if peer_wait or (not_before is not None and now < not_before):
                    # Still inside the platform's wait: adopt the dead owner's row without spending an attempt.
                    cursor = conn.execute(
                        """UPDATE delivery_obligations
                           SET owner_pid=?, owner_started_at=?,
                               adapter_profile=COALESCE(adapter_profile, 'default')
                           WHERE obligation_id=? AND (owner_pid IS ? OR owner_pid=?)""",
                        (pid, started, oid, owner_pid, owner_pid))
                    if cursor.rowcount:
                        claimed.append(_recovery_claim(ClaimedObligation(
                            obligation_id=oid, session_key=session_key, platform=platform, chat_id=chat_id,
                            thread_id=thread_id, content=content, profile=adapter_profile or "default",
                            attempts=attempts, adopted=True, not_before=not_before,
                            held_since=created_at if peer_wait else None),
                            routing_metadata, state, owner_pid, owner_started_at, last_error, updated_at,
                            include_recovery_context))
                    continue
                # Every claim starts a send, so the row leaves 'pending'/'failed' for 'attempting' in the same CAS; a
                # claimed flood row also drops its stale refusal.
                cursor = conn.execute(
                    """UPDATE delivery_obligations
                       SET owner_pid=?, owner_started_at=?, attempts=attempts+1, updated_at=?,
                           adapter_profile=COALESCE(adapter_profile, 'default'), state='attempting',
                           last_error=CASE WHEN ? THEN NULL ELSE last_error END
                       WHERE obligation_id=? AND (owner_pid IS ? OR owner_pid=?)""",
                    (pid, started, now, 1 if flood_row else 0, oid, owner_pid, owner_pid))
                if cursor.rowcount:
                    # A never-claimed pending row was never sent: redeliver plainly; anything else carries a marker.
                    claimed.append(_recovery_claim(_claimed_row(oid, session_key, platform, chat_id, thread_id, content, attempts,
                                                adapter_profile or "default",
                                                needs_marker=state != "pending" or attempts > 0, flood=flood_row,
                                                last_error=last_error),
                                                routing_metadata, state, owner_pid, owner_started_at, last_error, updated_at,
                                                include_recovery_context))
            return tuple(claimed)
        with translated():
            return self._obligation_write(_do)

    # The caller computes each row's deadline and passes it in ``due``; a row is claimed only while it is as the
    # candidate read saw it.
    def sweep_failed_obligations_for_runtime(self, platform: str, *, now: Optional[float] = None,
                                             profile: Optional[str] = None, owner: OwnerStamp,
                                             due: Sequence[RetryDue],
                                             include_recovery_context: bool = False) -> tuple[ClaimedObligation, ...]:
        """Claim this process's failed rows that are due for another send, for one adapter: only rows stamped to
        this exact process instance and profile, every update guarded by the prior owner stamp and ``failed``
        state. Claimed rows always carry a marker: the reconnect one, or the flood one."""
        now, (pid, started) = now if now is not None else time.time(), (owner.pid, owner.started_at)
        if started is None:  # PID alone cannot tell this process from a stale row left after PID reuse
            return ()
        expected_profile = _expected_profile(profile)
        def _do(conn):
            claimed: list[ClaimedObligation] = []
            rows = conn.execute(
                """SELECT obligation_id, session_key, platform, chat_id, thread_id,
                          content, attempts, created_at, owner_pid,
                          owner_started_at, last_error, adapter_profile, updated_at, routing_metadata
                   FROM delivery_obligations
                   WHERE state='failed' AND platform=?""", (platform,)).fetchall()
            current = {row[0]: row for row in rows}
            for item in due:
                row = current.get(item.obligation_id)
                if row is None:
                    continue
                (oid, session_key, row_platform, chat_id, thread_id, content, attempts, created_at,
                 owner_pid, owner_started_at, last_error, adapter_profile, updated_at, routing_metadata) = row
                # Exact process-start matching prevents PID reuse from stealing work.
                if adapter_profile != expected_profile or owner_pid != pid or owner_started_at != started:
                    continue
                if (updated_at, last_error, attempts) != (item.updated_at, item.last_error, item.attempts):
                    continue  # changed since the candidate read
                owner_guard = (now, oid, owner_pid, owner_started_at)
                if item.drop or attempts >= OBLIGATION_MAX_ATTEMPTS or (now - created_at) > OBLIGATION_STALE_AFTER_SECONDS:
                    conn.execute(
                        """UPDATE delivery_obligations
                           SET state='abandoned', updated_at=?
                           WHERE obligation_id=? AND state='failed'
                             AND owner_pid IS ? AND owner_started_at IS ?""", owner_guard)
                    continue
                if now < item.not_before:
                    continue  # the platform's wait or the backoff has not passed
                # The claim clears the stale error: this is a fresh attempt.
                cursor = conn.execute(
                    _START_ATTEMPT + " AND owner_pid IS ? AND owner_started_at IS ?",
                    (now, oid, "failed", owner_pid, owner_started_at))
                if cursor.rowcount:
                    claimed.append(_recovery_claim(_claimed_row(oid, session_key, row_platform, chat_id, thread_id, content,
                                                attempts, adapter_profile, needs_marker=True, runtime=True,
                                                flood=is_flood_error(last_error), last_error=last_error),
                                                routing_metadata, "failed", owner_pid, owner_started_at, last_error, updated_at,
                                                include_recovery_context))
            return tuple(claimed)
        with translated():
            return self._obligation_write(_do)

    # The read behind the retry schedule; the caller aggregates it per adapter.
    def list_owned_failed_obligations(self, *, owner: OwnerStamp) -> tuple[FailedObligationRow, ...]:
        pid, started = owner.pid, owner.started_at
        if started is None:
            return ()
        def _read(conn):
            rows = conn.execute(
                """SELECT platform, adapter_profile, updated_at, last_error, attempts, created_at, obligation_id
                   FROM delivery_obligations
                   WHERE state='failed' AND owner_pid IS ? AND owner_started_at IS ?""", (pid, started)).fetchall()
            return rows, _initial_attempts_counted(conn)
        with translated():
            rows, counted = self._obligation_read(_read)
        return tuple(FailedObligationRow(platform=platform, adapter_profile=adapter_profile, updated_at=updated_at,
                                         last_error=last_error, attempts=attempts, created_at=created_at,
                                         initial_attempt_counted=oid in counted)
                     for platform, adapter_profile, updated_at, last_error, attempts, created_at, oid in rows)

    # The owner stamps of rows still awaiting delivery: pending, attempting or failed.
    def list_obligation_owners(self) -> frozenset[RecordedOwner]:
        def _read(conn):
            return conn.execute(
                """SELECT DISTINCT owner_pid, owner_started_at
                   FROM delivery_obligations
                   WHERE state IN ('pending', 'attempting', 'failed')""").fetchall()
        with translated():
            rows = self._obligation_read(_read)
        return frozenset(RecordedOwner(pid=pid, started_at=started) for pid, started in rows)

    # The candidate read of ``sweep_failed_obligations_for_runtime``, kept to this process instance and profile.
    def list_runtime_retry_candidates(self, platform: str, *, profile: Optional[str] = None,
                                      owner: OwnerStamp) -> tuple[RetryCandidate, ...]:
        pid, started = owner.pid, owner.started_at
        if started is None:
            return ()
        expected_profile = _expected_profile(profile)
        def _read(conn):
            rows = conn.execute(
                """SELECT obligation_id, session_key, platform, chat_id, thread_id,
                          content, attempts, created_at, owner_pid,
                          owner_started_at, last_error, adapter_profile, updated_at
                   FROM delivery_obligations
                   WHERE state='failed' AND platform=?""", (platform,)).fetchall()
            return rows, _initial_attempts_counted(conn)
        with translated():
            rows, counted = self._obligation_read(_read)
        return tuple(RetryCandidate(obligation_id=oid, updated_at=updated_at, last_error=last_error, attempts=attempts,
                                    session_key=session_key, chat_id=chat_id, created_at=created_at,
                                    initial_attempt_counted=oid in counted)
                     for (oid, session_key, _platform, chat_id, _thread_id, _content, attempts, created_at,
                          owner_pid, owner_started_at, last_error, adapter_profile, updated_at) in rows
                     if adapter_profile == expected_profile and owner_pid == pid and owner_started_at == started)

    # Non-creating probe read: sessions with an undelivered obligation, keeping the handle's own lock wait.
    def list_pending_obligation_sessions(self, *, turn_starts: Optional[Mapping[str, float]] = None) -> frozenset[str]:
        def _read(conn):
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='delivery_obligations'"
            ).fetchone():
                return ()
            return conn.execute(
                """SELECT session_key, created_at, last_error FROM delivery_obligations
                   WHERE state IN ('pending', 'attempting', 'failed')""").fetchall()
        with translated():
            rows = self._ledger_probe_read(_read)
        starts = turn_starts or {}
        return frozenset(key for key, created_at, last_error in rows
                         if not (is_peer_wait(last_error) and created_at < starts.get(key, 0.0)))
