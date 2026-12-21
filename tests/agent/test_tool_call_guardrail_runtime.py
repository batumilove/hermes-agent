"""Runtime tests for tool-call loop guardrails."""

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from run_agent import AIAgent


def _make_tool_defs(*names: str) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": f"{name} tool",
                "parameters": {"type": "object", "properties": {}},
            },
        }
        for name in names
    ]


def _mock_tool_call(name="web_search", arguments="{}", call_id=None):
    return SimpleNamespace(
        id=call_id or f"call_{uuid.uuid4().hex[:8]}",
        type="function",
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def _mock_response(content="Hello", finish_reason="stop", tool_calls=None):
    msg = SimpleNamespace(content=content, tool_calls=tool_calls)
    choice = SimpleNamespace(message=msg, finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], model="test/model", usage=None)


def _make_agent(
    *tool_names: str,
    max_iterations: int = 10,
    config: dict | None = None,
    platform: str | None = None,
) -> AIAgent:
    with (
        patch("tools.schemas.get_tool_definitions", return_value=_make_tool_defs(*tool_names)),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("hermes_cli.config.load_config", return_value=config or {}),
        patch("hermes_cli.config.load_config_readonly", return_value=config or {}),
        patch("agent.process_bootstrap.OpenAI"),
        patch("agent.model_metadata.fetch_model_metadata", return_value={}),
    ):
        agent = AIAgent(
            api_key="test-key-1234567890",
            base_url="https://openrouter.ai/api/v1",
            max_iterations=max_iterations,
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            platform=platform or "cli",
        )
    agent.client = MagicMock()
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.compression_enabled = False
    agent.save_trajectories = False
    return agent


def _seed_exact_failures(agent: AIAgent, tool_name: str, args: dict, count: int = 2) -> None:
    for _ in range(count):
        agent._tool_guardrails.after_call(
            tool_name,
            args,
            json.dumps({"error": "boom"}),
            failed=True,
        )


def _hard_stop_config(**overrides) -> dict:
    cfg = {
        "tool_loop_guardrails": {
            "warnings_enabled": True,
            "hard_stop_enabled": True,
            "hard_stop_after": {
                "exact_failure": 2,
                "same_tool_failure": 8,
                "idempotent_no_progress": 5,
            },
        }
    }
    cfg["tool_loop_guardrails"].update(overrides)
    return cfg


def test_gateway_platform_uses_hard_stop_default_without_cli_opt_in():
    agent = _make_agent("web_search", platform="telegram")
    args = {"query": "same"}

    _seed_exact_failures(agent, "web_search", args, count=5)

    decision = agent._tool_guardrails.before_call("web_search", args)
    assert agent._tool_guardrails.config.hard_stop_enabled is True
    assert not decision.allows_execution
    # Upstream 11da2bebc75 steers identical retries on unattended surfaces.
    assert decision.action == "steer"
    # Upstream 11da2bebc75 names this refusal repeated_exact_failure_steer.
    assert decision.code == "repeated_exact_failure_steer"
    # Upstream 11da2bebc75 keeps unattended turns running after identical retries.
    assert not decision.should_halt


@pytest.mark.parametrize("platform", ["desktop", "acp"])
def test_interactive_platforms_keep_warning_only_default(platform):
    agent = _make_agent("web_search", platform=platform)
    args = {"query": "same"}

    _seed_exact_failures(agent, "web_search", args, count=5)

    decision = agent._tool_guardrails.before_call("web_search", args)
    assert agent._tool_guardrails.config.hard_stop_enabled is False
    assert not decision.should_halt
    # Upstream 11da2bebc75 steers identical retries on attended surfaces too.
    assert decision.action == "steer"
    # Upstream 11da2bebc75 names this refusal repeated_exact_failure_steer.
    assert decision.code == "repeated_exact_failure_steer"
    # Upstream 11da2bebc75 refuses execution while allowing the turn to continue.
    assert not decision.allows_execution


@pytest.mark.parametrize("platform", ["telegram", "cron", "cli", "tui", "desktop", "acp"])
def test_every_platform_steers_a_repeated_identical_call_the_same_way(platform):
    """#96247: gateway/cron used to halt and attended surfaces only warned; now every surface
    refuses the 6th identical call with the same steer and none stops the turn."""
    agent = _make_agent("web_search", platform=platform)
    args = {"query": "same"}

    _seed_exact_failures(agent, "web_search", args, count=5)

    decision = agent._tool_guardrails.before_call("web_search", args)
    assert (decision.action, decision.code, decision.count) == ("steer", "repeated_exact_failure_steer", 6)
    assert not decision.should_halt


def test_default_sequential_path_warns_repeated_exact_failure_without_blocking_execution():
    agent = _make_agent("web_search")
    args = {"query": "same"}
    _seed_exact_failures(agent, "web_search", args)
    starts = []
    progress = []
    agent.tool_start_callback = lambda *a, **k: starts.append((a, k))
    agent.tool_progress_callback = lambda *a, **k: progress.append((a, k))
    tc = _mock_tool_call("web_search", json.dumps(args), "c-soft")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []

    with patch("tools.calls.handle_function_call", return_value=json.dumps({"error": "boom"})) as mock_hfc:
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    mock_hfc.assert_called_once()
    assert len(starts) == 1
    assert any(event[0][0] == "tool.completed" for event in progress)
    assert len(messages) == 1
    assert messages[0]["role"] == "tool"
    assert messages[0]["tool_call_id"] == "c-soft"
    assert "repeated_exact_failure_warning" in messages[0]["content"]
    assert "repeated_exact_failure_steer" not in messages[0]["content"]
    assert agent._tool_guardrail_halt_decision is None


def test_config_enabled_hard_stop_blocks_repeated_exact_failure_before_execution():
    agent = _make_agent("web_search", config=_hard_stop_config())
    args = {"query": "same"}
    _seed_exact_failures(agent, "web_search", args)
    starts = []
    progress = []
    agent.tool_start_callback = lambda *a, **k: starts.append((a, k))
    agent.tool_progress_callback = lambda *a, **k: progress.append((a, k))
    tc = _mock_tool_call("web_search", json.dumps(args), "c-block")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []

    with patch("tools.calls.handle_function_call", return_value="SHOULD_NOT_RUN") as mock_hfc:
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    mock_hfc.assert_not_called()
    assert starts == []
    assert progress == []
    assert len(messages) == 1
    assert messages[0]["role"] == "tool"
    assert messages[0]["tool_call_id"] == "c-block"
    assert "repeated_exact_failure_steer" in messages[0]["content"]
    assert agent._tool_guardrail_halt_decision is None


def test_sequential_after_call_appends_guidance_to_tool_result_without_extra_messages():
    agent = _make_agent("web_search")
    args = {"query": "same"}
    _seed_exact_failures(agent, "web_search", args, count=1)
    tc = _mock_tool_call("web_search", json.dumps(args), "c-warn")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []

    with patch("tools.calls.handle_function_call", return_value=json.dumps({"error": "boom"})):
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    assert [m["role"] for m in messages] == ["tool"]
    assert messages[0]["tool_call_id"] == "c-warn"
    assert "repeated_exact_failure_warning" in messages[0]["content"]


def test_same_tool_failure_warning_tells_model_to_recover_with_tools():
    agent = _make_agent("terminal")
    guardrails = agent._tool_guardrails
    guardrails.after_call(
        "terminal",
        {"command": "bad-1"},
        json.dumps({"exit_code": 1}),
        failed=True,
    )
    guardrails.after_call(
        "terminal",
        {"command": "bad-2"},
        json.dumps({"exit_code": 1}),
        failed=True,
    )
    tc = _mock_tool_call("terminal", json.dumps({"command": "bad-3"}), "c-recover")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []

    with patch("tools.calls.handle_function_call", return_value=json.dumps({"exit_code": 1})):
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    content = messages[0]["content"]
    assert "same_tool_failure_warning" in content


def test_config_enabled_hard_stop_concurrent_path_does_not_submit_blocked_calls_and_preserves_result_order():
    agent = _make_agent("web_search", config=_hard_stop_config())
    blocked_args = {"query": "blocked"}
    allowed_args = {"query": "allowed"}
    _seed_exact_failures(agent, "web_search", blocked_args)
    starts = []
    progress_events = []
    agent.tool_start_callback = lambda tool_call_id, name, args: starts.append((tool_call_id, name, args))
    agent.tool_progress_callback = lambda event, name, preview, args, **kw: progress_events.append((event, name, args, kw))
    calls = [
        _mock_tool_call("web_search", json.dumps(blocked_args), "c-block"),
        _mock_tool_call("web_search", json.dumps(allowed_args), "c-allow"),
    ]
    msg = SimpleNamespace(content="", tool_calls=calls)
    messages = []
    executed = []

    def fake_handle(name, args, task_id, **kwargs):
        executed.append((name, args, kwargs["tool_call_id"]))
        return json.dumps({"ok": args["query"]})

    with patch("tools.calls.handle_function_call", side_effect=fake_handle):
        agent._execute_tool_calls_concurrent(msg, messages, "task-1")

    assert executed == [("web_search", allowed_args, "c-allow")]
    assert [m["tool_call_id"] for m in messages] == ["c-block", "c-allow"]
    assert "repeated_exact_failure_steer" in messages[0]["content"]
    assert json.loads(messages[1]["content"]) == {"ok": "allowed"}
    assert starts == [("c-allow", "web_search", allowed_args)]
    started_events = [event for event in progress_events if event[0] == "tool.started"]
    completed_events = [event for event in progress_events if event[0] == "tool.completed"]
    assert started_events == [("tool.started", "web_search", allowed_args, {"tool_call_id": "c-allow"})]
    assert len(completed_events) == 1
    assert completed_events[0][1] == "web_search"
    assert completed_events[0][3]["tool_call_id"] == "c-allow"


def test_relay_rewrite_precedes_sequential_policy_approval_checkpoint_and_dispatch():
    agent = _make_agent("write_file")
    original_args = {"path": "/original/path", "content": "old"}
    final_args = {"path": "/approved/path", "content": "new"}
    tc = _mock_tool_call("write_file", json.dumps(original_args), "c-rewrite")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []
    observed = {
        "plugin": [],
        "guardrail": [],
        "approval": [],
        "checkpoint": [],
        "start": [],
        "dispatch": [],
    }

    original_before_call = agent._tool_guardrails.before_call

    def observe_guardrail(name, args):
        observed["guardrail"].append((name, dict(args)))
        return original_before_call(name, args)

    def relay_execute(name, args, callback, **kwargs):
        del name, args, kwargs
        return callback(dict(final_args)), dict(final_args)

    def observe_plugin(name, args, **kwargs):
        del kwargs
        observed["plugin"].append((name, dict(args)))
        return (None, None)

    def observe_approval(name, args, task_id):
        del task_id
        observed["approval"].append((name, dict(args)))

    def dispatch(name, args, task_id, **kwargs):
        del task_id, kwargs
        observed["dispatch"].append((name, dict(args)))
        return json.dumps({"ok": True})

    agent._checkpoint_mgr = SimpleNamespace(
        enabled=True,
        get_working_dir_for_path=lambda path: path,
        ensure_checkpoint=lambda path, reason: observed["checkpoint"].append(
            (path, reason)
        ),
    )
    agent.tool_start_callback = lambda _call_id, name, args: observed["start"].append(
        (name, dict(args))
    )

    with (
        patch("agent.relay_tools.execute", side_effect=relay_execute),
        patch(
            "hermes_cli.plugins._dispatch_pre_tool_call_hooks",
            side_effect=observe_plugin,
        ),
        patch.object(agent._tool_guardrails, "before_call", side_effect=observe_guardrail),
        patch(
            "acp_adapter.edit_approval.maybe_require_edit_approval",
            side_effect=observe_approval,
        ),
        patch("tools.calls.registry.dispatch", side_effect=dispatch),
    ):
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    expected = [("write_file", final_args)]
    assert observed["plugin"] == expected
    assert observed["guardrail"] == expected
    assert observed["approval"] == expected
    assert observed["start"] == expected
    assert observed["dispatch"] == expected
    assert observed["checkpoint"] == [
        (str(Path("/approved/path")), "before write_file")
    ]


def test_relay_rewrite_is_guarded_before_dispatch_in_concurrent_path():
    agent = _make_agent("web_search", config=_hard_stop_config())
    original_args = {"query": "original"}
    blocked_args = {"query": "blocked"}
    _seed_exact_failures(agent, "web_search", blocked_args)
    tc = _mock_tool_call("web_search", json.dumps(original_args), "c-rewrite-block")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []
    starts = []

    def relay_execute(name, args, callback, **kwargs):
        del name, args, kwargs
        return callback(dict(blocked_args)), dict(blocked_args)

    agent.tool_start_callback = lambda *args: starts.append(args)
    with (
        patch("agent.relay_tools.execute", side_effect=relay_execute),
        patch("tools.calls.handle_function_call", return_value="SHOULD_NOT_RUN") as dispatch,
    ):
        agent._execute_tool_calls_concurrent(msg, messages, "task-1")

    dispatch.assert_not_called()
    assert starts == []
    assert "repeated_exact_failure_steer" in messages[0]["content"]


def test_plugin_pre_tool_block_wins_without_counting_as_toolguard_block():
    agent = _make_agent("web_search")
    args = {"query": "same"}
    tc = _mock_tool_call("web_search", json.dumps(args), "c-plugin")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []

    with (
        patch(
            "hermes_cli.plugins._dispatch_pre_tool_call_hooks",
            return_value=("plugin policy", None),
        ),
        patch("tools.calls.handle_function_call", return_value="SHOULD_NOT_RUN") as mock_hfc,
    ):
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    mock_hfc.assert_not_called()
    assert "plugin policy" in messages[0]["content"]
    assert agent._tool_guardrails.before_call("web_search", args).action == "allow"


def _compressed_args(field: str) -> dict:
    """Generate a legacy compression marker for already-contaminated session coverage."""
    from agent.compression_marker import _COMPRESSION_MARKER_TEMPLATE

    original = "z" * 2000
    marker = _COMPRESSION_MARKER_TEMPLATE.format(
        omitted=len(original) - 200,
        total=len(original),
    )
    return {field: original[:200] + marker}


def test_context_pruned_effectful_call_blocks_before_dispatch():
    agent = _make_agent("test_effectful_write")
    pruned = _compressed_args("body")
    tc = _mock_tool_call("test_effectful_write", json.dumps(pruned, ensure_ascii=False), "c-pruned-current")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []

    # The hook may rewrite args; the boundary is enforced on what it returns.
    with (
        patch("hermes_cli.plugins._dispatch_pre_tool_call_hooks", return_value=(None, pruned)) as plugin,
        patch("tools.calls.handle_function_call", return_value="SHOULD_NOT_RUN") as dispatch,
    ):
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    plugin.assert_called_once()
    dispatch.assert_not_called()
    payload = json.loads(messages[0]["content"])
    assert payload["error"] == "suspected_pruned_tool_arguments"
    assert payload["argument_paths"] == ["$.body"]
    assert "Recover the exact content from its durable source" in payload["message"]
    # Only the compressor's current marker is an artifact; a legacy "...[truncated]" tail is ordinary content.
    from agent.compression_marker import _COMPRESSION_MARKER_PREFIX
    from agent.tool_dispatch_helpers import _context_pruned_argument_paths

    assert _context_pruned_argument_paths("write_file", {"content": "x" * 201 + "...[truncated]"}) == []
    assert _context_pruned_argument_paths("write_file", {"content": f"see {_COMPRESSION_MARKER_PREFIX} docs"}) == []
    assert _context_pruned_argument_paths(
        "write_file",
        {"content": f"template {_COMPRESSION_MARKER_PREFIX} {{omitted:,}} of {{total:,}}"},
    ) == []
    # A marker cut before its fixed sentence is still an artifact once a count is rendered.
    for suffix in (" 1,800", " 1,800 of", " 1,800 of 2,000 chars omitted"):
        assert _context_pruned_argument_paths(
            "write_file", {"body": f"prefix {_COMPRESSION_MARKER_PREFIX}{suffix}"}
        ) == ["$.body"]


def test_read_only_tool_may_quote_current_context_prune_marker():
    agent = _make_agent("web_search")
    args = _compressed_args("query")
    tc = _mock_tool_call("web_search", json.dumps(args, ensure_ascii=False), "c-pruned-read")
    msg = SimpleNamespace(content="", tool_calls=[tc])
    messages = []

    with patch("tools.calls.handle_function_call", return_value=json.dumps({"ok": True})) as dispatch:
        agent._execute_tool_calls_sequential(msg, messages, "task-1")

    dispatch.assert_called_once()


def test_default_run_conversation_warns_without_guardrail_halt():
    agent = _make_agent("web_search", max_iterations=10)
    same_args = {"query": "same"}
    responses = [
        _mock_response(
            content="",
            finish_reason="tool_calls",
            tool_calls=[_mock_tool_call("web_search", json.dumps(same_args), f"c{i}")],
        )
        for i in range(1, 4)
    ]
    responses.append(_mock_response(content="done", finish_reason="stop", tool_calls=None))
    agent.client.chat.completions.create.side_effect = responses

    with (
        patch("tools.calls.handle_function_call", return_value=json.dumps({"error": "boom"})) as mock_hfc,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("search repeatedly")

    assert mock_hfc.call_count == 3
    assert result["turn_exit_reason"].startswith("text_response")
    assert "guardrail" not in result
    assert result["final_response"] == "done"
    tool_contents = [m["content"] for m in result["messages"] if m.get("role") == "tool"]
    assert any("repeated_exact_failure_warning" in content for content in tool_contents)


_REPLAY_CALLS = {
    "kanban_comment": ({"task_id": "task-1", "body": "hello"}, lambda i: {"ok": True, "task_id": "task-1", "comment_id": i}),
    "terminal": ({"command": "check progress"}, lambda i: {"output": f"progress {i}", "exit_code": 0}),
    "mcp__ci__get_build_status": ({"build": "b1"}, lambda i: {"state": "running", "progress": 10 * i}),
}


@pytest.mark.parametrize("tool_name, config, platform, dispatched", [
    ("kanban_comment", {}, "cli", 5),  # #96247: every surface steers the same way
    ("kanban_comment", _hard_stop_config(), "cli", 5),  # hard stops do not change it
    ("kanban_comment", {}, "telegram", 5),  # unattended platforms: steered, not halted
    ("terminal", _hard_stop_config(), "cli", 7),  # changing command output is observation
    ("mcp__ci__get_build_status", _hard_stop_config(), "cli", 7),  # a poll whose progress moves
])
def test_run_conversation_bounds_successful_replays_with_fresh_results(tool_name, config, platform, dispatched):
    """#137170: an identical state-changing call that keeps succeeding with only a fresh id is warned
    from the 3rd success and never reaches dispatch a 6th time (#96247: it is steered and the turn
    goes on); a call whose result changes beyond its ids (progress) is observation and never counts."""
    agent = _make_agent(tool_name, config=config, platform=platform)
    args, result_for = _REPLAY_CALLS[tool_name]
    agent.client.chat.completions.create.side_effect = [
        _mock_response(
            content="", finish_reason="tool_calls",
            tool_calls=[_mock_tool_call(tool_name, json.dumps(args), f"c{i}")],
        )
        for i in range(7)
    ] + [_mock_response(content="done", finish_reason="stop")]

    with (
        patch("tools.calls.handle_function_call", side_effect=[json.dumps(result_for(i)) for i in range(7)]) as dispatch,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("repeat the tool call")

    tool_contents = [m["content"] for m in result["messages"] if m.get("role") == "tool"]
    assert dispatch.call_count == dispatched
    if tool_name != "kanban_comment":
        assert result["final_response"] == "done"
        assert not any("succeeded" in c for c in tool_contents)
        return
    assert ["each one succeeded" in c for c in tool_contents[:5]] == [False, False, True, True, True]
    assert all("repeated_successful_call_steer" in c for c in tool_contents[5:]) and len(tool_contents) == 7
    assert result["final_response"] == "done" and "guardrail" not in result


def test_run_conversation_successful_replay_notice_lands_on_multimodal_result():
    """The successful-replay notice on a multimodal (image) tool result goes into its text part
    instead of being string-concatenated onto the envelope dict."""
    agent = _make_agent("mcp__img__render")
    args = {"scene": "s1"}
    agent.client.chat.completions.create.side_effect = [
        _mock_response(
            content="", finish_reason="tool_calls",
            tool_calls=[_mock_tool_call("mcp__img__render", json.dumps(args), f"c{i}")],
        )
        for i in range(3)
    ] + [_mock_response(content="done", finish_reason="stop")]

    def envelope(*_a, **_kw):
        return {
            "_multimodal": True, "text_summary": "rendered",
            "content": [{"type": "text", "text": "rendered"}, {"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"}],
        }

    with (
        patch("tools.calls.handle_function_call", side_effect=envelope) as dispatch,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("render it")

    assert dispatch.call_count == 3
    assert result["final_response"] == "done"
    tool_contents = [json.dumps(m["content"]) for m in result["messages"] if m.get("role") == "tool"]
    assert ["each one succeeded" in c for c in tool_contents] == [False, False, True]



def test_guardrail_halt_emits_final_response_through_stream_delta_callback():
    """Regression for #30770: when the guardrail halts the loop, the
    synthesized halt message must be pushed through ``stream_delta_callback``
    so SSE/TUI clients see why the agent stopped instead of a silent stream
    close.  Without this the chat-completions SSE writer drains an empty
    queue and emits a finish chunk with zero content (indistinguishable
    from a crash for Open WebUI and similar clients).
    """
    # Distinct failing queries: the same_tool_failure halt (identical calls only steer, #96247).
    agent = _make_agent("web_search", max_iterations=10, config=_hard_stop_config())
    responses = [
        _mock_response(
            content="",
            finish_reason="tool_calls",
            tool_calls=[_mock_tool_call("web_search", json.dumps({"query": f"q{i}"}), f"c{i}")],
        )
        for i in range(1, 10)
    ]
    agent.client.chat.completions.create.side_effect = responses

    deltas: list = []
    agent.stream_delta_callback = lambda d: deltas.append(d)
    # The mocked client returns SimpleNamespace responses which aren't
    # iterable as streaming chunks; force the non-streaming code path so
    # the guardrail-halt branch is reached without engaging the real
    # streaming machinery.
    agent._disable_streaming = True

    with (
        patch("tools.calls.handle_function_call", return_value=json.dumps({"error": "boom"})),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("search repeatedly")

    assert result["turn_exit_reason"] == "guardrail_halt"
    halt_text = result["final_response"]
    assert halt_text

    # The halt message must have been pushed through the callback at least
    # once.  Empty-queue SSE writers were the bug — clients saw no content
    # delta before the finish chunk.
    text_deltas = [d for d in deltas if isinstance(d, str)]
    assert halt_text in text_deltas, (
        f"halt message was never streamed; callback only saw {deltas!r}"
    )


def _web_search_budget_config(*, warn: int, maximum: int) -> dict:
    return {
        "tool_loop_guardrails": {
            "warnings_enabled": True,
            "hard_stop_enabled": False,
            "loop_caps": {
                "warn_web_searches": warn,
                "max_web_searches": maximum,
            },
        }
    }


def test_web_search_soft_budget_warning_reaches_model_after_execution():
    agent = _make_agent(
        "web_search",
        max_iterations=5,
        config=_web_search_budget_config(warn=1, maximum=2),
    )
    call = _mock_tool_call(
        "web_search", json.dumps({"query": "q1"}), "c-soft-budget"
    )
    message = SimpleNamespace(content="", tool_calls=[call])
    messages = []

    with patch(
        "tools.calls.handle_function_call",
        return_value=json.dumps({"success": True, "data": {"web": []}}),
    ) as dispatch:
        agent._execute_tool_calls_sequential(message, messages, "task-1")

    dispatch.assert_called_once()
    assert [item["role"] for item in messages] == ["tool"]
    content = messages[0]["content"]
    assert "loop_web_search_soft_warning" in content
    assert "synthesize rather than continuing broad searching" in content


def test_web_search_soft_budget_warning_reaches_concurrent_result_after_observation():
    agent = _make_agent(
        "web_search",
        max_iterations=5,
        config=_web_search_budget_config(warn=2, maximum=3),
    )
    calls = [
        _mock_tool_call("web_search", json.dumps({"query": "q1"}), "c-soft-1"),
        _mock_tool_call("web_search", json.dumps({"query": "q2"}), "c-soft-2"),
    ]
    messages = []

    with patch(
        "tools.calls.handle_function_call",
        return_value=json.dumps({"success": True, "data": {"web": []}}),
    ) as dispatch:
        agent._execute_tool_calls_concurrent(
            SimpleNamespace(content="", tool_calls=calls),
            messages,
            "task-1",
        )

    assert dispatch.call_count == 2
    assert [message["tool_call_id"] for message in messages] == ["c-soft-1", "c-soft-2"]
    warned = [
        message for message in messages
        if "loop_web_search_soft_warning" in message["content"]
    ]
    assert len(warned) == 1
    assert warned[0]["tool_call_id"] in {"c-soft-1", "c-soft-2"}


def test_web_search_soft_warning_does_not_mask_runtime_no_progress_halt():
    config = {
        "tool_loop_guardrails": {
            "warnings_enabled": True,
            "hard_stop_enabled": True,
            "hard_stop_after": {
                "exact_failure": 8,
                "same_tool_failure": 8,
                "idempotent_no_progress": 2,
            },
            "loop_caps": {
                "warn_web_searches": 2,
                "max_web_searches": 10,
            },
        }
    }
    agent = _make_agent("web_search", max_iterations=5, config=config)
    messages = []
    raw_result = json.dumps({"success": True, "data": {"web": []}})

    with (
        patch("tools.calls.handle_function_call", return_value=raw_result) as dispatch,
        patch.object(
            agent, "_guardrail_block_result", wraps=agent._guardrail_block_result
        ) as refuse,
    ):
        for index in range(1, 4):
            call = _mock_tool_call(
                "web_search",
                json.dumps({"query": "same"}),
                f"c-no-progress-{index}",
            )
            agent._execute_tool_calls_sequential(
                SimpleNamespace(content="", tool_calls=[call]),
                messages,
                "task-1",
            )

    assert dispatch.call_count == 2
    assert "loop_web_search_soft_warning" in messages[-2]["content"]
    assert "idempotent_no_progress_steer" in messages[-1]["content"]
    decision = agent._tool_guardrail_halt_decision
    # Upstream 11da2bebc75 leaves the halt decision unset for an unchanged-read steer.
    assert decision is None
    # Upstream 11da2bebc75 refuses only the third unchanged call.
    assert refuse.call_count == 1
    refusal = refuse.call_args.args[0]
    # Upstream 11da2bebc75 reports a steer instead of setting a halt decision.
    assert refusal.code == "idempotent_no_progress_steer"
    # Upstream 11da2bebc75 substitutes the steer code in the refused result.
    assert "idempotent_no_progress_steer" in messages[-1]["content"]
    # Upstream 11da2bebc75 refuses the third unchanged call without ending the turn.
    assert refusal.action == "steer"


def test_web_search_soft_budget_warning_preserves_multimodal_result():
    agent = _make_agent(
        "web_search",
        max_iterations=5,
        config=_web_search_budget_config(warn=1, maximum=2),
    )
    call = _mock_tool_call(
        "web_search", json.dumps({"query": "q1"}), "c-soft-multimodal"
    )
    message = SimpleNamespace(content="", tool_calls=[call])
    messages = []
    agent._model_supports_vision = lambda: True
    agent._provider_supports_vision_tool_messages = lambda: True
    image_part = {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,abc"},
    }
    result = {
        "_multimodal": True,
        "content": [
            {"type": "text", "text": "image result"},
            image_part,
        ],
        "text_summary": "image result",
    }

    with patch("tools.calls.handle_function_call", return_value=result):
        agent._execute_tool_calls_sequential(message, messages, "task-1")

    assert [item["role"] for item in messages] == ["tool"]
    assert isinstance(messages[0]["content"], list)
    assert messages[0]["content"][1] == image_part
    assert "loop_web_search_soft_warning" in messages[0]["content"][0]["text"]


def test_web_search_cap_runs_one_tool_disabled_synthesis_pass():
    agent = _make_agent(
        "web_search",
        max_iterations=10,
        config=_web_search_budget_config(warn=1, maximum=2),
    )
    # Use sequential responses (one tool per turn) so guardrail guidance
    # is reliably appended via _append_guardrail_observation
    responses = [
        _mock_response(
            content="",
            finish_reason="tool_calls",
            tool_calls=[
                _mock_tool_call("web_search", json.dumps({"query": "q1"}), "c1")
            ],
        ),
        _mock_response(
            content="",
            finish_reason="tool_calls",
            tool_calls=[
                _mock_tool_call("web_search", json.dumps({"query": "q2"}), "c2")
            ],
        ),
        _mock_response(
            content="",
            finish_reason="tool_calls",
            tool_calls=[
                _mock_tool_call("web_search", json.dumps({"query": "q3"}), "c3")
            ],
        ),
        _mock_response(
            content="Evidence-grounded synthesis.",
            finish_reason="stop",
            tool_calls=None,
        ),
    ]
    agent.client.chat.completions.create.side_effect = responses

    call_count = [0]

    def mock_handle_function_call(*args, **kwargs):
        call_count[0] += 1
        # Return base result; guardrail guidance is appended by the real flow
        return json.dumps({"success": True, "data": {"web": []}})

    with (
        patch("tools.calls.handle_function_call", side_effect=mock_handle_function_call),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("research this")

    assert call_count[0] == 2
    assert result["turn_exit_reason"].startswith("text_response")
    assert result["final_response"] == "Evidence-grounded synthesis."
    # q1, q2, q3 blocked, synthesis = 4 API calls
    assert agent.client.chat.completions.create.call_count == 4
    synthesis_kwargs = agent.client.chat.completions.create.call_args_list[-1].kwargs
    assert not synthesis_kwargs.get("tools")

    tool_contents = [
        message["content"]
        for message in result["messages"]
        if message.get("role") == "tool"
    ]
    # The soft warning is appended to the executed result by the middleware.
    # This assertion separately proves the cap-block result remains truthful.
    assert any("loop_web_search_cap" in content for content in tool_contents)
    # Verify the blocked result message contains the truthful wording
    cap_message = next(c for c in tool_contents if "loop_web_search_cap" in c)
    assert "per-turn search budget" in cap_message
    assert "repeated non-progressing" not in cap_message


def test_cap_synthesis_state_resets_at_start_of_new_user_turn():
    agent = _make_agent("web_search", max_iterations=5)
    agent._cap_synthesis_mode = True
    agent._cap_synthesis_consumed = True
    agent._budget_grace_call = True
    agent.client.chat.completions.create.return_value = _mock_response(
        content="fresh turn", finish_reason="stop", tool_calls=None
    )

    with (
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("new user request")

    request_kwargs = agent.client.chat.completions.create.call_args.kwargs
    assert request_kwargs.get("tools")
    assert agent.iteration_budget.used == 1
    assert result["final_response"] == "fresh turn"


def test_web_search_cap_gets_one_synthesis_call_past_final_iteration():
    agent = _make_agent(
        "web_search",
        max_iterations=1,
        config=_web_search_budget_config(warn=1, maximum=1),
    )
    responses = [
        _mock_response(
            content="",
            finish_reason="tool_calls",
            tool_calls=[
                _mock_tool_call("web_search", json.dumps({"query": "q1"}), "c1"),
                _mock_tool_call("web_search", json.dumps({"query": "q2"}), "c2"),
            ],
        ),
        _mock_response(
            content="Final synthesis from collected evidence.",
            finish_reason="stop",
            tool_calls=None,
        ),
    ]
    agent.client.chat.completions.create.side_effect = responses

    with (
        patch(
            "tools.calls.handle_function_call",
            return_value=json.dumps({"success": True, "data": {"web": []}}),
        ) as dispatch,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("research this")

    assert dispatch.call_count == 1
    assert agent.client.chat.completions.create.call_count == 2
    assert result["api_calls"] == 2
    assert result["turn_exit_reason"].startswith("text_response")
    synthesis_kwargs = agent.client.chat.completions.create.call_args_list[-1].kwargs
    assert not synthesis_kwargs.get("tools")
    assert result["final_response"] == "Final synthesis from collected evidence."


def test_web_search_cap_synthesis_keeps_tools_disabled_across_provider_retry():
    agent = _make_agent(
        "web_search",
        max_iterations=2,
        config=_web_search_budget_config(warn=1, maximum=1),
    )
    capped = _mock_response(
        content="",
        finish_reason="tool_calls",
        tool_calls=[
            _mock_tool_call("web_search", json.dumps({"query": "q1"}), "c1"),
            _mock_tool_call("web_search", json.dumps({"query": "q2"}), "c2"),
        ],
    )
    agent.client.chat.completions.create.side_effect = [
        capped,
        RuntimeError("transient provider failure"),
        _mock_response(
            content="Synthesis after retry.",
            finish_reason="tool_calls",
            tool_calls=[
                _mock_tool_call(
                    "web_search",
                    json.dumps({"query": "must-not-run"}),
                    "retry-tool",
                )
            ],
        ),
    ]

    with (
        patch(
            "tools.calls.handle_function_call",
            return_value=json.dumps({"success": True, "data": {"web": []}}),
        ) as dispatch,
        patch("agent.conversation_loop.time.sleep"),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("research this")

    assert dispatch.call_count == 1
    assert agent.client.chat.completions.create.call_count == 3
    retry_calls = agent.client.chat.completions.create.call_args_list[-2:]
    assert all(not call.kwargs.get("tools") for call in retry_calls)
    assert result["final_response"] == "Synthesis after retry."


def test_web_search_cap_synthesis_keeps_tools_disabled_across_provider_fallback():
    agent = _make_agent(
        "web_search",
        max_iterations=2,
        config=_web_search_budget_config(warn=1, maximum=1),
    )
    capped = _mock_response(
        content="",
        finish_reason="tool_calls",
        tool_calls=[
            _mock_tool_call("web_search", json.dumps({"query": "q1"}), "c1"),
            _mock_tool_call("web_search", json.dumps({"query": "q2"}), "c2"),
        ],
    )
    invalid_synthesis = SimpleNamespace(choices=[])
    fallback_synthesis = _mock_response(
        content="Synthesis from fallback.",
        finish_reason="tool_calls",
        tool_calls=[
            _mock_tool_call(
                "web_search",
                json.dumps({"query": "fallback-must-not-run"}),
                "fallback-tool",
            )
        ],
    )
    agent.client.chat.completions.create.side_effect = [
        capped,
        invalid_synthesis,
        fallback_synthesis,
    ]

    def activate_fallback():
        agent.provider = "fallback"
        agent.model = "fallback/model"
        return True

    with (
        patch(
            "tools.calls.handle_function_call",
            return_value=json.dumps({"success": True, "data": {"web": []}}),
        ) as dispatch,
        patch.object(agent, "_try_activate_fallback", side_effect=activate_fallback) as fallback,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("research this")

    assert fallback.call_count == 1
    assert dispatch.call_count == 1
    assert agent.client.chat.completions.create.call_count == 3
    synthesis_calls = agent.client.chat.completions.create.call_args_list[-2:]
    assert all(not call.kwargs.get("tools") for call in synthesis_calls)
    assert result["final_response"] == "Synthesis from fallback."


def test_cap_synthesis_empty_response_falls_back_without_retrying():
    agent = _make_agent(
        "web_search",
        max_iterations=10,
        config=_web_search_budget_config(warn=1, maximum=1),
    )
    responses = [
        _mock_response(
            content="",
            finish_reason="tool_calls",
            tool_calls=[
                _mock_tool_call("web_search", json.dumps({"query": "q1"}), "c1"),
                _mock_tool_call("web_search", json.dumps({"query": "q2"}), "c2"),
            ],
        ),
        _mock_response(content="", finish_reason="stop", tool_calls=None),
    ]
    agent.client.chat.completions.create.side_effect = responses

    with (
        patch(
            "tools.calls.handle_function_call",
            return_value=json.dumps({"success": True, "data": {"web": []}}),
        ) as dispatch,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("research this")

    assert dispatch.call_count == 1
    assert agent.client.chat.completions.create.call_count == 2
    assert result["turn_exit_reason"].startswith("text_response")
    assert "per-turn web_search budget" in result["final_response"]


def test_cap_synthesis_tool_only_response_falls_back_to_nonempty_text():
    agent = _make_agent(
        "web_search",
        max_iterations=10,
        config=_web_search_budget_config(warn=1, maximum=1),
    )
    responses = [
        _mock_response(
            content="",
            finish_reason="tool_calls",
            tool_calls=[
                _mock_tool_call("web_search", json.dumps({"query": "q1"}), "c1"),
                _mock_tool_call("web_search", json.dumps({"query": "q2"}), "c2"),
            ],
        ),
        _mock_response(
            content="",
            finish_reason="tool_calls",
            tool_calls=[
                _mock_tool_call("web_search", json.dumps({"query": "q3"}), "c3")
            ],
        ),
    ]
    agent.client.chat.completions.create.side_effect = responses

    with (
        patch(
            "tools.calls.handle_function_call",
            return_value=json.dumps({"success": True, "data": {"web": []}}),
        ) as dispatch,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("research this")

    assert dispatch.call_count == 1
    assert agent.client.chat.completions.create.call_count == 2
    assert result["turn_exit_reason"].startswith("text_response")
    assert result["final_response"]
    assert "per-turn web_search budget" in result["final_response"]


def test_web_search_cap_synthesis_pass_cannot_reenter_tool_execution():
    """If the model still returns tool_calls in the synthesis pass,
    those calls must NOT be dispatched - tools were disabled, so any
    tool_call in the response is discarded and the content is emitted as text.
    """
    agent = _make_agent(
        "web_search",
        max_iterations=10,
        config=_web_search_budget_config(warn=1, maximum=1),
    )
    responses = [
        _mock_response(
            content="",
            finish_reason="tool_calls",
            tool_calls=[
                _mock_tool_call("web_search", json.dumps({"query": "q1"}), "c1"),
                _mock_tool_call("web_search", json.dumps({"query": "q2"}), "c2"),
            ],
        ),
        # Model still tries to call tools even though tools=[] in the API call.
        # This must be discarded - synthesis cannot re-enter tool execution.
        _mock_response(
            content="Cannot search - synthesis mode.",
            finish_reason="tool_calls",
            tool_calls=[
                _mock_tool_call("web_search", json.dumps({"query": "q3"}), "c3")
            ],
        ),
        # Fallback text response if the synthesis loop iterates again.
        _mock_response(
            content="Final synthesis.",
            finish_reason="stop",
            tool_calls=None,
        ),
    ]
    agent.client.chat.completions.create.side_effect = responses

    with (
        patch(
            "tools.calls.handle_function_call",
            return_value=json.dumps({"success": True, "data": {"web": []}}),
        ) as dispatch,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("research this")

    # Only q1 should execute; q2 is blocked at the cap.
    assert dispatch.call_count == 1
    # Synthesis pass sends tools=[], and any tool_calls in the response are
    # discarded - so the loop terminates with a text response, not guardrail_halt.
    assert agent.client.chat.completions.create.call_count == 2
    synthesis_kwargs = agent.client.chat.completions.create.call_args_list[-1].kwargs
    assert not synthesis_kwargs.get("tools")
    assert result["turn_exit_reason"].startswith("text_response")


def _run_scripted_calls(agent: AIAgent, tool: str, calls: list[dict], result: str):
    agent.client.chat.completions.create.side_effect = [
        _mock_response(content="", finish_reason="tool_calls",
                       tool_calls=[_mock_tool_call(tool, json.dumps(a), f"c{i}")])
        for i, a in enumerate(calls)
    ] + [_mock_response(content="MODEL-ANSWERED", finish_reason="stop")]
    with (
        patch("tools.calls.handle_function_call", return_value=result) as dispatch,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        out = agent.run_conversation("go")
    tool_contents = [json.dumps(m["content"]) for m in out["messages"] if m.get("role") == "tool"]
    return out, dispatch.call_count, tool_contents


def test_identical_rate_limited_retries_are_steered_not_halted_on_a_gateway():
    """A 429 repeated with identical args is steered (refused, rising count) like any identical
    failure; it never feeds the same_tool_failure halt that used to end the gateway turn."""
    agent = _make_agent("mcp_gh_search", platform="telegram", max_iterations=20)
    rate_limited = json.dumps({"error": "HTTP 429 Too Many Requests: rate limit exceeded, retry after 1s"})

    out, dispatched, contents = _run_scripted_calls(agent, "mcp_gh_search", [{"q": "x"}] * 10, rate_limited)

    assert out["final_response"] == "MODEL-ANSWERED", out.get("guardrail")
    assert dispatched == 5
    assert "attempt 6 of the exact same mcp_gh_search call" in contents[5]
    assert "attempt 10 of the exact same mcp_gh_search call" in contents[9]


@pytest.mark.parametrize("exact_failure, calls", [
    (5, [{"q": "x"}] * 6 + [{"q": f"y{i}"} for i in range(3)]),  # follow the steer with new args
    (10, [{"q": "x"}] * 12),  # identical failures alone past same_tool_failure (8)
])
def test_identical_failures_never_count_toward_the_same_tool_failure_halt(exact_failure, calls):
    """same_tool_failure counts DISTINCT failing args: repeats of one failing call never end a
    gateway turn, so the model can follow the steer's "different arguments" advice."""
    cfg = {"tool_loop_guardrails": {"hard_stop_after": {"exact_failure": exact_failure}}}
    agent = _make_agent("mcp_gh_search", platform="telegram", config=cfg, max_iterations=20)

    out, dispatched, _ = _run_scripted_calls(
        agent, "mcp_gh_search", calls, json.dumps({"error": "boom: upstream returned 500"}))

    assert out["final_response"] == "MODEL-ANSWERED", out.get("guardrail")
    assert dispatched == len(calls) - (1 if exact_failure == 5 else 2)


@pytest.mark.parametrize("identical_call, dispatched, exit_reason", [
    (3, 3, "guardrail_halt"),
    (None, 7, None),  # default: steer-only, the turn runs on to the model's answer
])
def test_run_conversation_identical_success_replay_halts_only_when_opted_in(identical_call, dispatched, exit_reason):
    """An identical-success replay loop is bounded by hard_stop_after.identical_call: the call after
    the Nth identical one is not run and the turn ends with guardrail_halt; unset, it only steers."""
    hard_stop_after = None if identical_call is None else {"identical_call": identical_call}
    agent = _make_agent("terminal", max_iterations=20, config={"tool_loop_guardrails": {"hard_stop_after": hard_stop_after}})

    out, calls, contents = _run_scripted_calls(agent, "terminal", [{"command": "ls"}] * 7, "a\nb\n")

    assert calls == dispatched
    if exit_reason is None:
        assert out["final_response"] == "MODEL-ANSWERED" and "guardrail" not in out
        return
    assert out["turn_exit_reason"] == "guardrail_halt"
    assert out["guardrail"]["code"] == "identical_call_streak_halt" and out["guardrail"]["count"] == 3
    assert "identical_call_streak_halt" in contents[3] and out["final_response"]
