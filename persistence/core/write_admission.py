"""Bounded FIFO admission shared by turn scheduling and persistence writers.

The legacy exception classes retain sqlite3.OperationalError ancestry so existing
callers' storage-error handling remains valid; scheduling itself opens no store.
"""
from __future__ import annotations

import asyncio
import contextvars
import itertools
import re
import sqlite3
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

def clean_operation(operation: str) -> str:
    """Content-free, bounded operation label for admission and writer diagnostics."""
    return re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(operation))[:96] or "unknown"


_SESSION_DB_WRITE_ADMISSIONS: dict[str, SessionDBWriteAdmission] = {}
_SESSION_DB_WRITE_ADMISSIONS_LOCK = threading.Lock()

# Defaults: one active write transaction per db file, queue up to 64 waiters
# before rejecting. SQLite exposes one writer slot per database file, so the
# process-wide admission boundary uses that same granularity: independent
# SessionDB wrappers queue before BEGIN IMMEDIATE rather than convoying inside
# SQLite's busy wait. Queue-full becomes 429 + Retry-After at agent-serving
# endpoints (see gateway/write_admission.py).
_SESSION_DB_ADMISSION_DEFAULT_CAPACITY = 1
_SESSION_DB_ADMISSION_DEFAULT_QUEUE_LIMIT = 64
_SESSION_DB_ADMISSION_RETRY_AFTER_S = 1.0
# A waiter woken this long after its deadline did not wait: the whole machine stood still
# (SIGSTOP, sleep, memory stall). Matches persistence.sqlite._state.write._STALL_S.
_ADMISSION_STALL_S = 1.0


class SessionDBWriteAdmissionFullError(sqlite3.OperationalError):
    """Write rejected because the per-database admission queue is full.

    Subclasses ``sqlite3.OperationalError`` so every existing write path that
    already handles sqlite errors can carry it unchanged; carries
    ``retry_after_s`` / ``queue_depth`` for HTTP 429 + Retry-After mapping at
    agent-serving endpoints.
    """

    retry_after_s: float
    queue_depth: int

    def __init__(self, message: str, *, retry_after_s: float, queue_depth: int):
        super().__init__(message)
        self.retry_after_s = retry_after_s
        self.queue_depth = queue_depth


class SessionDBWriteAdmissionClosedError(sqlite3.OperationalError):
    """Write rejected because the admission controller was shut down."""


class _AdmissionTicket:
    """One registered write intent: queue entry + grant state.

    State machine (transitions only under the controller lock):

        queued ──grant──▶ granted ──release──▶ done
           │
           └──cancel──▶ cancelled

    ``event`` is set on every terminal-ish transition (grant, cancel,
    shutdown) so ``_AdmissionToken.__enter__`` can park on it.
    """

    __slots__ = (
        "cancelled",
        "event",
        "granted",
        "granted_at",
        "holder",
        "last_owner_operation",
        "operation",
        "owner_age_s",
        "owner_generation",
        "owner_operation",
        "owner_transitions",
        "queue_depth",
        "registered_at",
        "released",
        "seq",
        "session_key",
    )

    def __init__(self, seq: int, session_key: Optional[str], operation: str):
        self.seq = seq
        self.session_key = session_key
        self.operation = operation
        self.event = threading.Event()
        self.granted = False
        self.released = False
        self.cancelled = False
        self.registered_at = time.monotonic()
        self.granted_at: Optional[float] = None
        self.queue_depth = 0
        self.owner_operation = "-"
        self.owner_age_s = 0.0
        self.owner_generation = 0
        self.owner_transitions = 0
        self.last_owner_operation = "-"
        self.holder = "none"


_ASYNC_ADMISSION_OWNERS: contextvars.ContextVar[tuple[_AdmissionToken, ...]] = contextvars.ContextVar(
    "state_db_async_admission_owners", default=()
)


class _AdmissionTimeout(TimeoutError):
    """An admission ticket could not be granted within its caller's deadline."""


class _AdmissionToken:
    """Public handle returned by ``SessionDBWriteAdmission.acquire``.

    ``acquire()`` only REGISTERS the intent (it never blocks; queue-full
    raises immediately so a caller can answer 429 without spawning work).
    Blocking for the grant happens in ``__enter__``; the slot is released on
    ALL exit paths (body return, body raise, cancel, shutdown) because
    ``__exit__`` always calls ``release()``.
    """

    __slots__ = (
        "_async_scope",
        "_controller",
        "_depth_taken",
        "_passthrough",
        "_ticket",
    )

    def __init__(self, controller: SessionDBWriteAdmission, ticket: Optional[_AdmissionTicket]):
        self._controller = controller
        self._ticket = ticket
        self._passthrough = False
        self._depth_taken = False
        self._async_scope: Optional[contextvars.Token[tuple[_AdmissionToken, ...]]] = None

    def __enter__(self) -> _AdmissionToken:
        return self._enter_before(None)

    @contextmanager
    def before(self, deadline: float):
        """Enter within a monotonic deadline, abandoning any expired ticket."""
        try:
            yield self._enter_before(deadline)
        finally:
            self.release()

    def _enter_before(self, deadline: Optional[float]) -> _AdmissionToken:
        if self._passthrough or self._ticket is None:
            return self
        ticket = self._ticket
        patience = None if deadline is None else max(0.0, deadline - time.monotonic())
        stalled = False
        while not ticket.granted:
            if ticket.cancelled or self._controller._closed:
                raise SessionDBWriteAdmissionClosedError(
                    "SessionDB write admission shut down before this write was granted"
                )
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                late = -remaining
                # A wake this far past the deadline means the machine stood still (e.g. SIGSTOP or
                # sleep), not that the grant was withheld: allow one more bounded wait, as the
                # writer mutex's _acquire_by does, but never more than the original patience.
                if not stalled and late >= _ADMISSION_STALL_S:
                    stalled = True
                    wait = late if patience is None else min(late, patience)
                    ticket.event.wait(timeout=wait)
                    continue
                raise _AdmissionTimeout("write admission exceeded its caller's deadline")
            ticket.event.wait(timeout=0.5 if remaining is None else min(0.5, remaining))
        local = self._controller._thread_depth
        local.depth = getattr(local, "depth", 0) + 1
        self._depth_taken = True
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.release()
        return False

    async def __aenter__(self) -> _AdmissionToken:
        if self._passthrough or self._ticket is None:
            return self
        ticket = self._ticket
        try:
            while not ticket.granted:
                if ticket.cancelled or self._controller._closed:
                    raise SessionDBWriteAdmissionClosedError(
                        "SessionDB write admission shut down before this write was granted"
                    )
                await asyncio.sleep(0.01)
            # Thread-local depth would admit EVERY unrelated task sharing this loop.
            # Context-local ownership also follows the handler's offloaded DB work.
            self._async_scope = _ASYNC_ADMISSION_OWNERS.set(
                (*_ASYNC_ADMISSION_OWNERS.get(), self)
            )
            return self
        except BaseException:
            self.cancel()
            self.release()
            raise

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        if self._async_scope is not None:
            _ASYNC_ADMISSION_OWNERS.reset(self._async_scope)
            self._async_scope = None
        self.release()
        return False

    def release(self) -> None:
        if self._depth_taken:
            local = self._controller._thread_depth
            local.depth = max(0, getattr(local, "depth", 1) - 1)
            self._depth_taken = False
        if self._passthrough or self._ticket is None:
            return
        self._controller.release(self._ticket)

    def cancel(self) -> bool:
        """Abandon a still-queued ticket; returns False if already granted."""
        if self._passthrough or self._ticket is None:
            return False
        return self._controller.cancel(self._ticket)

    def diagnostics(self) -> Optional[dict[str, Any]]:
        """Return the immutable admission-wait snapshot after grant."""
        if self._passthrough or self._ticket is None:
            return None
        ticket = self._ticket
        granted_at = ticket.granted_at
        return {
            "wait": max(
                0.0, (granted_at or ticket.registered_at) - ticket.registered_at
            ),
            "queue_depth": ticket.queue_depth,
            "owner_operation": ticket.owner_operation,
            "owner_age_s": ticket.owner_age_s,
            "owner_transitions": ticket.owner_transitions,
            "last_owner_operation": ticket.last_owner_operation,
            "holder": ticket.holder,
        }


class SessionDBWriteAdmission:
    """Bounded, FIFO, per-session-ordered write admission for one db path.

    Guarantees:

    * FIFO fairness — waiters are granted in ticket order whenever eligible
      (a same-session waiter fenced behind its predecessor does not block
      other sessions' waiters).
    * Per-session ordering — a session's later write is granted only after
      its earlier write COMPLETES (release), not merely after it is admitted.
    * Bounded queue — beyond ``queue_limit`` waiting intents, ``acquire``
      raises ``SessionDBWriteAdmissionFullError`` (the load-shedding signal
      mapped to 429 + Retry-After by agent-serving endpoints).
    * Cancellation — an abandoned queued waiter is removed and consumes no
      slot.
    * Slot release on all exit paths — granted slots are freed by
      ``release()`` whether the body returned, raised, or the process is
      draining.
    * Drain-aware shutdown — after ``shutdown()`` new acquires fail fast
      with ``SessionDBWriteAdmissionClosedError``, queued waiters are
      cancelled (woken with the same error), and in-flight slots release
      normally (shutdown never orphans them).
    """

    def __init__(
        self,
        capacity: int = _SESSION_DB_ADMISSION_DEFAULT_CAPACITY,
        queue_limit: int = _SESSION_DB_ADMISSION_DEFAULT_QUEUE_LIMIT,
    ):
        self._capacity = max(1, int(capacity))
        self._queue_limit = max(0, int(queue_limit))
        self._lock = threading.Lock()
        self._seq = itertools.count(1)
        # Global FIFO of not-yet-granted tickets.
        self._waiters: deque[_AdmissionTicket] = deque()
        # Per-session arrival order of UNRELEASED tickets (queued or granted):
        # the head of each session deque is that session's non-overtake
        # fence. A later same-session ticket is grantable only when it IS the
        # head, i.e. every earlier same-session write has completed.
        self._session_order: dict[str, deque[_AdmissionTicket]] = {}
        self._in_flight = 0
        self._closed = False
        self._active: dict[int, _AdmissionTicket] = {}
        self._owner_generation = 0
        self._last_owner_operation: Optional[str] = None
        # Per-thread count of granted slots held (reentrancy guard — see
        # _AdmissionToken.__enter__).
        self._thread_depth = threading.local()

    # -- acquisition --------------------------------------------------------

    def acquire(
        self,
        session_key: Optional[str] = None,
        operation: Optional[str] = None,
    ) -> _AdmissionToken:
        """Register a write intent; returns a token context manager.

        Never blocks: if the intent cannot be granted immediately it is
        queued, and once ``queue_limit`` intents are already waiting this
        raises ``SessionDBWriteAdmissionFullError`` (``retry_after_s`` set)
        or ``SessionDBWriteAdmissionClosedError`` after shutdown. The wait
        for the grant happens in ``_AdmissionToken.__enter__``.
        """
        inherited_owner = any(
            owner._controller is self
            and owner._ticket is not None
            and owner._ticket.granted
            and not owner._ticket.released
            for owner in _ASYNC_ADMISSION_OWNERS.get()
        )
        if getattr(self._thread_depth, "depth", 0) > 0 or inherited_owner:
            # Reentrant: this thread already holds a granted slot (a write
            # callback performing another SessionDB write). The OUTERMOST
            # write is the admitted unit of disk work; a nested intent must
            # not register a queue ticket — a later promote could grant it
            # with no one left to release it (capacity leak).
            token = _AdmissionToken(self, None)
            token._passthrough = True
            return token
        with self._lock:
            if self._closed:
                raise SessionDBWriteAdmissionClosedError(
                    "SessionDB write admission is shut down for this database"
                )
            operation_label = clean_operation(
                operation or "unknown"
            )
            ticket = _AdmissionTicket(next(self._seq), session_key, operation_label)
            ticket.queue_depth = len(self._waiters) + 1
            ticket.owner_generation = self._owner_generation
            if self._active:
                owner = next(iter(self._active.values()))
                ticket.owner_operation = owner.operation
                ticket.owner_age_s = max(
                    0.0,
                    ticket.registered_at - (owner.granted_at or ticket.registered_at),
                )
                ticket.holder = "attributed"
            session_queue = None
            if session_key is not None:
                session_queue = self._session_order.setdefault(session_key, deque())
                session_queue.append(ticket)
            if self._in_flight < self._capacity and (
                session_queue is None or session_queue[0] is ticket
            ):
                self._grant_locked(ticket)
            else:
                if len(self._waiters) >= self._queue_limit:
                    # Undo the session-order registration before rejecting.
                    if session_key is not None:
                        self._discard_session_ticket_locked(session_key, ticket)
                    depth = len(self._waiters)
                    raise SessionDBWriteAdmissionFullError(
                        f"SessionDB write admission queue full for this database "
                        f"(waiting={depth} >= queue_limit={self._queue_limit}, "
                        f"in_flight={self._in_flight}/{self._capacity}); "
                        f"retry after {_SESSION_DB_ADMISSION_RETRY_AFTER_S:.1f}s",
                        retry_after_s=_SESSION_DB_ADMISSION_RETRY_AFTER_S,
                        queue_depth=depth,
                    )
                self._waiters.append(ticket)
        return _AdmissionToken(self, ticket)

    def _grant_locked(self, ticket: _AdmissionTicket) -> None:
        ticket.owner_transitions = self._owner_generation - ticket.owner_generation
        if ticket.owner_transitions > 0:
            ticket.last_owner_operation = self._last_owner_operation or "-"
            ticket.holder = "attributed"
        ticket.granted_at = time.monotonic()
        self._owner_generation += 1
        self._last_owner_operation = ticket.operation
        self._active[ticket.seq] = ticket
        ticket.granted = True
        self._in_flight += 1
        ticket.event.set()

    def _discard_session_ticket_locked(
        self, session_key: str, ticket: _AdmissionTicket
    ) -> None:
        session_queue = self._session_order.get(session_key)
        if session_queue is None:
            return
        try:
            session_queue.remove(ticket)
        except ValueError:
            pass
        if not session_queue:
            # Session deques must not accumulate for the life of the process
            # (session keys churn); drop them as soon as they empty.
            del self._session_order[session_key]

    # -- release / cancel ---------------------------------------------------

    def release(self, ticket: _AdmissionTicket) -> None:
        """Complete a ticket: free its slot (if granted) and promote waiters."""
        promote = False
        with self._lock:
            if ticket.released or ticket.cancelled:
                return
            if not ticket.granted:
                # release() on a still-queued ticket is an abandonment:
                # treat as cancellation so it never holds a queue slot.
                self._cancel_locked(ticket)
                return
            ticket.released = True
            self._in_flight -= 1
            self._active.pop(ticket.seq, None)
            if ticket.session_key is not None:
                self._discard_session_ticket_locked(ticket.session_key, ticket)
            promote = True
        if promote:
            self._promote()

    def cancel(self, ticket: _AdmissionTicket) -> bool:
        """Abandon a queued ticket; False if it was already granted/released."""
        with self._lock:
            if ticket.granted or ticket.cancelled or ticket.released:
                return False
            self._cancel_locked(ticket)
            return True

    def _cancel_locked(self, ticket: _AdmissionTicket) -> None:
        ticket.cancelled = True
        try:
            self._waiters.remove(ticket)
        except ValueError:
            pass
        if ticket.session_key is not None:
            self._discard_session_ticket_locked(ticket.session_key, ticket)
        ticket.event.set()

    def _promote(self) -> None:
        """Grant waiters in FIFO order while capacity and fences allow.

        A waiter fenced behind an earlier same-session ticket is skipped
        (not removed) so it does not block OTHER sessions' later waiters —
        that skip is what makes the queue FIFO-fair across sessions while
        still non-overtaking within one session.
        """
        with self._lock:
            if self._closed:
                return
            for ticket in list(self._waiters):
                if self._in_flight >= self._capacity:
                    break
                if ticket.cancelled or ticket.granted or ticket.released:
                    self._waiters.remove(ticket)
                    continue
                if ticket.session_key is not None:
                    session_queue = self._session_order.get(ticket.session_key)
                    if session_queue is None or session_queue[0] is not ticket:
                        continue  # fenced behind an earlier same-session write
                self._waiters.remove(ticket)
                self._grant_locked(ticket)

    # -- shutdown / introspection -------------------------------------------

    def shutdown(self) -> None:
        """Drain-aware shutdown: reject new intents, cancel queued waiters.

        In-flight tickets are NOT cancelled — their holders release normally
        (``release()`` keeps working after shutdown), so a shutdown never
        orphans a slot or a writer mid-transaction.
        """
        with self._lock:
            self._closed = True
            pending = list(self._waiters)
            self._waiters.clear()
            for ticket in pending:
                ticket.cancelled = True
                if ticket.session_key is not None:
                    self._discard_session_ticket_locked(ticket.session_key, ticket)
                ticket.event.set()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "in_flight": self._in_flight,
                "capacity": self._capacity,
                "waiting": len(self._waiters),
                "queue_limit": self._queue_limit,
                "closed": self._closed,
            }

    def _override_for_test(
        self,
        capacity: Optional[int] = None,
        queue_limit: Optional[int] = None,
    ) -> None:
        """Test-only reconfiguration (also used by deploy-gate verification)."""
        with self._lock:
            if capacity is not None:
                self._capacity = max(1, int(capacity))
            if queue_limit is not None:
                self._queue_limit = max(0, int(queue_limit))

    @classmethod
    def for_path(cls, db_path) -> SessionDBWriteAdmission:
        """Return the shared controller for a database file path.

        Keyed by the resolved absolute path so every SessionDB instance in
        this process that points at the same file — the gateway's long-lived
        handle, per-cron ephemerals, tool ephemerals, subagent children —
        shares ONE controller (the "gateway-wide" in gateway-wide cap; the
        same rule applies inside any multi-instance process).
        """
        key = str(Path(db_path).resolve())
        with _SESSION_DB_WRITE_ADMISSIONS_LOCK:
            admission = _SESSION_DB_WRITE_ADMISSIONS.get(key)
            if admission is None:
                admission = cls(
                    capacity=_SESSION_DB_ADMISSION_DEFAULT_CAPACITY,
                    queue_limit=_SESSION_DB_ADMISSION_DEFAULT_QUEUE_LIMIT,
                )
                _SESSION_DB_WRITE_ADMISSIONS[key] = admission
            return admission
