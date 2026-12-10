"""An expired disk-admission ticket neither executes nor blocks a later write."""

import threading

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state import transactions
from persistence.sqlite._state.write import WriterMutexTimeout


def test_expired_ticket_releases_its_queue_slot_and_session_order(tmp_path, monkeypatch):
    first = StoreHolder(tmp_path / "state.db")
    second = StoreHolder(tmp_path / "state.db")
    admission = first._write_admission()
    blocker = admission.acquire(session_key="same-session", operation="holder")
    monkeypatch.setattr(transactions, "_current_session_key_for_admission", lambda: "same-session")
    done = threading.Event()
    executed = threading.Event()
    errors = []

    def write():
        try:
            second._execute_write(lambda _conn: executed.set(), patience_s=0.05)
        except WriterMutexTimeout as exc:
            errors.append(exc)
        finally:
            done.set()

    waiter = threading.Thread(target=write)
    try:
        waiter.start()
        assert done.wait(2), "disk admission ignored the write deadline"
        assert len(errors) == 1
        assert not executed.is_set(), "an expired write reached the transaction"
        assert admission.stats()["waiting"] == 0
        assert admission.stats()["in_flight"] == 1
        blocker.release()
        assert second._execute_write(lambda _conn: 7, patience_s=2) == 7
        assert admission.stats()["in_flight"] == 0
    finally:
        blocker.release()
        waiter.join(5)
        second.close()
        first.close()
