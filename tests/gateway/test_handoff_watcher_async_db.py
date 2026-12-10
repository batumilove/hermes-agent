"""Regression test for #40695 (salvage of keystone PR #40782).

The Discord gateway heartbeat was stalling because the handoff watcher
(``GatewayRunner._handoff_watcher``) polled the synchronous, blocking
SQLite-backed store directly on the asyncio event loop every 2s
('Shard ID None heartbeat blocked for more than N seconds').

The watcher runs the storage interface's synchronous coordination verbs in
detached daemon threads. This keeps the loop responsive and lets shutdown
abandon a stuck database operation without pinning interpreter exit (#333).
"""

import asyncio
import os
import subprocess
import sys
import textwrap
import threading
import types
from concurrent.futures import ThreadPoolExecutor

import pytest

from gateway import run
from persistence.authority.coordination import PendingHandoff
from persistence.core.aio import AwaitableStore


class _RecordingCoordination:
    """Coordination stand-in that records the thread each verb runs on.

    The name and daemon flag distinguish abandonable workers from the loop and store pool.
    """

    def __init__(self):
        self.threads = {}

    def _record(self, name):
        thread = threading.current_thread()
        self.threads.setdefault(name, []).append((thread.name, thread.daemon))

    def ran_on(self, name, prefix):
        """True iff every call to ``name`` ran on a thread whose name starts with ``prefix``."""
        names = self.threads.get(name, [])
        return bool(names) and all(n.startswith(prefix) and daemon for n, daemon in names)

    def list_pending_handoffs(self):
        self._record("list_pending_handoffs")
        return (PendingHandoff(session_id="sess-1", platform=None, title=None, started_at=0.0),)

    def claim_handoff(self, *, session_id):
        self._record("claim_handoff")
        return True

    def complete_handoff(self, *, session_id):
        self._record("complete_handoff")

    def fail_handoff(self, *, session_id, error, only_states=None):
        self._record("fail_handoff")
        return True


class _Store:
    """A storage handle stand-in: ``coordination`` plus the default awaitable view on ``executor``."""

    def __init__(self, coordination, executor):
        self.coordination = coordination
        self.executor = executor
        self.aio = AwaitableStore(self)


def _make_fake_runner(store, *, fail_process=False):
    """Build a minimal object that exposes exactly what the loop body touches."""
    fake = types.SimpleNamespace()
    fake.persistence = store
    # _running yields True for the first loop check, then False so the loop
    # exits after a single tick.
    states = iter([True, False])

    class _Running:
        def __bool__(_self):
            try:
                return next(states)
            except StopIteration:
                return False

    fake._running = _Running()

    async def _process_handoff(row):
        if fail_process:
            raise RuntimeError("boom")

    fake._process_handoff = _process_handoff
    return fake


async def _run_one_tick(fake, monkeypatch):
    """Run the watcher for a single tick with sleeps neutralised."""

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(run.asyncio, "sleep", _no_sleep)
    # Bind the real (patched) method onto our minimal stand-in.
    coro = run.GatewayRunner._handoff_watcher(fake, interval=0.0)
    await asyncio.wait_for(coro, timeout=5)


@pytest.mark.asyncio
async def test_failed_handoff_records_failure_off_loop(monkeypatch):
    """A failed dispatch records failure on a daemon without completing the handoff."""
    coordination = _RecordingCoordination()
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="store-executor") as executor:
        fake = _make_fake_runner(_Store(coordination, executor), fail_process=True)
        await _run_one_tick(fake, monkeypatch)

    for verb in ("list_pending_handoffs", "claim_handoff", "fail_handoff"):
        assert coordination.ran_on(verb, "hermes-detached-sync")
    assert "complete_handoff" not in coordination.threads


@pytest.mark.asyncio
async def test_successful_handoff_uses_detached_workers(monkeypatch):
    """Every successful lifecycle verb runs off-loop on an abandonable daemon."""
    coordination = _RecordingCoordination()
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="store-executor") as executor:
        fake = _make_fake_runner(_Store(coordination, executor), fail_process=False)
        await _run_one_tick(fake, monkeypatch)

    wrapped = {name for name in coordination.threads if coordination.ran_on(name, "hermes-detached-sync")}

    assert "list_pending_handoffs" in wrapped
    assert "claim_handoff" in wrapped
    assert "complete_handoff" in wrapped


@pytest.mark.parametrize("blocked_verb", [
    "open", "reclaim_stale_running_handoffs", "list_pending_handoffs",
    "claim_handoff", "complete_handoff", "fail_handoff",
])
def test_blocked_handoff_io_can_be_cancelled_and_does_not_pin_process(tmp_path, blocked_verb):
    """A real store with a wedged lifecycle verb must permit normal interpreter exit."""
    script = textwrap.dedent('''
        import asyncio
        import os
        import sys
        import threading
        from pathlib import Path
        import gateway.run as run
        from gateway.config import GatewayConfig
        from persistence_assembly import open_persistence, profile_scope
        from tests.fixtures.storage_seed import seed_session

        blocked_verb = sys.argv[1]
        store = open_persistence(profile_scope(home=Path(os.environ["HERMES_HOME"])))
        seed_session(store, "pending", "cli")
        store.coordination.request_handoff(session_id="pending", platform="telegram")

        async def scenario():
            loop = asyncio.get_running_loop()
            entered = asyncio.Event()

            def blocked(*args, **kwargs):
                loop.call_soon_threadsafe(entered.set)
                threading.Event().wait()

            if blocked_verb != "open":
                setattr(store.coordination, blocked_verb, blocked)

            class Runner:
                config = GatewayConfig()
                _running = True

                @property
                def persistence(self):
                    return blocked() if blocked_verb == "open" else store

                async def _process_handoff(self, row):
                    if blocked_verb == "fail_handoff":
                        raise RuntimeError("dispatch failed")

            async def no_sleep(_seconds):
                return None

            run.asyncio.sleep = no_sleep
            watcher = asyncio.create_task(run.GatewayRunner._handoff_watcher(Runner(), drain_timeout=0))
            await asyncio.wait_for(entered.wait(), 5)
            watcher.cancel()
            try:
                await asyncio.wait_for(watcher, 5)
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("watcher did not propagate cancellation")

        asyncio.run(scenario())
        print("cancelled and loop closed", flush=True)
    ''')
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HERMES_HOME": str(home)}
    result = subprocess.run(
        [sys.executable, "-c", script, blocked_verb], env=env,
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "cancelled and loop closed" in result.stdout
