"""Share a durable commit only across adjacent queued short writes to one holder."""
from __future__ import annotations

import contextvars
import sqlite3
from concurrent.futures import Future


class WriteGroup:
    """The first queued submitter owns the write. No timer or background writer.

    Membership freezes at admission, under the FIFO controller lock. SQLite retries
    replay the original stamp-restoring callbacks. Publish results only on commit.
    """

    def __init__(self, holder, attempt, rows):
        self.holder = holder
        self.attempt = attempt
        self.context = contextvars.copy_context()
        self.rows = rows
        self.patience = None
        self.followers = []
        self.joined = False
        self.done = Future()

    def __len__(self):
        return 1 + len(self.followers)

    def join(self, leader):
        if self.patience != leader.patience:
            return False
        if leader.holder is not self.holder or len(leader) >= 32 or leader.rows + self.rows > 128:
            return False
        leader.followers.append(self)
        leader.rows += self.rows
        self.joined = True
        return True

    def execute(self, conn):
        if not self.followers:
            return [(self.attempt(conn), None)]
        results = []
        for member in (self, *self.followers):
            conn.execute("SAVEPOINT swarm_write")
            try:
                value = member.context.run(member.attempt, conn)
            except Exception as exc:
                # Engine failures belong to the outer transaction's rollback/retry path.
                if isinstance(exc, sqlite3.Error) and not isinstance(exc, sqlite3.IntegrityError):
                    raise
                if not conn.in_transaction:
                    raise
                conn.execute("ROLLBACK TO swarm_write")
                results.append((None, exc))
            else:
                results.append((value, None))
            conn.execute("RELEASE swarm_write")
        return results

    def submit(self, **kwargs):
        self.patience = kwargs.get("patience_s", self.holder._WRITE_PATIENCE_S)
        try:
            results = self.holder._execute_write(self.execute, write_group=self, **kwargs)
        except BaseException as exc:
            for member in self.followers:
                member.done.set_exception(exc)
            raise
        if self.joined:
            return self.done.result()
        for member, (value, error) in zip((self, *self.followers), results, strict=True):
            if error is None:
                member.done.set_result(value)
            else:
                member.done.set_exception(error)
        return self.done.result()
