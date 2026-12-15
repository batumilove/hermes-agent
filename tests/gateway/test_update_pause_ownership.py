"""A pause drains through the normal path without scheduling an independent restart."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.fixture
def control_verbs(monkeypatch):
    from gateway import control_socket
    captured = {}

    class Server:
        def __init__(self, *, verb_handlers):
            captured.update(verb_handlers)
            self.private_handlers = {}

        async def start(self):
            return True

        def cleanup_files(self):
            pass

    monkeypatch.setattr(control_socket, "GatewayControlServer", Server)
    return captured


def test_control_pause_propagates_updater_ownership(control_verbs, monkeypatch):
    from gateway import restart_when_idle
    from gateway.run_bootstrap import _start_gateway_start_control_socket
    captured = control_verbs
    runner = Mock()
    runner._restart_requested = False
    runner._pause_for_update = False
    restart_request = Mock(return_value=True)
    monkeypatch.setattr(restart_when_idle, "request_restart", restart_request)

    async def scenario():
        assert await _start_gateway_start_control_socket(runner) is not None
        return await asyncio.to_thread(captured["pause-for-update"], {})

    ack = asyncio.run(scenario())
    assert ack["pausing"] is True
    # Upstream routes pauses through restart-when-idle; the flag still reserves relaunch for the updater.
    restart_request.assert_called_once_with(runner, detached=False, via_service=True)
    assert runner._pause_for_update is True


@pytest.mark.asyncio
async def test_only_the_current_update_can_release_its_wait(control_verbs):
    from gateway.run_bootstrap import _start_gateway_start_control_socket
    from tests.gateway.test_cancel_pending_restart import _DummyRunner

    runner = _DummyRunner(active=1)
    runner._pause_for_update = False
    assert await _start_gateway_start_control_socket(runner) is not None
    pause = control_verbs["pause-for-update"]
    release = control_verbs["release-update-pause"]
    try:
        first = await asyncio.to_thread(pause, {})
        second = await asyncio.to_thread(pause, {})
        stale = await asyncio.to_thread(release, {"release_id": first["release_id"]})
        assert not stale["cancelled"] and not stale["plan_restored"]
        assert runner._restart_requested and runner._pause_for_update
        restored = await asyncio.to_thread(release, {"release_id": second["release_id"]})
        assert restored["plan_restored"] and runner._restart_requested
        repeated = await asyncio.to_thread(release, {"release_id": second["release_id"]})
        assert not repeated["cancelled"] and runner._restart_requested
    finally:
        if runner._restart_task:
            runner._restart_task.cancel()
        await asyncio.sleep(0)


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("for_update", [False, True])
def test_pause_suppresses_shortcut_but_ordinary_restart_keeps_it(monkeypatch, for_update):
    from gateway.run_shutdown import GatewayShutdownMixin
    from gateway.run_fork_contracts import GatewayForkContractsMixin
    from gateway import run, restart_when_idle
    import subprocess

    launches = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: launches.append(a))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=str(run.os.getpid())))
    from hermes_platform import resolver
    monkeypatch.setattr(resolver, "locate_command", lambda name: SimpleNamespace(command=(name,)))
    monkeypatch.setenv("INVOCATION_ID", "fixture")
    monkeypatch.setattr(restart_when_idle, "await_idle", AsyncMock(return_value=True))
    monkeypatch.setattr(restart_when_idle, "_try_idle_cutover", AsyncMock(return_value=True))
    runner = SimpleNamespace(_restart_task_started=False, stop=AsyncMock())

    async def scenario():
        assert GatewayShutdownMixin.request_restart(runner, via_service=True, for_update=for_update)
        await runner._restart_task
        GatewayForkContractsMixin._launch_systemd_restart_shortcut(runner)

    asyncio.run(scenario())
    runner.stop.assert_awaited_once_with(restart=True, detached_restart=False, service_restart=True)
    assert len(launches) == (0 if for_update else 1)
