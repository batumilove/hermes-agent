"""In-memory final receipts and ordered actions, serialized by the store's verb lock.

Build and validate the entire immutable receipt before publishing either table.
Attempt and owner guards prevent a stale producer from settling a newer claim.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
from typing import Any, Optional

from agent.redact import redact_sensitive_text
from gateway import status
from persistence.authority.coordination import FinalDeliveryBarrier, PostResponseAction


def _hash(value: str) -> str:
    return hashlib.sha256(str(value).encode("utf-8", "replace")).hexdigest()


def _owner_stamp() -> tuple[int, Optional[int]]:
    pid = os.getpid()
    try:
        return pid, status.get_process_start_time(pid)
    except (OSError, RuntimeError, ValueError, TypeError, OverflowError):
        return pid, None


def _owner_alive(pid: Any, started_at: Any) -> bool:
    if not pid:
        return False
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    try:
        current = status.get_process_start_time(pid)
    except (OSError, RuntimeError, ValueError, TypeError, OverflowError):
        current = None
    try:
        if current is None:
            return bool(status._pid_exists(pid))
        return (started_at is None or int(current) == int(started_at)) and status._pid_exists(pid)
    except (OSError, RuntimeError, ValueError, TypeError, OverflowError):
        return True


def _finalizable(row: Optional[dict[str, Any]]) -> bool:
    return row is not None and (
        row["state"] == "delivered"
        or (row["state"] == "abandoned" and row["last_error"] in {"chat not found", "bot blocked"})
    )


def _action(row: dict[str, Any]) -> PostResponseAction:
    return PostResponseAction(
        **{key: row[key] for key in (
            "obligation_id", "ordinal", "action_key", "action_kind", "session_key_hash",
            "session_lineage_hash", "state", "attempts", "owner_pid", "owner_started_at", "next_retry_at")},
        session_identifier=row["session_identifier_payload"], payload=json.loads(row["payload_json"]),
        claim_attempt=row["attempts"],
    )


class PostResponseLedger:
    """The host supplies profile-bound ``_table`` and ``_obligations`` storage."""

    def _actions(self) -> dict[str, dict[str, Any]]:
        return self._table("gateway_post_response_actions")

    def create_final_delivery_and_barrier(
        self, *, obligation_id: str, session_key: str, platform: str, chat_id: str,
        thread_id: Optional[str], content: str, actions: list[dict[str, Any]],
        session_lineage: Optional[str] = None, adapter_profile: Optional[str] = None,
        routing_metadata: Optional[dict[str, Any]] = None,
        turn_token: Optional[str] = None,
    ) -> FinalDeliveryBarrier:
        content = redact_sensitive_text(content)
        session_key = str(session_key)
        lineage = str(session_key if session_lineage is None else session_lineage)
        now = time.time()
        staged = []
        for ordinal, action in enumerate(actions):
            if not isinstance(action, dict):
                raise ValueError("post-response action must be a mapping")
            kind = str(action.get("action_kind", action.get("kind", "")))
            if not kind:
                raise ValueError("post-response action kind must not be empty")
            payload = json.dumps(action.get("payload", {}), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            staged.append(dict(
                obligation_id=str(obligation_id), ordinal=ordinal,
                action_key=_hash("\x1f".join((str(obligation_id), str(ordinal), kind, payload))),
                action_kind=kind, payload_json=payload, session_key_hash=_hash(session_key),
                session_lineage_hash=_hash(lineage), session_identifier_payload=session_key,
                session_lineage_payload=lineage, state="pending", attempts=0,
                owner_pid=None, owner_started_at=None, next_retry_at=None, last_error=None,
                created_at=now, updated_at=now,
            ))
        expected = dict(session_key=session_key, platform=str(platform), chat_id=str(chat_id),
                        thread_id=str(thread_id) if thread_id is not None else None,
                        content=str(content), adapter_profile=adapter_profile)
        existing = self._obligations().get(obligation_id)
        if existing is not None:
            if (any(existing[key] != value for key, value in expected.items())
                    or json.loads(existing.get("routing_metadata") or "{}") != (routing_metadata or {})
                    or existing.get("turn_token") != (str(turn_token) if turn_token else None)):
                raise ValueError("existing delivery obligation does not match retry")
            actual = sorted((row for row in self._actions().values() if row["obligation_id"] == obligation_id),
                            key=lambda row: row["ordinal"])
            identity = ("ordinal", "action_key", "action_kind", "payload_json", "session_key_hash",
                        "session_lineage_hash", "session_identifier_payload", "session_lineage_payload")
            if [tuple(row[key] for key in identity) for row in actual] != [tuple(row[key] for key in identity) for row in staged]:
                raise ValueError("existing post-response action set does not match retry")
        else:
            keys = [row["action_key"] for row in staged]
            if len(set(keys)) != len(keys) or any(key in self._actions() for key in keys):
                raise ValueError("post-response action identity collision")
            pid, started = _owner_stamp()
            self._obligations()[obligation_id] = dict(
                obligation_id=obligation_id, **expected, state="pending", attempts=0,
                created_at=now, updated_at=now, owner_pid=pid, owner_started_at=started,
                last_error=None, routing_metadata=json.dumps(routing_metadata, sort_keys=True) if routing_metadata else None,
                turn_token=str(turn_token) if turn_token else None,
            )
            self._actions().update({row["action_key"]: row for row in staged})
        return FinalDeliveryBarrier(str(obligation_id), tuple(row["action_key"] for row in staged))

    def _barriers(self, session_key: str, session_lineage: Optional[str]) -> list[dict[str, Any]]:
        key_hash = _hash(session_key)
        lineage_hash = _hash(session_key if session_lineage is None else session_lineage)
        return [row for row in self._actions().values() if row["state"] != "done"
                and (row["session_key_hash"] == key_hash or row["session_lineage_hash"] == lineage_hash)]

    def has_post_response_barrier(self, session_key: str, session_lineage: Optional[str] = None) -> bool:
        return bool(self._barriers(session_key, session_lineage))

    def stranded_telegram_obligation_id(self, session_key: str, session_lineage: str) -> Optional[str]:
        stranded = []
        for action in self._barriers(session_key, session_lineage):
            if action["action_kind"] != "finalize_turn" or action["state"] != "pending":
                continue
            row = self._obligations().get(action["obligation_id"])
            if (row and row["platform"] == "telegram" and row["state"] == "abandoned"
                    and row["last_error"] in {"send_path_degraded", "operator_retry_outcome_uncertain",
                                              "recovery_send_cancelled"}):
                stranded.append((row["created_at"], row["obligation_id"]))
        return min(stranded)[1] if stranded else None

    def post_response_finalization_ready(self, session_key: str, session_lineage: str) -> bool:
        return all(_finalizable(self._obligations().get(row["obligation_id"]))
                   for row in self._barriers(session_key, session_lineage))

    def mark_final_delivery_attempting(self, obligation_id: str) -> bool:
        row = self._obligations().get(str(obligation_id))
        if row is None or row["state"] != "pending":
            return False
        row.update(state="attempting", updated_at=time.time(), attempts=row["attempts"] + 1, last_error=None)
        return True

    def settle_final_delivery(
        self, obligation_id: str, *, delivered: bool, error: str = "",
        operational_error: Optional[str] = None, expected_attempts: Optional[int] = None,
    ) -> bool:
        token = "sha256:" + _hash(error or "")
        if operational_error in {"send_path_degraded", "chat not found", "bot blocked"}:
            token = operational_error
        elif str(operational_error or "").startswith("flood_control:"):
            try:
                delay = float(operational_error.split(":", 1)[1])
            except (ValueError, TypeError):
                delay = math.nan
            if math.isfinite(delay) and 0 < delay <= 900:
                token = f"flood_control:{delay:g}"
        row = self._obligations().get(str(obligation_id))
        if (row is None or row["state"] != "attempting"
                or (row["owner_pid"], row["owner_started_at"]) != _owner_stamp()
                or (expected_attempts is not None and row["attempts"] != expected_attempts)):
            return False
        state = "abandoned" if token in {"chat not found", "bot blocked"} else "failed"
        row.update(state="delivered" if delivered else state, updated_at=time.time(), last_error=None if delivered else token)
        return True

    def is_final_delivery_delivered(self, obligation_id: str) -> bool:
        row = self._obligations().get(str(obligation_id))
        return row is not None and row["state"] == "delivered"

    def is_final_delivery_finalizable(self, obligation_id: str) -> bool:
        return _finalizable(self._obligations().get(str(obligation_id)))

    def _ready_candidates(self, now: float) -> list[dict[str, Any]]:
        first = {}
        for row in self._actions().values():
            if row["state"] != "done":
                oid = row["obligation_id"]
                if oid not in first or row["ordinal"] < first[oid]["ordinal"]:
                    first[oid] = row
        candidates = [row for row in first.values()
                      if (row["action_kind"] != "finalize_turn" or _finalizable(self._obligations().get(row["obligation_id"])))
                      and (row["state"] == "running" or (row["state"] in {"pending", "failed"}
                           and (row["next_retry_at"] is None or row["next_retry_at"] <= now)))]
        candidates.sort(key=lambda row: (row["state"] == "running", row["obligation_id"], row["ordinal"]))
        return [row for row in candidates[:2000] if row["state"] != "running"
                or not _owner_alive(row["owner_pid"], row["owner_started_at"])]

    def list_ready_post_response_actions(self, *, limit: int = 20, now: Optional[float] = None) -> list[PostResponseAction]:
        limit = max(0, min(int(limit), 100))
        return [_action(row) for row in self._ready_candidates(time.time() if now is None else float(now))[:limit]]

    def claim_ready_post_response_actions(
        self, *, limit: int = 20, now: Optional[float] = None, max_attempts: int = 3,
    ) -> list[PostResponseAction]:
        now = time.time() if now is None else float(now)
        limit = max(0, min(int(limit), 100))
        if not limit:
            return []
        owner_pid, owner_started_at = _owner_stamp()
        claimed = []
        for row in self._ready_candidates(now):
            if row["attempts"] >= max(1, int(max_attempts)):
                row.update(state="blocked", owner_pid=None, owner_started_at=None, next_retry_at=None, updated_at=now)
                continue
            row.update(state="running", owner_pid=owner_pid, owner_started_at=owner_started_at,
                       attempts=row["attempts"] + 1, next_retry_at=None, last_error=None, updated_at=now)
            claimed.append(_action(row))
            if len(claimed) >= limit:
                break
        return claimed

    def _owned_action(self, action_key: str, claimed_attempt: int, owner_pid: Optional[int],
                      owner_started_at: Optional[int]) -> Optional[dict[str, Any]]:
        if owner_pid is None:
            owner_pid, owner_started_at = _owner_stamp()
        row = self._actions().get(action_key)
        if (row is None or row["state"] != "running" or row["attempts"] != int(claimed_attempt)
                or (row["owner_pid"], row["owner_started_at"]) != (owner_pid, owner_started_at)):
            return None
        return row

    def complete_post_response_action(
        self, action_key: str, *, claimed_attempt: int, owner_pid: Optional[int] = None,
        owner_started_at: Optional[int] = None, now: Optional[float] = None,
    ) -> bool:
        row = self._owned_action(action_key, claimed_attempt, owner_pid, owner_started_at)
        if row is None:
            return False
        row.update(state="done", owner_pid=None, owner_started_at=None, next_retry_at=None,
                   last_error=None, updated_at=time.time() if now is None else float(now))
        return True

    def fail_post_response_action(
        self, action_key: str, *, claimed_attempt: int, owner_pid: Optional[int] = None,
        owner_started_at: Optional[int] = None, error: Any = "", now: Optional[float] = None,
        max_attempts: int = 3,
    ) -> bool:
        row = self._owned_action(action_key, claimed_attempt, owner_pid, owner_started_at)
        if row is None:
            return False
        now = time.time() if now is None else float(now)
        terminal = row["attempts"] >= max(1, int(max_attempts))
        delay = min(60.0, 2 ** min(max(0, row["attempts"] - 1), 60))
        row.update(state="blocked" if terminal else "failed", owner_pid=None, owner_started_at=None,
                   next_retry_at=None if terminal else now + delay,
                   last_error="sha256:" + _hash(str(error or "")) if str(error or "") else None, updated_at=now)
        return True

    def get_post_response_barrier_diagnostics(self, obligation_id: str) -> list[dict[str, Any]]:
        rows = sorted((row for row in self._actions().values() if row["obligation_id"] == str(obligation_id)),
                      key=lambda row: row["ordinal"])
        return [{key: row[key] for key in ("obligation_id", "ordinal", "action_kind", "state", "attempts", "last_error")}
                for row in rows]
