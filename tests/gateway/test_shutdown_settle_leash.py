"""A gateway stop settles authority work within the watchdog leash it has left, and never closes
state.db under an authority turn that outlived the settle (N59).

The settle used to wait a flat TURN_SETTLE_SECONDS (45 s) whatever the drain and interrupt phases had
already spent, so the stop ran past its watchdog leash; and the SessionDB close gate counted executor,
cron, API and deferred workers but not the authority's still-running turn, so it closed and
checkpointed state.db under a live writer.
"""
import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

import gateway.run as gw_mod
from gateway import run_shutdown
from tests.gateway.test_shutdown_executor_quiesce import _make_gateway


@pytest.mark.asyncio
async def test_stop_settles_within_the_leash_and_keeps_state_db_open_for_a_live_turn(monkeypatch):
    events = []
    gw = _make_gateway(events)
    # A 12 s watchdog leash: the settle may spend at most what is left of it minus the tail reserve.
    monkeypatch.setattr(gw_mod, "resolve_shutdown_watchdog_delay", lambda drain, **_k: 12.0)
    never = asyncio.Event()
    turn = asyncio.create_task(never.wait())  # an executing turn that ignores its Stop
    live = SimpleNamespace(task=turn, route="r", event_stream=SimpleNamespace(execution={"execution_generation": 1}))
    gw.session_authority = SimpleNamespace(
        profile_id="default", sessions={"s": live}, _managed_workers={}, adopted={}, pending_stops={},
        runner=gw)
    started = time.monotonic()
    try:
        async with asyncio.timeout(10):
            await gw_mod.GatewayRunner.stop(gw)
    finally:
        turn.cancel()
    assert time.monotonic() - started < 6, "the settle overran the stop's watchdog leash"
    assert "close:session_db" not in events, f"state.db closed under a live authority turn: {events}"


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [None, 0.0, 5.0])
async def test_acp_shutdown_uses_workers_and_skips_scan_when_out_of_time(budget):
    from gateway.run_runtime import settle_gateway_runtime

    calls = []
    owner = threading.get_ident()

    def record(step, result):
        calls.append((step, threading.get_ident() == owner))
        return result

    receipt = SimpleNamespace(policy={"source": "acp"}, entry={"session_id": "target"})
    bindings = SimpleNamespace(
        local_session_ids=lambda *, open_source: record(open_source, ["local"]),
        acp_session_ids=lambda: record("origins", ["local"]),
        receipt=lambda sid: record("read", receipt),
        end_idle=lambda **kw: record(kw["target_id"], 1),
    )
    runner = SimpleNamespace(session_ticket_store=SimpleNamespace(revoke=lambda: record("revoke", None)))
    runner.session_authority = SimpleNamespace(
        runner=runner, sessions={}, epoch=1, persistence=SimpleNamespace(bindings=bindings),
    )
    await settle_gateway_runtime(runner, budget=budget)
    expected = [("acp", False), ("origins", False), ("read", False), ("target", False)] if budget is None else []
    assert calls == [*expected, ("revoke", True)]


@pytest.mark.asyncio
async def test_acp_sweep_leaves_viewed_and_non_acp_receipts_alone():
    from gateway.session_acp_lifecycle import end_idle_acp_sessions

    ended = []
    bindings = SimpleNamespace(
        local_session_ids=lambda *, open_source: ["viewed", "other", "idle"],
        acp_session_ids=lambda: ["viewed", "other"],
        receipt=lambda sid: SimpleNamespace(
            policy={"source": "cli" if sid == "other" else "acp"}, entry={"session_id": sid + "-target"},
        ),
        end_idle=lambda **kw: ended.append((kw["session_id"], kw["target_id"])) or 1,
    )
    authority = SimpleNamespace(
        runner=SimpleNamespace(), epoch=1, persistence=SimpleNamespace(bindings=bindings),
        sessions={"viewed": SimpleNamespace(subscribers={"viewer"})},
    )
    assert await end_idle_acp_sessions(authority) == 1
    assert ended == [("idle", "idle-target")]
