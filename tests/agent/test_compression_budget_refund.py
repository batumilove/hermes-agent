"""Fork regression tests for context-engine teardown during response accounting.

Upstream replaced the legacy compression-budget refund suite with property tests
under ``tests/agent/compaction/``.  This file keeps the fork's mid-turn engine
detach regressions so they remain runnable against the refactored runtime.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from run_agent import AIAgent


THRESHOLD = 10_000


def _usage(prompt_tokens: int | None):
    if prompt_tokens is None:
        return None
    return SimpleNamespace(
        prompt_tokens=prompt_tokens,
        completion_tokens=1,
        total_tokens=prompt_tokens + 1,
    )


def _stop_response(prompt_tokens: int | None):
    msg = SimpleNamespace(
        content="done",
        reasoning_content=None,
        reasoning=None,
        tool_calls=None,
    )
    choice = SimpleNamespace(message=msg, finish_reason="stop")
    return SimpleNamespace(
        choices=[choice], model="test/model", usage=_usage(prompt_tokens)
    )


def _make_tool_defs(*names: str) -> list:
    return [
        {
            "type": "function",
            "function": {
                "name": n,
                "description": f"{n} tool",
                "parameters": {"type": "object", "properties": {}},
            },
        }
        for n in names
    ]


def _coherent_compressor() -> MagicMock:
    """A compressor whose should_compress() reflects the passed estimate."""
    compressor = MagicMock()
    compressor.protect_first_n = 3
    compressor.protect_last_n = 20
    compressor.threshold_tokens = THRESHOLD
    compressor.context_length = 200_000
    compressor.last_prompt_tokens = 0
    compressor.compression_count = 0
    compressor._verify_compaction_cleared_threshold = False
    compressor.awaiting_real_usage_after_compression = False
    compressor.should_compress.side_effect = lambda t=None: (t or 0) >= THRESHOLD
    compressor.should_compress_preflight.return_value = False
    compressor.should_defer_preflight_to_real_usage.return_value = False
    compressor.get_active_compression_failure_cooldown.return_value = None

    def _update_from_response(usage):
        compressor.last_prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
        compressor._verify_compaction_cleared_threshold = False
        compressor.awaiting_real_usage_after_compression = False

    compressor.update_from_response.side_effect = _update_from_response
    return compressor


@pytest.fixture()
def agent():
    with (
        patch("tools.schemas.get_tool_definitions", return_value=_make_tool_defs("web_search")),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        a = AIAgent(
            api_key="test-key-1234567890",
            base_url="https://openrouter.ai/api/v1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            max_iterations=20,
        )
    a.client = MagicMock()
    a._cached_system_prompt = "You are helpful."
    a._use_prompt_caching = False
    a._disable_streaming = True
    a.tool_delay = 0
    a.save_trajectories = False
    a.compression_enabled = True
    a.context_compressor = _coherent_compressor()
    return a


class TestCompressionBudgetRefund:
    def test_context_engine_teardown_after_response_does_not_retry(self, agent):
        """A concurrent owner teardown cannot turn a returned response into an API retry."""
        def _response_then_teardown(*_args, **_kwargs):
            agent.context_compressor = None
            return _stop_response(123)

        agent.client.chat.completions.create.side_effect = _response_then_teardown
        with (
            patch.object(agent, "_persist_session"),
            patch.object(agent, "_save_trajectory"),
            patch.object(agent, "_cleanup_task_resources"),
        ):
            result = agent.run_conversation("finish this turn")

        assert result["completed"] is True
        assert agent.client.chat.completions.create.call_count == 1

    def test_no_usage_teardown_interleave_does_not_retry(self, agent):
        """A no-usage latch check cannot dereference an engine detached mid-check."""
        class DetachOnAwaiting:
            _awaiting = True

            @property
            def awaiting_real_usage_after_compression(self):
                agent.context_compressor = None
                return self._awaiting

            @awaiting_real_usage_after_compression.setter
            def awaiting_real_usage_after_compression(self, value):
                self._awaiting = value

            def update_from_response(self, usage):
                pass

        def _response_then_arm_race(*_args, **_kwargs):
            agent.context_compressor = DetachOnAwaiting()
            return _stop_response(None)

        agent.client.chat.completions.create.side_effect = _response_then_arm_race
        with (
            patch.object(agent, "_persist_session"),
            patch.object(agent, "_save_trajectory"),
            patch.object(agent, "_cleanup_task_resources"),
        ):
            result = agent.run_conversation("finish without usage")

        assert result["completed"] is True
        assert agent.client.chat.completions.create.call_count == 1

    def test_context_probe_teardown_interleave_does_not_retry(self, agent):
        """Probe-state consumption uses one engine snapshot under the lifecycle lock."""
        class DetachOnProbe:
            threshold_tokens = THRESHOLD
            context_length = 200_000
            _verify_compaction_cleared_threshold = False
            _context_probe_persistable = False

            def update_from_response(self, usage):
                pass

            @property
            def _context_probed(self):
                agent.context_compressor = None
                return True

            @_context_probed.setter
            def _context_probed(self, value):
                pass

        def _response_then_arm_race(*_args, **_kwargs):
            agent.context_compressor = DetachOnProbe()
            return _stop_response(123)

        agent.client.chat.completions.create.side_effect = _response_then_arm_race
        with (
            patch.object(agent, "_persist_session"),
            patch.object(agent, "_save_trajectory"),
            patch.object(agent, "_cleanup_task_resources"),
        ):
            result = agent.run_conversation("finish after probing")

        assert result["completed"] is True
        assert agent.client.chat.completions.create.call_count == 1
