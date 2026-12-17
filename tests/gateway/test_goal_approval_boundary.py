"""Approval boundaries for a goal that waits on you (#389948).

An approval tap (``ea:`` inline button) and a vault one-time-code reply are the two ways the owner
"approves" from Telegram. Neither may start a turn or a blocker check by itself: the tap only settles
the approval the agent thread is waiting on (the turn, when it ends, is judged once), and a code never
becomes chat text — not even the author's late reply to an ended card. The waits-on-you pause is left
exactly as it was; only a real message is reply-checked.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import PlatformConfig
from hermes_cli.goals import manager as goals
from hermes_cli.goals.manager import GoalManager
from plugins.platforms.telegram.adapter import TelegramAdapter


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(str(home))
    goals._DB_CACHE.clear()
    goals._get_session_db()
    yield home
    try:
        reset_hermes_home_override(token)
    except Exception:
        pass
    goals._DB_CACHE.clear()


def _paused_on_user(sid: str) -> GoalManager:
    mgr = GoalManager(sid)
    mgr.set("deploy after approval")
    with patch("hermes_cli.goals.manager.judge_goal",
               return_value=("needs_user", "approve production deploy", False, None, False)):
        mgr.evaluate_after_turn("waiting for approval")
    assert mgr.awaiting_user()
    return mgr


def _make_adapter() -> TelegramAdapter:
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="test-token", extra={}))
    adapter._bot = AsyncMock()
    adapter._app = MagicMock()
    adapter._message_handler = AsyncMock()
    return adapter


def _approval_tap(adapter: TelegramAdapter, approval_id: int = 5) -> None:
    adapter._approval_state[approval_id] = "agent:main:telegram:group:12345:99"
    adapter._approval_request_ids[approval_id] = f"req-{approval_id}"
    query = AsyncMock()
    query.data = f"ea:once:{approval_id}"
    query.message = MagicMock()
    query.message.chat_id = 12345
    query.message.message_id = 777
    query.from_user = MagicMock()
    query.from_user.first_name = "Norbert"
    query.from_user.id = "12345"
    query.answer = AsyncMock()
    query.edit_message_text = AsyncMock()
    update = MagicMock()
    update.callback_query = query
    return update, MagicMock()


@pytest.mark.asyncio
async def test_an_approval_tap_settles_the_card_and_never_starts_a_turn_or_a_blocker_check(hermes_home):
    sid = "sess-approval-tap"
    before = _paused_on_user(sid).state.to_json()
    adapter = _make_adapter()
    update, context = _approval_tap(adapter)

    with (
        patch.dict(os.environ, {"TELEGRAM_ALLOWED_USERS": "*"}, clear=False),
        patch("approval.gate.resolve_gateway_approval_card", return_value=1) as resolve,
        patch("hermes_cli.goals.manager.judge_goal") as judge,
    ):
        await adapter._handle_callback_query(update, context)

    resolve.assert_called_once()
    judge.assert_not_called()
    adapter._message_handler.assert_not_awaited()  # no turn: the tap only answers the waiting agent thread
    assert 5 not in adapter._approval_state
    assert GoalManager(sid).state.to_json() == before  # the waits-on-you pause is untouched


@pytest.mark.asyncio
async def test_a_code_reply_to_an_ended_card_is_deleted_not_a_turn_and_not_a_check(hermes_home):
    """The author's late reply to a retired code card is still a code: it never becomes a turn, so a goal
    waiting on them is not re-checked by it — the owner must say so in a fresh message."""
    sid = "sess-vault-ended"
    before = _paused_on_user(sid).state.to_json()
    adapter = _make_adapter()
    adapter._retired_vault_code_cards()[("12345", "555")] = "12345"
    msg = MagicMock()
    msg.chat_id = 12345
    msg.message_id = 556
    msg.text = "482913"
    msg.from_user = MagicMock(id="12345")
    msg.reply_to_message = MagicMock(message_id=555)
    msg.chat = MagicMock(type="private")
    with (
        patch.object(adapter, "delete_message_confirmed", AsyncMock(return_value=True)) as delete,
        patch("hermes_cli.goals.manager.judge_goal") as judge,
    ):
        consumed = await adapter.consume_vault_code_reply(msg)

    assert consumed is True
    delete.assert_awaited_once()
    adapter._message_handler.assert_not_awaited()
    judge.assert_not_called()
    assert GoalManager(sid).state.to_json() == before


@pytest.mark.asyncio
async def test_an_ordinary_message_is_not_a_code_reply_and_reaches_the_reply_check(hermes_home):
    sid = "sess-vault-plain"
    _paused_on_user(sid)
    adapter = _make_adapter()
    adapter._retired_vault_code_cards()[("12345", "555")] = "12345"
    msg = MagicMock()
    msg.chat_id = 12345
    msg.message_id = 557
    msg.text = "Done — I entered the code; continue."
    msg.from_user = MagicMock(id="12345")
    msg.reply_to_message = None  # a fresh message, not a reply to the card
    msg.chat = MagicMock(type="private")
    with patch.object(adapter, "delete_message_confirmed", AsyncMock(return_value=True)) as delete:
        consumed = await adapter.consume_vault_code_reply(msg)
    assert consumed is False
    delete.assert_not_awaited()
