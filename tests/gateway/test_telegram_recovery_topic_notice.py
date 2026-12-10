"""Durable Telegram recovery through the real adapter with a fake Bot API."""
import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from telegram.error import BadRequest, TimedOut

from gateway import delivery_ledger, delivery_recovery, delivery_recovery_consumer
from gateway.config import Platform, PlatformConfig
from gateway.session import SessionSource, build_session_key
from plugins.platforms.telegram.adapter import TelegramAdapter
from tests.gateway.test_post_response_delivery import (
    CaptureSlackAdapter, _close_runner, _deliver, _entry, _obligation_state, _receipt_holder, _runner, _seed_barrier,
    phase2_env as _phase2_fixture,
)
from tests.gateway.fixtures.storage_handles import close_storage_handles
from tests.waiting import async_wait_until


@pytest_asyncio.fixture
async def telegram_recovery(phase2_env):

    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token"))
    adapter._bot = SimpleNamespace(send_message=AsyncMock())
    runner = _runner(phase2_env, adapter)
    runner._running = adapter._running = True
    runner._gateway_loop = asyncio.get_running_loop()
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="123", chat_type="dm",
                           thread_id="42", user_id="123")
    entry = _entry(runner, source)
    token = runner.session_store.mark_turn_active(entry.session_key)
    db = _receipt_holder(runner.session_store)
    oid = delivery_ledger.compute_obligation_id(entry.session_key, "420", "saved final")
    db.create_final_delivery_and_barrier(
        obligation_id=oid, session_key=entry.session_key, session_lineage=entry.session_id,
        platform="telegram", chat_id=source.chat_id, thread_id=source.thread_id,
        content="saved final", adapter_profile="default", actions=[{"action_kind": "finalize_turn",
            "payload": {"session_key": entry.session_key, "session_id": entry.session_id,
                        "active_turn_token": token}}],
    )
    assert db.mark_final_delivery_attempting(oid)
    assert db.settle_final_delivery(oid, delivered=False, operational_error="send_path_degraded")
    try:
        yield runner, adapter, db, source, entry, oid
    finally:
        _close_runner(runner)


async def _operator_retry(runner, db, oid):
    delivery_recovery.request_retry(
        db.db_path, oid, fingerprint=delivery_recovery.inspect_obligation(db.db_path, oid)["fingerprint"],
        acknowledge_possible_duplicate=True, operator="test operator",
    )
    await delivery_recovery_consumer.consume_requests(runner, db.db_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("operator", [False, True], ids=["automatic", "operator"])
async def test_recovery_never_sends_to_root_on_topic_rejection(telegram_recovery, operator):
    runner, adapter, db, _, entry, oid = telegram_recovery

    async def send_message(**kwargs):
        if kwargs.get("message_thread_id") is not None:
            raise BadRequest("Message thread not found")
        return SimpleNamespace(message_id=501)  # a wrong-topic delivery would appear successful

    adapter._bot.send_message.side_effect = send_message
    if operator:
        db._execute_write(lambda conn: conn.execute(
            "UPDATE delivery_obligations SET state='abandoned' WHERE obligation_id=?", (oid,)))
        await _operator_retry(runner, db, oid)
    else:
        claims = delivery_ledger.sweep_failed_for_runtime("telegram", profile="default", db_path=db.db_path)
        assert claims
        await runner._redeliver_claimed_obligations(claims)

    assert [call.kwargs.get("message_thread_id") for call in adapter._bot.send_message.await_args_list] == [42]
    assert _obligation_state(db, oid) == ("abandoned" if operator else "failed")
    assert db.has_post_response_barrier(entry.session_key, entry.session_id)
    runner._run_agent.assert_not_awaited()


@pytest.mark.asyncio
async def test_uncertain_operator_retry_keeps_actionable_notice(telegram_recovery):
    runner, adapter, db, source, entry, oid = telegram_recovery
    db._execute_write(lambda conn: conn.execute(
        "UPDATE delivery_obligations SET state='abandoned' WHERE obligation_id=?", (oid,)))
    adapter._bot.send_message.side_effect = TimedOut()
    await _operator_retry(runner, db, oid)
    assert adapter._bot.send_message.await_count == 1
    assert _obligation_state(db, oid) == "abandoned"
    assert db.has_post_response_barrier(entry.session_key, entry.session_id)
    capture = CaptureSlackAdapter(platform=Platform.TELEGRAM)
    capture.set_message_handler(runner._handle_message)
    await _deliver(capture, source, message_id="421", text="blocked inbound")
    runner._run_agent.assert_not_awaited()
    [(_, notice, _, metadata)] = capture.sent
    assert metadata["thread_id"] == source.thread_id
    assert "recovery required" in notice.lower()
    assert "administrator" in notice.lower() and "resend" not in notice.lower()
    assert re.search(rf"\b{oid}\b", notice)
    for private in ("saved final", "blocked inbound", "test operator", entry.session_id, entry.session_key):
        assert private not in notice


@pytest.mark.asyncio
@pytest.mark.parametrize("superseded", [False, True], ids=["owned", "superseded"])
async def test_cancelled_automatic_send_requires_audited_recovery(telegram_recovery, superseded):
    runner, adapter, db, source, entry, oid = telegram_recovery
    entered = asyncio.Event()

    async def send_message(**kwargs):
        entered.set()
        await asyncio.Future()

    adapter._bot.send_message.side_effect = send_message
    claims = delivery_ledger.sweep_failed_for_runtime("telegram", profile="default", db_path=db.db_path)
    assert len(claims) == 1
    task = asyncio.create_task(runner._redeliver_claimed_obligations(claims))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        if superseded:
            db._execute_write(lambda conn: conn.execute(
                "UPDATE delivery_obligations SET attempts=attempts+1 WHERE obligation_id=?", (oid,)))
        before = delivery_recovery.inspect_obligation(db.db_path, oid)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    adapter._bot.send_message.assert_awaited_once()
    assert adapter._bot.send_message.await_args.kwargs["message_thread_id"] == 42
    after = delivery_recovery.inspect_obligation(db.db_path, oid)
    if superseded:
        assert after["fingerprint"] == before["fingerprint"]
        return

    assert after["state"] == "abandoned"
    assert after["attempts"] == before["attempts"]
    assert db.has_post_response_barrier(entry.session_key, entry.session_id)
    capture = CaptureSlackAdapter(platform=Platform.TELEGRAM)
    capture.set_message_handler(runner._handle_message)
    await _deliver(capture, source, message_id="421", text="blocked inbound")
    runner._run_agent.assert_not_awaited()
    [(_, notice, _, metadata)] = capture.sent
    assert metadata["thread_id"] == source.thread_id
    assert "recovery required" in notice.lower()
    assert "administrator" in notice.lower() and "resend" not in notice.lower()
    assert re.search(rf"\b{oid}\b", notice)

    adapter._bot.send_message.side_effect = None
    adapter._bot.send_message.return_value = SimpleNamespace(message_id=501)
    await _operator_retry(runner, db, oid)
    assert [call.kwargs.get("message_thread_id") for call in adapter._bot.send_message.await_args_list] == [42, 42]
    assert _obligation_state(db, oid) == "delivered"
    await async_wait_until(lambda: not db.has_post_response_barrier(entry.session_key, entry.session_id))


@pytest.mark.asyncio
async def test_confirmed_operator_recovery_reopens_same_topic(telegram_recovery):
    runner, adapter, db, source, entry, oid = telegram_recovery
    db._execute_write(lambda conn: conn.execute(
        "UPDATE delivery_obligations SET state='abandoned' WHERE obligation_id=?", (oid,)))
    adapter._bot.send_message.return_value = SimpleNamespace(message_id=501)
    await _operator_retry(runner, db, oid)
    adapter._bot.send_message.assert_awaited_once()
    assert adapter._bot.send_message.await_args.kwargs["message_thread_id"] == 42
    assert _obligation_state(db, oid) == "delivered"
    await async_wait_until(lambda: not db.has_post_response_barrier(entry.session_key, entry.session_id))
    assert _entry(runner, source).active_turn_token is None
    runner._run_agent.assert_not_awaited()
    await _deliver(adapter, source, message_id="422", text="new turn")
    runner._run_agent.assert_awaited_once()
    assert runner._run_agent.await_args.kwargs["session_key"] == build_session_key(source)
    assert adapter._bot.send_message.await_args.kwargs["message_thread_id"] == 42


@pytest.mark.asyncio
async def test_stranded_telegram_reply_requires_recovery_without_replaying(phase2_env):
    adapter = CaptureSlackAdapter(platform=Platform.TELEGRAM)
    runner = _runner(phase2_env, adapter)
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="-100123", chat_type="group",
                           thread_id="42", user_id="123")
    other = SessionSource(platform=Platform.TELEGRAM, chat_id="-100123", chat_type="group",
                          thread_id="43", user_id="123")
    try:
        entry = _entry(runner, source)
        token = runner.session_store.mark_turn_active(entry.session_key)
        assert token
        db = _receipt_holder(runner.session_store)
        oid = _seed_barrier(db, entry, actions=[{
            "action_kind": "finalize_turn",
            "payload": {"session_key": entry.session_key, "session_id": entry.session_id,
                        "active_turn_token": token},
        }])
        assert db.mark_final_delivery_attempting(oid)
        assert db.settle_final_delivery(oid, delivered=False, operational_error="send_path_degraded")
        # Seed the persisted outcome of an exhausted ledger sweep.
        db._execute_write(lambda conn: conn.execute(
            "UPDATE delivery_obligations SET state='abandoned' WHERE obligation_id=?", (oid,)
        ))
        assert _obligation_state(db, oid) == "abandoned"

        await _deliver(adapter, source, message_id="420", text="must wait")
        runner._run_agent.assert_not_awaited()
        [(chat_id, notice, _, metadata)] = adapter.sent
        assert (chat_id, metadata["thread_id"]) == (source.chat_id, "42")
        assert "recovery required" in notice.lower()
        assert "contact" in notice.lower() and "administrator" in notice.lower()
        assert "resend" not in notice.lower()
        assert _obligation_state(db, oid) == "abandoned"
        assert db.get_post_response_barrier_diagnostics(oid)[-1]["state"] == "pending"
        assert _entry(runner, source).active_turn_token == token

        await _deliver(adapter, other, message_id="430", text="may run")
        runner._run_agent.assert_awaited_once()
        assert runner._run_agent.await_args.kwargs["session_key"] == build_session_key(other)
        assert adapter.sent[-1][1] == "phase-2 final"
    finally:
        _close_runner(runner)
