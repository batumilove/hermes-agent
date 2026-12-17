"""The tool executor hands a side-effect-free tool's successful result to the continuity read seam after the tool
returned; errors and blocked calls are not reads, and nothing after the seam is the seam's business."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.tool_executor import _ToolCallRef, _commit_tool_result


class _Stop(Exception):
    """Raised where the executor would go on persisting: the test stops right after the seam."""


@pytest.fixture
def executor(monkeypatch):
    monkeypatch.setattr("hermes_cli.observability.shared_metrics_harness.observe_tool_outcome", lambda *a, **k: None)
    monkeypatch.setattr("agent.tool_executor.observe_onboarding_result", lambda agent, name, args, result, **kw: result)
    calls = []
    monkeypatch.setattr("agent.continuity_reads.read_returned",
                        lambda agent, name, args, result, now=None: calls.append((name, result)))
    monkeypatch.setattr("agent.tool_executor._append_pre_call_guardrail_warning", lambda *a, **k: (_ for _ in ()).throw(_Stop()))
    agent = SimpleNamespace(verbose_logging=False, _append_guardrail_observation=lambda *a, **k: a[2],
                            _record_file_mutation_result=lambda *a, **k: None, _touch_activity=lambda *a: None, _current_tool=None)
    return agent, calls


def _ref():
    return _ToolCallRef(name="read_file", args={"path": "a.txt"}, task_id="t1", call_id="c1", trace=[])


def test_the_executor_records_a_successful_read_after_the_tool_returned(executor):
    agent, calls = executor
    with pytest.raises(_Stop):
        _commit_tool_result(agent, [], _ref(), "contents", budget=None, tool_duration=0.1, is_error=False, blocked=False,
                            effect_disposition=None, observed=True)
    assert calls == [("read_file", "contents")]


def test_errors_and_blocked_calls_are_not_reads(executor):
    agent, calls = executor
    for is_error, blocked in ((True, False), (False, True)):
        with pytest.raises(_Stop):
            _commit_tool_result(agent, [], _ref(), "boom", budget=None, tool_duration=0.1, is_error=is_error, blocked=blocked,
                                effect_disposition=None, observed=True)
    assert calls == []
