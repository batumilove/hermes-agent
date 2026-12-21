"""A reply while a goal waits on you, through the gateway's post-turn hook (#389948).

The messaging gateway has no idle verify turns: each reply's blocker check is the automatic check
and each miss counts. These tests pin what one reply does on the gateway — one judge call, a
cleared blocker resuming the goal with its budget, a miss staying silent, a judge that did not
answer spending no check — and that a manual pause is never re-judged.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.run import GatewayRunner
from gateway.session import SessionEntry, SessionSource, build_session_key
from hermes_cli.goals import manager as goals
from hermes_cli.goals.manager import GoalManager, goal_continuation_identity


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


class _TestRunner(GatewayRunner):
    persistence: object = None


def _source() -> SessionSource:
    return SessionSource(platform=Platform.TELEGRAM, user_id="U1", chat_id="1001", user_name="tester",
                         chat_type="group", thread_id="42")


def _entry(src: SessionSource, sid: str) -> SessionEntry:
    return SessionEntry(session_key=build_session_key(src), session_id=sid, created_at=datetime.now(),
                        updated_at=datetime.now(), platform=src.platform, chat_type=src.chat_type, origin=src)


def _paused_on_user(sid: str) -> GoalManager:
    mgr = GoalManager(sid)
    mgr.set("deploy after approval")
    with patch("hermes_cli.goals.manager.judge_goal",
               return_value=("needs_user", "approve production deploy", False, None, False)):
        decision = mgr.evaluate_after_turn("waiting for approval")
    assert decision["status"] == "paused" and mgr.awaiting_user()
    return mgr


def _make_runner(entry: SessionEntry) -> _TestRunner:
    runner = object.__new__(_TestRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="x")})
    runner.adapters = {Platform.TELEGRAM: SimpleNamespace(_pending_messages={}, _active_sessions={})}
    runner.persistence = None
    # The async facade property returns ``_async_session_store`` while it is bound to ``session_store``.
    runner.session_store = MagicMock()
    runner._async_session_store = SimpleNamespace(
        _store=runner.session_store, get_or_create_session=AsyncMock(return_value=entry))

    async def _exec(fn, *args):
        return await asyncio.to_thread(fn, *args)

    runner._run_in_executor_with_context = _exec
    runner._defer_goal_status_notice_after_delivery = AsyncMock()
    runner._send_goal_status_notice = AsyncMock()
    return runner


@pytest.mark.asyncio
async def test_a_reply_that_clears_the_blocker_runs_one_check_and_resumes_with_the_budget(hermes_home):
    src = _source()
    sid = "sess-reply-cleared"
    entry = _entry(src, sid)
    _paused_on_user(sid)
    runner = _make_runner(entry)

    with (
        patch("hermes_cli.goals.manager.judge_goal",
              return_value=("done", "the user approved the deploy", False, None, False)) as judge,
        patch("gateway.run_goal_continuation.dispatch_goal_continuation", new_callable=AsyncMock) as dispatch,
    ):
        await runner._post_turn_goal_continuation(session_entry=entry, source=src,
                                                  final_response="Approved — deploying now.",
                                                  user_message=((1, "I approve the deploy."),))
    assert judge.call_count == 1  # one reply, one check: the goal text is the blocker question
    assert "approve production deploy" in judge.call_args.args[0]
    assert judge.call_args.args[1] == "User's reply:\nI approve the deploy."
    state = GoalManager(sid).state
    assert state.status == "active" and state.paused_reason is None
    assert state.turns_used == 1  # /goal resume's reset did not happen: the budget stays where it was
    dispatch.assert_awaited_once()
    pending = dispatch.await_args.kwargs["pending"]
    assert pending.identity == goal_continuation_identity(sid, state.created_at, state.turns_used)
    runner._defer_goal_status_notice_after_delivery.assert_awaited_once()
    assert runner._defer_goal_status_notice_after_delivery.await_args.args[1].startswith("▶ Blocker cleared")


@pytest.mark.asyncio
async def test_a_reply_that_does_not_clear_the_blocker_is_one_silent_counted_miss(hermes_home):
    src = _source()
    sid = "sess-reply-miss"
    entry = _entry(src, sid)
    _paused_on_user(sid)
    runner = _make_runner(entry)

    with (
        patch("hermes_cli.goals.manager.judge_goal",
              return_value=("needs_user", "the deploy is not approved yet", False, None, False)) as judge,
        patch("gateway.run_goal_continuation.dispatch_goal_continuation", new_callable=AsyncMock) as dispatch,
    ):
        await runner._post_turn_goal_continuation(session_entry=entry, source=src,
                                                  final_response="Still waiting for your approval.",
                                                  user_message=((1, "Wait."),))
    assert judge.call_count == 1
    dispatch.assert_not_awaited()
    runner._defer_goal_status_notice_after_delivery.assert_not_awaited()  # a miss is silent
    state = GoalManager(sid).state
    assert state.status == "paused" and state.blocker_checks == 1


@pytest.mark.asyncio
async def test_a_reply_check_whose_judge_did_not_answer_spends_no_check_and_says_so(hermes_home):
    src = _source()
    sid = "sess-reply-inconclusive"
    entry = _entry(src, sid)
    _paused_on_user(sid)
    runner = _make_runner(entry)

    with (
        patch("hermes_cli.goals.manager.judge_goal",
              return_value=("continue", "judge error: TimeoutError", False, None, True)),
        patch("gateway.run_goal_continuation.dispatch_goal_continuation", new_callable=AsyncMock) as dispatch,
    ):
        for _ in range(3):  # three broken judge calls never add up to the hold
            await runner._post_turn_goal_continuation(session_entry=entry, source=src,
                                                      final_response="Approved, continuing.",
                                                      user_message=((1, "I approve."),))
    dispatch.assert_not_awaited()
    state = GoalManager(sid).state
    assert state.status == "paused" and state.blocker_checks == 0
    assert (state.paused_reason or "").startswith("waiting on you: ")
    assert runner._defer_goal_status_notice_after_delivery.await_count == 3
    assert all("could not run" in call.args[1] for call in runner._defer_goal_status_notice_after_delivery.await_args_list)


@pytest.mark.asyncio
async def test_a_manual_pause_is_never_re_judged_by_a_reply(hermes_home):
    src = _source()
    sid = "sess-reply-manual"
    entry = _entry(src, sid)
    _paused_on_user(sid).pause(reason="user-paused")
    runner = _make_runner(entry)

    with (
        patch("hermes_cli.goals.manager.judge_goal") as judge,
        patch("gateway.run_goal_continuation.dispatch_goal_continuation", new_callable=AsyncMock) as dispatch,
    ):
        await runner._post_turn_goal_continuation(session_entry=entry, source=src, final_response="Done.")
    judge.assert_not_called()
    dispatch.assert_not_awaited()
    state = GoalManager(sid).state
    assert state.status == "paused" and state.paused_reason == "user-paused"
