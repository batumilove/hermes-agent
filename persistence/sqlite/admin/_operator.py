"""Operator inspection and explicit retry of a single stranded delivery on an existing file."""

from __future__ import annotations

from contextlib import closing, contextmanager
import sqlite3
from typing import Iterator

from hermes_cli import sqlite_safe_read
from persistence import PermanentStoreError
from persistence.core.admin import DeliveryRecovery, ReadOnlyQuery
from persistence.sqlite._backend import translated
from ._base import AdminFile


def _deny_attach(action: int, _arg1, _arg2, _database, _trigger) -> int:
    if action in {sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH}:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


class OperatorAdmin(AdminFile):
    """These operations must neither initialize a new file nor upgrade a live writer's schema."""

    def query_read_only(self, sql: str, *, max_rows: int) -> ReadOnlyQuery:
        if not 1 <= max_rows <= 10_000:
            raise ValueError("max_rows must be between 1 and 10000")
        with translated(), closing(sqlite_safe_read.connect_tracked(
            self.db_path.as_uri() + "?mode=ro", tracking_path=self.db_path, uri=True, timeout=5.0,
        )) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.set_authorizer(_deny_attach)
            cursor = conn.execute(sql)
            columns = tuple(item[0] for item in cursor.description or ())
            rows = cursor.fetchmany(max_rows + 1)
            return ReadOnlyQuery(columns, tuple(rows[:max_rows]), len(rows) > max_rows, sqlite3.sqlite_version)

    @contextmanager
    def delivery_recovery(self) -> Iterator[DeliveryRecovery]:
        uri = self.db_path.as_uri() + ("?mode=ro" if self.read_only else "?mode=rw")
        with translated(), closing(sqlite_safe_read.connect_tracked(uri, tracking_path=self.db_path, uri=True, timeout=1.0)) as conn:
            conn.row_factory = sqlite3.Row
            if self.read_only:
                conn.execute("PRAGMA query_only=ON")
            # Reserve the writer before any fingerprint, owner or attempt check. Close rolls back failures.
            conn.execute("BEGIN" if self.read_only else "BEGIN IMMEDIATE")
            yield _Recovery(conn, self.read_only)
            if not self.read_only:
                conn.commit()


class _Recovery:
    def __init__(self, conn: sqlite3.Connection, read_only: bool):
        self.conn = conn
        self.read_only = read_only

    def _write(self) -> sqlite3.Connection:
        if self.read_only:
            raise PermanentStoreError("delivery recovery requires a writable admin handle")
        return self.conn

    def _exists(self, table: str) -> bool:
        return self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None

    def snapshot(self, obligation_id: str) -> tuple[dict, list[dict]]:
        row = self.conn.execute("SELECT * FROM delivery_obligations WHERE obligation_id=?", (obligation_id,)).fetchone()
        if row is None:
            raise ValueError("obligation not found in selected DB")
        actions = self.conn.execute(
            "SELECT * FROM gateway_post_response_actions WHERE obligation_id=? ORDER BY ordinal", (obligation_id,))
        return dict(row), [dict(action) for action in actions]

    def requests(self, obligation_id: str) -> list[dict]:
        if not self._exists("delivery_recovery_requests"):
            return []
        # Operator labels can contain private information. Only return audit metadata.
        return [dict(row) for row in self.conn.execute(
            """SELECT request_id, fingerprint, status, requested_at, reviewed_at
               FROM delivery_recovery_requests WHERE obligation_id=? ORDER BY requested_at""", (obligation_id,))]

    def pending_requests(self, after: str) -> list[dict]:
        if not self._exists("delivery_recovery_requests"):
            return []
        unspent = ""
        if self._exists("delivery_recovery_executions"):
            unspent = "AND NOT EXISTS (SELECT 1 FROM delivery_recovery_executions e WHERE e.request_id=r.request_id)"
        return [dict(row) for row in self.conn.execute(
            """SELECT r.request_id, r.obligation_id FROM delivery_recovery_requests r
               JOIN delivery_obligations o ON o.obligation_id=r.obligation_id
               WHERE r.request_id > ? """ + unspent + " ORDER BY r.request_id LIMIT 32", (after,))]

    def request(self, request_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM delivery_recovery_requests WHERE request_id=?", (request_id,)).fetchone()
        return None if row is None else dict(row)

    def record_request(self, request_id: str, obligation_id: str, fingerprint: str, operator: str,
                       now: float, owner: tuple[int | None, int | None]) -> None:
        conn = self._write()
        conn.execute("""CREATE TABLE IF NOT EXISTS delivery_recovery_requests (
            request_id TEXT PRIMARY KEY, obligation_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL, operator TEXT NOT NULL,
            acknowledgement TEXT NOT NULL CHECK(acknowledgement='possible_duplicate'),
            status TEXT NOT NULL CHECK(status IN ('requested','owner_reviewed')),
            requested_at REAL NOT NULL, reviewed_at REAL, owner_pid INTEGER, owner_started_at INTEGER,
            UNIQUE(obligation_id, fingerprint))""")
        conn.execute("""INSERT INTO delivery_recovery_requests
            (request_id, obligation_id, fingerprint, operator, acknowledgement,
             status, requested_at, owner_pid, owner_started_at)
            VALUES (?, ?, ?, ?, 'possible_duplicate', 'requested', ?, ?, ?)""",
            (request_id, obligation_id, fingerprint, operator, now, *owner))

    def review(self, request_id: str, fingerprint: str, owner: tuple[int, int], now: float) -> bool:
        cursor = self._write().execute("""UPDATE delivery_recovery_requests SET status='owner_reviewed', reviewed_at=?
            WHERE request_id=? AND status='requested' AND fingerprint=? AND owner_pid=? AND owner_started_at=?""",
            (now, request_id, fingerprint, *owner))
        return cursor.rowcount == 1

    def active_owners(self, obligation_id: str) -> list[tuple[int, int]]:
        if not self._exists("delivery_recovery_executions"):
            return []
        return [(pid, started) for pid, started in self.conn.execute(
            """SELECT owner_pid, owner_started_at FROM delivery_recovery_executions
               WHERE obligation_id=? AND status='sending'""", (obligation_id,))]

    def execution(self, request_id: str) -> dict | None:
        if not self._exists("delivery_recovery_executions"):
            return None
        row = self.conn.execute("SELECT * FROM delivery_recovery_executions WHERE request_id=?", (request_id,)).fetchone()
        return None if row is None else dict(row)

    def reserve(self, obligation_id: str, owner: tuple[int, int], now: float) -> None:
        conn = self._write()
        # The v1 audit table must retain all reviewed decisions including when upgrading.
        conn.execute("""CREATE TABLE IF NOT EXISTS delivery_recovery_executions (
            request_id TEXT PRIMARY KEY, obligation_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
            owner_pid INTEGER NOT NULL, owner_started_at INTEGER NOT NULL, status TEXT NOT NULL,
            updated_at REAL NOT NULL)""")
        conn.execute("UPDATE delivery_recovery_executions SET status='uncertain' WHERE obligation_id=? AND status='sending'",
                     (obligation_id,))
        conn.execute("""UPDATE delivery_obligations SET state='abandoned',
            attempts=attempts+1, owner_pid=?, owner_started_at=?, updated_at=?,
            last_error='operator_retry_outcome_uncertain' WHERE obligation_id=?""", (*owner, now, obligation_id))

    def record_execution(self, request_id: str, obligation_id: str, fingerprint: str,
                         owner: tuple[int, int], now: float) -> None:
        self._write().execute("INSERT INTO delivery_recovery_executions VALUES (?,?,?,?,?,'sending',?)",
                              (request_id, obligation_id, fingerprint, *owner, now))

    def finish(self, request_id: str, now: float, *, obligation_id: str | None = None, delivered: bool = False) -> None:
        conn = self._write()
        # A lost receipt CAS only retires the execution. It must never rewrite a newer receipt.
        if obligation_id is not None:
            conn.execute("UPDATE delivery_obligations SET state=?, updated_at=?, last_error=? WHERE obligation_id=?",
                         ("delivered" if delivered else "abandoned", now,
                          None if delivered else "operator_retry_outcome_uncertain", obligation_id))
        conn.execute("UPDATE delivery_recovery_executions SET status=?,updated_at=? WHERE request_id=?",
                     ("delivered" if delivered else "uncertain", now, request_id))
