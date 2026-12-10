"""Polling recovery retries exact live-owned Telegram receipts, not agent turns."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import delivery_ledger
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.post_response_delivery import FinalDeliveryState
from gateway.session import SessionSource
from hermes_state import SessionDB
from plugins.platforms.telegram.adapter import TelegramAdapter
from tests.gateway.test_post_response_delivery import _close_runner, _obligation_state, _runner, phase2_env
from tests.waiting import async_wait_until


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
        db = runner.session_store._db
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
        db = runner.session_store._db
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
    late_db = SessionDB(phase2_env / "late.db")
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
        db = runner.session_store._db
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
        late_db.close()
        _close_runner(runner)
