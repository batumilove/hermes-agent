"""Admission-bound deadlines must not broaden retry authority or override policy."""

import logging
from types import SimpleNamespace

import pytest

from agent.model_wait import PendingTurn, current
from agent.recovery_watchdog import (
    RecoveryWatchdog,
    build_watchdog,
    request_deadline,
    transport_incident,
)


@pytest.fixture
def armed(monkeypatch):
    for key in (
        "HERMES_API_CALL_STALE_TIMEOUT",
        "HERMES_CODEX_HARD_TIMEOUT_SECONDS",
        "HERMES_STREAM_STALE_TIMEOUT",
        "HERMES_LOCAL_STREAM_STALE_TIMEOUT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        "agent.chat_completion_helpers.get_provider_stale_timeout", lambda *a: None
    )
    turn = PendingTurn(None, {}, "original", watchdog=RecoveryWatchdog(3))
    agent = SimpleNamespace(
        session_id="original", provider="custom", model="m", _pending_model_turn=turn
    )
    token = current.set(turn)
    try:
        yield agent, turn
    finally:
        current.reset(token)


@pytest.mark.parametrize("streaming", [True, False])
def test_recovery_deadline_respects_shorter_and_operator_limits(
    armed, monkeypatch, streaming
):
    agent, _ = armed
    assert request_deadline(agent, 20, streaming=streaming) == 3
    assert request_deadline(agent, 1, streaming=streaming) == 1
    assert request_deadline(agent, 0, streaming=streaming) == 0
    monkeypatch.setenv(
        "HERMES_STREAM_STALE_TIMEOUT" if streaming else "HERMES_API_CALL_STALE_TIMEOUT",
        "20",
    )
    assert request_deadline(agent, 20, streaming=streaming) == 20


@pytest.mark.parametrize(
    "field,value",
    [
        ("session_id", "foreign"),
        ("is_subagent", True),
        ("_interrupt_requested", True),
        ("_pending_model_turn", None),
    ],
)
def test_out_of_scope_wait_keeps_native_deadline(armed, field, value):
    agent, turn = armed
    setattr(agent, field, value)
    assert request_deadline(agent, 20) == 20
    assert turn.watchdog.failures == 0


def test_mutation_and_custom_provider_keep_native_deadline(armed, monkeypatch):
    agent, turn = armed
    turn.eligible = False
    assert request_deadline(agent, 90) == 90
    turn.eligible = True
    monkeypatch.setattr(
        "agent.chat_completion_helpers.get_provider_stale_timeout", lambda *a: 90
    )
    assert request_deadline(agent, 90) == 90


def test_cron_budget_and_opt_out(monkeypatch):
    config = {"agent": {"turn_liveness": {"timeout_s": 80}}}
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: config)
    monkeypatch.setattr("cron.scheduler._cron_inactivity_seconds", lambda: 20)
    monkeypatch.setenv("HERMES_AGENT_TIMEOUT", "100")
    assert build_watchdog(cron=True).timeout == 10
    assert build_watchdog(cron=False).timeout == 40
    config["agent"]["turn_liveness"]["timeout_s"] = 0
    assert build_watchdog(cron=True) is None


def test_no_alarm_on_recovery_and_one_alert_when_exhausted(armed, caplog):
    agent, turn = armed
    with caplog.at_level(logging.ERROR, logger="agent.recovery_watchdog"):
        transport_incident(agent, "stream_reconnect")
        transport_incident(agent, "stream_reconnect")
        turn.watchdog.settled("example", "completed")
        turn.watchdog.settled("cancelled", "interrupted")
        assert not caplog.records
        turn.watchdog.settled("failed", "failed")
        assert len(caplog.records) == 1
        assert "incidents=2 outcome=failed" in caplog.text


def test_local_override_and_codex_keep_progress_deadlines(armed):
    agent, turn = armed
    agent.base_url = "http://127.0.0.1:8080/v1"
    turn.watchdog.local_override = True
    assert request_deadline(agent, 900, streaming=True) == 900
    agent.api_mode = "codex_responses"
    assert request_deadline(agent, 900) == 900


@pytest.mark.parametrize("reason", ["turn_inactivity", "cron_inactivity"])
def test_unrecovered_stall_is_reported_even_when_interrupted(armed, caplog, reason):
    agent, turn = armed
    with caplog.at_level(logging.ERROR, logger="agent.recovery_watchdog"):
        transport_incident(agent, reason)
        turn.watchdog.settled("blocked", "interrupted")
    assert len(caplog.records) == 1
    assert f"last_incident={reason}" in caplog.text
