"""Invariant: messaging ``/stop`` kills the background processes THIS chat's session started (idle, or
mid-turn through the busy fast path) and never another chat's, so a forgotten server cannot outlive
the stop that should have ended it. Real ``GatewayRunner``, real process registry, real ``sleep``.
"""
import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from tests.gateway.test_stop_ends_background_delegations import _Adapter
from tests.waiting import async_wait_until
from terminal_backends.process_registry import process_registry

pytestmark = pytest.mark.platforms("posix")


# Keep the login shell alive while it waits for its child. /stop should see
# established jobs, even on a runner still loading the shell startup files.
_SLEEP = 'sleep 300 & child=$!; echo HERMES_SLEEP_READY; wait "$child"'


async def _wait_for_jobs(mine, other):
    await async_wait_until(
        lambda: all("HERMES_SLEEP_READY" in job.output_buffer for job in (mine, other)),
        timeout=30, what="both chats have started their sleep processes",
    )


def _status(key: str) -> list[str]:
    return [p["status"] for p in process_registry.list_sessions(session_key=key)]


@pytest.mark.asyncio
@pytest.mark.parametrize("session_state", ["idle", "busy"])
async def test_stop_kills_only_this_chats_background_processes(monkeypatch, session_state):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "u1")
    adapter = _Adapter()
    runner = GatewayRunner(config=GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="x")}))
    runner.adapters = {Platform.TELEGRAM: adapter}
    def chat(chat_id: str) -> MessageEvent:
        source = SessionSource(platform=Platform.TELEGRAM, chat_id=chat_id, chat_type="dm", user_id="u1",
                               user_name="tester")
        return MessageEvent(text="/stop", message_type=MessageType.TEXT, source=source)
    event = chat(f"mine-{session_state}")
    source, key = event.source, adapter._event_session_key(event)
    other_key = adapter._event_session_key(chat(f"other-{session_state}"))
    mine = process_registry.spawn_local(_SLEEP, session_key=key)
    other = process_registry.spawn_local(_SLEEP, session_key=other_key)
    try:
        await _wait_for_jobs(mine, other)
        if session_state == "busy":
            reply = await runner._busy_stop_command(event, key, source)
        else:
            reply = await runner._handle_stop_command(event)
        assert "background process" in str(reply), reply  # not "No active task to stop."
        assert _status(key) == ["exited"]
        assert _status(other_key) == ["running"]  # another chat's process is untouched
    finally:
        for proc in (mine, other):
            process_registry.kill_process(proc.id)


@pytest.mark.asyncio
async def test_stop_kills_a_process_a_subagent_handed_back_to_this_chat(monkeypatch):
    """``handoff_process`` re-keys a subagent's process to the parent agent's ``session_id`` (the
    conversation id), not the route key: an idle ``/stop`` still ends it, and never another chat's."""
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "u1")
    adapter = _Adapter()
    runner = GatewayRunner(config=GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="x")}))
    runner.adapters = {Platform.TELEGRAM: adapter}

    def chat(chat_id: str) -> MessageEvent:
        source = SessionSource(platform=Platform.TELEGRAM, chat_id=chat_id, chat_type="dm", user_id="u1",
                               user_name="tester")
        return MessageEvent(text="/stop", message_type=MessageType.TEXT, source=source)

    event, other_event = chat("handoff-mine"), chat("handoff-other")
    mine_sid = (await runner.async_session_store.get_or_create_session(event.source)).session_id
    other_sid = (await runner.async_session_store.get_or_create_session(other_event.source)).session_id
    mine = process_registry.spawn_local(_SLEEP, session_key=mine_sid)
    other = process_registry.spawn_local(_SLEEP, session_key=other_sid)
    try:
        await _wait_for_jobs(mine, other)
        reply = await runner._handle_stop_command(event)
        assert "background process" in str(reply), reply
        assert _status(mine_sid) == ["exited"]
        assert _status(other_sid) == ["running"]
    finally:
        for proc in (mine, other):
            process_registry.kill_process(proc.id)
