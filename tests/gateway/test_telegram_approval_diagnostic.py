"""An owner-started Telegram approval diagnostic has no executable continuation."""
import asyncio
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from gateway.run import GatewayRunner
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from approval import gate, gateway_wait
from plugins.platforms.telegram import adapter as tg


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "4101")
    monkeypatch.setattr(gateway_wait._ctx, "_get_approval_timeout", lambda: 1)
    monkeypatch.setattr(tg, "InlineKeyboardButton", lambda text, callback_data: NS(text=text, callback_data=callback_data))
    monkeypatch.setattr(tg, "InlineKeyboardMarkup", lambda rows: NS(inline_keyboard=rows))
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="4101", user_id="4101", chat_type="dm",
                           thread_id="801", message_id="802", profile="default")
    raw = NS(chat_id=4101, message_thread_id=801, message_id=802, from_user=NS(id=4101, is_bot=False))
    event = MessageEvent(text="/approvals test-card", message_id="802", source=source, raw_message=raw)
    config = PlatformConfig(enabled=True, token="fixture", extra={"allow_admin_from": ["4101"]})
    adapter = tg.TelegramAdapter(config)
    adapter._bot = AsyncMock()
    adapter._bot.send_message.return_value = NS(chat_id=4101, message_thread_id=801, message_id=803,
        chat=NS(id=4101, type="private"), reply_to_message=NS(message_id=802), text="test", text_html="test")
    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: config})
    runner._session_key_for_source = lambda source: "original"
    runner._delivery_adapter_for = lambda source: adapter
    runner._is_user_authorized_for_source = lambda source: True
    mode = Mock()
    monkeypatch.setattr(gate, "approve_session", mode)
    monkeypatch.setattr(gate, "approve_permanent", mode)
    monkeypatch.setattr("hermes_cli.approval_mode.run_approval_mode_command", mode)
    return runner, event, adapter, mode


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["deny", "once", "timeout"])
async def test_inert_diagnostic(setup, monkeypatch, decision, caplog):
    runner, event, adapter, mode = setup
    monkeypatch.setattr(gateway_wait._ctx, "_get_approval_timeout", lambda: 0 if decision == "timeout" else 5)
    ready = asyncio.Event()
    loop = asyncio.get_running_loop()
    poll = gateway_wait._poll_event

    def on_wait(*args, **kwargs):
        loop.call_soon_threadsafe(ready.set)
        return poll(*args, **kwargs)

    monkeypatch.setattr(gateway_wait, "_poll_event", on_wait)
    with caplog.at_level(logging.INFO):
        assert await runner._handle_approvals_command(event) is None
        mode.assert_not_called()
        await asyncio.wait_for(ready.wait(), 8)
        payload = adapter._bot.send_message.await_args.kwargs
        assert payload["message_thread_id"] == 801 and payload["reply_to_message_id"] == 802
        assert "nothing" in payload["text"].lower()
        buttons = payload["reply_markup"].inline_keyboard[0]
        assert [b.callback_data.split(":")[1] for b in buttons] == ["once", "deny"]
        if decision != "timeout":
            assert not gate.has_blocking_approval("original")
            key, = adapter._approval_state.values()
            entry, = gate.list_gateway_approval_authority(key)
            assert entry["requester_id"] == "4101" and entry["request_id"]
            await runner._handle_approvals_command(event)
            query = AsyncMock(data=buttons[1 if decision == "deny" else 0].callback_data, message=None,
                              inline_message_id=None, from_user=NS(id=4101, first_name="Test"))
            await adapter._handle_callback_query(NS(callback_query=query), None)
            assert not gate.has_blocking_approval(key)
        await asyncio.wait_for(asyncio.gather(*runner._background_tasks), 3)
        await asyncio.sleep(0)
    adapter._bot.send_message.assert_awaited_once()
    adapter._bot.edit_message_text.assert_awaited_once()
    mode.assert_not_called()
    assert not adapter._approval_cards and not adapter._dm_prompt_index._messages
    assert "diagnostic finished" in caplog.text and "chat_id=4101" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("target,field,value", [
    ("source", "thread_id", None), ("source", "chat_id", "4102"), ("source", "chat_type", "group"),
    ("source", "is_bot", True), ("source", "delivered_via_upstream_relay", True),
    ("event", "internal", True), ("event", "edit_revision", "edited"),
    ("raw_message", "message_thread_id", 804), ("raw_message", "forward_origin", True),
    ("raw_message", "via_bot", True), ("raw_message", "message_id", 804),
    ("gate", "pending", True), ("config", "allow_admin_from", ["4102"]),
])
async def test_declines_without_changing_mode_or_sending_a_card(setup, monkeypatch, target, field, value):
    runner, event, adapter, mode = setup
    if target == "gate":
        monkeypatch.setitem(gate._gateway_queues, "original", [gateway_wait._ApprovalEntry({})])
    elif target == "config":
        runner.config.platforms[Platform.TELEGRAM].extra[field] = value
    else:
        setattr(event if target == "event" else getattr(event, target), field, value)
    await runner._handle_approvals_command(event)
    mode.assert_not_called()
    await asyncio.sleep(0)
    assert not getattr(runner, "_background_tasks", None)
    adapter._bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_withdraws_only_the_diagnostic(setup, monkeypatch, caplog):
    runner, event, adapter, mode = setup
    monkeypatch.setattr(gateway_wait._ctx, "_get_approval_timeout", lambda: 5)
    waiting = asyncio.Event()
    loop = asyncio.get_running_loop()
    poll = gateway_wait._poll_event

    def signal(*args, **kwargs):
        loop.call_soon_threadsafe(waiting.set)
        return poll(*args, **kwargs)

    monkeypatch.setattr(gateway_wait, "_poll_event", signal)
    with caplog.at_level(logging.INFO):
        await runner._handle_approvals_command(event)
        await asyncio.wait_for(waiting.wait(), 8)
        key, = adapter._approval_state.values()
        other = gateway_wait._ApprovalEntry({})
        monkeypatch.setitem(gate._gateway_queues, "original", [other])
        task, = runner._background_tasks
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert not gate.has_blocking_approval(key)
        assert gate.has_blocking_approval("original") and not other.event.is_set()
        assert "resolved=False denied=False" in caplog.text
    mode.assert_not_called()
