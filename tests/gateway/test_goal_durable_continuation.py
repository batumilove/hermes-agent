"""Tests for durable goal continuation through restart, crash, and transient failure (P2)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.run_goal_continuation import (
    dispatch_goal_continuation,
    recover_pending_goal_continuations,
)
from gateway.session import SessionEntry, SessionSource, build_session_key
from hermes_cli.goals import manager as goals
from hermes_cli.goals.manager import (
    GoalManager,
    PendingGoalContinuation,
    goal_continuation_identity,
    list_pending_goal_continuations,
)
from persistence.core.errors import AuthorityRefusal


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(str(home))
    goals._DB_CACHE.clear()
    goals._get_session_db()
    yield home
    try:
        reset_hermes_home_override(token)
    except Exception:
        pass
    goals._DB_CACHE.clear()


def _telegram_source(chat_id: str = "1001", thread_id: str = "42") -> SessionSource:
    return SessionSource(
        platform=Platform.TELEGRAM,
        user_id="U1",
        chat_id=chat_id,
        user_name="tester",
        chat_type="group",
        thread_id=thread_id,
    )


class _TestRunner(GatewayRunner):
    """Minimal GatewayRunner subclass with writable persistence for unit tests."""

    persistence: Any = None


def _make_entry(src: SessionSource, sid: str = "sess-goal-1") -> SessionEntry:
    key = build_session_key(src)
    return SessionEntry(
        session_key=key,
        session_id=sid,
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=src.platform,
        chat_type=src.chat_type,
        origin=src,
    )


def test_evaluate_after_turn_persists_pending_continuation_and_clears_on_lifecycle(hermes_home):
    sid = "sess-p2-lifecycle"
    mgr = GoalManager(sid, default_max_turns=5)
    mgr.set("complete all milestones")

    with patch(
        "hermes_cli.goals.manager.judge_goal",
        return_value=("continue", "milestone 1 done, 2 left", False, None, False),
    ):
        decision = mgr.evaluate_after_turn("completed milestone 1")

    assert decision["should_continue"] is True
    reloaded = GoalManager(sid).state
    assert reloaded is not None
    assert reloaded.pending_continuation is not None
    expected_id = goal_continuation_identity(sid, reloaded.created_at, reloaded.turns_used)
    assert reloaded.pending_continuation.identity == expected_id
    assert reloaded.pending_continuation.prompt == decision["continuation_prompt"]
    assert reloaded.pending_continuation.admitted is False
    assert len(list_pending_goal_continuations()) == 1

    # Pause clears pending continuation
    mgr.pause("user-paused")
    assert GoalManager(sid).state.pending_continuation is None
    assert list_pending_goal_continuations() == []

    # Resume + new continue persists fresh identity
    mgr.resume(reset_budget=False)
    with patch(
        "hermes_cli.goals.manager.judge_goal",
        return_value=("continue", "still working", False, None, False),
    ):
        mgr.evaluate_after_turn("milestone 2 done")
    assert GoalManager(sid).state.pending_continuation is not None

    # Replacement clears previous pending continuation
    mgr.set("brand new objective")
    assert GoalManager(sid).state.pending_continuation is None

    # Budget exhaustion does NOT persist pending continuation
    mgr.set("one shot", max_turns=1)
    with patch(
        "hermes_cli.goals.manager.judge_goal",
        return_value=("continue", "more needed", False, None, False),
    ):
        dec_budget = mgr.evaluate_after_turn("did partial work")
    assert dec_budget["status"] == "paused"
    assert GoalManager(sid).state.pending_continuation is None


@pytest.mark.asyncio
async def test_dispatch_uses_authoritative_admission_with_stable_id_and_is_idempotent(hermes_home):
    src = _telegram_source()
    entry = _make_entry(src, "sess-p2-auth")
    mgr = GoalManager(entry.session_id)
    mgr.set("ship durable continuation")
    with patch(
        "hermes_cli.goals.manager.judge_goal",
        return_value=("continue", "next step", False, None, False),
    ):
        mgr.evaluate_after_turn("step 1 complete")
    pending = GoalManager(entry.session_id).state.pending_continuation
    assert pending is not None

    adapter = SimpleNamespace(_pending_messages={}, _active_sessions={})
    admitted_ids: list[str] = []

    async def fake_admit(runner, adp, s, text, producer, metadata=None, *, request_id=None, replay=None, **_kw):
        assert producer == "goal-continuation"
        assert request_id == pending.identity
        # A later turn in the same round shares this wake. A budget reset or
        # session rotation needs a distinct wake, even with the same prompt.
        def waiting(sid, round_number):
            identity = goal_continuation_identity(sid, mgr.state.created_at, mgr.state.turns_used + 1, round_number)
            return _kw["coalesce"](SimpleNamespace(
                principal_id="automation:" + entry.session_key,
                request_id=json.dumps([producer, entry.session_key, identity]), payload={"text": text},
            ))

        assert waiting(entry.session_id, mgr.state.round)
        assert not waiting(entry.session_id, mgr.state.round + 1)
        assert not waiting("different-session", mgr.state.round)
        admitted_ids.append(request_id)
        if replay is not None:
            replay.created = len(admitted_ids) == 1
        return True

    runner = object.__new__(_TestRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="x")})
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner.session_store = MagicMock()
    runner.session_store._generate_session_key.return_value = entry.session_key
    runner.session_store.lookup_by_session_id.return_value = entry
    runner.persistence = SimpleNamespace(
        coordination=SimpleNamespace(
            has_post_response_barrier=lambda _k, _s=None: False,
            stranded_telegram_obligation_id=lambda _k, _s: None,
        )
    )
    runner._send_goal_status_notice = AsyncMock()
    runner._running_agents = {}

    fake_authority = SimpleNamespace(profile_id="default", logical_owner=lambda sid: sid)

    with (
        patch("gateway.session_authorities.active_authority", return_value=fake_authority),
        patch("gateway.session_automation.admit_route_wake", side_effect=fake_admit),
    ):
        outcome = await dispatch_goal_continuation(
            runner, session_entry=entry, source=src, mgr=GoalManager(entry.session_id), pending=pending
        )
        assert outcome == "admitted"
        assert GoalManager(entry.session_id).state.pending_continuation.admitted is True

        # Re-dispatching the same identity after a simulated crash-before-mark still uses same request_id
        outcome2 = await dispatch_goal_continuation(
            runner, session_entry=entry, source=src, mgr=GoalManager(entry.session_id), pending=pending
        )
        assert outcome2 == "admitted"
        assert admitted_ids == [pending.identity, pending.identity]


@pytest.mark.asyncio
async def test_transient_failures_backoff_then_permanent_pause_with_actionable_notice(hermes_home):
    src = _telegram_source()
    entry = _make_entry(src, "sess-p2-backoff")
    mgr = GoalManager(entry.session_id)
    mgr.set("ship it")
    with patch(
        "hermes_cli.goals.manager.judge_goal",
        return_value=("continue", "next step", False, None, False),
    ):
        mgr.evaluate_after_turn("partial")

    # Lower max_attempts to 2 for deterministic test
    st = GoalManager(entry.session_id).state
    st.pending_continuation.max_attempts = 2
    goals.save_goal(entry.session_id, st)

    adapter = SimpleNamespace(_pending_messages={}, _active_sessions={})
    runner = object.__new__(_TestRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="x")})
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner.session_store = MagicMock()
    runner.session_store._generate_session_key.return_value = entry.session_key
    runner.persistence = SimpleNamespace(
        coordination=SimpleNamespace(
            has_post_response_barrier=lambda _k, _s=None: False,
            stranded_telegram_obligation_id=lambda _k, _s: None,
        )
    )
    runner._send_goal_status_notice = AsyncMock()
    runner._running_agents = {}
    fake_authority = SimpleNamespace(profile_id="default", logical_owner=lambda sid: sid)

    async def fail_transient(*_a, **_kw):
        raise AuthorityRefusal("draining", detail="maintenance drain")

    with (
        patch("gateway.session_authorities.active_authority", return_value=fake_authority),
        patch("gateway.session_automation.admit_route_wake", side_effect=fail_transient),
    ):
        out1 = await dispatch_goal_continuation(
            runner,
            session_entry=entry,
            source=src,
            mgr=GoalManager(entry.session_id),
            pending=GoalManager(entry.session_id).state.pending_continuation,
            now=1000.0,
        )
        assert out1 == "deferred"
        st1 = GoalManager(entry.session_id).state
        assert st1.status == "active"
        assert st1.pending_continuation.attempts == 1
        assert st1.pending_continuation.next_attempt_at > 1000.0
        runner._send_goal_status_notice.assert_not_awaited()

        out2 = await dispatch_goal_continuation(
            runner,
            session_entry=entry,
            source=src,
            mgr=GoalManager(entry.session_id),
            pending=st1.pending_continuation,
            now=2000.0,
        )
        assert out2 == "paused_permanent"
        st2 = GoalManager(entry.session_id).state
        assert st2.status == "paused"
        assert st2.pending_continuation is None
        assert "draining" in (st2.paused_reason or "")
        runner._send_goal_status_notice.assert_awaited_once()
        notice = runner._send_goal_status_notice.await_args.args[1]
        assert "/goal resume" in notice


@pytest.mark.asyncio
async def test_watcher_recovers_after_crash_yields_to_human_and_fails_closed_on_unknown_admission(hermes_home):
    src = _telegram_source()
    entry = _make_entry(src, "sess-p2-recover")
    mgr = GoalManager(entry.session_id)
    mgr.set("finish report")
    with patch(
        "hermes_cli.goals.manager.judge_goal",
        return_value=("continue", "keep going", False, None, False),
    ):
        mgr.evaluate_after_turn("draft ready")
    pending = GoalManager(entry.session_id).state.pending_continuation
    assert pending is not None

    adapter = SimpleNamespace(_pending_messages={}, _active_sessions={})
    runner = object.__new__(_TestRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="x")})
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner.session_store = MagicMock()
    runner.session_store._generate_session_key.return_value = entry.session_key
    runner.session_store.lookup_by_session_id.return_value = entry
    runner._restored_source = lambda e: e.origin
    runner._prime_revived_route = lambda adp, s: None
    runner._send_goal_status_notice = AsyncMock()
    runner._running_agents = {}
    runner.persistence = SimpleNamespace(
        coordination=SimpleNamespace(
            has_post_response_barrier=lambda _k, _s=None: False,
            stranded_telegram_obligation_id=lambda _k, _s: None,
        )
    )

    admissions_rows: list[Any] = []
    fake_store = SimpleNamespace(
        admissions=SimpleNamespace(list=lambda session_id, pending_only=True: list(admissions_rows))
    )
    fake_authority = SimpleNamespace(profile_id="default", logical_owner=lambda sid: sid)

    # 1. Human input buffered in adapter -> watcher yields without burning attempts
    adapter._pending_messages[entry.session_key] = MessageEvent(
        text="wait, do X instead", message_type=MessageType.TEXT, source=src
    )
    with (
        patch("gateway.session_authorities.active_authority", return_value=fake_authority),
        patch("gateway.session_persistence.authority_persistence", return_value=fake_store),
        patch("gateway.session_automation.admit_route_wake", new_callable=AsyncMock) as admit_mock,
    ):
        results = await recover_pending_goal_continuations(runner, now=5000.0)
        assert results == [(entry.session_id, "deferred_human_priority")]
        admit_mock.assert_not_awaited()
        assert GoalManager(entry.session_id).state.pending_continuation.attempts == 0

    # 2. Human buffer clears -> watcher recovers and admits durably
    adapter._pending_messages.clear()
    with (
        patch("gateway.session_authorities.active_authority", return_value=fake_authority),
        patch("gateway.session_persistence.authority_persistence", return_value=fake_store),
        patch("gateway.session_automation.admit_route_wake", new_callable=AsyncMock, return_value=True) as admit_mock,
    ):
        results = await recover_pending_goal_continuations(runner, now=5001.0)
        assert results == [(entry.session_id, "admitted")]
        admit_mock.assert_awaited_once()
        assert GoalManager(entry.session_id).state.pending_continuation.admitted is True

    # 3. Simulated crash mid-turn leaves admission in 'unknown' state -> fail closed, pause with notice, NO re-execution!
    admissions_rows.append(
        SimpleNamespace(
            request_id=f'["goal-continuation","{entry.session_key}","{pending.identity}"]',
            status="unknown",
        )
    )
    with (
        patch("gateway.session_authorities.active_authority", return_value=fake_authority),
        patch("gateway.session_persistence.authority_persistence", return_value=fake_store),
        patch("gateway.session_automation.admit_route_wake", new_callable=AsyncMock) as admit_mock,
    ):
        results = await recover_pending_goal_continuations(runner, now=5010.0)
        assert results == [(entry.session_id, "paused_unknown_admission")]
        admit_mock.assert_not_awaited()
        st = GoalManager(entry.session_id).state
        assert st.status == "paused"
        assert st.pending_continuation is None
        runner._send_goal_status_notice.assert_awaited_once()


@pytest.mark.asyncio
async def test_watcher_respects_post_response_barrier_and_pauses_on_stranded_telegram(hermes_home):
    src = _telegram_source()
    entry = _make_entry(src, "sess-p2-barrier")
    mgr = GoalManager(entry.session_id)
    mgr.set("deliver result")
    with patch(
        "hermes_cli.goals.manager.judge_goal",
        return_value=("continue", "more to do", False, None, False),
    ):
        mgr.evaluate_after_turn("step 1")

    adapter = SimpleNamespace(_pending_messages={}, _active_sessions={})
    runner = object.__new__(_TestRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="x")})
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner.session_store = MagicMock()
    runner.session_store._generate_session_key.return_value = entry.session_key
    runner.session_store.lookup_by_session_id.return_value = entry
    runner._restored_source = lambda e: e.origin
    runner._prime_revived_route = lambda adp, s: None
    runner._send_goal_status_notice = AsyncMock()
    runner._running_agents = {}
    controller = MagicMock()
    runner._post_response_controller = controller

    stranded_id: list[str | None] = [None]
    runner.persistence = SimpleNamespace(
        coordination=SimpleNamespace(
            has_post_response_barrier=lambda _k, _s=None: True,
            post_response_finalization_ready=lambda _k, _s: True,
            stranded_telegram_obligation_id=lambda _k, _s: stranded_id[0],
        )
    )

    # 1. Active barrier -> defers without bypassing barrier, wakes controller
    res1 = await recover_pending_goal_continuations(runner, now=6000.0)
    assert res1 == [(entry.session_id, "deferred")]
    controller.wake.assert_called_once()
    assert GoalManager(entry.session_id).state.status == "active"

    # 2. Stranded Telegram obligation -> permanent pause + actionable notice
    stranded_id[0] = "0123456789abcdef01234567"
    res2 = await recover_pending_goal_continuations(runner, now=6100.0)
    assert res2 == [(entry.session_id, "paused_permanent")]
    st = GoalManager(entry.session_id).state
    assert st.status == "paused"
    assert st.pending_continuation is None
    runner._send_goal_status_notice.assert_awaited_once()


@pytest.mark.asyncio
async def test_watcher_handles_started_and_terminal_admission_outcomes_with_exact_identity(hermes_home):
    src = _telegram_source()
    entry = _make_entry(src, "sess-p2-outcomes")
    mgr = GoalManager(entry.session_id)
    mgr.set("ship cleanly")
    with patch(
        "hermes_cli.goals.manager.judge_goal",
        return_value=("continue", "next step", False, None, False),
    ):
        mgr.evaluate_after_turn("step 1")
    pending = GoalManager(entry.session_id).state.pending_continuation
    assert pending is not None

    adapter = SimpleNamespace(_pending_messages={}, _active_sessions={})
    runner = object.__new__(_TestRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="x")})
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner.session_store = MagicMock()
    runner.session_store._generate_session_key.return_value = entry.session_key
    runner.session_store.lookup_by_session_id.return_value = entry
    runner._restored_source = lambda e: e.origin
    runner._prime_revived_route = lambda adp, s: None
    runner._send_goal_status_notice = AsyncMock()
    runner._running_agents = {}
    runner.persistence = SimpleNamespace(
        coordination=SimpleNamespace(
            has_post_response_barrier=lambda _k, _s=None: False,
            stranded_telegram_obligation_id=lambda _k, _s: None,
        )
    )

    admissions_rows: list[Any] = [
        # Prefix-collision decoy (must NOT match pending.identity)
        SimpleNamespace(request_id=f'["goal-continuation","{entry.session_key}","{pending.identity}0"]', status="unknown"),
        # Exact match in 'started' state -> in-flight, do not re-admit
        SimpleNamespace(request_id=f'["goal-continuation","{entry.session_key}","{pending.identity}"]', status="started"),
    ]
    fake_store = SimpleNamespace(
        admissions=SimpleNamespace(list=lambda session_id, pending_only=True: list(admissions_rows))
    )
    fake_authority = SimpleNamespace(profile_id="default", logical_owner=lambda sid: sid)

    with (
        patch("gateway.session_authorities.active_authority", return_value=fake_authority),
        patch("gateway.session_persistence.authority_persistence", return_value=fake_store),
        patch("gateway.session_automation.admit_route_wake", new_callable=AsyncMock) as admit_mock,
    ):
        assert await recover_pending_goal_continuations(runner, now=7000.0) == []
        admit_mock.assert_not_awaited()

        # Terminal failed outcome -> pauses goal with actionable notice (never silently stalls)
        admissions_rows[1] = SimpleNamespace(
            request_id=f'["goal-continuation","{entry.session_key}","{pending.identity}"]',
            status="terminal",
            outcome="failed",
        )
        res = await recover_pending_goal_continuations(runner, now=7010.0)
        assert res == [(entry.session_id, "paused_terminal_failure")]
        st = GoalManager(entry.session_id).state
        assert st.status == "paused"
        assert st.pending_continuation is None
        runner._send_goal_status_notice.assert_awaited_once()




def test_fresh_round_does_not_reuse_an_old_admission(hermes_home):
    sid = "resumed-goal"
    mgr = GoalManager(sid, default_max_turns=5)
    mgr.set("finish both rounds")
    with patch("hermes_cli.goals.manager.judge_goal", return_value=("continue", "more work", False, None, False)):
        mgr.evaluate_after_turn("first attempt")
        first = GoalManager(sid).state.pending_continuation
        mgr.pause("user-paused")
        mgr.resume(reset_budget=True)
        mgr.evaluate_after_turn("second attempt")
    second = GoalManager(sid).state.pending_continuation
    assert second.identity != first.identity
    from hermes_cli.goals.continuation import mark_continuation_admitted
    assert not mark_continuation_admitted(sid, first.identity)
    assert not GoalManager(sid).state.pending_continuation.admitted


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["unknown", "terminal", "stopped", "stopped_before_fallback", "stale_generation", "no_drain"])
async def test_shared_wake_recovery_and_route_fences(hermes_home, case):
    src = _telegram_source()
    entry = _make_entry(src)
    sid = entry.session_id
    mgr = GoalManager(sid)
    mgr.set("ship cleanly")
    with patch("hermes_cli.goals.manager.judge_goal", return_value=("continue", "next", False, None, False)):
        mgr.evaluate_after_turn("first turn")
        first = mgr.state.pending_continuation.identity
        mgr.evaluate_after_turn("next turn")
    pending = mgr.state.pending_continuation
    assert first != pending.identity
    runner = MagicMock()
    runner._session_key_for_source.return_value = entry.session_key
    runner._route_stop_epoch.return_value = 2 if case == "stopped" else 1
    runner._adapter_drains_after_turn.return_value = False
    runner.session_store.lookup_by_session_id.return_value = entry
    runner._restored_source.return_value = src
    runner._send_goal_status_notice = AsyncMock()
    row = SimpleNamespace(request_id=json.dumps(["goal-continuation", entry.session_key, first]),
                          status=case, outcome="failed", principal_id="automation:" + entry.session_key)
    store = SimpleNamespace(admissions=SimpleNamespace(list=lambda **kw: [row]))

    async def admit(*args, replay, coalesce, **kwargs):
        if case == "stale_generation":
            raise AuthorityRefusal("stale_generation", field="route")
        if case == "stopped_before_fallback":
            runner._route_stop_epoch.return_value = 2
            return False
        if case == "no_drain":
            return False
        assert coalesce(row)
        replay.created = False
        replay.coalesced_request_id = row.request_id
        return True

    with (patch("gateway.session_authorities.active_authority", return_value=MagicMock()),
          patch("gateway.session_persistence.authority_persistence", return_value=store),
          patch("gateway.session_automation.admit_route_wake", side_effect=admit) as submit):
        outcome = await dispatch_goal_continuation(
            runner, session_entry=entry, source=src, mgr=mgr, pending=pending, stop_epoch=1)
        if case == "no_drain":
            assert outcome == "deferred"
            runner._enqueue_fifo.assert_not_called()
            assert GoalManager(sid).state.pending_continuation is not None
            return
        if case in ("stopped", "stopped_before_fallback", "stale_generation"):
            assert outcome == "stale"
            assert GoalManager(sid).state.pending_continuation is None
            assert await recover_pending_goal_continuations(runner) == []
            assert submit.await_count == int(case != "stopped")
            return
        assert outcome == "admitted"
        expected = "paused_unknown_admission" if case == "unknown" else "paused_terminal_failure"
        assert await recover_pending_goal_continuations(runner) == [(sid, expected)]
        assert submit.await_count == 1
        assert GoalManager(sid).state.status == "paused"
