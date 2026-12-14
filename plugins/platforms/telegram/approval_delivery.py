"""Keep private-topic exec cards, callbacks and retirement on one verified route."""
from __future__ import annotations

import logging
from dataclasses import dataclass

from .telegram_dm_topic_send import private_chat
from .telegram_ids import parse_telegram_message_id as message_id
from .telegram_send_errors import may_have_delivered

logger = logging.getLogger(__name__)


def private_topic(adapter, chat_id, metadata):
    thread = adapter._metadata_thread_id(metadata)
    return private_chat(chat_id) and (adapter._dm_topic_fallback(metadata) or thread is not None)


@dataclass
class TopicCard:
    chat_id: int
    thread_id: int
    anchor: int | None
    request_id: str | None
    choices: list[str]
    message_id: int | None = None
    anchor_only: bool = False

    def accepts(self, msg, choice):
        return (choice in self.choices and getattr(msg, "chat_id", None) == self.chat_id
                and getattr(msg, "message_id", None) == self.message_id
                and getattr(msg, "message_thread_id", None) == self.thread_id)

    def wrong_topic(self, msg):
        return (getattr(msg, "message_thread_id", None) not in (None, self.thread_id)
                or getattr(msg, "is_topic_message", None) is False)

    def placement(self, msg):
        chat = getattr(msg, "chat_id", None)
        if chat not in (None, self.chat_id) or self.wrong_topic(msg):
            return "mismatch"
        if chat is None or getattr(msg, "message_thread_id", None) is None or not message_id(getattr(msg, "message_id", None)):
            return "unknown"
        return "matched"

    def receipt(self, msg, keyboard, source_anchor):
        from .adapter import hash_for_log

        self.message_id = message_id(getattr(msg, "message_id", None))
        chat = getattr(msg, "chat_id", None)
        thread = getattr(msg, "message_thread_id", None)
        anchor = getattr(getattr(msg, "reply_to_message", None), "message_id", None)
        markup = getattr(msg, "reply_markup", None)
        # Optional echoes (reply, markup) may be absent. A contradictory echo is never safe.
        markup_state = "unknown" if markup is None else "matched" if markup == keyboard else "mismatch"
        placement = self.placement(msg)
        if anchor not in (None, self.anchor) or markup_state == "mismatch":
            placement = "mismatch"
        logger.log(logging.INFO if placement == "matched" else logging.WARNING,
                   "Telegram approval acknowledged request_id=%s message_id=%s placement=%s "
                   "requested_chat=%s returned_chat=%s requested_thread=%s returned_thread=%s "
                   "source_anchor=%s requested_anchor=%s returned_anchor=%s anchor_only=%s keyboard=%s",
                   self.request_id, self.message_id, placement, hash_for_log(self.chat_id), hash_for_log(chat),
                   self.thread_id, message_id(thread), source_anchor, self.anchor, message_id(anchor),
                   self.anchor_only, markup_state)
        return placement


async def _notice(adapter, card, text, *, misplaced=False):
    """Replace an unusable card when possible. Never paste its contents into a fresh message."""
    from telegram.error import TelegramError
    from .adapter import _await_with_thread_deadline, _TEXT_SEND_DEADLINE

    if card.message_id:
        try:
            await _await_with_thread_deadline(adapter._bot.edit_message_text(
                chat_id=card.chat_id, message_id=card.message_id, text=text, reply_markup=None),
                timeout=_TEXT_SEND_DEADLINE, label="telegram-approval-edit", dump_on_blocked_loop=False)
            logger.info("Telegram approval notice edit acknowledged request_id=%s message_id=%s",
                        card.request_id, card.message_id)
            if not misplaced:
                return
        except (TelegramError, OSError, RuntimeError) as error:
            logger.warning("Telegram approval edit failed request_id=%s message_id=%s", card.request_id, card.message_id)
            if not misplaced and may_have_delivered(error):
                return  # an ambiguous edit may already have landed
    # Editing a known wrong-topic card cannot notify the intended topic. Never retry the card.
    try:
        msg = await _await_with_thread_deadline(adapter._bot.send_message(
            chat_id=card.chat_id, message_thread_id=card.thread_id, text=text),
            timeout=_TEXT_SEND_DEADLINE, label="telegram-approval-notice", dump_on_blocked_loop=False)
        placement = card.placement(msg)
        logger.log(logging.INFO if placement == "matched" else logging.WARNING,
                   "Telegram approval notice acknowledged request_id=%s requested_thread=%s returned_thread=%s notice_placement=%s",
                   card.request_id, card.thread_id, message_id(getattr(msg, "message_thread_id", None)), placement)
    except (TelegramError, OSError, RuntimeError):
        logger.warning("Telegram approval notice failed request_id=%s requested_thread=%s", card.request_id, card.thread_id)


async def send_topic_card(adapter, prompt, approval_id, keyboard):
    from telegram.error import TelegramError
    from .adapter import ParseMode, SendResult, t

    topic = message_id(adapter._metadata_thread_id(prompt.metadata))
    failure = SendResult(success=False, error="Approval topic unavailable", raw_response={"no_fallback": True})
    if not adapter._bot or not topic or topic == 1:
        return failure
    anchor = adapter._reply_to_message_id_for_send(None, prompt.metadata, adapter._reply_to_mode)
    card = TopicCard(int(prompt.chat_id), topic, anchor, prompt.request_id, prompt.choices)
    try:
        msg = await adapter._send_control_message(
            prompt.chat_id, prompt.text, parse_mode=ParseMode.HTML, thread_id=str(topic), metadata=prompt.metadata,
            reply_markup=keyboard, reply_to_mode=adapter._reply_to_mode, approval=card)
    except (TelegramError, OSError, RuntimeError) as error:
        ambiguous = may_have_delivered(error)
        logger.warning("Telegram approval send failed request_id=%s requested_thread=%s requested_anchor=%s "
                       "anchor_only=%s ambiguous=%s", card.request_id, topic, anchor, card.anchor_only, ambiguous)
        if ambiguous:
            failure.raw_response["ambiguous"] = True
        else:
            await _notice(adapter, card, t("platform.telegram.approval.topic_failed"))
        return failure

    placement = card.receipt(msg, keyboard, adapter._metadata_reply_to_message_id(prompt.metadata))
    if placement != "matched":
        failure.raw_response["placement"] = placement
        if getattr(msg, "chat_id", None) != card.chat_id:
            card.message_id = None  # never edit a same-numbered message in another chat
        await _notice(adapter, card, t("platform.telegram.approval.topic_failed"), misplaced=card.wrong_topic(msg))
        return failure
    adapter._dm_prompt_index.remember(keyboard, msg)
    adapter._approval_cards[approval_id] = card
    adapter._approval_state[approval_id] = prompt.session_key
    if prompt.request_id:
        adapter._approval_request_ids[approval_id] = prompt.request_id
    return SendResult(success=True, message_id=str(card.message_id), raw_response={"placement": placement})


async def retire_topic_card(adapter, request_id, notice, *, chat_id, metadata):
    if not private_topic(adapter, chat_id, metadata):
        return False
    for key, card in list(adapter._approval_cards.items()):
        if card.request_id == request_id:
            adapter._approval_cards.pop(key)
            adapter._approval_state.pop(key, None)
            adapter._approval_request_ids.pop(key, None)
            adapter._dm_prompt_index.forget(card.chat_id, card)
            if notice:
                await _notice(adapter, card, notice)
            break
    return True  # a racing callback may already have retired it; never fall through to a root-capable send


async def answer_decision(query, label, request_id):
    """A failed toast must not prevent the already-decided card from being edited."""
    from telegram.error import TelegramError
    from .callback_answer import answer_callback

    try:
        await answer_callback(query, label)
    except (TelegramError, OSError):
        logger.warning("Telegram approval callback answer failed request_id=%s", request_id)
