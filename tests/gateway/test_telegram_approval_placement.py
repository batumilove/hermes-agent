"""Exercise private-topic approval delivery with a fake Bot API and the real gateway wait."""
import asyncio
from concurrent.futures import Future
import logging
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.error import BadRequest

import gateway.run  # load the gateway before the test-home guard
from approval import gate, gateway_wait
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import _thread_metadata_for_source
from gateway.run_turn_runner import TurnRunner
from plugins.platforms.telegram import adapter as tg

CHAT, TOPIC, ANCHOR, CARD = 543219, 782, 819, 820
SESSION = f"agent:main:telegram:dm:{CHAT}:{TOPIC}"
SOURCE = NS(platform=Platform.TELEGRAM, chat_id=str(CHAT), chat_type="dm", thread_id=str(TOPIC),
            message_id=str(ANCHOR), profile="default")
META = _thread_metadata_for_source(SOURCE)
DATA = {"command": "inert-canary", "description": "fixture-only", "request_id": "fixture-id"}


def message(**changes):
    return NS(**dict(dict(chat_id=CHAT, message_id=CARD, message_thread_id=TOPIC,
                          reply_to_message=NS(message_id=ANCHOR), chat=NS(type="private", id=CHAT),
                          text="fixture", text_html="fixture"), **changes))


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", str(CHAT))
    monkeypatch.setattr(tg, "InlineKeyboardButton", lambda text, callback_data: NS(text=text, callback_data=callback_data))
    monkeypatch.setattr(tg, "InlineKeyboardMarkup", lambda rows: NS(inline_keyboard=rows))
    a = tg.TelegramAdapter(PlatformConfig(enabled=True, token="fixture", extra={}))
    a._bot = AsyncMock()
    a._bot.send_message.return_value = message()
    a._prune_stale_dm_topic_binding = Mock()
    return a


async def send(a, metadata=META, **kwargs):
    return await a.send_exec_approval(str(CHAT), session_key=SESSION, metadata=metadata, **DATA, **kwargs)


def runner(a):
    turn = object.__new__(TurnRunner)
    turn._ctx = NS(_status_adapter=a, _status_chat_id=str(CHAT), _status_thread_metadata=META,
                   source=SOURCE, session_key=SESSION)
    turn._close_native_stream_boundary = lambda why: None

    def schedule(coro, label):
        future = Future()
        future.set_result(asyncio.run(coro))
        return future

    turn._schedule = schedule
    return turn


def wait(a, monkeypatch):
    monkeypatch.setattr(gateway_wait, "_poll_event", lambda *args, **kwargs: "timeout")
    return gateway_wait._await_gateway_decision(SESSION, runner(a)._approval_notify_sync, DATA)


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [False, True])
async def test_receipt_and_anchored_retry(adapter, caplog, stale):
    if stale:
        adapter._bot.send_message.side_effect = [BadRequest("Message thread not found"), message()]
    with caplog.at_level(logging.INFO):
        result = await send(adapter, allow_permanent=False, allow_session=False, audience="Only the requester")
    calls = [c.kwargs for c in adapter._bot.send_message.await_args_list]
    assert [c.get("message_thread_id") for c in calls] == ([TOPIC, None] if stale else [TOPIC])
    assert all("Only the requester" in c["text"] for c in calls)
    assert all(c["reply_to_message_id"] == ANCHOR and not c.get("direct_messages_topic_id") for c in calls)
    assert all(c.get("allow_sending_without_reply") is False for c in calls)
    assert [b.callback_data.split(":")[1] for row in calls[-1]["reply_markup"].inline_keyboard
            for b in row] == ["once", "deny"]
    adapter._prune_stale_dm_topic_binding.assert_not_called()
    assert result.success and result.raw_response["placement"] == "matched"
    assert f"requested_thread={TOPIC}" in caplog.text and f"returned_thread={TOPIC}" in caplog.text
    assert f"returned_anchor={ANCHOR}" in caplog.text and f"anchor_only={stale}" in caplog.text
    assert DATA["command"] not in caplog.text and str(CHAT) not in caplog.text


@pytest.mark.parametrize("changes,state", [
    ({"is_topic_message": False}, "mismatch"), ({"message_thread_id": TOPIC + 1}, "mismatch"), ({"chat_id": CHAT + 1}, "mismatch"),
    ({"reply_to_message": NS(message_id=ANCHOR + 1)}, "mismatch"),
    ({"message_thread_id": None}, "unknown"), ({"chat_id": None}, "unknown"),
    ({"message_id": None}, "unknown"), ({"reply_markup": NS(inline_keyboard=[])}, "mismatch"),
])
def test_unverified_card_cannot_arm_or_fall_back(adapter, monkeypatch, caplog, changes, state):
    adapter._bot.send_message.return_value = message(**changes)
    adapter.send = AsyncMock()
    with caplog.at_level(logging.INFO):
        result = wait(adapter, monkeypatch)
    assert result.get("notify_failed") and not gate.has_blocking_approval(SESSION)
    assert not adapter._approval_state and not adapter._approval_request_ids
    assert not adapter._dm_prompt_index._messages
    adapter.send.assert_not_awaited()
    calls = [call.kwargs for call in adapter._bot.send_message.await_args_list]
    assert sum(bool(c.get("reply_markup")) for c in calls) == 1
    assert f"placement={state}" in caplog.text and "card delivered" not in caplog.text
    if changes.get("chat_id", CHAT) == CHAT and changes.get("message_id", CARD):
        edit = adapter._bot.edit_message_text.await_args.kwargs
        assert edit["message_id"] == CARD and edit.get("reply_markup") is None
        assert "topic" in edit["text"].lower() and DATA["command"] not in edit["text"]
        misplaced = changes.get("message_thread_id") == TOPIC + 1 or changes.get("is_topic_message") is False
        assert len(calls) == (2 if misplaced else 1)
        if misplaced:
            assert calls[-1]["message_thread_id"] == TOPIC and not calls[-1].get("reply_markup")
            assert DATA["command"] not in calls[-1]["text"]
    else:
        adapter._bot.edit_message_text.assert_not_awaited()
        assert len(calls) == 2 and calls[-1]["message_thread_id"] == TOPIC
        assert DATA["command"] not in calls[-1]["text"] and "topic" in calls[-1]["text"].lower()


@pytest.mark.parametrize("returned,state", [(TOPIC, "matched"), (TOPIC + 1, "mismatch"), (None, "unknown")])
def test_misplaced_card_edit_timeout_still_notifies_requested_topic_once(adapter, monkeypatch, caplog, returned, state):
    adapter._bot.send_message.side_effect = [
        message(message_thread_id=TOPIC + 1), message(message_id=CARD + 1, message_thread_id=returned)]
    adapter._bot.edit_message_text.side_effect = TimeoutError("edit-canary")
    with caplog.at_level(logging.INFO):
        result = wait(adapter, monkeypatch)
    assert result.get("notify_failed") and not adapter._approval_cards
    adapter._bot.edit_message_text.assert_awaited_once()
    card, notice = (call.kwargs for call in adapter._bot.send_message.await_args_list)
    assert card["reply_markup"] and not notice.get("reply_markup")
    assert notice["message_thread_id"] == TOPIC and notice["chat_id"] == CHAT
    assert DATA["command"] not in notice["text"] and "edit-canary" not in caplog.text
    assert f"notice_placement={state}" in caplog.text


@pytest.mark.parametrize("off,anchor", [(True, ANCHOR), (False, None), (False, ANCHOR)])
def test_rejection_never_drops_last_route_or_reposts_text(adapter, monkeypatch, off, anchor):
    adapter._reply_to_mode = "off" if off else "first"
    monkeypatch.setitem(META, "telegram_reply_to_message_id", anchor)
    adapter._bot.send_message.side_effect = BadRequest("Message thread not found")
    adapter.send = AsyncMock()
    decision = wait(adapter, monkeypatch)
    calls = [c.kwargs for c in adapter._bot.send_message.await_args_list if c.kwargs.get("reply_markup")]
    assert len(calls) == (2 if anchor and not off else 1)
    assert all(c.get("message_thread_id") == TOPIC or c.get("reply_to_message_id") == ANCHOR for c in calls)
    assert decision.get("notify_failed") and not adapter._approval_state
    adapter.send.assert_not_awaited()
    adapter._prune_stale_dm_topic_binding.assert_not_called()


@pytest.mark.parametrize("editable", [True, False])
def test_timeout_disarms_card_and_index_even_if_edit_fails(adapter, monkeypatch, editable):
    # The fake poll returns "timeout" immediately; keep the configured window at zero so this
    # exercises a timeout that elapsed rather than the early-expiry (MCP form) wording branch.
    monkeypatch.setattr("approval.context._get_approval_timeout", lambda: 0)
    if not editable:
        adapter._bot.edit_message_text.side_effect = BadRequest("Message to edit not found")
    decision = wait(adapter, monkeypatch)
    assert decision["choice"] is None and not decision["resolved"]
    assert not adapter._approval_state and not adapter._approval_request_ids and not adapter._dm_prompt_index._messages
    edit = adapter._bot.edit_message_text.await_args.kwargs
    assert edit["message_id"] == CARD and edit.get("reply_markup") is None
    assert "NOT run" in edit["text"]
    calls = adapter._bot.send_message.await_args_list
    assert len(calls) == (1 if editable else 2)
    if not editable:
        assert calls[-1].kwargs["message_thread_id"] == TOPIC
        assert not calls[-1].kwargs.get("reply_markup") and DATA["command"] not in calls[-1].kwargs["text"]


@pytest.mark.asyncio
async def test_callback_bound_to_sent_topic_card_and_request(adapter, monkeypatch, caplog):
    other = gateway_wait._ApprovalEntry(dict(DATA, request_id="other"))
    pending = gateway_wait._ApprovalEntry(DATA)
    pending.authority = {"requester_id": str(CHAT), "approvers": [], "chat_type": "dm"}
    monkeypatch.setitem(gate._gateway_queues, SESSION, [other, pending])
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", f"{CHAT},{CHAT + 1}")
    await send(adapter, allow_session=False)
    data = adapter._bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data

    async def tap(msg, user=CHAT, payload=data):
        query = AsyncMock(data=payload, message=msg, inline_message_id=None, from_user=NS(id=user, first_name="Test"))
        await adapter._handle_callback_query(NS(callback_query=query), None)
        query.answer.assert_awaited()

    with caplog.at_level(logging.INFO):
        await tap(None, CHAT + 1)
        await tap(message(), CHAT + 1)
        await tap(message(), payload=data.replace(":once:", ":always:"))
        await tap(message(message_id=CARD + 1))
        await tap(message(message_thread_id=TOPIC + 1))
        assert not pending.event.is_set() and not other.event.is_set()
        await tap(None)
        await tap(None)
    assert pending.event.is_set() and pending.result == "once"
    assert not other.event.is_set() and gate.list_gateway_approvals(SESSION) == [other.data]
    assert "request_id=fixture-id" in caplog.text and str(CHAT) not in caplog.text


@pytest.mark.asyncio
async def test_off_preserves_thread_and_clarify_retains_its_own_anchor_policy(adapter):
    adapter._reply_to_mode = "off"
    adapter._bot.send_message.return_value = message(reply_to_message=None)
    result = await send(adapter)
    assert result.success
    await adapter.send_clarify(str(CHAT), "Pick", ["A", "B"], "clarify", SESSION, metadata=META)
    calls = [c.kwargs for c in adapter._bot.send_message.await_args_list]
    assert [c["reply_to_message_id"] for c in calls] == [None, ANCHOR]
    assert all(c["message_thread_id"] == TOPIC and c["reply_markup"] for c in calls)


def test_lost_ack_keeps_bounded_wait_without_duplicate_prompt(adapter, monkeypatch, caplog):
    adapter._bot.send_message.side_effect = TimeoutError("fixture-only")
    adapter.send = AsyncMock()
    decision = wait(adapter, monkeypatch)
    assert decision["choice"] is None and not decision["resolved"] and not decision.get("notify_failed")
    assert adapter._bot.send_message.await_count == 1
    adapter.send.assert_not_awaited()
    assert "fixture-only" not in caplog.text


@pytest.mark.parametrize("already_expired", [False, True])
def test_late_ack_retires_the_one_card_on_timeout(adapter, monkeypatch, already_expired):
    turn = runner(adapter)
    schedule = turn._schedule
    pending = Future()
    original = pending.result
    pending.result = lambda timeout=None: original(timeout=0)
    sends = []

    def delay(coro, label):
        if not sends:
            sends.append(coro)
            return pending
        return schedule(coro, label)

    def expire(*args, **kwargs):
        if not already_expired:
            pending.set_result(asyncio.run(sends[0]))
        return "timeout"

    turn._schedule = delay
    monkeypatch.setattr(gateway_wait, "_poll_event", expire)
    decision = gateway_wait._await_gateway_decision(SESSION, turn._approval_notify_sync, DATA)
    if already_expired:
        pending.set_result(asyncio.run(sends[0]))
    assert not decision["resolved"] and not adapter._approval_state
    adapter._bot.send_message.assert_awaited_once()
    assert adapter._bot.edit_message_text.await_args.kwargs["message_id"] == CARD


@pytest.mark.asyncio
async def test_long_preview_detail_cannot_escape_to_root_or_enable_unseen_choices(adapter):
    async def send_message(**kwargs):
        if kwargs.get("message_thread_id") and not kwargs.get("reply_markup"):
            raise BadRequest("Message thread not found")
        return message(reply_to_message=None)

    adapter._reply_to_mode = "off"
    adapter._bot.send_message.side_effect = send_message
    await adapter.send_exec_approval(str(CHAT), "x" * 5000, SESSION, metadata=META, request_id="long")
    calls = [c.kwargs for c in adapter._bot.send_message.await_args_list]
    assert all(c.get("message_thread_id") == TOPIC and not c.get("direct_messages_topic_id") for c in calls)
    buttons = calls[-1]["reply_markup"].inline_keyboard
    assert [b.callback_data.split(":")[1] for row in buttons for b in row] == ["deny"]


@pytest.mark.asyncio
async def test_forum_approval_keeps_existing_control_routing(adapter):
    adapter._bot.send_message.side_effect = [BadRequest("Message thread not found"), message(chat_id=-991)]
    result = await adapter.send_exec_approval(
        "-991", "inert", "group", metadata={"thread_id": str(TOPIC)}, audience="Only administrators")
    assert all("Only administrators" in c.kwargs["text"] for c in adapter._bot.send_message.await_args_list)
    assert result.success
    assert [c.kwargs.get("message_thread_id") for c in adapter._bot.send_message.await_args_list] == [TOPIC, None]


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["toast", "edit"])
async def test_deny_stays_final_when_telegram_loses_callback_feedback(adapter, monkeypatch, caplog, lost):
    """Once the gate settles, neither feedback request owns the card or the typing pause."""
    from telegram.error import TimedOut

    pending = gateway_wait._ApprovalEntry(DATA)
    pending.authority = {"requester_id": str(CHAT), "approvers": [], "chat_type": "dm"}
    monkeypatch.setitem(gate._gateway_queues, SESSION, [pending])
    adapter.pause_typing_for_chat(str(CHAT))
    await send(adapter, allow_session=False)
    keyboard = adapter._bot.send_message.await_args.kwargs["reply_markup"]
    data = next(b.callback_data for row in keyboard.inline_keyboard for b in row if b.callback_data.startswith("ea:deny:"))
    query = AsyncMock(data=data, message=None, inline_message_id=None, from_user=NS(id=CHAT, first_name="Test"))
    failed = query.answer if lost == "toast" else adapter._bot.edit_message_text
    failed.side_effect = TimedOut("feedback-canary")
    with caplog.at_level(logging.DEBUG):
        await adapter._handle_callback_query(NS(callback_query=query), None)

    assert pending.event.is_set() and pending.result == "deny"
    assert not gate.has_blocking_approval(SESSION)
    assert str(CHAT) not in adapter._typing_paused
    assert not adapter._approval_cards and not adapter._dm_prompt_index._messages
    query.answer.assert_awaited_once()
    adapter._bot.send_message.assert_awaited_once()
    adapter._bot.edit_message_text.assert_awaited_once()
    assert adapter._bot.edit_message_text.await_args.kwargs["message_id"] == CARD
    assert "feedback-canary" not in caplog.text
