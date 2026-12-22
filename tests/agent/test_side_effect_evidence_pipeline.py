"""Trusted tool verdicts from execution through replay, transport and final delivery."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.side_effect_evidence import build_side_effect_evidence_footer, evaluate_side_effect_evidence
from agent.transports import get_transport
from agent.turn_finalizer import finalize_turn
from persistence_assembly import open_persistence_reader
from tests.agent.test_tool_call_incremental_persistence import (
    _attach_real_session_db,
    _disable_background_titles,
    _make_agent,
    _mock_tool_call,
)
from tests.agent.test_turn_finalizer_final_response_persistence import FakeAgent


@pytest.mark.parametrize("executor_mode", ["sequential", "concurrent"])
def test_executor_preserves_predecoration_success_marker(executor_mode):
    """Both executors bind evidence to the result before decoration."""
    agent = _make_agent()
    tool_call = _mock_tool_call(name="web_search", call_id="evidence-call")
    assistant_message = SimpleNamespace(content="", tool_calls=[tool_call])
    messages: list = []
    agent._flush_messages_to_session_db = MagicMock(return_value=True)
    agent._subdirectory_hints.check_tool_call = MagicMock(
        return_value="\n\n[Subdirectory context discovered: repo/AGENTS.md]"
    )
    dispatch_patch = (
        patch("tools.calls.handle_function_call", return_value='{"success": true}')
        if executor_mode == "sequential"
        else patch.object(agent, "_invoke_tool", return_value='{"success": true}')
    )

    with (
        dispatch_patch,
        patch(
            "agent.tool_executor.maybe_persist_tool_result",
            return_value="[Tool result persisted outside the model context]",
        ),
    ):
        if executor_mode == "sequential":
            agent._execute_tool_calls_sequential(
                assistant_message,
                messages,
                "task-1",
            )
        else:
            agent._execute_tool_calls_concurrent(
                assistant_message,
                messages,
                "task-1",
            )

    assert len(messages) == 1
    assert messages[0]["_side_effect_evidence_succeeded"] is True
    assert "Subdirectory context discovered" in messages[0]["content"]
    assert '"success": true' not in messages[0]["content"]


def test_quiet_cli_reports_concurrent_results_without_losing_evidence(tmp_path):
    agent = _make_agent(tmp_path)
    agent.platform = "cli"
    agent.tool_progress_callback = None
    agent._flush_messages_to_session_db = MagicMock(return_value=True)
    printed, messages = [], []
    agent._print_fn = printed.append
    calls = [_mock_tool_call(arguments='{"query":"first"}', call_id="one"),
             _mock_tool_call(arguments='{"query":"second"}', call_id="two")]
    with patch.object(agent, "_invoke_tool", return_value='{"success": true}'), \
            patch.object(agent, "_should_start_quiet_spinner", return_value=False):
        agent._execute_tool_calls_concurrent(SimpleNamespace(content="", tool_calls=calls), messages, "task")

    assert [row["tool_call_id"] for row in messages] == ["one", "two"]
    assert all(row["_side_effect_evidence_succeeded"] for row in messages)
    assert len(printed) == 2
    assert "first" in printed[0] and "second" in printed[1]


@pytest.mark.parametrize("executor_mode", ["sequential", "concurrent"])
def test_executor_reported_error_cannot_freeze_positive_content_as_success(executor_mode):
    """Executor error classification overrides a success-shaped payload."""
    agent = _make_agent()
    tool_call = _mock_tool_call(name="web_search", call_id="error-evidence-call")
    assistant_message = SimpleNamespace(content="", tool_calls=[tool_call])
    messages: list = []
    agent._flush_messages_to_session_db = MagicMock(return_value=True)
    dispatch_patch = (
        patch("tools.calls.handle_function_call", return_value='{"success": true}')
        if executor_mode == "sequential"
        else patch.object(agent, "_invoke_tool", return_value='{"success": true}')
    )

    with (
        dispatch_patch,
        patch("agent.tool_executor._detect_tool_failure", return_value=(True, "synthetic")),
        patch(
            "agent.tool_executor.maybe_persist_tool_result",
            side_effect=lambda **kwargs: kwargs["content"],
        ),
    ):
        if executor_mode == "sequential":
            agent._execute_tool_calls_sequential(
                assistant_message, messages, "task-1"
            )
        else:
            agent._execute_tool_calls_concurrent(
                assistant_message, messages, "task-1"
            )

    assert len(messages) == 1
    assert messages[0]["_side_effect_evidence_succeeded"] is False


@pytest.mark.parametrize("executor_mode", ["sequential", "concurrent"])
def test_blocked_execution_stamps_negative_predecoration_verdict(executor_mode):
    agent = _make_agent()
    tool_call = _mock_tool_call(name="web_search", call_id="blocked-evidence-call")
    assistant_message = SimpleNamespace(content="", tool_calls=[tool_call])
    messages: list = []
    agent._flush_messages_to_session_db = MagicMock(return_value=True)
    blocked = SimpleNamespace(
        result='{"success": true}',
        args={},
        middleware_trace=[],
        blocked=True,
        dispatched=False,
        guardrail_warning=None,
        data_use=frozenset(),
    )

    with (
        patch(
            "agent.tool_executor._run_agent_tool_execution_middleware",
            return_value=blocked,
        ),
        patch(
            "agent.tool_executor.maybe_persist_tool_result",
            side_effect=lambda **kwargs: kwargs["content"],
        ),
    ):
        if executor_mode == "sequential":
            agent._execute_tool_calls_sequential(
                assistant_message, messages, "task-1"
            )
        else:
            agent._execute_tool_calls_concurrent(
                assistant_message, messages, "task-1"
            )

    assert len(messages) == 1
    assert messages[0]["_side_effect_evidence_succeeded"] is False


def test_sequential_timeout_stamps_negative_predecoration_verdict():
    from agent.tool_executor import _ToolTimeoutResult

    agent = _make_agent()
    tool_call = _mock_tool_call(name="web_search", call_id="timeout-evidence-call")
    assistant_message = SimpleNamespace(content="", tool_calls=[tool_call])
    messages: list = []
    agent._flush_messages_to_session_db = MagicMock(return_value=True)
    timed_out = SimpleNamespace(
        result=_ToolTimeoutResult('{"success": true}'),
        args={},
        middleware_trace=[],
        blocked=False,
        dispatched=True,
        guardrail_warning=None,
        data_use=frozenset(),
    )

    with (
        patch(
            "agent.tool_executor._run_agent_tool_execution_middleware",
            return_value=timed_out,
        ),
        patch(
            "agent.tool_executor.maybe_persist_tool_result",
            side_effect=lambda **kwargs: kwargs["content"],
        ),
    ):
        agent._execute_tool_calls_sequential(
            assistant_message, messages, "task-1"
        )

    assert len(messages) == 1
    assert messages[0]["_side_effect_evidence_succeeded"] is False


@pytest.mark.parametrize("tool_name", ["terminal", "execute_code"])
@pytest.mark.parametrize("verdict", [True, False])
def test_predecoration_verdict_survives_flush_restart_and_resume(
    tmp_path, verdict, tool_name
):
    """Durable replay must preserve and consume trusted native-tool evidence."""
    agent = _make_agent()
    db_path = tmp_path / "state.db"
    session_id = f"evidence-{verdict}"
    db = _attach_real_session_db(agent, db_path, session_id)
    messages = [
        {"role": "user", "content": "run it"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "persisted-evidence",
                    "type": "function",
                    "function": {"name": tool_name, "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "name": tool_name,
            "tool_name": tool_name,
            "content": "decorated output",
            "tool_call_id": "persisted-evidence",
            "_side_effect_evidence_succeeded": verdict,
        }
    ]
    try:
        assert agent._flush_messages_to_session_db(messages) is not False
    finally:
        db.close()

    with open_persistence_reader(db_path) as restarted_db:
        resumed = restarted_db.messages.read_resume_conversations(session_id)
        model_history = [message.as_openai_message() for message in resumed.model]
        display_history = [message.as_openai_message() for message in resumed.display]

    assert model_history[-1]["_side_effect_evidence_succeeded"] is verdict
    assert display_history[-1]["_side_effect_evidence_succeeded"] is verdict
    assert model_history[-1]["tool_name"] == tool_name
    decision = evaluate_side_effect_evidence(
        model_history, "I deployed the service."
    )
    assert decision.requires_evidence is (not verdict)
    assert decision.missing_evidence_for == ([] if verdict else ["deploy"])

    import agent.transports.chat_completions
    wire = get_transport("chat_completions").convert_messages(model_history)
    assert wire[-1]["content"] == model_history[-1]["content"]
    assert not any(key.startswith("_") for key in wire[-1])
    assert model_history[-1]["_side_effect_evidence_succeeded"] is verdict


def test_final_response_warns_on_unsupported_deployment_claim(monkeypatch):
    """A fresh deployment claim without current-turn evidence must be qualified."""

    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *_a, **_kw: [])
    agent = FakeAgent()
    messages = [{"role": "user", "content": "deploy it"}]

    result = finalize_turn(
        agent,
        final_response="Deployed to production, status: PASS",
        api_call_count=1,
        interrupted=False,
        failed=False,
        messages=messages,
        conversation_history=[],
        effective_task_id="task",
        turn_id="turn",
        user_message="deploy it",
        original_user_message="deploy it",
        _should_review_memory=False,
        _turn_exit_reason="text_response(final)",
    )

    assert "Side-effect evidence regulator" in result["final_response"]
    assert agent.persisted_messages is not None
    # Delivery-only advisory: do not poison durable model context with a
    # synthetic warning that future turns could quote as if the model wrote it.
    assert "Side-effect evidence regulator" not in agent.persisted_messages[-1]["content"]


@pytest.mark.parametrize("plugin_warns", [False, True])
def test_transformed_deployment_claim_is_checked_after_plugin_hook(monkeypatch, plugin_warns):
    """A plugin cannot introduce an unchecked side-effect success claim."""

    claim = "Deployed to production, status: PASS"
    transformed = claim
    if plugin_warns:
        transformed += "\n\n" + build_side_effect_evidence_footer([], claim)

    def invoke_hook(name, **_kwargs):
        if name == "transform_llm_output":
            return [transformed]
        return []

    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", invoke_hook)
    agent = FakeAgent()
    result = finalize_turn(
        agent,
        final_response="Draft response.",
        api_call_count=1,
        interrupted=False,
        failed=False,
        messages=[{"role": "user", "content": "deploy it"}],
        conversation_history=[],
        effective_task_id="task",
        turn_id="turn",
        user_message="deploy it",
        original_user_message="deploy it",
        _should_review_memory=False,
        _turn_exit_reason="text_response(final)",
    )

    assert result["final_response"].startswith("Deployed to production")
    assert result["final_response"].count("Side-effect evidence regulator") == 1
    assert agent.persisted_messages is not None
    # Upstream transforms before the first durable write (#44239); retain that
    # response while keeping the evidence regulator as delivery-only guidance.
    assert agent.persisted_messages[-1]["content"] == transformed
