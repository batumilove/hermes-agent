"""Telegram protected-file approval visibility, timeout outcome, and final rendered output.

Covers HERMES-EVIDENCE-387509-R1:
- Pending protected-file approvals (`gateway/AGENTS.md`, `tests/AGENTS.md`) are
  visible in the originating Telegram topic before expiry with action, target,
  explicit deadline, and one-operation buttons only (no silent consent).
- On timeout, the card in the originating topic is retired with an explicit
  timeout outcome naming action, target, and that the write was NOT applied.
- Final rendered Telegram output deduplicates identical warnings around a valid
  failed-file warning while preserving distinct warnings and future turns.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

import gateway.run  # load gateway before test-home guard
from approval import gate, gateway_wait
from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import _thread_metadata_for_source
from gateway.run_turn_runner import TurnRunner
from plugins.platforms.telegram import adapter as tg
from tools.builtin.files import guards as file_guards


CHAT, TOPIC, ANCHOR, CARD = 543219, 782, 819, 820
SESSION = f"agent:main:telegram:dm:{CHAT}:{TOPIC}"
SOURCE = NS(
    platform=Platform.TELEGRAM,
    chat_id=str(CHAT),
    chat_type="dm",
    thread_id=str(TOPIC),
    message_id=str(ANCHOR),
    profile="default",
)
META = _thread_metadata_for_source(SOURCE)


def _tg_message(**changes):
    return NS(
        **dict(
            dict(
                chat_id=CHAT,
                message_id=CARD,
                message_thread_id=TOPIC,
                reply_to_message=NS(message_id=ANCHOR),
                chat=NS(type="private", id=CHAT),
                text="fixture",
                text_html="fixture",
            ),
            **changes,
        )
    )


@pytest.fixture
def tg_adapter(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", str(CHAT))
    monkeypatch.setattr(
        tg,
        "InlineKeyboardButton",
        lambda text, callback_data: NS(text=text, callback_data=callback_data),
    )
    monkeypatch.setattr(
        tg, "InlineKeyboardMarkup", lambda rows: NS(inline_keyboard=rows)
    )
    a = tg.TelegramAdapter(PlatformConfig(enabled=True, token="fixture", extra={}))
    a._bot = AsyncMock()
    a._bot.send_message.return_value = _tg_message()
    a._prune_stale_dm_topic_binding = Mock()
    return a


def _runner(adapter):
    turn = object.__new__(TurnRunner)
    turn._ctx = NS(
        _status_adapter=adapter,
        _status_chat_id=str(CHAT),
        _status_thread_metadata=META,
        source=SOURCE,
        session_key=SESSION,
    )
    turn._close_native_stream_boundary = lambda why: None
    turn._approval_owner = None

    def schedule(coro, label):
        fut = Future()
        fut.set_result(asyncio.run(coro))
        return fut

    turn._schedule = schedule
    return turn


def test_protected_file_approval_visible_in_originating_topic_and_explicit_timeout(
    tg_adapter, monkeypatch
):
    """Protected-file approval shows action, target, deadline in originating topic and explicit timeout."""
    turn = _runner(tg_adapter)
    monkeypatch.setattr("approval.context.get_current_session_key", lambda: SESSION)
    monkeypatch.setattr("approval.gate._gateway_notify_cb", lambda _sk: turn._approval_notify_sync)
    monkeypatch.setattr(gateway_wait, "_poll_event", lambda *args, **kwargs: "timeout")

    blocked_msg = file_guards._request_protected_instruction_approval(
        ["gateway/AGENTS.md", "tests/AGENTS.md"], task_id="default"
    )

    # 1. Permission check preserved: no silent consent; explicit timeout refusal returned.
    assert blocked_msg is not None
    assert "BLOCKED" in blocked_msg
    assert "timed out" in blocked_msg.lower()
    assert "Silence is not consent" in blocked_msg

    # 2. Before expiry, the approval card was sent to the originating Telegram topic.
    assert tg_adapter._bot.send_message.await_count == 1
    sent = tg_adapter._bot.send_message.await_args.kwargs
    assert sent["chat_id"] == CHAT
    assert sent["message_thread_id"] == TOPIC
    assert sent["reply_to_message_id"] == ANCHOR
    card_text = sent["text"]
    assert "gateway/AGENTS.md" in card_text
    assert "tests/AGENTS.md" in card_text
    assert "protected" in card_text.lower()
    assert "UTC" in card_text  # explicit deadline timestamp in addition to window
    # One-operation only: never offers session or permanent grant.
    choices = [
        btn.callback_data.split(":")[1]
        for row in sent["reply_markup"].inline_keyboard
        for btn in row
    ]
    assert choices == ["once", "deny"]

    # 3. On timeout, the card in the originating topic is retired with explicit action, target & outcome.
    assert tg_adapter._bot.edit_message_text.await_count == 1
    edited = tg_adapter._bot.edit_message_text.await_args.kwargs
    assert edited["chat_id"] == CHAT
    assert edited["message_id"] == CARD
    assert edited.get("reply_markup") is None
    timeout_text = edited["text"]
    assert "gateway/AGENTS.md" in timeout_text
    assert "tests/AGENTS.md" in timeout_text
    assert "timed out" in timeout_text.lower()
    assert "not" in timeout_text.lower()


@pytest.mark.asyncio
async def test_telegram_rendered_output_deduplicates_warnings_around_failed_file_footer(
    tg_adapter,
):
    """Final rendered Telegram message keeps failed-file warning and deduplicates identical regulator warnings."""
    w_reg = (
        "⚠️ Side-effect evidence regulator: this response claims external or "
        "state-changing action(s) without current-turn evidence for: github. "
        "Require a tool result handle/status/readback before treating the claim as complete."
    )
    w_file = (
        "⚠️ Note: 2 file edits failed during this turn:\n"
        "- `gateway/AGENTS.md` (patch): approval timed out\n"
        "- `tests/AGENTS.md` (patch): approval timed out"
    )
    raw_response = f"PR #584 status checked.\n\n{w_reg}\n\n{w_file}\n\n{w_reg}"

    result = await tg_adapter.send(str(CHAT), raw_response, metadata=META)
    assert result.success
    sent_text = tg_adapter._bot.send_message.await_args.kwargs["text"]
    # MarkdownV2 escapes punctuation, so check the core phrases in rendered output.
    assert sent_text.count("Side\\-effect evidence regulator") == 1 or sent_text.count("Side-effect evidence regulator") == 1
    assert "gateway/AGENTS" in sent_text
    assert "tests/AGENTS" in sent_text


@pytest.mark.asyncio
async def test_telegram_mixed_success_and_timeout_e2e_with_negative_control(
    tg_adapter, monkeypatch
):
    """Mixed verified gh pr view + protected-file timeout renders cleanly; over-claim warns once."""
    import json
    from agent.side_effect_evidence import extract_side_effect_receipts
    from agent.turn_finalizer import finalize_turn
    from tests.agent.test_turn_finalizer_final_response_persistence import FakeAgent

    cmd = "gh pr view 584 --repo batumilove/hermes-agent --json number,state,url,headRefOid,statusCheckRollup"
    pr_payload = {
        "output": json.dumps({
            "number": 584,
            "state": "OPEN",
            "url": "https://github.com/batumilove/hermes-agent/pull/584",
            "headRefOid": "0c7459cc06e39bb37739e3d39288d7e9b43149f9",
            "statusCheckRollup": [{"name": "Review", "conclusion": "SUCCESS", "title": "review rate limited"}],
        }),
        "exit_code": 0,
        "error": None,
    }
    receipts = extract_side_effect_receipts(
        "terminal", {"command": cmd}, pr_payload, succeeded=True, turn_id="turn-mix"
    )
    messages = [
        {"role": "user", "content": "check PR and edit files"},
        {
            "role": "tool",
            "name": "terminal",
            "content": json.dumps(pr_payload),
            "_side_effect_evidence_succeeded": True,
            "_side_effect_evidence_receipts": [r.to_dict() for r in receipts],
        },
    ]

    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", lambda *_a, **_kw: [])

    def _make_mixed_agent():
        agent = FakeAgent()
        agent._turn_failed_file_mutations = {
            "gateway/AGENTS.md": {
                "tool": "patch",
                "error_preview": "BLOCKED: approval prompt timed out without a user response.",
            }
        }
        agent._file_mutation_verifier_enabled = lambda: True
        agent._file_mutations_still_failed = lambda failed: failed
        agent._format_file_mutation_failure_footer = (
            lambda failed: "⚠️ Note: 1 file edit failed during this turn:\n- `gateway/AGENTS.md` (patch): approval timed out"
        )
        return agent

    # 1. Accurate readback + protected-file timeout: NO false-positive regulator warning, valid failed-file warning kept.
    accurate = (
        "Verified PR #584 in batumilove/hermes-agent is OPEN at head "
        "0c7459cc06e39bb37739e3d39288d7e9b43149f9. Review check is rate limited (not independent review)."
    )
    ok_res = finalize_turn(
        _make_mixed_agent(),
        final_response=accurate,
        api_call_count=1,
        interrupted=False,
        failed=False,
        messages=messages,
        conversation_history=[],
        effective_task_id="task",
        turn_id="turn-mix",
        user_message="check PR",
        original_user_message="check PR",
        _should_review_memory=False,
        _turn_exit_reason="text_response(final)",
    )
    send_ok = await tg_adapter.send(str(CHAT), ok_res["final_response"], metadata=META)
    assert send_ok.success
    rendered_ok = tg_adapter._bot.send_message.await_args.kwargs["text"]
    assert "Side\\-effect evidence regulator" not in rendered_ok
    assert "Side-effect evidence regulator" not in rendered_ok
    assert "gateway/AGENTS" in rendered_ok

    # 2. Negative control: over-claiming new creation + independent review passed MUST warn once alongside failed-file warning.
    overclaim = (
        "I created PR #584 in batumilove/hermes-agent and independent review passed."
    )
    bad_res = finalize_turn(
        _make_mixed_agent(),
        final_response=overclaim,
        api_call_count=1,
        interrupted=False,
        failed=False,
        messages=messages,
        conversation_history=[],
        effective_task_id="task",
        turn_id="turn-mix",
        user_message="check PR",
        original_user_message="check PR",
        _should_review_memory=False,
        _turn_exit_reason="text_response(final)",
    )
    send_bad = await tg_adapter.send(str(CHAT), bad_res["final_response"], metadata=META)
    assert send_bad.success
    rendered_bad = tg_adapter._bot.send_message.await_args.kwargs["text"]
    assert rendered_bad.count("Side\\-effect evidence regulator") == 1 or rendered_bad.count("Side-effect evidence regulator") == 1
    assert "github" in rendered_bad
    assert "independent" in rendered_bad
    assert "gateway/AGENTS" in rendered_bad
