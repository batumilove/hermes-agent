"""In-place Telegram polling recovery replays finals refused with ``send_path_degraded``."""

import asyncio

import pytest

from types import SimpleNamespace
from unittest.mock import AsyncMock

from gateway import delivery_ledger
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.post_response_delivery import FinalDeliveryState
from gateway.session import SessionSource
from tests.gateway.test_post_response_delivery import _close_runner, _obligation_state, _receipt_holder, _runner, phase2_env as _phase2_fixture
from tests.waiting import async_wait_until
from plugins.platforms.telegram import telegram_send_path_recovery as recovery
from plugins.platforms.telegram.adapter import TelegramAdapter
from tests.fixtures.storage_holder import raw_holder
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


class _Runner:
    """The runner seam the adapter calls: the runtime-ledger sweep for one bot identity."""

    def __init__(self, gate=None):
        self.sweeps = []
        self.gate = gate

    async def _redeliver_failed_obligations_for_platform(self, platform, *, profile=None):
        self.sweeps.append((platform.value, profile))
        if self.gate is not None:
            await self.gate.wait()
        return 0


def _degraded_adapter(runner) -> TelegramAdapter:
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    adapter.gateway_runner = runner
    adapter._running = True
    adapter._owner_profile = "work"
    generation, _progress = adapter._begin_polling_generation()
    assert adapter.send_path_degraded
    return adapter, generation


@pytest.fixture(autouse=True)
def _no_settle(monkeypatch):
    monkeypatch.setattr(recovery, "_SWEEP_SETTLE_SECONDS", 0)


async def _drain(adapter):
    task = getattr(adapter, "_send_path_recovery_task", None)
    if task is not None:
        await asyncio.wait_for(task, timeout=5)


@pytest.mark.asyncio
async def test_in_place_recovery_sweeps_the_adapters_own_identity_once():
    runner = _Runner()
    adapter, generation = _degraded_adapter(runner)

    assert adapter._record_polling_progress(generation)
    await _drain(adapter)
    assert not adapter.send_path_degraded
    assert runner.sweeps == [("telegram", "work")]

    # Progress on an already-healthy send path is not a recovery edge: no further sweeps.
    assert adapter._record_polling_progress(generation)
    await asyncio.sleep(0)
    await _drain(adapter)
    assert runner.sweeps == [("telegram", "work")]


@pytest.mark.asyncio
async def test_an_edge_during_a_running_sweep_coalesces_into_one_rerun():
    gate = asyncio.Event()
    runner = _Runner(gate=gate)
    adapter, generation = _degraded_adapter(runner)

    assert adapter._record_polling_progress(generation)
    for _ in range(20):
        if runner.sweeps:
            break
        await asyncio.sleep(0)
    assert runner.sweeps == [("telegram", "work")]
    # Two more degraded -> healthy flaps while the first sweep is still sending.
    for _ in range(2):
        generation, _progress = adapter._begin_polling_generation()
        assert adapter._record_polling_progress(generation)
    gate.set()
    await _drain(adapter)
    assert runner.sweeps == [("telegram", "work"), ("telegram", "work")]


@pytest.mark.asyncio
async def test_a_refusal_whose_failed_row_lands_after_recovery_is_still_swept(monkeypatch):
    """The edge's sweep runs while ``_send_with_retry`` still holds the delivery-failure notice open;
    the ``failed`` row written after that sweep must re-arm it (healthy polling has no second edge)."""
    import gateway.delivery_ledger as ledger
    from gateway.config import Platform
    from gateway.platforms.base import SendResult
    from gateway.session import SessionSource
    from gateway.platforms.event import MessageEvent

    runner = _Runner()
    adapter, generation = _degraded_adapter(runner)
    marked = []
    monkeypatch.setattr(ledger, "mark_failed", lambda oid, error, **_kw: marked.append((oid, error)))
    notice_open, release_notice = asyncio.Event(), asyncio.Event()

    async def _send_with_retry(**_kw):
        notice_open.set()
        await release_notice.wait()  # the notice send outlives the settle delay
        return SendResult(success=False, error="send_path_degraded", retryable=True)
    adapter._send_with_retry = _send_with_retry
    event = MessageEvent(text="q", source=SessionSource(platform=Platform.TELEGRAM, chat_id="1", chat_type="dm"),
                         message_id="m1")
    adapter._record_delivery_obligation = lambda *a, **k: asyncio.sleep(0, result="oid-1")

    final = asyncio.ensure_future(adapter.send_final_ledgered(event, "sk", "answer", {}, reply_to=None))
    await notice_open.wait()
    assert adapter._record_polling_progress(generation)
    await _drain(adapter)
    assert runner.sweeps == [("telegram", "work")]  # ran before the row existed

    release_notice.set()
    await final
    assert marked == [("oid-1", "send_path_degraded")]
    await _drain(adapter)
    assert runner.sweeps == [("telegram", "work"), ("telegram", "work")]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_during", ["claim", "resume_clear", "send"])
async def test_stopping_a_profile_mid_recovery_leaves_no_reply_stranded(tmp_path, monkeypatch, stop_during):
    """A stopped sweep returns unsent siblings and isolates a send with unknown outcome."""
    import threading
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    import gateway.delivery_ledger as ledger
    from gateway.config import Platform
    from gateway.run import GatewayRunner

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))  # the ledger opens the launch home's store
    monkeypatch.setattr(ledger, "ledger_enabled", lambda config=None: True)
    for oid in ("ob-1", "ob-2", "ob-3"):
        ledger.record_obligation(obligation_id=oid, session_key=f"agent:work:telegram:dm:{oid}",
                                 platform="telegram", chat_id="1", thread_id=None,
                                 content=f"answer {oid}", adapter_profile="work")
        ledger.mark_failed(oid, "send_path_degraded")

    loop = asyncio.get_running_loop()
    stop_point, stopped, sent = asyncio.Event(), threading.Event(), []
    real_sweep = ledger.sweep_failed_for_runtime

    def _sweep(*args, **kwargs):
        rows = real_sweep(*args, **kwargs)  # committed: these rows are now 'attempting'
        if stop_during == "claim" and not stopped.is_set():
            loop.call_soon_threadsafe(stop_point.set)
            stopped.wait(5)  # the stop lands before the claiming thread hands its rows back
        return rows
    monkeypatch.setattr(ledger, "sweep_failed_for_runtime", _sweep)

    async def _clear(_session_key):
        if stop_during == "resume_clear" and not stopped.is_set():
            stop_point.set()
            await asyncio.Event().wait()

    interrupted = set()

    async def _send(*, chat_id, content, metadata=None):
        if stop_during == "send" and not stopped.is_set():
            interrupted.add(content.split()[-1])
            stop_point.set()
            await asyncio.Event().wait()  # the first resend never completes before the stop
        sent.append(content)
        return SimpleNamespace(success=True, error=None)

    runner = object.__new__(GatewayRunner)
    runner.adapters = {}
    runner._profile_adapters = {"work": {Platform.TELEGRAM: SimpleNamespace(send=_send)}}
    runner.session_store = None
    runner._async_session_store = MagicMock(_store=None, clear_resume_pending=_clear)
    runner._arm_flood_timers_for_waiting_rows = AsyncMock()

    adapter, generation = _degraded_adapter(runner)
    assert adapter._record_polling_progress(generation)
    await asyncio.wait_for(stop_point.wait(), timeout=5)
    stop = asyncio.ensure_future(adapter.cancel_background_tasks())  # what stopping the profile does
    await asyncio.sleep(0)
    stopped.set()
    await stop
    assert sent == []

    # The profile starts again and its next sweep runs.
    recovered = await runner._redeliver_failed_obligations_for_platform(Platform.TELEGRAM, profile="work")
    assert recovered == (2 if stop_during == "send" else 3)
    with raw_holder(storage_handle(ledger._scope().profile_dir))._read_ctx() as conn:
        states = {oid: conn.execute(
            "SELECT state FROM delivery_obligations WHERE obligation_id=?", (oid,)).fetchone()[0]
            for oid in ("ob-1", "ob-2", "ob-3")}
    assert len(interrupted) == int(stop_during == "send")
    assert states == {oid: "abandoned" if oid in interrupted else "delivered" for oid in states}


@pytest.mark.asyncio
@pytest.mark.parametrize("settle_after_heal", [False, True], ids=["edge", "late-receipt"])
async def test_polling_heal_recovers_failed_receipt_and_releases_barrier(
    phase2_env, monkeypatch, settle_after_heal,
):
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    runner = _runner(phase2_env, adapter)
    try:
        runner.adapters = {Platform.TELEGRAM: adapter}
        adapter.gateway_runner = runner
        runner._running = adapter._running = True
        adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="recovered"))
        monkeypatch.setattr(delivery_ledger, "ledger_enabled", lambda: True)
        db = _receipt_holder(runner.session_store)
        runner._post_response_controller.register_db_path(db.db_path)
        assert runner._authorization_adapter(Platform.TELEGRAM, None) is adapter
        assert delivery_ledger._owner_stamp()[1] is not None
        source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", thread_id="42",
                               chat_type="dm", user_id="123")
        entry = runner.session_store.get_or_create_session(source)
        token = runner.session_store.mark_turn_active(entry.session_key)
        assert token
        for oid, profile in [("owed", "default"), ("abandoned", "default"), ("other-bot", "work")]:
            db.create_final_delivery_and_barrier(
                obligation_id=oid, session_key=entry.session_key, session_lineage=entry.session_id,
                platform="telegram", chat_id=source.chat_id, thread_id=source.thread_id,
                content=oid, adapter_profile=profile,
                actions=[{"action_kind": "finalize_turn", "payload": {
                    "session_key": entry.session_key, "session_id": entry.session_id,
                    "active_turn_token": token,
                }}] if oid == "owed" else [],
            )
            assert db.mark_final_delivery_attempting(oid)
        assert db.settle_final_delivery("abandoned", delivered=False, operational_error="bot blocked")
        assert db.settle_final_delivery("other-bot", delivered=False, operational_error="send_path_degraded")
        delivery = FinalDeliveryState()
        delivery.handoff = SimpleNamespace(
            runner=runner, obligation_id="owed", post_response_db_path=db.db_path,
            delivery_platform="telegram", delivery_adapter_profile="default", delivery_adapter_ref=adapter,
        )
        delivery.observe(SendResult(success=False, error="send_path_degraded"))
        generation, _ = adapter._begin_polling_generation()
        if not settle_after_heal:
            await delivery.finish()
            assert _obligation_state(db, "owed") == "failed"
        assert not adapter._record_polling_progress(generation - 1)
        adapter.send.assert_not_awaited()
        assert adapter._record_polling_progress(generation)
        if settle_after_heal:
            sweep = getattr(adapter, "_send_path_recovery_task", None)
            if sweep is not None:
                await asyncio.wait_for(sweep, timeout=5)
            assert _obligation_state(db, "owed") == "attempting"
            adapter.send.assert_not_awaited()
            await delivery.finish()
        task = getattr(adapter, "_send_path_recovery_task", None)
        if task is not None:
            await asyncio.wait_for(task, timeout=5)
        assert _obligation_state(db, "owed") == "delivered", adapter.send.await_args_list
        await async_wait_until(lambda: not db.has_post_response_barrier(entry.session_key, entry.session_id))
        assert runner.session_store.get_or_create_session(source).active_turn_token is None
        adapter.send.assert_awaited_once_with(
            chat_id="123", content=delivery_ledger.RECONNECTED_MARKER + "owed", metadata={"thread_id": "42", "strict_topic": True},
        )
        assert _obligation_state(db, "abandoned") == "abandoned"
        assert _obligation_state(db, "other-bot") == "failed"
        runner._run_agent.assert_not_awaited()
    finally:
        _close_runner(runner)


def _failed_receipt(db, obligation_id, entry):
    db.create_final_delivery_and_barrier(
        obligation_id=obligation_id, session_key=entry.session_key, session_lineage=entry.session_id,
        platform="telegram", chat_id="123", thread_id="42", content=obligation_id,
        adapter_profile="default", actions=[],
    )
    assert db.mark_final_delivery_attempting(obligation_id)
    assert db.settle_final_delivery(obligation_id, delivered=False, operational_error="send_path_degraded")


def _receipt_snapshot(db):
    with db._read_ctx() as conn:
        return dict((oid, (state, attempts, error, updated_at))
                    for oid, state, attempts, error, updated_at in conn.execute(
                        "SELECT obligation_id, state, attempts, last_error, updated_at FROM delivery_obligations"))


@pytest.mark.asyncio
@pytest.mark.parametrize("during_send", [False, True], ids=["before-send", "uncertain-send"])
async def test_polling_disconnect_releases_only_unsent_claims(phase2_env, monkeypatch, during_send):
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    runner = _runner(phase2_env, adapter)
    entered = asyncio.Event()
    attempted = []

    async def park():
        entered.set()
        await asyncio.Future()

    async def send(*, content, **kwargs):
        attempted.append(content.removeprefix(delivery_ledger.RECONNECTED_MARKER))
        await park()

    async def clear(_):
        await park()

    try:
        adapter.gateway_runner = runner
        runner._running = adapter._running = True
        monkeypatch.setattr(delivery_ledger, "ledger_enabled", lambda: True)
        source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", thread_id="42",
                               chat_type="dm", user_id="123")
        entry = runner.session_store.get_or_create_session(source)
        db = _receipt_holder(runner.session_store)
        assert runner._post_response_controller.register_db_path(db.db_path)
        for obligation_id in ("first", "sibling"):
            _failed_receipt(db, obligation_id, entry)
        before = _receipt_snapshot(db)
        if during_send:
            adapter.send = AsyncMock(side_effect=send)
        else:
            adapter.send = AsyncMock(return_value=SendResult(success=True))
            monkeypatch.setattr(runner.async_session_store, "clear_resume_pending", clear)
        generation, _ = adapter._begin_polling_generation()
        assert adapter._record_polling_progress(generation)
        await asyncio.wait_for(entered.wait(), timeout=5)
        await asyncio.wait_for(adapter.disconnect(), timeout=5)

        after = _receipt_snapshot(db)
        assert len(attempted) == int(during_send)
        for obligation_id, old in before.items():
            if obligation_id in attempted:
                assert after[obligation_id][:3] == ("abandoned", old[1] + 1, "recovery_send_cancelled")
            else:
                assert after[obligation_id] == old
        if not during_send:
            adapter.send.assert_not_awaited()

        # A subsequent healthy runtime sweep can only pick up the unsent rows.
        adapter.send = AsyncMock(return_value=SendResult(success=True))
        if not during_send:
            monkeypatch.setattr(runner.async_session_store, "clear_resume_pending", AsyncMock())
        await runner._redeliver_failed_obligations_for_platform(Platform.TELEGRAM, db_path=db.db_path)
        retried = [call.kwargs["content"].removeprefix(delivery_ledger.RECONNECTED_MARKER)
                   for call in adapter.send.await_args_list]
        assert sorted(retried) == sorted(set(before) - set(attempted))
    finally:
        await adapter.disconnect()
        _close_runner(runner)


@pytest.mark.asyncio
async def test_polling_heal_drains_late_exact_db_outside_registered_snapshot(phase2_env, monkeypatch):
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    runner = _runner(phase2_env, adapter)
    late_home = phase2_env / "profiles" / "late"
    late_home.mkdir(parents=True)
    late_db = raw_holder(storage_handle(late_home))
    entered, release = asyncio.Event(), asyncio.Event()

    async def clear(_):
        entered.set()
        await release.wait()

    try:
        adapter.gateway_runner = runner
        runner._running = adapter._running = True
        adapter.send = AsyncMock(return_value=SendResult(success=True, message_id="recovered"))
        monkeypatch.setattr(delivery_ledger, "ledger_enabled", lambda: True)
        monkeypatch.setattr(runner.async_session_store, "clear_resume_pending", clear)
        source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", thread_id="42",
                               chat_type="dm", user_id="123")
        entry = runner.session_store.get_or_create_session(source)
        db = _receipt_holder(runner.session_store)
        assert runner._post_response_controller.register_db_path(db.db_path)
        assert late_db.db_path not in runner._registered_delivery_databases()
        _failed_receipt(db, "first", entry)
        _failed_receipt(late_db, "late", entry)

        generation, _ = adapter._begin_polling_generation()
        assert adapter._record_polling_progress(generation)
        await asyncio.wait_for(entered.wait(), timeout=5)
        adapter._schedule_send_path_recovery(db_path=late_db.db_path)
        next_generation, _ = adapter._begin_polling_generation()
        release.set()
        await asyncio.wait_for(adapter._send_path_recovery_task, timeout=5)
        assert _obligation_state(late_db, "late") == "failed"

        assert adapter._record_polling_progress(next_generation)
        await asyncio.wait_for(adapter._send_path_recovery_task, timeout=5)
        assert _obligation_state(late_db, "late") == "delivered"
        assert [call.kwargs["content"] for call in adapter.send.await_args_list].count(
            delivery_ledger.RECONNECTED_MARKER + "late") == 1
    finally:
        await adapter.disconnect()
        _close_runner(runner)
