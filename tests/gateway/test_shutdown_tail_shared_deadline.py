"""The gateway shutdown tail spends one shared deadline across its cooperative waits.

``_start_gateway_shutdown_tail`` caps every post-drain wait at what is left of the runner's
``_shutdown_tail_deadline`` when that wait is computed — less a transport-cleanup reserve for
the thread joins — so time the cron ticker uses is not handed out again to housekeeping or the
planned-stop watcher. A startup aborted before any shutdown budget existed carries no deadline,
and every wait falls back to its configured limit.

Both run against a scripted monotonic clock: the waits are spies that record their ``timeout``
argument and never block, so nothing here measures wall time.
"""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import gateway.run as gateway_run
from gateway.run_bootstrap import _start_gateway_shutdown_tail

_NOW = 1000.0  # where the scripted loop clock starts


class _Clock:
    """Scripted stand-in for the running loop's monotonic ``time()``; only a test moves it."""

    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


async def _run_tail(monkeypatch, runner, *, cron_wait_cost: float = 0.0) -> list[tuple[str, float]]:
    """Run the shutdown tail with every cooperative wait replaced by a spy.

    Returns ``[(stage, timeout), ...]`` in call order. The scripted clock is the running loop's
    clock for the duration of the call only; the cron wait moves it forward by ``cron_wait_cost``.
    """
    timeline: list[tuple[str, float]] = []
    clock = _Clock(_NOW)
    # Never started: only their names label the recorded waits.
    cron_thread = threading.Thread(name="cron")
    housekeeping_thread = threading.Thread(name="housekeeping")
    watcher = MagicMock()
    watcher.join.side_effect = lambda timeout: timeline.append(("planned-stop-watcher", timeout))

    async def _await_thread_exit(thread, timeout):
        timeline.append((thread.name, timeout))
        if thread is cron_thread:
            clock.now += cron_wait_cost
        return True

    async def _shutdown_mcp_servers(timeout, config):
        timeline.append(("mcp", timeout))
        return True

    with monkeypatch.context() as patch:
        patch.setattr(asyncio.get_running_loop(), "time", clock)
        patch.setattr(gateway_run, "_await_thread_exit", _await_thread_exit)
        patch.setattr(gateway_run, "_shutdown_mcp_servers_nonblocking", _shutdown_mcp_servers)
        patch.setattr(gateway_run, "_stop_cron_provider", lambda provider: None)
        patch.setattr(gateway_run, "_resolve_gateway_exit_verdict", lambda *_: True)
        patch.setattr("hermes_cli.nous_auth_keepalive.stop_nous_auth_keepalive", lambda: None)
        await _start_gateway_shutdown_tail(
            runner, None, threading.Event(), None, cron_thread, housekeeping_thread,
            threading.Event(), watcher, [False])
    return timeline


@pytest.mark.asyncio
async def test_shutdown_tail_waits_share_one_deadline(monkeypatch):
    """A wait gets what is left of the deadline when it is computed, never a fresh allowance."""
    runner = SimpleNamespace(_shutdown_tail_deadline=_NOW + 8.0)

    timeline = await _run_tail(monkeypatch, runner, cron_wait_cost=2.0)

    assert timeline == [
        ("cron", 3.0),  # 8s left, less the 5s transport cleanup holds in reserve
        ("housekeeping", 1.0),  # the cron wait spent 2s of that same budget
        ("planned-stop-watcher", 1.0),
        ("mcp", 5.0),
    ]


@pytest.mark.asyncio
async def test_shutdown_tail_falls_back_to_configured_limits_without_deadline(monkeypatch):
    """A startup that never got a shutdown budget keeps every stage's own limit."""
    timeline = await _run_tail(monkeypatch, SimpleNamespace())

    assert timeline == [
        ("cron", gateway_run._CRON_SHUTDOWN_DRAIN_TIMEOUT),
        ("housekeeping", gateway_run._HOUSEKEEPING_SHUTDOWN_DRAIN_TIMEOUT),
        ("planned-stop-watcher", 2.0),
        ("mcp", 5.0),
    ]
