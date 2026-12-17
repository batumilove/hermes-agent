"""Bounded CDP supervisor recovery: transient 502s get a longer, wall-clock-capped window,
definitive rejections keep the short budget, a flapping endpoint cannot reset the window, and
recovery is logged. No real Chrome/network: ``websockets.connect`` is stubbed and time is fake."""

from __future__ import annotations

import asyncio
import time
import types
from types import SimpleNamespace

import pytest
import websockets
from websockets.exceptions import InvalidStatus

from browser import supervisor as bs


class _ClosingWebSocket:
    async def close(self):
        pass


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _fake_time(monkeypatch, clock: _Clock) -> None:
    """``_run`` sees a fake monotonic clock and every backoff advances it instantly."""
    monkeypatch.setattr(bs, "time", types.SimpleNamespace(monotonic=clock.monotonic, time=time.time))
    real_sleep = asyncio.sleep

    async def fast_sleep(delay):
        clock.advance(delay)
        await real_sleep(0)

    monkeypatch.setattr(bs.asyncio, "sleep", fast_sleep)


def _status(code: int) -> InvalidStatus:
    return InvalidStatus(SimpleNamespace(status_code=code, headers={}, body=b""))


async def _noop(*_args, **_kwargs):
    pass


@pytest.fixture
def unregister():
    task_ids: list[str] = []
    yield task_ids
    for task_id in task_ids:
        bs.SUPERVISOR_REGISTRY._pop(task_id)


def _supervisor(task_id: str) -> bs.CDPSupervisor:
    supervisor = bs.CDPSupervisor(task_id=task_id, cdp_url="ws://127.0.0.1:9222")
    bs.SUPERVISOR_REGISTRY._by_task[task_id] = supervisor
    return supervisor


def test_transient_502_gets_the_longer_budget(monkeypatch, unregister, caplog):
    """A proxy/browser restart answers HTTP 502: it gets the longer transient budget, then one
    actionable line names the status and the endpoint host, without the URL path."""
    supervisor = _supervisor("transient-502")
    unregister.append(supervisor.task_id)
    dials = 0

    async def connect(*_args, **_kwargs):
        nonlocal dials
        dials += 1
        if dials == 1:
            return _ClosingWebSocket()
        if dials <= bs.MAX_TRANSIENT_RECONNECT_FAILURES + 1:
            raise _status(502)
        await asyncio.Event().wait()  # never reached: the budget must stop the loop

    monkeypatch.setattr(websockets, "connect", connect)
    monkeypatch.setattr(supervisor, "_attach_initial_page", _noop)
    monkeypatch.setattr(supervisor, "_read_loop", _noop)
    _fake_time(monkeypatch, _Clock())

    with caplog.at_level("WARNING", logger="browser.supervisor"):
        asyncio.run(asyncio.wait_for(supervisor._run(), timeout=2.0))

    assert dials == bs.MAX_TRANSIENT_RECONNECT_FAILURES + 1
    final = [r.getMessage() for r in caplog.records if "stopped after" in r.getMessage()]
    assert len(final) == 1
    assert "attempt budget" in final[0]
    assert "upstream_unavailable" in final[0] and "HTTP 502" in final[0]
    assert "ws://127.0.0.1:9222" in final[0]
    assert supervisor.snapshot().active is False
    assert bs.SUPERVISOR_REGISTRY.get(supervisor.task_id) is None


def test_definitive_auth_rejection_keeps_the_short_budget(monkeypatch, unregister, caplog):
    """HTTP 401 is definitive: no extended window, and the final line points at credentials."""
    supervisor = _supervisor("auth-rejected")
    unregister.append(supervisor.task_id)
    dials = 0

    async def connect(*_args, **_kwargs):
        nonlocal dials
        dials += 1
        if dials == 1:
            return _ClosingWebSocket()
        raise _status(401)

    monkeypatch.setattr(websockets, "connect", connect)
    monkeypatch.setattr(supervisor, "_attach_initial_page", _noop)
    monkeypatch.setattr(supervisor, "_read_loop", _noop)
    _fake_time(monkeypatch, _Clock())

    with caplog.at_level("WARNING", logger="browser.supervisor"):
        asyncio.run(asyncio.wait_for(supervisor._run(), timeout=2.0))

    assert dials == bs.MAX_POST_ATTACH_RECONNECT_FAILURES + 1
    final = [r.getMessage() for r in caplog.records if "stopped after" in r.getMessage()]
    assert len(final) == 1
    assert "auth_rejected" in final[0] and "HTTP 401" in final[0]


def test_flapping_endpoint_cannot_outlive_the_recovery_window(monkeypatch, unregister, caplog):
    """Every dial succeeds and drops at once, so consecutive failures reset to zero forever.
    The wall-clock window, not the failure counter, must end the episode."""
    supervisor = _supervisor("flapping")
    unregister.append(supervisor.task_id)
    dials = 0

    async def connect(*_args, **_kwargs):
        nonlocal dials
        dials += 1
        return _ClosingWebSocket()

    monkeypatch.setattr(websockets, "connect", connect)
    monkeypatch.setattr(supervisor, "_attach_initial_page", _noop)
    monkeypatch.setattr(supervisor, "_read_loop", _noop)
    _fake_time(monkeypatch, _Clock())

    with caplog.at_level("WARNING", logger="browser.supervisor"):
        asyncio.run(asyncio.wait_for(supervisor._run(), timeout=2.0))

    assert dials < 30  # 0.5+1+2+4+8+10... crosses 120s in ~13 dials, never an unbounded loop
    final = [r.getMessage() for r in caplog.records if "stopped after" in r.getMessage()]
    assert len(final) == 1
    assert "recovery window" in final[0] and "connection_dropped" in final[0]
    assert bs.SUPERVISOR_REGISTRY.get(supervisor.task_id) is None


def test_recovery_is_logged_after_transient_failures(monkeypatch, unregister, caplog):
    """A 502 episode that ends in a successful re-attach leaves an INFO receipt, so "recovery
    unconfirmed" is answerable from the journal."""
    supervisor = _supervisor("recovers")
    unregister.append(supervisor.task_id)
    dials = 0

    async def connect(*_args, **_kwargs):
        nonlocal dials
        dials += 1
        if dials in (2, 3):
            raise _status(502)
        return _ClosingWebSocket()

    async def read_loop():
        if dials >= 4:
            supervisor._stop_requested = True

    monkeypatch.setattr(websockets, "connect", connect)
    monkeypatch.setattr(supervisor, "_attach_initial_page", _noop)
    monkeypatch.setattr(supervisor, "_read_loop", read_loop)
    _fake_time(monkeypatch, _Clock())

    with caplog.at_level("INFO", logger="browser.supervisor"):
        asyncio.run(asyncio.wait_for(supervisor._run(), timeout=2.0))

    recovered = [r.getMessage() for r in caplog.records if "recovered after" in r.getMessage()]
    assert len(recovered) == 1 and "2 failed attempt" in recovered[0]
    assert dials == 4


def test_cancellation_propagates_instead_of_becoming_a_reconnect(monkeypatch):
    """``stop()``/event-loop shutdown cancels the supervisor; that must not be counted as a
    failed reconnect and swallowed, or the thread outlives its caller."""
    supervisor = _supervisor("cancelled")

    async def connect(*_args, **_kwargs):
        return _ClosingWebSocket()

    async def read_loop():
        supervisor._stop_requested = True
        raise asyncio.CancelledError()

    monkeypatch.setattr(websockets, "connect", connect)
    monkeypatch.setattr(supervisor, "_attach_initial_page", _noop)
    monkeypatch.setattr(supervisor, "_read_loop", read_loop)
    _fake_time(monkeypatch, _Clock())

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(supervisor._run())


def test_initial_failure_is_classified_and_sanitized(monkeypatch):
    """A first-dial 502 reaches the caller with a category, status, hint and endpoint host — never
    the userinfo, path token or query."""
    supervisor = bs.CDPSupervisor(
        task_id="start-502",
        cdp_url="wss://user:secret@127.0.0.1:9222/devtools/browser/abcdef0123456789?token=tok",
    )

    async def connect(*_args, **_kwargs):
        raise _status(502)

    monkeypatch.setattr(websockets, "connect", connect)

    with pytest.raises(RuntimeError) as raised:
        supervisor.start(timeout=1.0)

    message = str(raised.value)
    assert "upstream_unavailable" in message and "HTTP 502" in message
    assert "wss://127.0.0.1:9222" in message
    assert "secret" not in message and "abcdef0123456789" not in message and "token=" not in message


def test_recovery_never_creates_a_page_target(monkeypatch):
    """Re-attach is the only side effect: with no page target it refuses instead of opening a tab."""
    supervisor = bs.CDPSupervisor(task_id="no-create", cdp_url="ws://127.0.0.1:9222")
    methods: list[str] = []

    async def fake_cdp(method, params=None, *, session_id=None, timeout=10.0):
        methods.append(method)
        if method == "Target.getTargets":
            return {"result": {"targetInfos": []}}
        raise AssertionError(f"unexpected CDP method {method}")

    monkeypatch.setattr(supervisor, "_cdp", fake_cdp)

    with pytest.raises(bs._NoPageTarget):
        asyncio.run(supervisor._attach_initial_page(create_if_missing=False))

    assert methods == ["Target.getTargets"]


def test_endpoint_label_keeps_only_scheme_host_port():
    assert bs._endpoint_label("wss://user:secret@cdp.example.com:8443/devtools/browser/abc?token=tok") \
        == "wss://cdp.example.com:8443"
    assert bs._endpoint_label("not a url") == "<endpoint>"


def test_no_reconnect_starts_past_deadline(monkeypatch, unregister):
    supervisor = _supervisor("deadline")
    unregister.append(supervisor.task_id)
    clock = _Clock()
    starts = []

    async def connect(*args, **kwargs):
        starts.append(clock.now)
        if len(starts) == 1:
            return _ClosingWebSocket()
        raise _status(502)

    _fake_time(monkeypatch, clock)
    monkeypatch.setattr(bs, "MAX_RECONNECT_WINDOW_S", 1.0)
    monkeypatch.setattr(websockets, "connect", connect)
    monkeypatch.setattr(supervisor, "_attach_initial_page", _noop)
    monkeypatch.setattr(supervisor, "_read_loop", _noop)
    asyncio.run(supervisor._run())
    assert starts == [1000.0, 1000.5]
    assert clock.now <= 1001.0
    assert bs.SUPERVISOR_REGISTRY.get(supervisor.task_id) is None


def test_stop_interrupts_backoff(monkeypatch):
    import threading

    sleeping = threading.Event()
    supervisor = bs.CDPSupervisor(task_id="stop-backoff", cdp_url="ws://127.0.0.1:9222")

    async def connect(*args, **kwargs):
        return _ClosingWebSocket()

    async def wait_for_stop(delay):
        sleeping.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(websockets, "connect", connect)
    monkeypatch.setattr(supervisor, "_attach_initial_page", _noop)
    monkeypatch.setattr(supervisor, "_read_loop", _noop)
    monkeypatch.setattr(bs.asyncio, "sleep", wait_for_stop)
    supervisor.start(timeout=2)
    assert sleeping.wait(2)
    supervisor.stop(timeout=2)
    assert not supervisor._thread.is_alive()


def test_expired_supervisor_cannot_remove_replacement():
    registry = bs._SupervisorRegistry()
    old = bs.CDPSupervisor(task_id="slot", cdp_url="ws://127.0.0.1:9222")
    new = bs.CDPSupervisor(task_id="slot", cdp_url="ws://127.0.0.1:9223")
    registry._by_task["slot"] = new
    assert registry._pop("slot", expected=old) is None
    assert registry.get("slot") is new
