import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.quarantine.owner import OwnerInbox
from gateway.quarantine_inbox import QuarantineInbox

SENDER = "15550000001@s.whatsapp.net"


@pytest.mark.asyncio
async def test_review_and_confirm(tmp_path):
    inbox = QuarantineInbox(tmp_path)
    args = dict(platform="whatsapp", sender_id=SENDER, text="/stop bogus")
    first = inbox.record(**args)
    assert first["notify"]
    assert not inbox.record(**args)["notify"]
    send = AsyncMock(return_value=SimpleNamespace(success=True))
    owner = OwnerInbox(inbox, "42", send)
    assert not await owner.command("41", "read 1")
    assert "/stop bogus" in await owner.command("42", "read 1")
    await owner.command("42", "label 1 Friend")
    assert "Friend" in await owner.command("42", "search bogus")
    preview = await owner.command("42", "reply 1 Hello")
    send.assert_not_awaited()
    confirm = preview.split("/wainbox ")[-1]
    await asyncio.gather(*(owner.command("42", confirm) for _ in range(2)))
    send.assert_awaited_once_with(SENDER, "Hello")
    await owner.command("42", "archive 1")
    assert "#1 " not in await owner.command("42", "list")
    assert "#1 " in await owner.command("42", "archived")
    await owner.command("42", "dismiss 2")
    assert inbox.get(2) is None


@pytest.mark.asyncio
async def test_block_and_expiry(tmp_path, monkeypatch):
    inbox = QuarantineInbox(tmp_path)
    args = dict(platform="whatsapp", sender_id=SENDER, text="hello")
    inbox.record(**args)
    send = AsyncMock()
    owner = OwnerInbox(inbox, "42", send)
    preview = await owner.command("42", "reply 1 Hello")
    await owner.command("42", "block 1")
    assert inbox.record(**args)["suppressed"]
    await owner.command("42", "unblock 1")
    await owner.command("42", preview.split("/wainbox ")[-1])
    preview = await owner.command("42", "reply 1 Hello")
    monkeypatch.setattr("gateway.quarantine.owner.now", lambda: 10**11)
    await owner.command("42", preview.split("/wainbox ")[-1])
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_contact_survives_purge_and_can_be_forgotten(tmp_path):
    inbox = QuarantineInbox(tmp_path)
    args = dict(platform="whatsapp", sender_id=SENDER)
    first = inbox.record(**args)
    owner = OwnerInbox(inbox, "42", AsyncMock())
    await owner.command("42", "block 1")
    inbox.purge()
    assert inbox.record(**args)["suppressed"]
    assert first["tag"] in await owner.command("42", "contacts")
    await owner.command("42", "forget " + first["tag"])
    assert not inbox.record(**args)["suppressed"]


@pytest.mark.asyncio
async def test_primary_only_and_durable_alert(tmp_path, monkeypatch):
    from gateway.config import Platform
    from gateway.quarantine.routing import OwnerRoute, sender_limit

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    inbox = QuarantineInbox(tmp_path)
    inbox.record(platform="whatsapp", sender_id=SENDER, text="private")
    wa = SimpleNamespace(config=SimpleNamespace(extra={
        "unauthorized_dm_inbox": True, "inbox_telegram_owner": "42", "inbox_sender_limit": 3}))
    assert sender_limit(wa) == 3
    tg = SimpleNamespace(_is_sender_authorized=lambda *a: None, send_inbox_notice=AsyncMock())
    runner = SimpleNamespace(adapters={Platform.TELEGRAM: tg, Platform.WHATSAPP: wa},
                             config=SimpleNamespace(get_home_channel=lambda p: SimpleNamespace(chat_id="42")),
                             _canonicalize=lambda *a, **kw: SimpleNamespace(runtime_home=tmp_path))
    route = OwnerRoute(runner, tg)
    assert not await route.command("42", "list")
    tg._is_sender_authorized = lambda *a: True
    assert not await route.command("43", "list")
    runner._canonicalize = lambda *a, **kw: SimpleNamespace(runtime_home=tmp_path / "other")
    assert not await route.command("42", "list")
    runner._canonicalize = lambda *a, **kw: SimpleNamespace(runtime_home=tmp_path)
    tg.send_inbox_notice.side_effect = OSError()
    await route.notice(wa)
    assert "#1" in await route.command("42", "pending")
    tg.send_inbox_notice.side_effect = None
    route.next_notice = 0
    await route.notice(wa)
    assert "private" not in str(tg.send_inbox_notice.call_args)
    assert await route.command("42", "pending") == "Empty."
    runner.adapters.pop(Platform.TELEGRAM)
    assert not await route.command("42", "read 1")


@pytest.mark.asyncio
async def test_reply_bridge_only_in_bot_mode(monkeypatch):
    from plugins.platforms.whatsapp.adapter import WhatsAppAdapter

    adapter = object.__new__(WhatsAppAdapter)
    adapter._bridge_unavailable = AsyncMock(return_value=None)
    adapter._post_bridge_message = AsyncMock(return_value=SimpleNamespace(success=True))
    monkeypatch.setenv("WHATSAPP_MODE", "self-chat")
    assert not (await adapter.send_inbox_reply(SENDER, "Hi")).success
    adapter._post_bridge_message.assert_not_awaited()
    monkeypatch.setenv("WHATSAPP_MODE", "bot")
    assert (await adapter.send_inbox_reply(SENDER, "**literal**")).success
    adapter._post_bridge_message.assert_awaited_once_with(
        "send", {"chatId": SENDER, "message": "**literal**"}, timeout=30)
