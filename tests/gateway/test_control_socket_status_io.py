"""A control status query must not move filesystem reads onto the gateway loop."""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from gateway.control_socket import query_gateway_control
from gateway.run_bootstrap import _start_gateway_start_control_socket


@pytest.mark.platforms("posix")
@pytest.mark.asyncio
async def test_live_status_query_keeps_loop_alive_while_status_read_is_blocked(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from gateway import status

    loop = asyncio.get_running_loop()
    loop_thread = threading.current_thread()
    entered = asyncio.Event()
    release = threading.Event()

    def blocked_status_read(path=None):
        loop.call_soon_threadsafe(entered.set)
        assert threading.current_thread() is not loop_thread
        assert release.wait(timeout=10)
        return {"gateway_state": "running"}

    runner = SimpleNamespace(
        config=SimpleNamespace(multiplex_profiles=False),
        session_runtime_descriptor={},
        session_ticket_store=None,
        _running_agent_count=lambda: 1,
        _active_cron_job_count=lambda: 2,
        _active_api_run_count=lambda: 3,
        _active_delegation_count=lambda: 4,
        _cron_thread=SimpleNamespace(is_alive=lambda: True),
    )
    server = await _start_gateway_start_control_socket(runner)
    assert server is not None
    # Exercise the real payload builder, including its optional portal parameters.
    monkeypatch.setattr(status, "read_runtime_status", blocked_status_read)
    request = asyncio.create_task(asyncio.to_thread(query_gateway_control, tmp_path, "status", timeout=15))
    try:
        # Only the loop can signal this event and release the blocked reader.
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert not request.done()
    finally:
        release.set()
        try:
            response = await asyncio.wait_for(request, timeout=16)
        finally:
            await server.stop()
    assert response["gateway_state"] == "running"
    assert response["active_agents"] == 10
    assert response["occupancy"] == {
        "foreground_agents": 1, "cron_runs": 2, "api_runs": 3,
        "detached_workers": 4, "total": 10,
    }
