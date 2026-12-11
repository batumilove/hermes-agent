"""Gateway shutdown quiesces its thread pool before closing state.db (#101093).

``_shutdown_executor()`` used to run *after* the session store close block in
``_stop_impl``, and it never waited: ``cancel_futures`` only drops work that has
not started, and cancelling the awaiting task does not stop the worker thread
behind a ``run_in_executor`` future.  So blocking DB work could still be running
when the store's ``close()`` checkpointed the WAL and let SQLite unlink the
sidecar.  The late write then reopens the handle (#94736) and mints a fresh WAL
generation behind that checkpoint, leaving teardown to checkpoint the same file
a second time from a connection the shutdown log never accounts for -- the
close-time page-write damage in #101093 and the split WAL generation in #101064.

The order is now: quiesce (bounded) -> close.
"""

import asyncio
import concurrent.futures
import threading
import time
from contextlib import suppress
from unittest.mock import AsyncMock

import pytest

import gateway.run as gw_mod
from gateway.session_db_recovery import RecoverableHandleCache
from tests.gateway.restart_test_helpers import make_restart_runner
from tests.waiting import async_wait_until

class _FakeStore:
    """Records when the gateway closed it, on a shared event log."""

    def __init__(self, events, name):
        self._events = events
        self._name = name

    def close(self):
        self._events.append(f"close:{self._name}")

def _make_gateway(events):
    """Native shutdown runner with a recording DB and an owned executor."""
    runner, _adapter = make_restart_runner()
    runner._restart_drain_timeout = 0.01
    runner._cron_drain_timeout = 0.01
    runner._signal_interrupt_grace_timeout = 0.01
    runner._restart_task = None
    runner._systemd_watchdog = None
    runner._stop_hosted_room_worker = AsyncMock(return_value=True)
    runner._agent_cache = {}
    runner._agent_cache_lock = threading.Lock()
    runner.adapters = {}
    runner._failed_platforms = {}
    runner._busy_ack_ts = {}
    runner._executor_lock = threading.Lock()
    runner._executor_closing = False
    runner._executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=2, thread_name_prefix="quiesce-test"
    )
    runner._session_db = _FakeStore(events, "session_db")
    runner._session_db_handle_cache = RecoverableHandleCache(
        handles={}, lock=threading.Lock()
    )
    runner.session_store = None
    runner._active_cron_job_count = lambda: 0
    return runner

@pytest.mark.asyncio
async def test_running_executor_work_finishes_before_session_db_close():
    """A future already running when stop() begins writes before the close."""
    events = []
    gw = _make_gateway(events)
    started = threading.Event()
    release = threading.Event()

    def _blocking_db_write():
        started.set()
        assert release.wait(5.0), "worker was not released during executor quiesce"
        events.append("worker_write")

    future = gw._executor.submit(_blocking_db_write)
    assert started.wait(2.0), "worker never started"

    stopping = asyncio.create_task(gw.stop())
    try:
        await async_wait_until(
            lambda: gw._executor_closing, timeout=5.0, what="executor quiesce began"
        )
        assert "worker_write" not in events, events
        assert "close:session_db" not in events, events
    finally:
        release.set()
        await stopping
    future.result(timeout=5)

    assert "worker_write" in events, "worker never ran"
    assert "close:session_db" in events, "the session store was never closed"
    assert events.index("worker_write") < events.index("close:session_db"), (
        f"state.db was closed while a worker was still writing: {events}"
    )

@pytest.mark.asyncio
async def test_executor_refuses_new_work_before_session_db_close():
    """``_executor_closing`` is set before the close, so no fresh pool is minted."""
    events = []
    gw = _make_gateway(events)

    real_close = gw._session_db.close

    def _close_and_probe():
        # The flag must already be set by the time the DB is closed, or a
        # coroutine reaching _get_executor() here would spin up a new pool and
        # run more blocking DB work against the handle being torn down.
        events.append(f"closing_flag:{gw._executor_closing}")
        real_close()

    gw._session_db.close = _close_and_probe

    await gw_mod.GatewayRunner.stop(gw)

    assert "closing_flag:True" in events, events
    with pytest.raises(RuntimeError):
        gw_mod.GatewayRunner._get_executor(gw)

@pytest.mark.asyncio
async def test_stuck_worker_skips_the_session_db_close():
    """A worker that outlives the quiesce budget must not be raced by close().

    Reporting the live worker with a "may reopen state.db" warning is not
    enough: the close()/checkpoint itself is the operation that raced the
    late write and produced the wrong-page-number corruption in #101093,
    so the close path has to be skipped whenever a worker survives the
    budget, not merely logged around.
    """
    events = []
    gw = _make_gateway(events)
    release = threading.Event()
    started = threading.Event()

    def _stuck():
        started.set()
        release.wait(5.0)
        events.append("worker_write")

    future = gw._executor.submit(_stuck)
    assert started.wait(2.0), "worker never started"

    # Force the quiesce budget to 0 so the worker is deterministically still
    # alive when `_shutdown_executor` returns, without sleeping through the
    # real 2s ceiling.
    original_timeout = gw_mod._EXECUTOR_QUIESCE_TIMEOUT
    gw_mod._EXECUTOR_QUIESCE_TIMEOUT = 0.0
    try:
        await gw_mod.GatewayRunner.stop(gw)
    finally:
        gw_mod._EXECUTOR_QUIESCE_TIMEOUT = original_timeout

    assert "close:session_db" not in events, (
        f"the session store was closed/checkpointed while a worker was still alive: {events}"
    )

    release.set()
    future.result(timeout=5)
    assert "worker_write" in events, "worker never finished"

def _arm_cron(gw):
    gw._active_cron_job_count = lambda: 1

def _arm_api(gw):
    # Through the real hook: the adapter map is cleared one phase before the close gate, so the
    # gate must use the count taken before the clear, not a live lookup.
    from gateway.config import Platform

    class _ApiAdapter:
        def active_agent_work_count(self):
            return 1

    async def _teardown(adapter, platform, *, profile=None):
        pass  # the run keeps going on the default executor after the transport is torn down

    gw.adapters[Platform.API_SERVER] = _ApiAdapter()
    gw._bounded_adapter_teardown = _teardown

def _arm_deferred(gw):
    # A hygiene worker on the loop's default executor, never finished.
    gw._deferred_agent_workers = {asyncio.get_event_loop().create_future(): object()}

@pytest.mark.asyncio
@pytest.mark.parametrize("arm", [_arm_cron, _arm_api, _arm_deferred], ids=["cron", "api", "deferred"])
async def test_live_writer_outside_the_executor_skips_the_session_db_close(monkeypatch, arm):
    """A cron job, API-server run or deferred worker that outlived the drain must not have state.db
    closed under it (#102198).

    None of them run on ``self._executor`` (scheduler pool / loop default executor), so the executor
    join above the close block never sees them; the close has to consult their counters too.
    The executor must still be sealed on this path (#101118).
    """
    import persistence_assembly

    events = []
    gw = _make_gateway(events)
    arm(gw)
    monkeypatch.setattr(
        persistence_assembly, "close_all_stores", lambda: events.append("close_all") or 0
    )

    await gw_mod.GatewayRunner.stop(gw)

    assert "close:session_db" not in events and "close_all" not in events, (
        f"the session store closed despite a live {arm.__name__[5:]} writer: {events}"
    )
    assert gw._executor_closing is True, "executor left unsealed on the outside-writer path"

@pytest.mark.asyncio
async def test_cancelled_api_handler_worker_still_blocks_session_db_close(monkeypatch):
    """A cancelled request handler must not let state.db be closed under its live worker (#116535).

    The handler-side ``_inflight_agent_runs`` count drops in the handler's ``finally`` when the
    handler task is cancelled, while the executor thread behind ``run_in_executor`` is still
    blocked in the turn. Only the worker-scoped count still sees that thread, so the session store
    close gate must consult it alongside the handler snapshot -- and must not close until the
    worker itself exits.
    """
    import persistence_assembly
    from gateway.platforms import api_server_runs as api_runs

    events = []
    gw = _make_gateway(events)
    monkeypatch.setattr(
        persistence_assembly, "close_all_stores", lambda: events.append("close_all") or 0
    )

    release = threading.Event()
    worker_started = threading.Event()

    def _blocked_turn():
        worker_started.set()
        assert release.wait(5.0), "test tore down while the worker was still blocked"
        events.append("worker_done")

    loop = asyncio.get_running_loop()

    async def _handler():
        # Same shape as the api_server call sites: the worker-scoped count is taken before
        # run_in_executor and released in the worker's own finally, so cancelling this task
        # drops the handler side while the thread keeps holding the worker side.
        return await api_runs._submit_api_worker(loop, _blocked_turn)

    task = asyncio.ensure_future(_handler())
    assert await loop.run_in_executor(None, worker_started.wait, 5.0), "worker never started"
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    assert api_runs.api_worker_live_count() == 1, (
        "cancelled handler took the worker count with it"
    )

    await gw_mod.GatewayRunner.stop(gw)

    assert "close:session_db" not in events and "close_all" not in events, (
        f"the session store closed while the API worker was still alive: {events}"
    )

    release.set()
    for _ in range(100):
        if "worker_done" in events:
            break
        await asyncio.sleep(0.05)
    assert "worker_done" in events, "worker never finished"
    assert api_runs.api_worker_live_count() == 0, "worker exit did not release the count"

def test_shutdown_executor_defaults_to_no_wait():
    """The no-argument call keeps the historical fire-and-forget contract."""
    gw = _make_gateway([])
    release = threading.Event()
    started = threading.Event()

    def _slow():
        started.set()
        release.wait(5.0)

    future = gw._executor.submit(_slow)
    assert started.wait(2.0)

    began = time.monotonic()
    still_live = gw_mod.GatewayRunner._shutdown_executor(gw)
    elapsed = time.monotonic() - began

    assert elapsed < 0.5, f"default call waited {elapsed:.2f}s"
    assert still_live == 1
    release.set()
    future.result(timeout=5)

def test_shutdown_executor_reports_a_stuck_worker():
    """A worker that outlives the budget is reported, not waited on forever."""
    gw = _make_gateway([])
    release = threading.Event()
    started = threading.Event()

    def _stuck():
        started.set()
        release.wait(5.0)

    future = gw._executor.submit(_stuck)
    assert started.wait(2.0)

    began = time.monotonic()
    still_live = gw_mod.GatewayRunner._shutdown_executor(gw, drain_timeout=0.2)
    elapsed = time.monotonic() - began

    assert still_live == 1
    assert 0.15 <= elapsed < 2.0, f"budget not honoured: {elapsed:.2f}s"
    release.set()
    future.result(timeout=5)


@pytest.mark.asyncio
async def test_default_executor_worker_is_seen_by_the_close_guard():
    """The detached hygiene compressor runs on the loop's DEFAULT executor, which the
    ``self._executor`` quiesce never joins. It must be visible to the store-close guard
    from the moment it is submitted -- not only once a timeout/turn-hold/unwind defers it --
    or stop() closes/checkpoints state.db under the worker's late write (#101064 shape;
    reported by @pmaho in #121360).

    Drives the real ``_hmwa_hygiene_detached_attempt`` submission site, and stops the gateway
    while the awaiting turn has NOT been unwound yet (the window where nothing else tracks it).
    """
    from types import SimpleNamespace

    events = []
    gw = _make_gateway(events)
    release = threading.Event()
    started = threading.Event()
    turn_waiting = asyncio.Event()

    class _HygieneAgent:
        context_compressor = None

        def _compress_context(self, msgs, *_a, **_kw):
            started.set()
            release.wait(30.0)
            events.append("hygiene_worker_write")
            return msgs, None

    agent = _HygieneAgent()

    async def _build_agent(*_a):
        return agent, None

    async def _wait_for_summary(attempt, *_a):
        turn_waiting.set()
        await asyncio.shield(attempt.future)  # the live turn is still waiting at stop()

    async def _apply_result(*_a, **_kw):
        pass

    gw._hmwa_hygiene_build_agent = _build_agent
    gw._hmwa_hygiene_wait_for_summary = _wait_for_summary
    gw._hmwa_hygiene_apply_result = _apply_result

    attempt = gw_mod.GatewayRunner._HygieneAttempt(agent=None, meta=None)
    hs = SimpleNamespace(total_ceiling_seconds=60.0)
    plan = SimpleNamespace(approx_tokens=100)
    turn = asyncio.create_task(gw._hmwa_hygiene_detached_attempt(
        attempt, hs, plan, [], [{"role": "user", "content": "x"}] * 4, "m", {},
        None, SimpleNamespace(session_id="sess-1"), "sk", "qk", 0,
    ))
    await asyncio.wait_for(turn_waiting.wait(), 2.0)
    assert await asyncio.to_thread(started.wait, 2.0), "hygiene worker never started"

    original_timeout = gw_mod._EXECUTOR_QUIESCE_TIMEOUT
    gw_mod._EXECUTOR_QUIESCE_TIMEOUT = 0.0
    try:
        await gw_mod.GatewayRunner.stop(gw)
    finally:
        gw_mod._EXECUTOR_QUIESCE_TIMEOUT = original_timeout
        release.set()
        await asyncio.wait_for(turn, 5.0)

    assert "hygiene_worker_write" in events, "worker never finished"
    assert "close:session_db" not in events, (
        f"the session store was closed/checkpointed while the detached hygiene worker was still alive: {events}"
    )
    assert gw._active_deferred_agent_worker_count() == 0, "finished worker left registered"
