"""Retained restart and durable post-response session routing contracts."""

from __future__ import annotations

import json
import sqlite3
import logging

logger = logging.getLogger("gateway.session")
import threading
from contextlib import ExitStack
from copy import deepcopy
from typing import TYPE_CHECKING, Any, Optional

from gateway.session_lifecycle import _now

if TYPE_CHECKING:
    from gateway.session import SessionEntry, SessionStore


class SessionRetainedMixin:
    _key_revisions: dict[str, int]

    def _register_pending_routing_generation(self: SessionStore, generation: int) -> None:
        pending_lock = getattr(self, "_pending_routing_lock", None)
        if pending_lock is None:
            pending_lock = threading.Lock()
            self._pending_routing_lock = pending_lock
        with pending_lock:
            pending = getattr(self, "_pending_routing_generations", None)
            if pending is None:
                pending = set()
                self._pending_routing_generations = pending
            pending.add(generation)

    def _unregister_pending_routing_generation(self: SessionStore, generation: int) -> None:
        pending_lock = getattr(self, "_pending_routing_lock", None)
        if pending_lock is None:
            return
        with pending_lock:
            pending = getattr(self, "_pending_routing_generations", None)
            if pending is not None:
                pending.discard(generation)

    def _has_older_pending_routing_generation(self: SessionStore, generation: int) -> bool:
        pending_lock = getattr(self, "_pending_routing_lock", None)
        if pending_lock is None:
            return False
        with pending_lock:
            pending = getattr(self, "_pending_routing_generations", set())
            return any(candidate < generation for candidate in pending)

    def _reserve_retained_revision_locked(self: SessionStore, keys, *, full_snapshot=False):
        """Reserve a candidate's fences atomically, including registration failures. Lock held."""
        revisions = getattr(self, "_key_revisions", None)
        previous = {
            "generation": getattr(self, "_routing_generation", 0),
            "full": getattr(self, "_last_full_snapshot_generation", 0),
            "is_full": full_snapshot,
            "had_revisions": revisions is not None,
            "keys": {key: (revisions or {}).get(key) for key in keys},
        }
        revision = previous["generation"] + 1
        try:
            revision = self._bump_key_revision_locked(keys[0])
            for key in keys[1:]:
                self._key_revisions[key] = revision
            if full_snapshot:
                self._last_full_snapshot_generation = revision
            self._register_pending_routing_generation(revision)
        except BaseException:
            self._rollback_retained_revision_locked(revision, previous)
            self._unregister_pending_routing_generation(revision)
            raise
        return revision, previous

    def _rollback_retained_revision_locked(self: SessionStore, revision, previous):
        """Undo only this attempt's fences; never rewind a concurrent or committed write. Lock held."""
        revisions = getattr(self, "_key_revisions", None)
        if revisions is not None:
            for key, old_revision in previous["keys"].items():
                if revisions.get(key) == revision:
                    if old_revision is None:
                        revisions.pop(key)
                    else:
                        revisions[key] = old_revision
            if not previous["had_revisions"] and not revisions:
                del self._key_revisions
        fast = getattr(self, "_fast_persisted_entries", None) or {}
        durable_revision = max(
            getattr(self, "_persisted_routing_generation", 0),
            getattr(self, "_mirrored_routing_generation", 0),
            *(fast.get(key, (0, ""))[0] for key in previous["keys"]),
        )
        if durable_revision >= revision:
            return  # persistence may have committed before a later step raised
        if previous["is_full"] and getattr(self, "_last_full_snapshot_generation", 0) == revision:
            self._last_full_snapshot_generation = previous["full"]
        if self._routing_generation == revision:
            self._routing_generation = previous["generation"]

    def rebind_session_id(
        self: SessionStore,
        session_key: str,
        expected_session_id: str,
        new_session_id: str,
    ) -> bool:
        """CAS one routing binding and durably refresh its legacy mirror.

        Follow the candidate-write protocol, but persist a structural point
        snapshot so the legacy mirror follows the rotation too. The live entry
        is untouched until persistence succeeds: a False return or exception
        leaves its prior identity intact without exposing a tentative child.
        """
        with self._key_write_lock(session_key):
            self._ensure_loaded()
            while True:
                with self._lock:
                    entry = self._entries.get(session_key)
                    if entry is None:
                        return False
                    if entry.session_id == new_session_id:
                        return True
                    if entry.session_id != expected_session_id:
                        return False
                    observed = entry
                    candidate = deepcopy(entry.to_dict())
                    candidate["session_id"] = new_session_id
                    data = deepcopy(self._routing_data_locked())
                    data[session_key] = candidate
                    revision, previous = self._reserve_retained_revision_locked([session_key])
                try:
                    persisted = self._persist_routing_data(
                        data, revision, reason="rebind_session_id",
                        point_key=session_key, require_state_db=True)
                except BaseException:
                    with self._lock:
                        self._rollback_retained_revision_locked(revision, previous)
                    raise
                finally:
                    self._unregister_pending_routing_generation(revision)
                if not persisted:
                    with self._lock:
                        self._rollback_retained_revision_locked(revision, previous)
                    return False
                with self._lock:
                    current = self._entries.get(session_key)
                    if current is not observed or current.session_id != expected_session_id:
                        return False
                    key_rev = (getattr(self, "_key_revisions", None) or {}).get(session_key)
                    if (
                        key_rev != revision
                        or getattr(self, "_last_full_snapshot_generation", 0) > revision
                        or getattr(self, "_persisted_routing_generation", 0) > revision
                    ):
                        # A metadata write or full snapshot captured the old id
                        # while we saved: retry from its newer state.
                        continue
                    current.session_id = new_session_id
                    return True

    def mark_resume_pending_batch(
        self: SessionStore,
        session_keys: list[str],
        reason: str = "restart_timeout",
    ) -> list[str]:
        """Atomically mark multiple sessions resumable in one durable write.

        Shutdown may need to preserve many concurrent turns within one short
        deadline.  Per-key point saves can commit only an arbitrary prefix
        before that deadline expires, so this path persists one complete
        candidate snapshot off-lock, then publishes all markers together.
        Explicitly suspended sessions remain excluded.

        Returns the ordered unique keys that existed and were marked.
        """
        unique_keys = list(dict.fromkeys(session_keys))
        return self._persist_resume_markers(
            unique_keys, reason, persistence_reason="mark_resume_pending_batch", require_state_db=True)

    def _persist_resume_markers(
        self: SessionStore, session_keys, resume_reason, *, persistence_reason, require_state_db=False, cutoff=None,
    ) -> list[str]:
        """Commit one marker batch before publishing it; retry any snapshot whose owners changed."""
        self._ensure_loaded()
        with self._lock:
            keys = list(self._entries) if session_keys is None else session_keys
        # Deduplicate stripes (several keys may hash to one) and always take them in the same order.
        stripes = sorted({self._key_write_lock(key) for key in keys}, key=id)
        marked_at = _now()
        with ExitStack() as stack:
            for stripe in stripes:
                stack.enter_context(stripe)
            while True:
                with self._lock:
                    data, observed = self._resume_marker_candidates_locked(keys, resume_reason, marked_at, cutoff)
                    marked = list(observed)
                    if not marked:
                        return []
                    revision, previous = self._reserve_retained_revision_locked(marked, full_snapshot=True)
                try:
                    persisted = self._persist_resume_snapshot(
                        data, revision, marked, persistence_reason, require_state_db)
                    if not persisted:
                        raise RuntimeError("resume-marker batch was not persisted")
                    with self._lock:
                        if not self._retained_candidates_unchanged_locked(observed, revision):
                            continue
                        for entry, _original in observed.values():
                            entry.resume_pending = True
                            entry.resume_reason = resume_reason
                            entry.last_resume_marked_at = marked_at
                        return marked
                except BaseException:
                    with self._lock:
                        self._rollback_retained_revision_locked(revision, previous)
                    raise
                finally:
                    self._unregister_pending_routing_generation(revision)

    def _resume_marker_candidates_locked(self: SessionStore, keys, resume_reason, marked_at, cutoff):
        """Copy eligible entries and their previous values without publishing a marker. Lock held."""
        marked = [key for key in keys if (entry := self._entries.get(key)) is not None
                  and not entry.suspended and (cutoff is None or (
                      not entry.resume_pending and entry.updated_at >= cutoff))]
        if not marked:
            return {}, {}
        data = deepcopy(self._routing_data_locked())
        observed = {key: (self._entries[key], data[key]) for key in marked}
        for key in marked:
            data[key] = dict(data[key], resume_pending=True, resume_reason=resume_reason,
                             last_resume_marked_at=marked_at.isoformat())
        return data, observed

    def _retained_candidates_unchanged_locked(self: SessionStore, observed, revision) -> bool:
        """Revalidate owners, fields and persistence generations before batch publication. Lock held."""
        revisions = getattr(self, "_key_revisions", None) or {}
        return (getattr(self, "_last_full_snapshot_generation", 0) <= revision
                and getattr(self, "_persisted_routing_generation", 0) <= revision
                and all(self._entries.get(key) is entry and entry.to_dict() == original
                        and revisions.get(key) == revision for key, (entry, original) in observed.items()))

    def _persist_resume_snapshot(self: SessionStore, data, revision, marked, reason, require_state_db) -> bool:
        """Persist off-lock; a legacy-mirror interruption cannot undo a committed primary batch."""
        try:
            return self._persist_routing_data(data, revision, reason=reason, require_state_db=require_state_db)
        except BaseException:
            if not require_state_db or not self._resume_markers_committed(data, marked):
                raise
            logger.warning("gateway.session: resume markers committed before routing save interruption")
            return True

    def _resume_markers_committed(self: SessionStore, data, keys) -> bool:
        """Prove an interrupted batch reached the authoritative store, without taking ``_lock``."""
        try:
            store = self._routing_persistence
            if store is None:
                return False
            durable = store.routing.load_routing_entries(routing_scope=self._routing_scope())
            return all(json.loads(durable.get(key, "null")) == data[key] for key in keys)
        except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error):
            return False

    def peek_active_turn_token(self: SessionStore, session_key: str) -> Optional[str]:
        """Return the current active-turn token without mutating ownership."""
        if not session_key:
            return None
        self._ensure_loaded()
        with self._lock:
            entry = self._entries.get(session_key)
            return getattr(entry, "active_turn_token", None) if entry else None

    def load_durable_routing_entry(self: SessionStore, session_key: str) -> Optional[dict[str, Any]]:
        """Read one routing entry from state.db for post-action verification.

        The in-memory index is deliberately insufficient after a durable action:
        a failed/spooled write can leave it looking updated while a restart loses
        the mutation.  This narrow read is only used by the ordered worker.
        """
        if not session_key:
            return None
        try:
            store = self._routing_persistence
            if store is None:
                return None
            encoded = store.routing.load_routing_entries(routing_scope=self._routing_scope()).get(session_key)
            value = json.loads(encoded) if encoded else None
            return value if isinstance(value, dict) else None
        except (OSError, RuntimeError, ValueError, TypeError, sqlite3.Error):
            return None

    def set_expiry_finalized(
        self: SessionStore, entry: SessionEntry, *, clear_model_override: bool = True
    ) -> None:
        """Persist expiry finalization before publishing the entry's flags.

        The single-entry routing save leaves the legacy sessions.json mirror
        for structural saves. Session-row writes use the entry's owning profile.

        ``clear_model_override=False`` preserves the give-up path's original
        behavior (flag only, no override drop).
        """
        session_key, session_id = entry.session_key, entry.session_id
        with self._key_write_lock(session_key):
            self._ensure_loaded()
            while True:
                with self._lock:
                    current = self._entries.get(session_key)
                    if current is not entry or current.session_id != session_id:
                        return
                    candidate = deepcopy(current.to_dict())
                    candidate["expiry_finalized"] = True
                    if clear_model_override:
                        candidate["model_override"] = None
                    revision, previous = self._reserve_retained_revision_locked([session_key])
                try:
                    store = self._persistence_for_key(session_key)
                    if store is not None:
                        store.sessions.set_expiry_finalized(session_id)
                        # Upgrade recoverable cleanup ends so stale-route recovery
                        # cannot resurrect the expired history; explicit ends win.
                        store.sessions.promote_to_reset(session_id)
                    saved = self._save_entry(session_key, entry_data=candidate, revision=revision)
                except BaseException:
                    with self._lock:
                        self._rollback_retained_revision_locked(revision, previous)
                    raise
                finally:
                    self._unregister_pending_routing_generation(revision)
                with self._lock:
                    current = self._entries.get(session_key)
                    if current is not entry or current.session_id != session_id:
                        return
                    key_rev = (getattr(self, "_key_revisions", None) or {}).get(session_key)
                    if (
                        saved is False
                        or key_rev != revision
                        or getattr(self, "_last_full_snapshot_generation", 0) > revision
                        or getattr(self, "_persisted_routing_generation", 0) > revision
                    ):
                        continue
                    current.expiry_finalized = True
                    if clear_model_override:
                        current.model_override = None
                    return

    def suspend_recently_active(self: SessionStore, max_age_seconds: int = 120) -> int:
        """Mark recently-active sessions as resumable after an unexpected exit.

        Called on gateway startup after a crash or fast restart to preserve
        in-flight sessions instead of destroying their conversation history
        (#7536).  Only marks sessions updated within *max_age_seconds* to
        avoid touching long-idle sessions.  Sets ``resume_pending=True`` so
        the next incoming message on the same session_key auto-resumes from
        the existing transcript.

        Entries already flagged ``resume_pending=True`` are skipped.  Entries
        explicitly ``suspended=True`` (from /stop or stuck-loop escalation)
        are also skipped.  Terminal escalation for genuinely stuck sessions
        is still handled by the existing ``.restart_failure_counts`` counter
        (threshold 3), which runs after this method and sets ``suspended=True``.

        Returns the number of sessions marked resumable.
        """
        from datetime import timedelta

        cutoff = _now() - timedelta(seconds=max_age_seconds)
        return len(self._persist_resume_markers(
            None, "restart_interrupted", persistence_reason="suspend_recently_active", cutoff=cutoff))
