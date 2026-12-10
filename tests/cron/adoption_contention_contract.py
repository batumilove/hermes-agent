"""Real SQLite contention contracts against the current execution ledger.

All databases are temporary; only observability and process identity are stubbed.
"""
import pathlib
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from cron import executions as e

class AdoptionContention(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        for name, value in (
            ('EXECUTIONS_FILE', pathlib.Path(self.temp.name) / 'executions.db'),
            ('_emit_execution_state', lambda *a, **kw: None),
            ('_process_start_time', lambda pid: 123),
        ):
            override = patch.object(e, name, value)
            override.start()
            self.addCleanup(override.stop)
        conn = e._connect()
        conn.execute("INSERT INTO executions(id,job_id,source,process_id,pid,status,claimed_at,handoff_pending,handoff_started_at) VALUES ('x','test','test','parent',1,'claimed','now',1,?)", (time.time(),))
        conn.commit()
        conn.close()
        self.original_connect = e._connect
        self.attempts = 0
        def connect(**kw):
            self.attempts += 1
            conn = self.original_connect(**kw)
            conn.execute('PRAGMA busy_timeout=0')
            return conn
        e._connect = connect
        self.writer = sqlite3.connect(e.EXECUTIONS_FILE, timeout=0)
        self.writer.execute('BEGIN IMMEDIATE')
    def tearDown(self):
        self.writer.close()
        e._connect = self.original_connect
        self.temp.cleanup()
    def adopt(self, seconds=.4):
        return e.adopt_claimed_execution('x', deadline=time.monotonic()+seconds)
    def test_release_within_budget_adopts_once(self):
        # Release only after a failed real SQLite attempt, not a scheduling sleep.
        old_sleep = e.time.sleep
        def release(delay):
            self.writer.commit()
            old_sleep(delay)
        e.time.sleep = release
        try:
            self.assertEqual(self.adopt()['status'], 'running')
        finally:
            e.time.sleep = old_sleep
        self.assertGreaterEqual(self.attempts, 2)
        self.assertIsNone(self.adopt())
    def test_exhaustion_preserves_claim(self):
        start = time.monotonic()
        self.assertIsNone(self.adopt(.06))
        self.assertLess(time.monotonic()-start, .3)
        self.writer.rollback()
        self.assertEqual(self.writer.execute("SELECT status FROM executions").fetchone()[0], 'claimed')
    def test_nonlock_error_not_retried(self):
        self.writer.rollback()
        self.writer.execute('DROP TABLE executions')
        self.writer.commit()
        def broken(**kw):
            self.attempts += 1
            c = sqlite3.connect(e.EXECUTIONS_FILE)
            c.row_factory = sqlite3.Row
            return c
        e._connect = broken
        with self.assertRaisesRegex(sqlite3.OperationalError, 'no such table'):
            self.adopt()
        self.assertEqual(self.attempts, 1)
    def test_cancelled_during_backoff_never_adopts(self):
        old_sleep = e.time.sleep
        def cancel(delay):
            raise KeyboardInterrupt('cancel')
        e.time.sleep = cancel
        try:
            with self.assertRaises(KeyboardInterrupt):
                self.adopt()
        finally:
            e.time.sleep = old_sleep
        self.writer.rollback()
        self.assertEqual(self.writer.execute('SELECT process_id FROM executions').fetchone()[0], 'parent')
    def test_competing_adopter_wins_without_steal(self):
        old_sleep = e.time.sleep
        def compete(delay):
            self.writer.execute("UPDATE executions SET status='running',process_id='winner',handoff_pending=0")
            self.writer.commit()
        e.time.sleep = compete
        try:
            self.assertIsNone(self.adopt())
        finally:
            e.time.sleep = old_sleep
        self.assertEqual(self.writer.execute('SELECT process_id FROM executions').fetchone()[0], 'winner')
    def test_expired_recovery_grace_does_not_revoke_pending_handoff(self):
        self.writer.execute('UPDATE executions SET handoff_started_at=?', (time.time()-31,))
        self.writer.commit()
        self.writer.rollback()
        self.assertIsNotNone(self.adopt())
        self.assertEqual(self.writer.execute('SELECT status FROM executions').fetchone()[0], 'running')

    def test_terminalized_during_backoff_never_adopts(self):
        old_sleep = e.time.sleep
        def terminalize(delay):
            self.writer.execute("UPDATE executions SET status='failed',handoff_pending=0")
            self.writer.commit()
        e.time.sleep = terminalize
        try:
            self.assertIsNone(self.adopt())
        finally:
            e.time.sleep = old_sleep
        self.assertEqual(self.writer.execute('SELECT status FROM executions').fetchone()[0], 'failed')

    def test_expired_deadline_does_not_open_connection(self):
        self.writer.rollback()
        self.assertIsNone(e.adopt_claimed_execution('x', deadline=time.monotonic()-1))
        self.assertEqual(self.attempts, 0)

if __name__ == '__main__':
    unittest.main(verbosity=2)
