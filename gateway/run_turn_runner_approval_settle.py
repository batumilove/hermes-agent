"""Tell the chat when an exec-approval prompt times out (messaging platforms).

``approval.gateway_wait._await_gateway_decision`` calls ``entry.settle(reason)`` once the
wait ends. Only the TUI registered such a hook, so on Telegram / Slack / WhatsApp a card whose
timer ran out kept live buttons and the user never learned the command did NOT run. The turn
runner registers the hook here right after the prompt was delivered.

Best-effort by design: a failed notice is logged at debug — the approval already resolved as
"no", and nothing here may block the agent thread.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Optional

from agent.i18n import t
from gateway.platforms.base import fit_prefix
from gateway.platforms.base_exec_approval import (
    approval_timeout_seconds, ea_default_reason_text, ea_reason_label_text,
    format_approval_timed_out_notice, format_approval_window)

logger = logging.getLogger(__name__)


def watch_late_card(runner, approval_data, future):
    """The send and the wait can complete in either order. Never re-send an ambiguous card."""
    from approval.gate import withdraw_gateway_approval

    ctx = runner._ctx
    request_id = approval_data.get("request_id")
    if not getattr(type(ctx._status_adapter), "retire_exec_approval", None) or not request_id or not ctx.session_key:
        return

    def received(done):
        if done.cancelled() or done.exception():
            return
        raw = getattr(done.result(), "raw_response", None)
        if isinstance(raw, dict) and raw.get("no_fallback") and not raw.get("ambiguous"):
            withdraw_gateway_approval(ctx.session_key, request_id, "approval destination could not be verified")

    register_timeout_notice(runner, approval_data, command="", card_message_id=None, pending_card=future)
    future.add_done_callback(received)


def register_timeout_notice(
    runner, approval_data: dict, *, command: str, card_message_id: Optional[str], pending_card=None) -> None:
    """Arm a settle hook that posts the timed-out notice for ``approval_data['request_id']``.

    ``runner`` is the ``TurnRunner`` (for ``_ctx`` and ``_schedule``); ``card_message_id`` is the
    delivered BUTTON card's id when the adapter returned one, so the card itself is edited in place
    (which also drops its buttons). The plain-text prompt passes ``None``: it has no buttons to
    drop and rewriting it would erase the record of what was asked. ``command`` is the
    already-redacted command shown to the user. The notice is skipped when the run is no longer
    current (``ctx._run_still_current``).
    """
    from approval.gate import register_gateway_settle

    request_id = approval_data.get("request_id")
    session_key = runner._ctx.session_key or ""
    if not request_id or not session_key:
        return
    timeout_s = approval_data.get("timeout_s")
    if timeout_s is None:
        timeout_s = approval_timeout_seconds()
    from gateway.run import _redact_approval_command
    flagged = _redact_approval_command(approval_data.get("description")) or ea_default_reason_text()
    protected_targets = (
        [str(item) for item in approval_data.get("targets") or () if item]
        if approval_data.get("pattern_key") == "protected_instruction_file"
        else []
    )
    adapter = getattr(runner._ctx, "_status_adapter", None)
    retire = getattr(type(adapter), "retire_exec_approval", None) if card_message_id or pending_card else None

    def settle(reason: str) -> None:
        if reason != "timeout" and not retire:
            return  # answered / interrupted / notify_failed already produced their own feedback
        if pending_card is not None:
            if not pending_card.done():
                pending_card.add_done_callback(lambda _: settle(reason))
                return
            if pending_card.cancelled() or pending_card.exception() or not getattr(pending_card.result(), "success", False):
                return
        # Same guard as every other late notice in TurnRunner: after /stop, /new or a restart the
        # turn is over and this chat belongs to a newer run — do not edit or post into it.
        still_current = getattr(runner._ctx, "_run_still_current", None)
        current = not callable(still_current) or still_current()
        if retire:
            runner._schedule(_retire_card(retire, runner._ctx, request_id, reason == "timeout" and current,
                                          command, card_message_id, timeout_s, flagged,
                                          protected_targets=protected_targets),
                             "Approval card retirement scheduling error")
            return
        if not current:
            return
        runner._schedule(
            _post_timeout_notice(runner._ctx, command, card_message_id, timeout_s, flagged,
                                 protected_targets=protected_targets),
            "Approval timeout notice scheduling error")

    if not register_gateway_settle(session_key, request_id, settle) and retire:
        settle("gone")  # an answer or withdrawal beat the acknowledgement


def _timeout_notice_text(timeout_s: int, protected_targets: list[str] | None = None) -> str:
    if protected_targets:
        targets = ", ".join(protected_targets)
        return (
            f"⌛ Approval timed out after {format_approval_window(timeout_s)} — "
            f"write to protected file(s) ({targets}) was NOT applied (silence is not consent)."
        )
    return format_approval_timed_out_notice(timeout_s)


async def _retire_card(
    retire, ctx, request_id, timed_out, command, card_message_id, timeout_s, flagged,
    *, protected_targets: list[str] | None = None,
):
    from gateway.bot_peer_notices import automatic_notices_allowed

    notify = timed_out and automatic_notices_allowed(getattr(ctx, "source", None))
    notice = _timeout_notice_text(timeout_s, protected_targets) if notify else None
    handled = await retire(ctx._status_adapter, request_id, notice, chat_id=ctx._status_chat_id,
                           metadata=ctx._status_thread_metadata)
    if not handled and notify and card_message_id:
        await _post_timeout_notice(ctx, command, card_message_id, timeout_s, flagged,
                                   protected_targets=protected_targets)


async def _post_timeout_notice(
        ctx, command: str, card_message_id: Optional[str], timeout_s: int, reason: str = "",
        *, protected_targets: list[str] | None = None) -> None:
    from gateway.run import _interim_metadata

    from gateway.bot_peer_notices import automatic_notices_allowed

    adapter = ctx._status_adapter
    if not automatic_notices_allowed(getattr(ctx, "source", None)):
        return
    notice = _timeout_notice_text(timeout_s, protected_targets)
    metadata = _interim_metadata(ctx._status_thread_metadata)
    try:
        # Plain markdown, not the card's platform markup: ``edit_message`` re-formats it itself.
        if card_message_id and await _edit_card(adapter, ctx._status_chat_id, card_message_id, notice, command, reason):
            return
        await adapter.send(ctx._status_chat_id, notice, metadata=metadata)
    except Exception:
        logger.debug("Approval timeout notice failed", exc_info=True)


def _timed_out_card_body(adapter, chat_id: str, notice: str, command: str, reason: str = "") -> str:
    """The notice plus the reason and command, which are now the card's only record of the request. It must fit one
    message in the platform's own units (Telegram counts UTF-16), or the edit is truncated in
    place behind a dangling "(1/N)" and keeps streaming-preview state. A run of backticks in the
    command would close the card's fence and let the platform's formatter rewrite, and grow,
    the rest, so it is split with zero-width spaces (which also ride along in a copy)."""
    command, reason = (re.sub(r"`{3,}", lambda run: "\u200b".join(run.group()), s) for s in (command, reason))
    measure, suffix = adapter.message_len_fn_for_chat(chat_id), "..."
    if reason:  # capped like the card's own reason, so the command keeps most of the budget
        notice = f"{notice}\n{ea_reason_label_text()}: {fit_prefix(reason, 500, measure, suffix)}"
    frame = measure(t("gateway.exec_approval.timed_out_card_body", notice=notice, command=""))
    budget = adapter.max_message_length_for_chat(chat_id) - frame - measure(suffix)
    return t("gateway.exec_approval.timed_out_card_body", notice=notice,
             command=fit_prefix(command, max(0, budget), measure, suffix))


async def _edit_card(adapter, chat_id: str, message_id: str, notice: str, command: str, reason: str = "") -> bool:
    """Edit the card in place to the timed-out body; False sends the notice as a new message.
    Platforms whose edit replaces the markup drop the buttons here; Discord's edit keeps them,
    and its card's settle observer removes them."""
    edit: Optional[Callable[..., Any]] = getattr(adapter, "edit_message", None)
    if edit is None:
        return False
    try:
        # No later preview will replace a timeout that the adapter drops for pacing.
        body = _timed_out_card_body(adapter, chat_id, notice, command, reason)
        result = await edit(chat_id, message_id, body, finalize=True)
    except Exception:
        logger.debug("Approval card edit failed; sending the notice as a new message", exc_info=True)
        return False
    raw = getattr(result, "raw_response", None)
    return bool(getattr(result, "success", False)) and not (isinstance(raw, dict) and raw.get("skipped"))
