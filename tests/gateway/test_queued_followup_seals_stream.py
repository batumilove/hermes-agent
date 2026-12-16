"""A queued follow-up seals the first turn's streamed reply before it starts.

Real ``GatewayRunner._run_agent`` on a ``LOCAL`` source (the TUI / Desktop viewer route) with a
live viewer: the first turn streams deltas, then the in-band follow-up runs. The viewer must see
one ``message.interim`` frame with ``already_streamed`` (the seal) between the two turns' deltas,
so the first reply's box closes before the follow-up's text appends to it.
"""

import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from gateway.config import Platform, StreamingConfig
from gateway.platforms.base import MessageEvent
from gateway.session import SessionSource
from gateway.session_local import LocalSessionAdapter
from gateway.session_results import execution_result
from tests.fakes.fake_llm_provider import FakeLLMServer
from tests.fakes.redactor_plugin import redactor_home, redactor_turn
from tests.gateway.test_run_progress_topics import _make_runner

SESSION_KEY = "agent:main:local:sid"


async def _local_turn_with_followup(monkeypatch):
    import gateway.run as gateway_run
    from hermes_cli import plugins

    home = Path(os.environ["HERMES_HOME"])
    authority = MagicMock()
    authority.sessions = {"sid": MagicMock()}
    authority.db.get_session.return_value = {"runtime_generation": 1}
    authority.publish_execution.return_value = True  # a viewer is attached and takes each frame
    source = SessionSource(platform=Platform.LOCAL, chat_id="sid", user_id="u", chat_type="dm")
    with FakeLLMServer(redactor_turn(delay_per_chunk=0.01)) as srv:
        redactor_home(home, srv.base_url, hold=False)
        plugins._reset_plugin_managers_for_tests()
        monkeypatch.setattr(gateway_run, "_hermes_home", home)
        monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {
            "api_key": "sk-fake-e2e", "base_url": srv.base_url, "provider": "custom", "api_mode": "chat_completions"})
        local = LocalSessionAdapter(authority)
        runner = _make_runner(local)
        runner.session_authority = authority
        runner.config.streaming = StreamingConfig(enabled=True, edit_interval=0.01, buffer_threshold=1, cursor="")
        local._pending_messages[SESSION_KEY] = MessageEvent(
            text="and the follow-up", source=source, message_id="queued-1")
        token = execution_result.set({})
        try:
            await runner._run_agent(message="show me the config", context_prompt="", history=[],
                                    source=source, session_id="sid", session_key=SESSION_KEY)
        finally:
            execution_result.reset(token)
            plugins._reset_plugin_managers_for_tests()
    return [(c.args[2], c.args[3]) for c in authority.publish_execution.call_args_list]


def _seal_index(frames):
    return next((i for i, (kind, payload) in enumerate(frames)
                 if kind == "message.interim" and isinstance(payload, dict)
                 and payload.get("already_streamed") is True and payload.get("text") == ""), None)


def _is_seal(kind, payload):
    # Only the seal publishes an empty interim; ``interim_assistant_cb`` carries the commentary text.
    return kind == "message.interim" and isinstance(payload, dict) and payload.get("text") == "" \
        and payload.get("already_streamed") is True


def _streamed_delta_indexes(frames):
    return [i for i, (kind, payload) in enumerate(frames)
            if kind == "message.delta" and isinstance(payload, dict) and payload.get("text")]


@pytest.mark.asyncio
async def test_followup_seals_the_first_turns_streamed_reply(monkeypatch):
    frames = await _local_turn_with_followup(monkeypatch)

    deltas = _streamed_delta_indexes(frames)
    seal = _seal_index(frames)
    assert deltas, "the viewer route streams deltas"
    assert seal is not None, "exactly the seal publishes an empty already_streamed interim"
    assert sum(1 for kind, payload in frames if _is_seal(kind, payload)) == 1
    assert min(deltas) < seal < max(deltas), "the seal closes the first reply before the follow-up streams"
