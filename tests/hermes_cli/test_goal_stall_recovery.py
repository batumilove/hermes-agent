"""Tests for conservative stalled-goal detection and safe bounded recovery (P1)."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hermes_cli.goals.manager import GoalState
from hermes_cli.goals.stall_recovery import (
    LiveSessionSample,
    RecoveryStatus,
    StallDisposition,
    audit_stalled_goals,
    classify_stalled_goal,
    probe_live_session_via_viewer,
    recover_stalled_goal,
)


class _FakeStateMeta:
    def __init__(self, initial: Optional[dict[str, str]] = None) -> None:
        self._data: dict[str, str] = dict(initial or {})

    def get(self, key: str) -> Optional[str]:
        return self._data.get(key)

    def set(self, key: str, value: str) -> None:
        self._data[key] = value

    def replace(self, key: str, expected: Optional[str], value: str) -> bool:
        if self._data.get(key) != expected:
            return False
        self._data[key] = value
        return True

    def list_prefix(self, prefix: str) -> list[Any]:
        return [SimpleNamespace(key=k, value=v) for k, v in self._data.items() if k.startswith(prefix)]


class _FakeStore:
    def __init__(
        self,
        *,
        meta: Optional[dict[str, str]] = None,
        sessions: Optional[dict[str, Any]] = None,
        messages: Optional[dict[str, list[Any]]] = None,
        admissions: Optional[list[Any]] = None,
        unknown_admissions: Optional[list[Any]] = None,
        has_barrier: bool = False,
        stranded_telegram_id: Optional[str] = None,
        delivery_obligations: Optional[list[dict[str, Any]]] = None,
        active_turn_leases: Optional[list[str]] = None,
        compression_lock_holder: Optional[str] = None,
        handoff: Optional[Any] = None,
    ) -> None:
        self.state_meta = _FakeStateMeta(meta)
        self._sessions = dict(sessions or {})
        self._messages = dict(messages or {})
        self._admissions = list(admissions or [])
        self._unknown_admissions = list(unknown_admissions or [])
        self.sessions = SimpleNamespace(get=lambda sid: self._sessions.get(str(sid)))
        self.messages = SimpleNamespace(
            read_transcript=lambda sid, _req: list(self._messages.get(str(sid), []))
        )
        self.admissions = SimpleNamespace(
            list=lambda session_id, pending_only=True: [
                r
                for r in self._admissions
                if (not pending_only or getattr(r, "status", None) in {"queued", "started"})
            ],
            list_unknown=lambda: list(self._unknown_admissions),
        )
        self.lineage = SimpleNamespace(conversation_root=lambda sid: str(sid), tip=lambda sid: str(sid))
        self.coordination = SimpleNamespace(
            has_post_response_barrier=lambda _k, _s=None: has_barrier,
            stranded_telegram_obligation_id=lambda _k, _s: stranded_telegram_id,
            list_delivery_obligations=lambda limit=50: tuple(delivery_obligations or ()),
            list_active_turn_lease_ids=lambda: tuple(active_turn_leases or ()),
            get_compression_lock_holder=lambda session_id: compression_lock_holder,
            get_handoff=lambda session_id: handoff,
        )


def _goal_json(now: float, **overrides: Any) -> str:
    defaults: dict[str, Any] = {
        "goal": "finish the migration",
        "status": "active",
        "turns_used": 2,
        "max_turns": 20,
        "created_at": now - 3600.0,
        "last_turn_at": now - 1200.0,
        "last_verdict": "continue",
        "last_reason": "step 2 done, step 3 next",
    }
    defaults.update(overrides)
    return GoalState(**defaults).to_json()


def _open_session(sid: str = "sess-1", *, ended_at: Optional[float] = None, metadata: Optional[dict[str, Any]] = None):
    return SimpleNamespace(id=sid, ended_at=ended_at, metadata=metadata or {})


def _route(sid: str = "sess-1", key: str = "agent:main:telegram:group:123", *, suspended: bool = False):
    return SimpleNamespace(session_id=sid, session_key=key, suspended=suspended)


def _msg(role: str, timestamp: float, content: str = "hi"):
    return SimpleNamespace(role=role, timestamp=timestamp, content=content, as_wire_row=lambda: {"role": role, "content": content})


def _live_idle(sid: str = "sess-1", *, epoch: int = 7, gen: int = 3, running: bool = False, pending: tuple = (), queue_held: bool = False) -> LiveSessionSample:
    return LiveSessionSample(
        stored_session_id=sid,
        running=running,
        pending=pending,
        queue_held=queue_held,
        authority_epoch=epoch,
        execution_generation=gen,
    )


def test_classify_recoverable_when_all_guards_and_fifo_pass():
    now = 1_700_000_000.0
    sid = "sess-1"
    store = _FakeStore(
        meta={f"goal:{sid}": _goal_json(now)},
        sessions={sid: _open_session(sid)},
        messages={sid: [_msg("user", now - 1500.0), _msg("assistant", now - 1200.0)]},
    )
    probes = [_live_idle(sid), _live_idle(sid)]
    record = classify_stalled_goal(
        store=store,
        session_id=sid,
        route_entry=_route(sid),
        live_probe=lambda: probes.pop(0),
        adapter_fifo_probe=lambda: True,
        now=now,
    )
    assert record.disposition is StallDisposition.RECOVERABLE
    assert record.reasons == ()
    assert record.turns_used == 2
    assert record.max_turns == 20
    assert record.sample_1 is not None and record.sample_2 is not None


def test_classify_viewer_only_without_fifo_probe_is_dry_run_candidate_only():
    now = 1_700_000_000.0
    sid = "sess-1"
    store = _FakeStore(
        meta={f"goal:{sid}": _goal_json(now)},
        sessions={sid: _open_session(sid)},
    )
    record = classify_stalled_goal(
        store=store,
        session_id=sid,
        route_entry=_route(sid),
        live_probe=lambda: _live_idle(sid),
        adapter_fifo_probe=None,
        now=now,
    )
    assert record.disposition is StallDisposition.DRY_RUN_CANDIDATE
    assert "adapter_fifo_unobserved" in record.reasons


@pytest.mark.parametrize(
    ("overrides", "expected_disp", "expected_reason"),
    [
        ({"status": "paused"}, StallDisposition.SKIP, "status_paused"),
        ({"status": "done"}, StallDisposition.SKIP, "status_done"),
        ({"last_verdict": "wait"}, StallDisposition.SKIP, "verdict_wait"),
        ({"last_verdict": None}, StallDisposition.SKIP, "verdict_none"),
        ({"turns_used": 20, "max_turns": 20}, StallDisposition.SKIP, "budget_exhausted"),
        ({"last_turn_at": 1_700_000_000.0 - 60.0}, StallDisposition.SKIP, "not_idle_enough"),
        ({"waiting_on_pid": 9999}, StallDisposition.SKIP, "waiting_on_barrier"),
        ({"waiting_on_session": "proc-1"}, StallDisposition.SKIP, "waiting_on_barrier"),
        ({"waiting_until": 1_700_000_000.0 + 300.0}, StallDisposition.SKIP, "waiting_on_barrier"),
        ({"waiting_on_delegations": 1}, StallDisposition.SKIP, "waiting_on_barrier"),
        ({"blocker_verify_pending": True}, StallDisposition.SKIP, "waiting_on_barrier"),
    ],
)
def test_classify_skips_non_stalled_goal_states(overrides, expected_disp, expected_reason):
    now = 1_700_000_000.0
    sid = "sess-1"
    store = _FakeStore(
        meta={f"goal:{sid}": _goal_json(now, **overrides)},
        sessions={sid: _open_session(sid)},
    )
    record = classify_stalled_goal(
        store=store,
        session_id=sid,
        route_entry=_route(sid),
        live_probe=lambda: _live_idle(sid),
        adapter_fifo_probe=lambda: True,
        now=now,
    )
    assert record.disposition is expected_disp
    assert expected_reason in record.reasons


def test_classify_fails_closed_on_corrupt_json_and_route_mismatch():
    now = 1_700_000_000.0
    store = _FakeStore(meta={"goal:sess-bad": "{not json"})
    rec = classify_stalled_goal(
        store=store,
        session_id="sess-bad",
        route_entry=_route("sess-bad"),
        live_probe=lambda: _live_idle("sess-bad"),
        adapter_fifo_probe=lambda: True,
        now=now,
    )
    assert rec.disposition is StallDisposition.FAIL_CLOSED
    assert "corrupt_goal_state" in rec.reasons

    store2 = _FakeStore(meta={"goal:sess-1": _goal_json(now)}, sessions={"sess-1": _open_session("sess-1")})
    rec2 = classify_stalled_goal(
        store=store2,
        session_id="sess-1",
        route_entry=_route("sess-newer"),
        live_probe=lambda: _live_idle("sess-1"),
        adapter_fifo_probe=lambda: True,
        now=now,
    )
    assert rec2.disposition is StallDisposition.FAIL_CLOSED
    assert "route_session_mismatch" in rec2.reasons


def test_classify_skips_newer_user_input_and_closed_session():
    now = 1_700_000_000.0
    sid = "sess-1"
    store = _FakeStore(
        meta={f"goal:{sid}": _goal_json(now)},
        sessions={sid: _open_session(sid)},
        messages={sid: [_msg("user", now - 600.0)]},  # newer than last_turn_at (now - 1200)
    )
    rec = classify_stalled_goal(
        store=store,
        session_id=sid,
        route_entry=_route(sid),
        live_probe=lambda: _live_idle(sid),
        adapter_fifo_probe=lambda: True,
        now=now,
    )
    assert rec.disposition is StallDisposition.SKIP
    assert "newer_user_input" in rec.reasons

    store_closed = _FakeStore(
        meta={f"goal:{sid}": _goal_json(now)},
        sessions={sid: _open_session(sid, ended_at=now - 100.0)},
    )
    rec_closed = classify_stalled_goal(
        store=store_closed,
        session_id=sid,
        route_entry=_route(sid),
        live_probe=lambda: _live_idle(sid),
        adapter_fifo_probe=lambda: True,
        now=now,
    )
    assert rec_closed.disposition is StallDisposition.SKIP
    assert "session_closed_or_missing" in rec_closed.reasons


def test_classify_fails_closed_on_barrier_delivery_lease_unknown_admission_and_side_effect():
    now = 1_700_000_000.0
    sid = "sess-1"
    key = "agent:main:telegram:group:123"

    # 1. Post-response barrier
    rec_barrier = classify_stalled_goal(
        store=_FakeStore(meta={f"goal:{sid}": _goal_json(now)}, sessions={sid: _open_session(sid)}, has_barrier=True),
        session_id=sid,
        route_entry=_route(sid, key),
        live_probe=lambda: _live_idle(sid),
        adapter_fifo_probe=lambda: True,
        now=now,
    )
    assert rec_barrier.disposition is StallDisposition.FAIL_CLOSED
    assert "outstanding_delivery_or_barrier" in rec_barrier.reasons

    # 2. Non-terminal delivery obligation for this route
    rec_deliv = classify_stalled_goal(
        store=_FakeStore(
            meta={f"goal:{sid}": _goal_json(now)},
            sessions={sid: _open_session(sid)},
            delivery_obligations=[{"session_key": key, "state": "failed", "obligation_id": "ob1"}],
        ),
        session_id=sid,
        route_entry=_route(sid, key),
        live_probe=lambda: _live_idle(sid),
        adapter_fifo_probe=lambda: True,
        now=now,
    )
    assert rec_deliv.disposition is StallDisposition.FAIL_CLOSED
    assert "outstanding_delivery_or_barrier" in rec_deliv.reasons

    # 3. Active turn lease
    rec_lease = classify_stalled_goal(
        store=_FakeStore(
            meta={f"goal:{sid}": _goal_json(now)},
            sessions={sid: _open_session(sid)},
            active_turn_leases=[sid],
        ),
        session_id=sid,
        route_entry=_route(sid, key),
        live_probe=lambda: _live_idle(sid),
        adapter_fifo_probe=lambda: True,
        now=now,
    )
    assert rec_lease.disposition is StallDisposition.FAIL_CLOSED
    assert "active_lease_or_lock" in rec_lease.reasons

    # 4. Unknown admission (real AdmissionRecord uses target_session_id)
    rec_unknown = classify_stalled_goal(
        store=_FakeStore(
            meta={f"goal:{sid}": _goal_json(now)},
            sessions={sid: _open_session(sid)},
            unknown_admissions=[SimpleNamespace(target_session_id=sid, status="unknown", admission_id="adm-1")],
        ),
        session_id=sid,
        route_entry=_route(sid, key),
        live_probe=lambda: _live_idle(sid),
        adapter_fifo_probe=lambda: True,
        now=now,
    )
    assert rec_unknown.disposition is StallDisposition.FAIL_CLOSED
    assert "unknown_admission" in rec_unknown.reasons

    # 5. Unconfirmed external side-effect marker on transcript row
    rec_side = classify_stalled_goal(
        store=_FakeStore(
            meta={f"goal:{sid}": _goal_json(now)},
            sessions={sid: _open_session(sid)},
            messages={sid: [SimpleNamespace(role="assistant", timestamp=now - 1200.0, effect_disposition="unknown")]},
        ),
        session_id=sid,
        route_entry=_route(sid, key),
        live_probe=lambda: _live_idle(sid),
        adapter_fifo_probe=lambda: True,
        now=now,
    )
    assert rec_side.disposition is StallDisposition.FAIL_CLOSED
    assert "unconfirmed_side_effect" in rec_side.reasons


def test_classify_twice_sampled_stability_and_fifo_check():
    now = 1_700_000_000.0
    sid = "sess-1"
    store = _FakeStore(meta={f"goal:{sid}": _goal_json(now)}, sessions={sid: _open_session(sid)})

    # Epoch/generation drift between sample 1 and sample 2 -> fail closed
    samples = [_live_idle(sid, epoch=7, gen=3), _live_idle(sid, epoch=7, gen=4)]
    rec_drift = classify_stalled_goal(
        store=store,
        session_id=sid,
        route_entry=_route(sid),
        live_probe=lambda: samples.pop(0),
        adapter_fifo_probe=lambda: True,
        now=now,
    )
    assert rec_drift.disposition is StallDisposition.FAIL_CLOSED
    assert "unstable_between_samples" in rec_drift.reasons

    # Adapter FIFO not empty -> skip
    rec_fifo = classify_stalled_goal(
        store=store,
        session_id=sid,
        route_entry=_route(sid),
        live_probe=lambda: _live_idle(sid),
        adapter_fifo_probe=lambda: False,
        now=now,
    )
    assert rec_fifo.disposition is StallDisposition.SKIP
    assert "adapter_fifo_not_empty" in rec_fifo.reasons

    # Live probe exception -> fail closed
    def _boom():
        raise RuntimeError("gateway unreachable")

    rec_err = classify_stalled_goal(
        store=store,
        session_id=sid,
        route_entry=_route(sid),
        live_probe=_boom,
        adapter_fifo_probe=lambda: True,
        now=now,
    )
    assert rec_err.disposition is StallDisposition.FAIL_CLOSED
    assert "live_probe_error" in rec_err.reasons


def test_audit_stalled_goals_scans_all_goal_rows_read_only():
    now = 1_700_000_000.0
    store = _FakeStore(
        meta={
            "goal:s1": _goal_json(now),
            "goal:s2": _goal_json(now, status="paused"),
            "other:k": "ignored",
        },
        sessions={"s1": _open_session("s1"), "s2": _open_session("s2")},
    )
    records = audit_stalled_goals(
        store=store,
        route_lookup=lambda sid: _route(sid),
        live_probe_for=lambda sid: (lambda: _live_idle(sid)),
        adapter_fifo_probe_for=lambda _key: (lambda: True),
        now=now,
    )
    by_sid = {r.session_id: r for r in records}
    assert set(by_sid) == {"s1", "s2"}
    assert by_sid["s1"].disposition is StallDisposition.RECOVERABLE
    assert by_sid["s2"].disposition is StallDisposition.SKIP


def test_recover_stalled_goal_dry_run_and_bounded_cas_recovery():
    now = 1_700_000_000.0
    sid = "sess-1"
    store = _FakeStore(meta={f"goal:{sid}": _goal_json(now)}, sessions={sid: _open_session(sid)})
    rec = classify_stalled_goal(
        store=store,
        session_id=sid,
        route_entry=_route(sid),
        live_probe=lambda: _live_idle(sid),
        adapter_fifo_probe=lambda: True,
        now=now,
    )
    admitted: list[tuple[str, str]] = []

    # 1. Dry-run never admits
    dry = recover_stalled_goal(
        store=store,
        record=rec,
        admit_fn=lambda req_id, prompt: admitted.append((req_id, prompt)),
        dry_run=True,
        now=now,
    )
    assert dry.status is RecoveryStatus.DRY_RUN
    assert admitted == []

    # 2. Live guarded recovery admits with stable request_id and increments recovery_attempts
    out = recover_stalled_goal(
        store=store,
        record=rec,
        admit_fn=lambda req_id, prompt: admitted.append((req_id, prompt)),
        dry_run=False,
        now=now,
        max_attempts=2,
        cooldown_seconds=300.0,
    )
    assert out.status is RecoveryStatus.RECOVERED
    assert len(admitted) == 1
    assert admitted[0][0].startswith(f"goal-recovery:{sid}:")

    # 3. Immediate second call within cooldown is refused
    cool = recover_stalled_goal(
        store=store,
        record=rec,
        admit_fn=lambda req_id, prompt: admitted.append((req_id, prompt)),
        dry_run=False,
        now=now + 10.0,
        max_attempts=2,
        cooldown_seconds=300.0,
    )
    assert cool.status is RecoveryStatus.COOLDOWN
    assert len(admitted) == 1

    # 4. After cooldown, second attempt succeeds; third exceeds max_attempts
    out2 = recover_stalled_goal(
        store=store,
        record=rec,
        admit_fn=lambda req_id, prompt: admitted.append((req_id, prompt)),
        dry_run=False,
        now=now + 400.0,
        max_attempts=2,
        cooldown_seconds=300.0,
    )
    assert out2.status is RecoveryStatus.RECOVERED
    assert len(admitted) == 2

    exhausted = recover_stalled_goal(
        store=store,
        record=rec,
        admit_fn=lambda req_id, prompt: admitted.append((req_id, prompt)),
        dry_run=False,
        now=now + 900.0,
        max_attempts=2,
        cooldown_seconds=300.0,
    )
    assert exhausted.status is RecoveryStatus.BUDGET_EXHAUSTED
    assert len(admitted) == 2


def test_recover_stalled_goal_refuses_dry_run_candidate_and_concurrent_change():
    now = 1_700_000_000.0
    sid = "sess-1"
    store = _FakeStore(meta={f"goal:{sid}": _goal_json(now)}, sessions={sid: _open_session(sid)})
    rec_candidate = classify_stalled_goal(
        store=store,
        session_id=sid,
        route_entry=_route(sid),
        live_probe=lambda: _live_idle(sid),
        adapter_fifo_probe=None,
        now=now,
    )
    admitted: list[Any] = []
    out = recover_stalled_goal(
        store=store,
        record=rec_candidate,
        admit_fn=lambda req_id, prompt: admitted.append((req_id, prompt)),
        dry_run=False,
        now=now,
    )
    assert out.status is RecoveryStatus.REFUSED
    assert admitted == []

    # Concurrent pause between classify and recover -> refused (CAS / state check)
    rec_ok = classify_stalled_goal(
        store=store,
        session_id=sid,
        route_entry=_route(sid),
        live_probe=lambda: _live_idle(sid),
        adapter_fifo_probe=lambda: True,
        now=now,
    )
    store.state_meta.set(f"goal:{sid}", _goal_json(now, status="paused"))
    out_stale = recover_stalled_goal(
        store=store,
        record=rec_ok,
        admit_fn=lambda req_id, prompt: admitted.append((req_id, prompt)),
        dry_run=False,
        now=now,
    )
    assert out_stale.status is RecoveryStatus.REFUSED
    assert admitted == []


@pytest.mark.asyncio
async def test_probe_live_session_via_viewer_uses_discovered_endpoint_and_omit_messages(tmp_path):
    from hermes_cli.gateway_client import GatewayClient

    home = tmp_path / "profile-a"
    home.mkdir()
    fake_ep = SimpleNamespace(profile_id="profile-a", home=str(home))
    fake_client = MagicMock(spec=GatewayClient)
    fake_client.rpc = AsyncMock(
        return_value={
            "stored_session_id": "sess-1",
            "running": False,
            "pending": [],
            "queue_held": False,
            "authority_epoch": 11,
            "execution_generation": 4,
        }
    )

    class _Ctx:
        async def __aenter__(self):
            return fake_client

        async def __aexit__(self, *args):
            return False

    with (
        patch("hermes_cli.gateway_runtime.discover_gateway_endpoint", return_value=SimpleNamespace(endpoint=fake_ep)) as disc,
        patch("hermes_cli.gateway_client.connect_gateway", return_value=_Ctx()) as conn,
    ):
        sample = await probe_live_session_via_viewer(home, "sess-1", expected_profile_id="profile-a")

    disc.assert_called_once_with(home)
    conn.assert_called_once_with(endpoint=fake_ep)
    fake_client.rpc.assert_awaited_once_with("session.resume", session_id="sess-1", omit_messages=True)
    assert sample.stored_session_id == "sess-1"
    assert sample.running is False
    assert sample.pending == ()
    assert sample.queue_held is False
    assert sample.authority_epoch == 11
    assert sample.execution_generation == 4


def test_real_sqlite_store_classify_and_recover_first_attempt(tmp_path):
    """Exercise classify_stalled_goal and recover_stalled_goal against a real SQLite Persistence
    store (catches real repo API & replace() contracts that in-memory fakes can mask)."""
    from persistence.core.identity import SessionId
    from persistence_assembly import open_persistence, profile_scope

    home = tmp_path / ".hermes"
    home.mkdir()
    store = open_persistence(profile_scope(home=home), eager=True)
    try:
        now = 1_700_000_000.0
        sid = "real-sqlite-sess-1"
        store.sessions.create_exclusive(
            SessionId(sid),
            source="telegram",
        )
        store.state_meta.set(f"goal:{sid}", _goal_json(now))

        rec = classify_stalled_goal(
            store=store,
            session_id=sid,
            route_entry=_route(sid),
            live_probe=lambda: _live_idle(sid),
            adapter_fifo_probe=lambda: True,
            now=now,
        )
        assert rec.disposition is StallDisposition.RECOVERABLE

        admitted: list[tuple[str, str]] = []
        out1 = recover_stalled_goal(
            store=store,
            record=rec,
            admit_fn=lambda req_id, prompt: admitted.append((req_id, prompt)),
            dry_run=False,
            now=now,
            max_attempts=2,
            cooldown_seconds=300.0,
        )
        assert out1.status is RecoveryStatus.RECOVERED
        assert len(admitted) == 1

        cool = recover_stalled_goal(
            store=store,
            record=rec,
            admit_fn=lambda req_id, prompt: admitted.append((req_id, prompt)),
            dry_run=False,
            now=now + 30.0,
            max_attempts=2,
            cooldown_seconds=300.0,
        )
        assert cool.status is RecoveryStatus.COOLDOWN
    finally:
        store.close()

