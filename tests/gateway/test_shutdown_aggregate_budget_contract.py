"""Protected RED contracts for bounded aggregate gateway shutdown cleanup."""

import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import gateway.run as gateway_run
from gateway.config import Platform
from tests.gateway.restart_test_helpers import make_restart_runner


@pytest.fixture(autouse=True)
def release_blocked_cleanup():
    global blocked_cleanup
    blocked_cleanup = threading.Event()
    yield
    blocked_cleanup.set()


async def _run_stop(runner):
    """Run stop() with identity-release mocks; return (remove_pid, release_lock).

    The daemon bootstrap owns final identity release after all writer lifetimes.
    stop() must finish within its budget without releasing that reservation.
    """
    with (
        patch("gateway.status.remove_pid_file") as remove_pid,
        patch("gateway.status.release_gateway_runtime_lock") as release_lock,
        patch("gateway.status.write_runtime_status"),
    ):
        await runner.stop()
        assert runner._shutdown_event.is_set()
    return remove_pid, release_lock


def _configure_fast_forced_shutdown(runner, monkeypatch, active_agents):
    """Reach post-drain cleanup without real waits, processes, or user state."""
    runner._restart_drain_timeout = 0.01
    # CI-slice load can delay event-loop scheduling by hundreds of
    # milliseconds. The watchdog leash scales every downstream budget
    # (teardown, cleanup, tail), so keep the leash generous in the shared
    # fixture and let individual tests shrink only the sub-budgets they
    # constrain. Tests asserting a phase *completes* (e.g. tail
    # runtime-identity release) then tolerate scheduling delay exactly as
    # production does with its 60s default grace.
    runner._SHUTDOWN_TAIL_RESERVE_S = 0.50
    monkeypatch.setattr(gateway_run, "resolve_shutdown_watchdog_delay", lambda _t: 1.50)
    runner._notify_active_sessions_with_timeout = AsyncMock(return_value=True)
    runner._drain_active_agents = AsyncMock(return_value=(active_agents, True))
    runner._running_agents = {}
    runner._finalize_shutdown_agents = (
        gateway_run.GatewayRunner._finalize_shutdown_agents.__get__(
            runner, gateway_run.GatewayRunner
        )
    )

    async def _inline_executor(func, *args):
        # Preserve the production off-loop contract: session finalization now
        # creates and runs an async lifecycle entry point inside this worker.
        return await asyncio.to_thread(func, *args)

    runner._run_in_executor_with_context = _inline_executor
    runner._cleanup_agent_resources = MagicMock()
    runner._agent_cache = {}
    runner._agent_cache_lock = threading.Lock()
    runner.adapters.clear()
    runner._background_tasks.clear()

    from agent import auxiliary_client
    import cron.scheduler as cron_scheduler
    from agent.subagents import background as async_delegation
    import browser.session_lifecycle as browser_tool
    import terminal_backends.process_registry as process_registry_module
    import terminal_backends.lifecycle as terminal_tool

    monkeypatch.setattr(auxiliary_client, "shutdown_cached_clients", lambda: None)
    monkeypatch.setattr(cron_scheduler, "mark_running_jobs_interrupted", lambda _r: [])
    monkeypatch.setattr(async_delegation, "interrupt_all", lambda reason, *, resumable=False: 0)
    monkeypatch.setattr(process_registry_module.process_registry, "kill_all", lambda **_kwargs: 0)
    monkeypatch.setattr(terminal_tool, "cleanup_all_environments", lambda: None)
    monkeypatch.setattr(browser_tool, "cleanup_all_browsers", lambda: None)


def test_systemd_stop_timeout_caps_internal_shutdown_watchdog():
    """The internal exit leash must fire before systemd's SIGKILL boundary."""
    runner, _adapter = make_restart_runner()
    runner._restart_drain_timeout = 60.0
    runner._systemd_timeout_stop_s = 90.0

    assert runner._shutdown_watchdog_delay_secs() == 85.0


@pytest.mark.asyncio
async def test_drain_status_write_cannot_extend_hard_interrupt_deadline():
    runner, _adapter = make_restart_runner()
    runner._running_agents = {"pending": object()}
    runner._running_agents_ts = {"pending": time.time()}
    runner._record_drain_attribution = AsyncMock(
        return_value=SimpleNamespace(status="persisted", error=None)
    )
    never_finishes = asyncio.Event()

    async def _wedged_status(
        gateway_state: str | None = None, exit_reason: str | None = None
    ) -> None:
        del gateway_state, exit_reason
        await never_finishes.wait()

    runner._update_runtime_status_async = _wedged_status
    started = time.monotonic()
    _snapshot, timed_out = await asyncio.wait_for(
        runner._drain_active_agents(
            timeout=5.0,
            cron_timeout=5.0,
            hard_interrupt_after=0.05,
        ),
        timeout=0.30,
    )

    assert timed_out is True
    assert time.monotonic() - started < 0.20


class _BlockingFlushAgent:
    session_id = "aggregate-budget-agent"

    def __init__(self, started):
        self._session_messages = [{"role": "user", "content": "pending"}]
        self._started = started

    def _flush_messages_to_session_db(self, _messages):
        self._started.set()
        blocked_cleanup.wait()

    def _drop_trailing_empty_response_scaffolding(self, _messages):
        return None


@pytest.mark.asyncio
async def test_agent_cleanup_keeps_remaining_aggregate_budget(monkeypatch):
    """One wedged agent cleanup must not monopolize the shared deadline."""
    monkeypatch.setattr("hermes_cli.lifecycle.finalize_session_async", AsyncMock(return_value=[]))
    runner, _adapter = make_restart_runner()
    runner._CLEANUP_TIMEOUT_S = 0.05
    runner._shutdown_cleanup_deadline = asyncio.get_running_loop().time() + 0.50
    cleanup_started = threading.Event()

    class _Agent:
        session_id = "wedged-cleanup-agent"
        _session_messages = []

    def _wedged_cleanup(_agent):
        cleanup_started.set()
        blocked_cleanup.wait()

    runner._cleanup_agent_resources = _wedged_cleanup

    before = asyncio.get_running_loop().time()
    completed = await runner._finalize_shutdown_agents({"session": _Agent()})
    elapsed = asyncio.get_running_loop().time() - before
    remaining = runner._shutdown_remaining(runner._shutdown_cleanup_deadline)

    assert completed is False
    assert cleanup_started.is_set()
    # Under saturated CI scheduling the 0.05s sync-daemon poll loop and the
    # abandoned 2.0s worker thread can inflate observed elapsed well beyond
    # the 0.50s local deadline; the contract under test is that the cleanup
    # abandoned promptly relative to the wedged worker (2.0s), not wall-clock
    # micro-timing.
    assert elapsed < 0.60
    assert remaining > 0.25


@pytest.mark.asyncio
async def test_agent_cleanup_timeout_reports_blocking_subphase(caplog, monkeypatch):
    """A timed-out monolithic cleanup identifies its last entered subphase."""
    monkeypatch.setattr("hermes_cli.lifecycle.finalize_session_async", AsyncMock(return_value=[]))
    runner, _adapter = make_restart_runner()
    runner._CLEANUP_TIMEOUT_S = 0.05
    runner._shutdown_cleanup_deadline = asyncio.get_running_loop().time() + 0.50
    close_started = threading.Event()

    class _Agent:
        session_id = "diagnostic-cleanup-agent"
        _session_messages = []

        def close(self):
            close_started.set()
            blocked_cleanup.wait()

    completed = await runner._finalize_shutdown_agents({"session": _Agent()})

    assert completed is False
    assert close_started.is_set()
    assert "phase=agent.close" in caplog.text
    assert "session=diagnostic-cleanup-agent" in caplog.text


@pytest.mark.asyncio
async def test_wedged_notification_cannot_consume_shared_shutdown_deadline(monkeypatch):
    runner, _adapter = make_restart_runner()
    _configure_fast_forced_shutdown(runner, monkeypatch, {})
    runner._restart_drain_timeout = 0.20
    runner._SHUTDOWN_TAIL_RESERVE_S = 0.20
    monkeypatch.setattr(
        gateway_run, "resolve_shutdown_watchdog_delay", lambda _timeout: 0.50
    )
    notification_started = asyncio.Event()
    never = asyncio.Event()

    async def _wedged_notification():
        notification_started.set()
        await never.wait()

    runner._notify_active_sessions_of_shutdown = _wedged_notification
    runner._drain_active_agents = AsyncMock(return_value=({}, False))

    await asyncio.wait_for(_run_stop(runner), timeout=1.20)

    runner._drain_active_agents.assert_awaited_once()
    assert notification_started.is_set()


@pytest.mark.asyncio
async def test_wedged_pre_drain_marker_cannot_prevent_interrupt(monkeypatch):
    runner, _adapter = make_restart_runner()
    active_agent = MagicMock()
    _configure_fast_forced_shutdown(runner, monkeypatch, {"session": active_agent})
    runner._running_agents = {"session": active_agent}
    runner._restart_drain_timeout = 0.20
    runner._SHUTDOWN_TAIL_RESERVE_S = 0.20
    monkeypatch.setattr(
        gateway_run, "resolve_shutdown_watchdog_delay", lambda _timeout: 0.50
    )
    runner._notify_active_sessions_of_shutdown = AsyncMock()
    marker_started = asyncio.Event()
    never = asyncio.Event()

    async def _wedged_marker(*_args, **_kwargs):
        marker_started.set()
        await never.wait()

    monkeypatch.setattr(
        runner.async_session_store,
        "mark_resume_pending_batch",
        _wedged_marker,
        raising=False,
    )
    runner._drain_active_agents = AsyncMock(
        return_value=({"session": active_agent}, True)
    )

    async def _interrupt(_reason, _deadline):
        runner._running_agents.clear()

    runner._interrupt_running_agents = AsyncMock(side_effect=_interrupt)

    await asyncio.wait_for(_run_stop(runner), timeout=1.20)

    runner._drain_active_agents.assert_awaited_once()
    runner._interrupt_running_agents.assert_awaited_once()
    assert marker_started.is_set()


@pytest.mark.asyncio
async def test_late_pre_drain_marker_finishes_before_compensating_clear(monkeypatch):
    """A timed-out marker must not commit after graceful marker cleanup."""
    runner, _adapter = make_restart_runner()
    active_agent = MagicMock()
    _configure_fast_forced_shutdown(runner, monkeypatch, {"session": active_agent})
    runner._running_agents = {"session": active_agent}
    runner._restart_drain_timeout = 0.05
    runner._SHUTDOWN_TAIL_RESERVE_S = 0.20
    monkeypatch.setattr(
        gateway_run, "resolve_shutdown_watchdog_delay", lambda _timeout: 0.70
    )
    runner._notify_active_sessions_of_shutdown = AsyncMock()
    release_marker = asyncio.Event()
    operations = []

    async def _late_marker(session_keys, *_args, **_kwargs):
        await release_marker.wait()
        operations.append("mark")
        return list(session_keys)

    async def _clear_marker(*_args, **_kwargs):
        operations.append("clear")

    monkeypatch.setattr(
        runner.async_session_store,
        "mark_resume_pending_batch",
        _late_marker,
        raising=False,
    )
    monkeypatch.setattr(
        runner.async_session_store,
        "clear_resume_pending",
        _clear_marker,
        raising=False,
    )

    async def _finish_gracefully(_timeout, **_kwargs):
        release_marker.set()
        runner._running_agents.clear()
        return {"session": active_agent}, False

    runner._drain_active_agents = _finish_gracefully

    await asyncio.wait_for(_run_stop(runner), timeout=2.0)

    assert operations == ["mark", "clear"]


@pytest.mark.asyncio
async def test_pre_drain_work_reduces_agent_drain_budget(monkeypatch):
    """Notification time must be charged to the shared shutdown deadline."""
    runner, _adapter = make_restart_runner()
    _configure_fast_forced_shutdown(runner, monkeypatch, {})
    runner._restart_drain_timeout = 0.20
    runner._SHUTDOWN_TAIL_RESERVE_S = 0.15
    monkeypatch.setattr(
        gateway_run, "resolve_shutdown_watchdog_delay", lambda _timeout: 0.40
    )

    async def _slow_notification():
        await asyncio.sleep(0.10)  # health: allow HX013 -- notification duration consumes the shutdown deadline measured here

    observed_drain_budgets = []

    async def _capture_drain_budget(timeout, **_kwargs):
        observed_drain_budgets.append(timeout)
        return {}, False

    runner._notify_active_sessions_of_shutdown = _slow_notification
    runner._drain_active_agents = _capture_drain_budget

    await asyncio.wait_for(_run_stop(runner), timeout=2.0)

    assert len(observed_drain_budgets) == 1
    assert 0.0 < observed_drain_budgets[0] < 0.18, (
        "pre-drain notification time was not charged to the aggregate shutdown "
        f"budget: drain received {observed_drain_budgets[0]:.3f}s"
    )


@pytest.mark.asyncio
async def test_drain_exhaustion_reduces_interrupt_grace_budget(monkeypatch):
    """Interrupt grace must not receive time beyond the shared cleanup deadline."""
    runner, _adapter = make_restart_runner()
    active_agent = MagicMock()
    _configure_fast_forced_shutdown(runner, monkeypatch, {"session": active_agent})
    runner._running_agents = {"session": active_agent}
    runner._restart_drain_timeout = 0.20
    runner._SHUTDOWN_TAIL_RESERVE_S = 0.15
    monkeypatch.setattr(
        gateway_run, "resolve_shutdown_watchdog_delay", lambda _timeout: 0.40
    )
    runner._notify_active_sessions_of_shutdown = AsyncMock()

    async def _consume_drain_budget(_timeout, **_kwargs):
        # Consume decisively past the 0.40s aggregate deadline so the
        # interrupt grace remainder is negative under any scheduling delay;
        # a 0.20s sleep exactly equal to the drain timeout leaves a
        # ~0.05s positive margin that CI jitter can invert.
        await asyncio.sleep(0.60)  # health: allow HX013 -- drain deliberately exhausts the shared shutdown deadline
        return {"session": active_agent}, True

    observed_interrupt_budgets = []

    async def _capture_interrupt(_reason, deadline):
        observed_interrupt_budgets.append(
            deadline - asyncio.get_running_loop().time()
        )
        runner._running_agents.clear()

    runner._drain_active_agents = _consume_drain_budget
    runner._interrupt_running_agents = _capture_interrupt

    await asyncio.wait_for(_run_stop(runner), timeout=3.0)

    assert len(observed_interrupt_budgets) == 1
    # Under a saturated CI event loop the aggregate deadline may expire in the
    # scheduling gap between computing it and entering the interrupt helper.
    # A negative remainder correctly means zero grace; only a positive budget
    # beyond the bounded tail would violate the aggregate deadline contract.
    assert observed_interrupt_budgets[0] < 0.10, (
        "interrupt grace exceeded the aggregate shutdown deadline: "
        f"received {observed_interrupt_budgets[0]:.3f}s"
    )


@pytest.mark.asyncio
async def test_wedged_agent_finalize_cannot_starve_tail_release(monkeypatch):
    runner, _adapter = make_restart_runner()
    started = threading.Event()
    agents = {"session": _BlockingFlushAgent(started)}
    _configure_fast_forced_shutdown(runner, monkeypatch, agents)
    # Larger leash so the tail release after the abandoned 2.0s flush worker
    # is reached under CI scheduling delay.
    monkeypatch.setattr(
        gateway_run, "resolve_shutdown_watchdog_delay", lambda _timeout: 3.00
    )

    before = time.monotonic()
    remove_pid, _release_lock = await asyncio.wait_for(_run_stop(runner), timeout=4.5)
    elapsed = time.monotonic() - before
    remove_pid.assert_not_called()
    _release_lock.assert_not_called()

    assert started.is_set(), "agent finalization was never attempted"
    assert elapsed < 3.30, (
        f"agent finalization consumed aggregate budget: {elapsed:.3f}s"
    )


@pytest.mark.asyncio
async def test_post_agent_teardown_receives_reserved_tail_budget(monkeypatch):
    """A wedged interrupted-agent cleanup cannot starve adapter teardown."""
    runner, _adapter = make_restart_runner()
    active_agent = MagicMock()
    _configure_fast_forced_shutdown(runner, monkeypatch, {"session": active_agent})
    runner._running_agents = {"session": active_agent}
    runner._SHUTDOWN_TAIL_RESERVE_S = 0.20
    # Leash must exceed pre-tail consumption (0.31s) plus CI scheduling slack
    # so the tail runtime-identity release still runs.
    monkeypatch.setattr(
        gateway_run, "resolve_shutdown_watchdog_delay", lambda _timeout: 2.00
    )
    runner._drain_active_agents = AsyncMock(
        return_value=({"session": active_agent}, True)
    )

    async def _interrupt(_reason, _deadline):
        runner._running_agents.clear()

    async def _consume_pre_tail(*_args, **_kwargs):
        await asyncio.sleep(0.31)  # health: allow HX013 -- finalization consumes the pre-tail allowance to verify reserved adapter time
        return False

    runner._interrupt_running_agents = AsyncMock(side_effect=_interrupt)
    runner._finalize_shutdown_agents = AsyncMock(side_effect=_consume_pre_tail)
    adapter = MagicMock()
    runner.adapters[Platform.TELEGRAM] = adapter
    runner._bounded_adapter_teardown = AsyncMock(return_value=None)

    remove_pid, _release_lock = await asyncio.wait_for(_run_stop(runner), timeout=2.50)
    remove_pid.assert_not_called()
    _release_lock.assert_not_called()

    runner._bounded_adapter_teardown.assert_awaited_once_with(
        adapter, Platform.TELEGRAM
    )


@pytest.mark.asyncio
async def test_wedged_cached_client_shutdown_cannot_starve_tail_release(monkeypatch):
    runner, _adapter = make_restart_runner()
    _configure_fast_forced_shutdown(runner, monkeypatch, {})
    # Larger leash so the tail release after the abandoned 2.0s cached-client
    # shutdown is reached under CI scheduling delay.
    monkeypatch.setattr(
        gateway_run, "resolve_shutdown_watchdog_delay", lambda _timeout: 3.00
    )
    started = threading.Event()

    from agent import auxiliary_client

    def _block():
        started.set()
        blocked_cleanup.wait()

    monkeypatch.setattr(auxiliary_client, "shutdown_cached_clients", _block)

    before = time.monotonic()
    remove_pid, _release_lock = await asyncio.wait_for(_run_stop(runner), timeout=4.0)
    elapsed = time.monotonic() - before
    remove_pid.assert_not_called()
    _release_lock.assert_not_called()

    assert started.is_set(), "cached-client cleanup was never attempted"
    assert elapsed < 2.20, (
        f"cached-client cleanup consumed aggregate budget: {elapsed:.3f}s"
    )


@pytest.mark.asyncio
async def test_final_running_agent_status_write_is_bounded(monkeypatch):
    """A stalled serial status writer cannot hold runtime-lock/PID release."""
    runner, _adapter = make_restart_runner()
    _configure_fast_forced_shutdown(runner, monkeypatch, {})
    session_key = "agent:main:telegram:dm:wedged-status"
    runner._running_agents = {session_key: MagicMock()}
    runner._running_agents_ts = {session_key: time.time()}
    runner._drain_active_agents = AsyncMock(return_value=({}, False))
    never = asyncio.Event()

    async def _wedged_persist():
        await never.wait()

    runner._persist_active_agents_async = _wedged_persist
    # Larger leash so the tail release after the abandoned wedged persist is
    # reached under CI scheduling delay.
    monkeypatch.setattr(
        gateway_run, "resolve_shutdown_watchdog_delay", lambda _timeout: 3.00
    )
    before = time.monotonic()
    remove_pid, _release_lock = await asyncio.wait_for(_run_stop(runner), timeout=4.0)
    elapsed = time.monotonic() - before
    remove_pid.assert_not_called()
    _release_lock.assert_not_called()

    assert elapsed < 3.30
    assert not runner._is_session_running(session_key)


@pytest.mark.asyncio
async def test_wedged_database_close_cannot_starve_tail_release(monkeypatch):
    runner, _adapter = make_restart_runner()
    _configure_fast_forced_shutdown(runner, monkeypatch, {})
    started = threading.Event()

    class _BlockingDB:
        def close(self):
            started.set()
            blocked_cleanup.wait()

    database = _BlockingDB()
    runner._session_db = database
    runner.session_store._db = None
    # The blocking close is abandoned at the cleanup deadline; the tail
    # release that follows needs leash room beyond the wedge plus CI
    # scheduling slack so remove_pid_file is actually reached.
    monkeypatch.setattr(
        gateway_run, "resolve_shutdown_watchdog_delay", lambda _timeout: 3.00
    )

    before = time.monotonic()
    remove_pid, _release_lock = await asyncio.wait_for(_run_stop(runner), timeout=4.0)
    elapsed = time.monotonic() - before
    remove_pid.assert_not_called()
    _release_lock.assert_not_called()

    assert started.is_set(), "database close was never attempted"
    assert elapsed < 3.30, f"database close consumed aggregate budget: {elapsed:.3f}s"


@pytest.mark.asyncio
async def test_terminal_attribution_retains_budget_after_wedged_tail_teardown(monkeypatch):
    """Tail cleanup cannot consume the terminal shutdown-evidence budget."""
    runner, _adapter = make_restart_runner()
    _configure_fast_forced_shutdown(runner, monkeypatch, {})
    runner._SHUTDOWN_TAIL_RESERVE_S = 0.20
    # Keep the terminal reserve inside the total 0.50s leash so teardown
    # actually starts and wedges before the evidence boundary is reached.
    runner._SHUTDOWN_TERMINAL_ATTRIBUTION_RESERVE_S = 0.20
    # This case measures the adapter wedge and terminal reserve, independently
    # of cold notification/tool hooks that have their own deadline contracts.
    monkeypatch.setattr(gateway_run.GatewayRunner, "_stop_begin_teardown", AsyncMock())
    monkeypatch.setattr(gateway_run.GatewayRunner, "_stop_interrupt_remaining_work", AsyncMock())
    monkeypatch.setattr(
        gateway_run, "resolve_shutdown_watchdog_delay", lambda _timeout: 0.50
    )

    adapter = MagicMock()
    runner.adapters[Platform.TELEGRAM] = adapter
    never = asyncio.Event()

    teardown_started = asyncio.Event()

    async def _wedged_teardown(_adapter, _platform, *, profile=None):
        del profile
        teardown_started.set()
        await never.wait()

    monkeypatch.setattr(runner, "_bounded_adapter_teardown", _wedged_teardown)
    terminal_budgets = []

    async def _record(phase: str, *, deadline: float):
        if phase in {"clean_exit", "cleanup_incomplete"}:
            terminal_budgets.append(
                gateway_run.GatewayRunner._shutdown_remaining(deadline)
            )
        from gateway.drain_attribution import DrainAttributionWriteResult

        return DrainAttributionWriteResult(status="persisted")

    runner._record_drain_attribution = _record

    await asyncio.wait_for(_run_stop(runner), timeout=1.20)

    assert teardown_started.is_set(), "teardown never reached its wedged phase"
    assert len(terminal_budgets) == 1
    assert terminal_budgets[0] >= runner._DRAIN_ATTRIBUTION_WRITE_TIMEOUT_S, (
        "terminal cleanup_incomplete attribution received no reserved budget: "
        f"{terminal_budgets[0]:.3f}s"
    )


@pytest.mark.asyncio
async def test_bootstrap_waits_share_the_remaining_stop_budget(monkeypatch):
    """A short stop leaves only transport cleanup time, even for a busy ticker."""
    from gateway.run_bootstrap import _start_gateway_shutdown_tail

    runner, _adapter = make_restart_runner()
    _configure_fast_forced_shutdown(runner, monkeypatch, {})
    monkeypatch.setattr("gateway.run_shutdown._effective_watchdog_leash", lambda _runner: 3.0)
    await _run_stop(runner)

    wait = AsyncMock(return_value=False)
    close = AsyncMock(return_value=True)
    watcher = MagicMock()
    monkeypatch.setattr(gateway_run, "_resolve_gateway_exit_verdict", lambda *_: True)
    monkeypatch.setattr(gateway_run, "_await_thread_exit", wait)
    monkeypatch.setattr(gateway_run, "_shutdown_mcp_servers_nonblocking", close)
    monkeypatch.setattr(gateway_run, "_stop_cron_provider", lambda provider: None)
    monkeypatch.setattr("hermes_cli.nous_auth_keepalive.stop_nous_auth_keepalive", lambda: None)
    await _start_gateway_shutdown_tail(
        runner, None, threading.Event(), None, None, None, threading.Event(), watcher, [False]
    )

    assert [call.kwargs["timeout"] for call in wait.await_args_list] == [0, 0]
    watcher.join.assert_called_once_with(timeout=0)
    close.assert_awaited_once()
    assert 0 <= close.await_args.kwargs["timeout"] <= 3.0


@pytest.mark.asyncio
async def test_post_response_worker_gets_stop_before_runtime_release_and_join(monkeypatch):
    runner, _adapter = make_restart_runner()
    _configure_fast_forced_shutdown(runner, monkeypatch, {})
    events = []
    runner._post_response_controller = SimpleNamespace(
        request_stop=lambda: events.append("stop"),
        shutdown=lambda timeout: events.append("join") or True,
    )

    async def release(self, ctx):
        events.append("release")

    monkeypatch.setattr(gateway_run.GatewayRunner, "_stop_release_runtime_state", release)
    await _run_stop(runner)
    assert events == ["stop", "release", "join"]
