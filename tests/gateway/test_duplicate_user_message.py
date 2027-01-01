"""Tests for #42039 — user messages stored twice in state.db.

When the agent has its own SessionDB reference (``_session_db is not None``),
``_flush_messages_to_session_db()`` persists messages to SQLite during the
agent run. The gateway must not enqueue or call its ``skip_db=True``
``append_to_transcript()`` no-op on fallback paths, preventing both duplicate
writes and durable serialization of agent-owned payloads.

This test covers the two fallback paths that previously lacked
``skip_db=agent_persisted``:

1. ``agent_failed_early`` path — transient 429/timeout failures
2. ``not new_messages`` path — edge case where ``history_offset`` exceeds
   the actual message count
"""

import sys
import types
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.turn_failure_copy import FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE
import gateway.run as gateway_run
from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent
from gateway.session import SessionEntry, SessionSource
from gateway.session_transcript import TranscriptReadError


def _bootstrap(monkeypatch, tmp_path):
    """Minimal GatewayRunner setup shared by all tests in this module."""
    fake_dotenv = types.ModuleType("dotenv")
    fake_dotenv.load_dotenv = lambda *args, **kwargs: None
    monkeypatch.setitem(sys.modules, "dotenv", fake_dotenv)

    config = GatewayConfig()
    runner = gateway_run.GatewayRunner(config)
    runner.shutdown_post_response_worker(timeout=1.0)
    runner.adapters = {}
    runner._running_agents = {}
    runner._pending_messages = {}
    runner._is_user_authorized = lambda _source: True
    runner._set_session_env = lambda _context: None
    runner._handle_active_session_busy_message = AsyncMock(return_value=False)
    runner._session_db = MagicMock()
    runner._recover_telegram_topic_thread_id = lambda _source: None
    runner._cache_session_source = lambda _key, _source: None
    runner._is_session_run_current = lambda _key, _gen: True
    runner._begin_session_run_generation = lambda _key: 1
    runner._reply_anchor_for_event = lambda _event: None
    runner._get_guild_id = lambda _event: None
    runner._should_send_voice_reply = lambda *_a, **_kw: False
    runner.hooks = MagicMock()
    runner.hooks.emit = AsyncMock()

    runner.session_store = MagicMock()
    runner.session_store.get_or_create_session.return_value = SessionEntry(
        session_key="agent:main:telegram:group:-1001:12345",
        session_id="sess-dedup",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="group",
    )
    runner.session_store.load_transcript.return_value = []
    runner.session_store.append_to_transcript = MagicMock()
    # Mock has_platform_message_id to return False so the dedupe guard
    # (#47237) in gateway/run.py does not skip the append_to_transcript call.
    runner.session_store.has_platform_message_id.return_value = False
    # The durable tail after the user row landed (gateway write or agent flush) is that user row.
    runner.session_store.transcript_tail_role.return_value = "user"
    runner.session_store.update_session = MagicMock()

    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    monkeypatch.setattr(
        gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "fake"}
    )
    monkeypatch.setattr(
        "agent.model_metadata.get_model_context_length",
        lambda *_args, **_kwargs: 100_000,
    )
    return runner


def _event():
    return MessageEvent(
        text="hello world",
        source=SessionSource(
            platform=Platform.TELEGRAM,
            chat_id="-1001",
            chat_type="group",
            user_id="12345",
        ),
        message_id="msg-42",
    )


def _source():
    return SessionSource(
        platform=Platform.TELEGRAM,
        chat_id="-1001",
        chat_type="group",
        user_id="12345",
    )


def _assert_no_user_transcript_call(calls):
    """Agent-owned user rows must not reach the gateway no-op append path."""
    user_calls = []
    for call in calls:
        args = call.args
        if len(args) >= 2 and isinstance(args[1], dict):
            if args[1].get("role") == "user":
                user_calls.append(call)
    assert user_calls == []


# ── Test 1: agent_failed_early path omits the no-op append ────────────


@pytest.mark.asyncio
async def test_agent_failed_early_skip_db_when_agent_has_session_db(
    monkeypatch, tmp_path
):
    runner = _bootstrap(monkeypatch, tmp_path)

    # Agent fails with transient 429
    runner._run_agent = AsyncMock(
        return_value={
            "failed": True,
            "final_response": "API call failed after 3 retries: 429 Too Many Requests",
            "error": "429 Too Many Requests — rate limit exceeded",
            "messages": [],
            "history_offset": 0,
            "last_prompt_tokens": 0,
        }
    )

    response = await runner._handle_message_with_agent(
        _event(), _source(), "agent:main:telegram:group:-1001:12345", 1
    )
    _assert_no_user_transcript_call(runner.session_store.append_to_transcript.call_args_list)
    assert all(
        action["payload"]["message"].get("role") != "user"
        for action in response.actions_for_text(str(response))
        if action["action_kind"] == "append_to_transcript"
    )
    assert FAILED_TURN_NOTICE in response

    # The agent has already flushed the user row; the gateway closes it
    # through the durable action plan, without appending another user row.
    transcript_rows = [{"role": "user", "content": _event().text}] + [
        action["payload"]["message"]
        for action in response.actions_for_text(str(response))
        if action["action_kind"] == "append_to_transcript"
        and action["payload"]["message"].get("role") in {"user", "assistant"}
    ]
    assert [row["role"] for row in transcript_rows] == ["user", "assistant"]
    assert transcript_rows[-1]["content"] == FAILED_TURN_NOTICE

    # The next unrelated input remains its own turn instead of alternation repair
    # merging the failed mutating request into it.
    from session_rules.turns import repair_message_sequence

    replay = [*transcript_rows, {"role": "user", "content": "unrelated question"}]
    assert repair_message_sequence(None, replay) == 0
    assert replay[-1]["content"] == "unrelated question"



@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tail_role, expected_roles",
    [("user", ["assistant"]), ("assistant", [])],
    ids=["agent-flushed-user-row-still-closed", "redelivery-of-closed-turn-adds-nothing"],
)
async def test_boundary_keyed_on_durable_tail_when_user_row_is_deduped(
    monkeypatch, tmp_path, tail_role, expected_roles
):
    """The platform-id dedupe skips the gateway's user write in two production shapes: the agent's
    own turn-start flush already persisted THIS turn's row (tail = user → boundary must still land),
    and a platform redelivery of an already-closed turn (tail = boundary → nothing may stack)."""
    runner = _bootstrap(monkeypatch, tmp_path)
    runner.session_store.has_platform_message_id.return_value = True
    runner.session_store.transcript_tail_role.return_value = tail_role
    runner._run_agent = AsyncMock(
        return_value={
            "failed": True,
            "final_response": "API call failed after 3 retries: 429 Too Many Requests",
            "error": "429 Too Many Requests — rate limit exceeded",
            "messages": [],
            "history_offset": 0,
            "last_prompt_tokens": 0,
        }
    )

    response = await runner._handle_message_with_agent(
        _event(), _source(), "agent:main:telegram:group:-1001:12345", 1
    )

    rows = [
        action["payload"]["message"]
        for action in response.actions_for_text(str(response))
        if action["action_kind"] == "append_to_transcript"
        and action["payload"]["message"].get("role") in {"user", "assistant"}
    ]
    assert [row["role"] for row in rows] == expected_roles
    assert all(row["content"] == FAILED_TURN_NOTICE for row in rows)


@pytest.mark.asyncio
async def test_failed_turn_with_tool_activity_does_not_recommend_blind_retry(
    monkeypatch, tmp_path
):
    runner = _bootstrap(monkeypatch, tmp_path)
    runner._run_agent = AsyncMock(
        return_value={
            "failed": True,
            "final_response": "API call failed after 3 retries: 500 Internal Server Error",
            "error": "500 Internal Server Error",
            "messages": [
                {"role": "user", "content": "reset the password"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "function": {"name": "reset_password", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call-1", "content": "Password reset"},
            ],
            "history_offset": 0,
            "last_prompt_tokens": 0,
        }
    )

    response = await runner._handle_message_with_agent(
        _event(), _source(), "agent:main:telegram:group:-1001:12345", 1
    )

    assistant_rows = [
        action["payload"]["message"]
        for action in response.actions_for_text(str(response))
        if action["action_kind"] == "append_to_transcript"
        and action["payload"]["message"].get("role") == "assistant"
    ]
    assert len(assistant_rows) == 1
    assert assistant_rows[0]["content"] == PARTIAL_FAILED_TURN_NOTICE
    assert PARTIAL_FAILED_TURN_NOTICE in response
    assert "not processed" not in response
    assert "Send it again" not in response


@pytest.mark.asyncio
async def test_unpersisted_failed_turn_queues_its_user_row_and_boundary_together(
    monkeypatch, tmp_path
):
    """An early failure whose agent wrote no user row queues both the row and its failed-turn
    boundary in the deferred final plan. The durable tail is still closed when the row is
    queued, so checking only the durable tail drops the boundary and leaves a user-only tail
    that alternation repair merges into the next user message."""
    runner = _bootstrap(monkeypatch, tmp_path)
    runner._session_db = None  # no agent flush: the gateway owns the user row
    runner.session_store.transcript_tail_role.return_value = "assistant"
    runner._run_agent = AsyncMock(
        return_value={
            "failed": True,
            "final_response": "Hermes is not connected to any AI provider yet.",
            "error": "Hermes is not connected to any AI provider yet.",
            "messages": [{"role": "user", "content": _event().text}],
            "history_offset": 0,
            "last_prompt_tokens": 0,
        }
    )

    response = await runner._handle_message_with_agent(
        _event(), _source(), "agent:main:telegram:group:-1001:12345", 1
    )

    rows = [
        action["payload"]["message"]
        for action in response.actions_for_text(str(response))
        if action["action_kind"] == "append_to_transcript"
    ]
    assert [row["role"] for row in rows] == ["session_meta", "user", "assistant"]
    assert rows[-1]["content"] == FAILED_TURN_NOTICE
    runner.session_store.append_to_transcript.assert_not_called()


# ── Test 2: agent_failed_early with no _session_db → skip_db not True ─


# ── Test 3: not-new-messages path omits skip_db no-op actions ─────────


@pytest.mark.asyncio
async def test_not_new_messages_skip_db_when_agent_has_session_db(
    monkeypatch, tmp_path
):
    runner = _bootstrap(monkeypatch, tmp_path)

    # Agent succeeds but history_offset equals messages length → no new messages
    runner._run_agent = AsyncMock(
        return_value={
            "final_response": "Hello!",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [],
            "history_offset": 1,  # equals len(messages) → new_messages=[]
            "last_prompt_tokens": 0,
        }
    )

    result = await runner._handle_message_with_agent(
        _event(), _source(), "agent:main:telegram:group:-1001:12345", 1
    )
    # ``skip_db=True`` is an immediate SessionStore no-op.  Agent-owned rows
    # must never be serialized into the durable finalization plan.
    actions = result.actions_for_text("Hello!")
    user_actions = [
        action for action in actions
        if action["action_kind"] == "append_to_transcript"
        and action["payload"]["message"].get("role") == "user"
    ]
    assert user_actions == []


@pytest.mark.asyncio
async def test_transcript_read_failure_stops_turn_before_agent_or_append(
    monkeypatch, tmp_path
):
    runner = _bootstrap(monkeypatch, tmp_path)
    runner.session_store.load_transcript.side_effect = TranscriptReadError("sess-dedup")
    runner._run_agent = AsyncMock()

    response = await runner._handle_message_with_agent(
        _event(), _source(), "agent:main:telegram:group:-1001:12345", 1
    )

    assert "history is temporarily unavailable" in response
    assert "not processed" in response
    runner._run_agent.assert_not_awaited()
    runner.session_store.append_to_transcript.assert_not_called()


# ── Post-stream MEDIA delivery keeps prior-turn deduplication ──────────


# ── Test 4: normal path (new_messages found) uses skip_db=True ────────
