"""Regression coverage for the gateway's systemd stop-budget fallback.

The live ``TimeoutStopSec`` probe at startup is best-effort. When it fails or
is still running, the gateway must still fit its shutdown watchdog and its
post-teardown exit inside the generated unit's stop budget; otherwise the
watchdog is armed at ``drain + grace`` (120s for a 60s drain) and systemd
SIGKILLs at 90s before the watchdog or the post-teardown backstop can exit.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.restart import resolve_systemd_timeout_stop_sec
from gateway.run_bootstrap import _start_gateway_make_shutdown_signal_handler
from gateway.run_exit_backstop import _ExitBudget, _budget, record_systemd_stop
from gateway.run_fork_contracts import GatewayForkContractsMixin
from gateway.run_shutdown_budget import GatewayShutdownBudgetMixin
from gateway.run_startup import GatewayStartupMixin


class _Runner(GatewayForkContractsMixin):
    """Minimal stop-budget reader; the methods under test only read these attributes."""

    _SYSTEMD_SHUTDOWN_MARGIN_S = 5.0

    def __init__(self) -> None:
        self._restart_drain_timeout = 60.0
        self._cron_drain_timeout = 30.0
        self._systemd_timeout_stop_s = None


def _alignment(timeout_stop_sec: float) -> dict:
    return {
        "unit": "hermes-gateway.service",
        "timeout_stop_sec": timeout_stop_sec,
        "drain_timeout": 60.0,
        "cron_drain_timeout": 30.0,
        "expected_min": resolve_systemd_timeout_stop_sec(60.0, 30.0),
        "mismatch": False,
    }


def _install_fake_gateway_run(monkeypatch) -> None:
    """The two budget readers import gateway.run lazily; supply only the names they use."""
    fake_run = types.ModuleType("gateway.run")
    fake_run.GatewayRunner = SimpleNamespace(_SYSTEMD_SHUTDOWN_MARGIN_S=5.0)
    fake_run.resolve_shutdown_watchdog_delay = lambda drain: float(drain) + 60.0
    monkeypatch.setitem(sys.modules, "gateway.run", fake_run)


def test_live_lookup_failure_publishes_generated_budget_before_the_probe_settles(monkeypatch):
    """The budget must exist while the probe is still blocked, not only after it returns."""
    runner = _Runner()
    monkeypatch.setenv("INVOCATION_ID", "test-invocation-id")
    started, release = threading.Event(), threading.Event()

    def slow_probe(*_args, **_kwargs):
        started.set()
        release.wait(timeout=5.0)

    monkeypatch.setattr(
        "gateway.shutdown_forensics.check_systemd_timing_alignment", slow_probe
    )

    probe = threading.Thread(
        target=GatewayStartupMixin._start_log_systemd_timing_alignment,
        args=(runner,),
        daemon=True,
    )
    probe.start()
    try:
        assert started.wait(timeout=1.0), "the live probe never started"
        assert runner._systemd_timeout_stop_s == pytest.approx(90.0)
        assert runner._systemd_stop_budget_source == "generated"
        _install_fake_gateway_run(monkeypatch)
        assert runner._systemd_stop_budget_remaining() == pytest.approx(85.0)
    finally:
        release.set()
        probe.join(timeout=5.0)


def test_live_lookup_success_overrides_generated_budget(monkeypatch):
    runner = _Runner()
    monkeypatch.setenv("INVOCATION_ID", "test-invocation-id")
    monkeypatch.setattr(
        "gateway.shutdown_forensics.check_systemd_timing_alignment",
        lambda *_args, **_kwargs: _alignment(120.0),
    )

    GatewayStartupMixin._start_log_systemd_timing_alignment(runner)

    assert runner._systemd_timeout_stop_s == 120.0
    assert runner._systemd_stop_budget_source == "live"
    _install_fake_gateway_run(monkeypatch)
    assert runner._systemd_stop_budget_remaining() == 115.0


def test_no_systemd_budget_without_invocation_id(monkeypatch):
    runner = _Runner()
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setattr(
        "gateway.shutdown_forensics.check_systemd_timing_alignment",
        lambda *_args, **_kwargs: None,
    )

    GatewayStartupMixin._start_log_systemd_timing_alignment(runner)

    assert getattr(runner, "_systemd_timeout_stop_s", None) is None
    assert runner._systemd_stop_budget_source == "unknown"
    _install_fake_gateway_run(monkeypatch)
    assert runner._systemd_stop_budget_remaining() is None


def test_generated_budget_bounds_the_shutdown_watchdog_leash(monkeypatch):
    runner = _Runner()
    runner._systemd_timeout_stop_s = 90.0
    runner._systemd_stop_budget_source = "generated"
    _install_fake_gateway_run(monkeypatch)

    assert runner._shutdown_watchdog_delay_secs() == pytest.approx(85.0)
    # The unclamped leash would be 120s, past the generated unit's 90s stop budget.
    assert runner._loop_freeze_hard_deadline_s() is None


@pytest.mark.asyncio
async def test_record_systemd_stop_uses_generated_budget_after_probe_failure(monkeypatch):
    runner = _Runner()
    monkeypatch.setenv("INVOCATION_ID", "test-invocation-id")
    monkeypatch.setattr(
        "gateway.shutdown_forensics.check_systemd_timing_alignment",
        lambda *_args, **_kwargs: None,
    )
    GatewayStartupMixin._start_log_systemd_timing_alignment(runner)

    budget = _ExitBudget()
    token = _budget.set(budget)
    try:
        loop = asyncio.get_running_loop()
        record_systemd_stop(runner)
        assert budget.deadline == pytest.approx(loop.time() + 85.0)
    finally:
        _budget.reset(token)


@pytest.mark.asyncio
async def test_shutdown_signal_handler_records_signal_receipt(monkeypatch):
    """The handler stamps receipt before it schedules stop(), so a late loop is visible."""
    fake_run = types.ModuleType("gateway.run")
    fake_run._best_effort = lambda fn, _msg: fn()
    fake_run._hermes_home = Path("/tmp")
    fake_run.asyncio = asyncio
    fake_run.logger = logging.getLogger("gateway-stop-budget-test")
    fake_run.signal = signal
    monkeypatch.setitem(sys.modules, "gateway.run", fake_run)
    monkeypatch.setattr("gateway.status.consume_takeover_marker_for_self", lambda: False)
    monkeypatch.setattr("gateway.status.consume_planned_stop_marker_for_self", lambda: True)
    monkeypatch.setattr("gateway.shutdown_forensics.snapshot_shutdown_context", lambda _sig: None)

    stopped = asyncio.Event()

    async def _stop():
        stopped.set()

    runner = SimpleNamespace(stop=_stop)
    handler = _start_gateway_make_shutdown_signal_handler(runner, [False])

    before = time.monotonic()
    handler(signal.SIGTERM)
    await asyncio.sleep(0)

    assert stopped.is_set()
    assert before <= runner._shutdown_signal_received_monotonic <= time.monotonic()
    first = runner._systemd_sigterm_monotonic
    handler(signal.SIGTERM)
    await asyncio.sleep(0)
    assert runner._systemd_sigterm_monotonic == first


def test_signal_to_stop_lag_is_measured_at_stop_start_not_watchdog_fire_time():
    ctx = SimpleNamespace(started_at=100.0, elapsed=lambda: 50.0)

    assert GatewayShutdownBudgetMixin._signal_to_stop_lag_s(ctx, 97.5) == 2.5
    assert GatewayShutdownBudgetMixin._signal_to_stop_lag_s(ctx, None) is None
    assert GatewayShutdownBudgetMixin._signal_to_stop_lag_s(SimpleNamespace(), 97.5) is None


def test_shutdown_watchdog_snapshot_reports_budget_source():
    runner = SimpleNamespace(
        _shutdown_work_attribution={},
        _restart_requested=False,
        _draining=True,
        _running=False,
        _restart_drain_timeout=60.0,
        _systemd_timeout_stop_s=90.0,
        _systemd_stop_budget_source="generated",
        _shutdown_signal_to_stop_lag_s=2.5,
    )
    ctx = SimpleNamespace(elapsed=lambda: 1.5)

    snapshot = GatewayShutdownBudgetMixin._shutdown_watchdog_snapshot(runner, ctx)

    assert snapshot["systemd_stop_budget_s"] == 90.0
    assert snapshot["systemd_stop_budget_source"] == "generated"
    assert snapshot["signal_to_stop_lag_s"] == 2.5

def test_scheduling_delay_consumes_the_systemd_budget(monkeypatch):
    runner = _Runner()
    _install_fake_gateway_run(monkeypatch)
    runner._systemd_timeout_stop_s = 90.0
    runner._systemd_sigterm_monotonic = time.monotonic() - 12
    assert 72 < runner._shutdown_watchdog_delay_secs() <= 73
    runner._systemd_sigterm_monotonic -= 100
    assert runner._systemd_stop_budget_remaining() == 0
