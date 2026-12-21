"""Bounded FIFO writer admission and content-free ownership diagnostics."""

from __future__ import annotations

import hashlib
import itertools
import logging
import os
import sys
import threading
import time
import traceback
import weakref
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Literal, Optional, TypeVar

from persistence.core.write_admission import clean_operation
from persistence.sqlite._state.write import WriterMutexTimeout, _log_writer_owner

if TYPE_CHECKING:
    from persistence.sqlite._holder import StoreHolder as SessionDB
logger = logging.getLogger("hermes_state")
T = TypeVar("T")
_SESSION_DB_INSTANCE_IDS = itertools.count(1)
_SESSION_DB_LOCK_KINDS = frozenset(
    {"direct", "lifecycle", "maintenance", "read", "write"}
)


# ── Live-instance census (P0-A part 1) ──
#
# The 2026-08-19 gateway evidence (db_instance=1..137 in one process) was
# churn made invisible: nothing observed how many SessionDB handles were
# concurrently alive, so a leak could grow until fd exhaustion with no signal
# in between. The registry below is that signal. It holds only STRONG
# references to ids/paths/stack-digests — never to the SessionDB itself — so
# registration cannot extend an instance's lifetime (the same rule the
# attributed-lock wrapper follows); ``close()`` deregisters, and an instance
# whose owner forgot ``close()`` stays visible until GC clears the weakref,
# which is exactly the population an operator needs to see.
_SESSION_DB_LIVE_REGISTRY: dict[int, dict[str, Any]] = {}
_SESSION_DB_LIVE_REGISTRY_LOCK = threading.Lock()


def _session_db_creation_stack_digest() -> str:
    """Short stable digest of the caller's creation stack (diagnostic only).

    The census exists to answer "WHO is holding live handles"; an instance id
    alone cannot say that. A digest (not raw text) keeps the answer compact
    and free of source paths/code detail while still grouping instances that
    share one construction site.
    """
    try:
        stack = traceback.extract_stack()
        # Drop hermes_state frames so the digest tracks the CONSTRUCTION SITE
        # (run_agent / cron / gateway method), not SessionDB.__init__ itself.
        site = traceback.format_list(stack[:-1])[-4:]
        raw = "".join(site)
    except (RuntimeError, ValueError, OSError):
        raw = "unavailable"
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:12]


def session_db_live_census() -> dict[str, Any]:
    """Snapshot of every live SessionDB instance in this process.

    Returns ``{"total": N, "by_path": {path: [entry, ...]}}`` where each
    entry is ``{"instance_id": str, "created_stack_digest": str}``. Closed
    instances never appear; ``total`` counts live instances only. Intended
    for diagnostics endpoints/logs (e.g. alongside slow-write warnings), not
    for correctness decisions — callers must not treat it as a lock.
    """
    with _SESSION_DB_LIVE_REGISTRY_LOCK:
        by_path: dict[str, list[dict[str, Any]]] = {}
        for entry in list(_SESSION_DB_LIVE_REGISTRY.values()):
            by_path.setdefault(entry["path"], []).append(
                {
                    "instance_id": entry["instance_id"],
                    "created_stack_digest": entry["created_stack_digest"],
                }
            )
        return {"total": len(_SESSION_DB_LIVE_REGISTRY), "by_path": by_path}


def _session_db_register_live(instance: SessionDB) -> None:
    try:
        path_key = str(getattr(instance, "db_path", "") or "")
        entry = {
            "path": path_key,
            "instance_id": getattr(instance, "_write_instance_id", "?"),
            "created_stack_digest": _session_db_creation_stack_digest(),
            "weak": weakref.ref(instance, _session_db_registry_drop),
        }
        with _SESSION_DB_LIVE_REGISTRY_LOCK:
            _SESSION_DB_LIVE_REGISTRY[id(instance)] = entry
    except Exception:
        logger.debug("SessionDB live-registry register failed", exc_info=True)


def _session_db_registry_drop(ref: Any) -> None:
    """weakref finalizer: purge the entry when an unclosed instance is GC'd."""
    # The dict is keyed by id(instance); we cannot recover the key from the
    # dead ref, so purge by identity scan. This runs on GC, not on hot paths.
    with _SESSION_DB_LIVE_REGISTRY_LOCK:
        for key, entry in list(_SESSION_DB_LIVE_REGISTRY.items()):
            if entry.get("weak") is ref:
                del _SESSION_DB_LIVE_REGISTRY[key]
                break


def _session_db_unregister_live(instance: SessionDB) -> None:
    with _SESSION_DB_LIVE_REGISTRY_LOCK:
        _SESSION_DB_LIVE_REGISTRY.pop(id(instance), None)


class _SessionDBAttributedLock:
    """A ``threading.Lock``-compatible mutex with content-free holder telemetry."""

    def __init__(self, owner: SessionDB) -> None:
        # Avoid turning the lock into a new SessionDB retention root. The owner
        # already owns this wrapper; a strong back-reference would create a
        # cycle and delay connection cleanup when callers omit close().
        self._owner_ref = weakref.ref(owner)
        self._raw = threading.Lock()
        self._active: Optional[dict[str, Any]] = None

    def _owner(self) -> SessionDB:
        owner = self._owner_ref()
        if owner is None:  # pragma: no cover - wrapper is normally owner-reachable
            raise RuntimeError("SessionDB lock owner is no longer available")
        return owner

    @staticmethod
    def _infer_kind(operation: str) -> str:
        lowered = operation.lower()
        if operation in ("_read_ctx", "_read_ctx_gen") or lowered.startswith(
            ("get_", "list_", "load_", "search_", "find_", "count_", "has_", "is_")
        ):
            return "read"
        if any(
            token in lowered
            for token in ("checkpoint", "fts", "optimize", "rebuild", "vacuum")
        ):
            return "maintenance"
        if any(token in lowered for token in ("close", "open", "init", "shutdown")):
            return "lifecycle"
        return "direct"

    def _acquire(
        self,
        operation: str,
        holder_kind: str,
        blocking: bool = True,
        timeout: float = -1,
    ) -> tuple[bool, Optional[tuple[float, int, str, float, int, str, str, str, str]]]:
        owner = self._owner()
        operation_label = clean_operation(operation)
        kind = holder_kind if holder_kind in _SESSION_DB_LOCK_KINDS else "direct"
        wait_started = time.monotonic()
        with owner._write_diag_lock:
            owner._write_waiter_count += 1
            queue_depth = owner._write_waiter_count
            owner_operation = owner._write_owner_operation or "-"
            owner_kind = owner._write_owner_kind or "-"
            owner_generation = owner._write_owner_generation
            owner_age_s = (
                max(0.0, wait_started - owner._write_owner_started)
                if owner._write_owner_started is not None
                else 0.0
            )

        try:
            if timeout == -1:
                acquired = self._raw.acquire(blocking)
            else:
                acquired = self._raw.acquire(blocking, timeout)
        except BaseException:
            with owner._write_diag_lock:
                owner._write_waiter_count -= 1
            raise
        if not acquired:
            with owner._write_diag_lock:
                owner._write_waiter_count -= 1
            return False, None

        acquired_at = time.monotonic()
        lock_wait = acquired_at - wait_started
        with owner._write_diag_lock:
            owner._write_waiter_count -= 1
            owner_transitions = owner._write_owner_generation - owner_generation
            last_owner_operation = (
                owner._write_last_owner_operation if owner_transitions > 0 else None
            ) or "-"
            last_owner_kind = (
                owner._write_last_owner_kind if owner_transitions > 0 else None
            ) or "-"
            if owner_operation != "-" or owner_transitions > 0:
                lock_holder = "attributed"
            elif lock_wait >= 0.001:
                lock_holder = "unattributed"
            else:
                lock_holder = "none"
            owner._write_owner_generation += 1
            owner._write_last_owner_operation = operation_label
            owner._write_last_owner_kind = kind
            owner._write_owner_operation = operation_label
            owner._write_owner_kind = kind
            owner._write_owner_started = acquired_at
            self._active = {
                "operation": operation_label,
                "holder_kind": kind,
                "wait": lock_wait,
                "hold_started": acquired_at,
                "queue_depth": queue_depth,
                "thread_id": threading.get_ident(),
            }
        return True, (
            lock_wait,
            queue_depth,
            owner_operation,
            owner_age_s,
            owner_transitions,
            last_owner_operation,
            lock_holder,
            owner_kind,
            last_owner_kind,
        )

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        operation = sys._getframe(1).f_code.co_name
        acquired, _ = self._acquire(
            operation,
            self._infer_kind(operation),
            blocking=blocking,
            timeout=timeout,
        )
        return acquired

    def release(self) -> None:
        owner = self._owner()
        released_at = time.monotonic()
        with owner._write_diag_lock:
            active = self._active
            if active is not None:
                self._active = None
                owner._write_owner_operation = None
                owner._write_owner_kind = None
                owner._write_owner_started = None
        self._raw.release()
        if active is None or active["holder_kind"] == "write":
            return
        hold_s = released_at - active["hold_started"]
        if (
            active["wait"] < owner._SLOW_LOCK_WAIT_WARN_S
            and hold_s < owner._SLOW_LOCK_HOLD_WARN_S
        ):
            return
        logger.warning(
            "SessionDB lock latency: operation=%s holder_kind=%s wait=%.3fs "
            "hold=%.3fs pid=%d thread_id=%d db_instance=%s queue_depth=%d",
            active["operation"],
            active["holder_kind"],
            active["wait"],
            hold_s,
            os.getpid(),
            active["thread_id"],
            owner._write_instance_id,
            active["queue_depth"],
        )

    def locked(self) -> bool:
        return self._raw.locked()

    def __enter__(self) -> _SessionDBAttributedLock:
        operation = sys._getframe(1).f_code.co_name
        acquired, _ = self._acquire(operation, self._infer_kind(operation))
        if not acquired:  # pragma: no cover - blocking acquisition cannot do this
            raise RuntimeError("failed to acquire SessionDB lock")
        return self

    def __exit__(self, exc_type, exc, tb) -> Literal[False]:
        self.release()
        return False

    @contextmanager
    def hold(self, operation: str, holder_kind: str):
        acquired, diagnostics = self._acquire(operation, holder_kind)
        if not acquired:  # pragma: no cover - blocking acquisition cannot do this
            raise RuntimeError("failed to acquire SessionDB lock")
        try:
            assert diagnostics is not None
            yield diagnostics
        finally:
            self.release()

    @contextmanager
    def hold_until(self, operation: str, holder_kind: str, *, deadline: float, site: Any = None):
        """``hold()`` bounded by *deadline*, as the writer mutex always is: a waiter that runs out of
        patience raises ``WriterMutexTimeout`` naming the holder instead of queueing forever, and the
        holder is published on ``_writer_owner`` for the same rate-limited owner log."""
        acquired, diagnostics = self._acquire(
            operation, holder_kind, timeout=max(0.0, deadline - time.monotonic())
        )
        owner = self._owner()
        if not acquired:
            _log_writer_owner(owner, site)
            raise WriterMutexTimeout(
                "database is locked (in-process state.db writer mutex exceeded write patience)"
            )
        owner._writer_owner = (threading.current_thread().name, site, time.monotonic())
        try:
            assert diagnostics is not None
            yield diagnostics
        finally:
            owner._writer_owner = None
            self.release()


def _current_session_key_for_admission() -> Optional[str]:
    """Best-effort session key for write-admission ordering.

    Prefers the session ContextVar (task-local, correct for concurrent
    gateway turns), falls back to the process env var (CLI single-session
    case). Never raises: ordering is best-effort when identity is unknown.
    """
    value = ""
    try:
        from gateway.session_context import get_session_env  # stdlib-only module

        value = get_session_env("HERMES_SESSION_KEY", "")
    except (ImportError, AttributeError, RuntimeError, TypeError):
        value = os.environ.get("HERMES_SESSION_KEY", "")
    return (value or "").strip() or None
