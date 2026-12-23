"""Reserve private inbox traffic before Telegram handlers and observers."""

import logging


logger = logging.getLogger(__name__)
PREFIX = "WhatsApp inbox · "


def _reserved(message):
    text = message.text or message.caption or ""
    return text.lower().lstrip().startswith("/wainbox") or text.startswith(PREFIX)


async def consume_inbox(adapter, update):
    message = update.effective_message
    if not message or not (_reserved(message) or (message.reply_to_message and _reserved(message.reply_to_message))):
        return False
    try:
        route = getattr(adapter, "_inbox_route", None)
        user = message.from_user
        if (not route or update.message is not message or message.chat.type != "private"
                or not user or user.is_bot or user.id != message.chat.id or message.forward_origin
                or message.message_thread_id or message.via_bot or message.sender_chat or not message.text):
            return True
        verb, _, args = message.text.partition(" ")
        if verb != "/wainbox" or len(message.text) > 1200:
            return True
        response = await route.command(str(user.id), args)
        if response:
            await adapter.send_inbox_notice(str(user.id), response)
    except Exception:  # health: allow BLE001 -- consume failures without exposing command text
        logger.warning("Private inbox command unavailable")
    return True
