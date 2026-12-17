"""A /goal resume's queued turn at the admission gate's post-response barrier (#389948).

Fork #584 gave the judge's own continuations a bounded deferral behind an unfinished response
finalization. The explicit ``/goal resume`` lane went through the same gate without the goal
identity, so a barrier that outlived its 2 s grace answered "please resend shortly" and the
continuation was consumed: the goal sat active and idle. The resume turn now carries
``_goal_origin`` like any goal turn.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.run_inbound_finalization import _DEFERRED_GOAL, _post_response_gate
from gateway.session import SessionEntry, SessionSource, build_session_key
from hermes_cli.goals import manager as goals
from hermes_cli.goals.manager import GoalManager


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


RESEND_NOTICE = "⏳ This session is finishing its previous response. Please resend shortly."


def _source() -> SessionSource:
    return SessionSource(platform=Platform.TELEGRAM, user_id="U1", chat_id="1001", user_name="tester",
                         chat_type="group", thread_id="42")


def _entry(src: SessionSource, sid: str) -> SessionEntry:
    return SessionEntry(session_key=build_session_key(src), session_id=sid, created_at=datetime.now(),
                        updated_at=datetime.now(), platform=src.platform, chat_type=src.chat_type, origin=src)


def _resumed_goal(sid: str) -> GoalManager:
    mgr = GoalManager(sid)
    mgr.set("ship the release")
    with patch("hermes_cli.goals.manager.judge_goal",
               return_value=("needs_user", "approve the release", False, None, False)):
        mgr.evaluate_after_turn("waiting for approval")
    assert mgr.resume() and mgr.is_active() and mgr.state.turns_used == 0
    return mgr


def _resume_turn(src: SessionSource, mgr: GoalManager) -> MessageEvent:
    """What ``/goal resume`` enqueues once #389948 lands: the continuation prompt, marked as a goal turn."""
    event = MessageEvent(text=mgr.next_continuation_prompt(), message_type=MessageType.TEXT, source=src)
    event._goal_origin = (mgr.session_id, mgr.state.created_at, mgr.state.turns_used, mgr.state.round)
    return event


def _make_runner(entry: SessionEntry, *, barrier: bool):
    runner = object.__new__(_TestRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="x")})
    adapter = SimpleNamespace(_pending_messages={}, _active_sessions={})
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._delivery_adapter_for = lambda source: adapter
    runner._enqueue_fifo = MagicMock()
    runner._post_response_controller = MagicMock()
    runner.persistence = SimpleNamespace(coordination=SimpleNamespace(
        has_post_response_barrier=lambda key, sid=None: barrier,
        post_response_finalization_ready=lambda key, sid: True,
        stranded_telegram_obligation_id=lambda key, sid: None,
    ))
    runner.session_store = MagicMock()
    runner._async_session_store = SimpleNamespace(
        _store=runner.session_store, get_or_create_session=AsyncMock(return_value=entry))
    return runner, adapter


@pytest.mark.asyncio
async def test_a_resume_turn_behind_an_unfinished_response_is_requeued_not_answered_with_resend(hermes_home):
    src = _source()
    sid = "sess-resume-barrier"
    entry = _entry(src, sid)
    mgr = _resumed_goal(sid)
    event = _resume_turn(src, mgr)
    runner, adapter = _make_runner(entry, barrier=True)

    with patch("gateway.run_inbound_finalization._wait_for_ready_finalization",
               new_callable=AsyncMock, return_value=False):  # the barrier outlives the 2 s grace
        reply = await _post_response_gate(runner, event, src, False)

    assert reply is _DEFERRED_GOAL  # no "please resend shortly" is posted for a goal turn
    runner._enqueue_fifo.assert_called_once_with(entry.session_key, event, adapter)
    assert event._goal_barrier_retries == 1
    state = GoalManager(sid).state
    assert state.status == "active" and state.turns_used == 0  # the goal never went active-idle


@pytest.mark.asyncio
async def test_a_resume_turn_admits_once_the_barrier_clears(hermes_home):
    src = _source()
    sid = "sess-resume-clear"
    entry = _entry(src, sid)
    mgr = _resumed_goal(sid)
    event = _resume_turn(src, mgr)
    runner, _adapter = _make_runner(entry, barrier=False)

    assert await _post_response_gate(runner, event, src, False) is None
    runner._enqueue_fifo.assert_not_called()


@pytest.mark.asyncio
async def test_a_resume_turn_whose_goal_already_moved_on_is_dropped_without_a_turn(hermes_home):
    """A user turn that ran first spends the resume's ``turns_used`` and gets its own fresh judgment: the
    stale resume prompt is dropped silently (never a duplicate continuation), whether or not a barrier
    is still active."""
    src = _source()
    sid = "sess-resume-stale"
    entry = _entry(src, sid)
    mgr = _resumed_goal(sid)
    event = _resume_turn(src, mgr)
    with patch("hermes_cli.goals.manager.judge_goal", return_value=("continue", "working", False, None, False)):
        mgr.evaluate_after_turn("a user message ran first")  # turns_used is now 1
    for barrier in (False, True):
        runner, _adapter = _make_runner(entry, barrier=barrier)
        event._goal_barrier_retries = 0
        with patch("gateway.run_inbound_finalization._wait_for_ready_finalization",
                   new_callable=AsyncMock, return_value=False):
            reply = await _post_response_gate(runner, event, src, False)
        assert reply is _DEFERRED_GOAL
        runner._enqueue_fifo.assert_not_called()


@pytest.mark.asyncio
async def test_a_plain_event_behind_the_barrier_still_gets_the_resend_notice(hermes_home):
    """Unchanged behaviour for ordinary input: no goal identity, so the gate answers and the sender resends."""
    src = _source()
    sid = "sess-plain-barrier"
    entry = _entry(src, sid)
    runner, _adapter = _make_runner(entry, barrier=True)
    event = MessageEvent(text="hello", message_type=MessageType.TEXT, source=src)

    with patch("gateway.run_inbound_finalization._wait_for_ready_finalization",
               new_callable=AsyncMock, return_value=False):
        reply = await _post_response_gate(runner, event, src, False)

    assert reply == RESEND_NOTICE
