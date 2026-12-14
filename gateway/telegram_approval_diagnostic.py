"""Owner-initiated, non-executing test of the Telegram private topic approval path."""
from __future__ import annotations

import asyncio
import logging
import threading
import uuid

from approval import gate, gateway_wait
from gateway.config import Platform
from gateway.platforms.base import _thread_metadata_for_source
from gateway.session import SessionContext
from gateway.turn_context import TurnContext

logger = logging.getLogger(__name__)


def _own_message(event):
    source, raw = event.source, event.raw_message
    sender = getattr(raw, "from_user", None)
    return (
        source.platform == Platform.TELEGRAM and source.chat_type == "dm"
        and not (event.internal or event.edit_revision or source.is_bot or source.delivered_via_upstream_relay)
        and not getattr(raw, "forward_origin", None) and not getattr(raw, "via_bot", None)
        and not getattr(sender, "is_bot", True)
        and str(getattr(sender, "id", "")) == source.user_id == source.chat_id == str(getattr(raw, "chat_id", ""))
        and str(source.chat_id).isdigit() and int(source.chat_id) > 0
        and str(source.thread_id).isdigit() and int(source.thread_id) > 1
        and str(getattr(raw, "message_thread_id", "")) == source.thread_id
        and str(event.message_id).isdigit() and int(event.message_id) > 0
        and str(getattr(raw, "message_id", "")) == event.message_id == source.message_id
    )


def start_card_test(runner, event):
    """Called after the normal /approvals admin check. Never accept a destination or command argument."""
    source = event.source
    if not _own_message(event) or not runner._is_user_authorized_for_source(source):
        return "Start the card test from a new message in your own Telegram private topic."
    adapter = runner._delivery_adapter_for(source)
    if adapter is None or adapter.platform != Platform.TELEGRAM or not adapter.supports_exec_approval_buttons():
        return "Telegram approval buttons are unavailable."
    if gate.has_blocking_approval(runner._session_key_for_source(source)):
        return "An approval is already pending in this topic."
    if getattr(adapter, "_approval_test_active", False):
        return None

    # Keep the test out of the real session's typed approval queue and coalescing keys.
    key = "telegram-card-test-" + uuid.uuid4().hex
    ctx = TurnContext(source=source, session_key=key, _loop_for_step=asyncio.get_running_loop(),
                      _status_chat_id=source.chat_id, _status_adapter_pinned=adapter,
                      _status_thread_metadata=_thread_metadata_for_source(source, event.message_id))
    task = runner._retain_background_task(asyncio.create_task(_run(runner, ctx)))
    adapter._approval_test_active = True
    task.add_done_callback(lambda _: setattr(adapter, "_approval_test_active", False))
    return None


async def _run(runner, ctx):
    # The Telegram callback needs the gateway loop after the slash handler returns.
    request_id = uuid.uuid4().hex
    cancelled = threading.Event()
    worker = asyncio.create_task(asyncio.to_thread(_wait, runner, ctx, request_id, cancelled))
    try:
        await asyncio.shield(worker)
    except asyncio.CancelledError:
        # Cancelling to_thread does not stop the blocking approval wait.
        cancelled.set()
        gate.withdraw_gateway_approval(ctx.session_key, request_id, "diagnostic stopped")
        await worker
        raise


def _wait(runner, ctx, request_id, cancelled):
    from gateway.run_turn_runner import TurnRunner

    session = SessionContext(source=ctx.source, session_key=ctx.session_key, connected_platforms=[Platform.TELEGRAM],
                             home_channels={}, actor_user_id=ctx.source.user_id)
    with runner._session_env_scope(session):
        turn = TurnRunner(runner, ctx)

        def notify(data):
            if cancelled.is_set():  # cancellation before the entry reached the queue
                raise RuntimeError("diagnostic stopped")
            logger.info("Telegram approval diagnostic started request_id=%s", request_id)
            turn._render_approval_sync(data, background=True)

        result = gateway_wait._await_gateway_decision(ctx.session_key, notify, {
            "request_id": request_id, "command": "Telegram approval display test",
            "description": "Tap Deny. Nothing will run and no permission will be saved.",
            "allow_permanent": False, "allow_session": False,
        })
        # No tool call, grant writer or other continuation consumes this result.
        answered = bool(result.get("resolved") and not result.get("cancelled") and result.get("choice"))
        logger.info("Telegram approval diagnostic finished request_id=%s resolved=%s denied=%s",
                    request_id, answered, answered and result.get("choice") == "deny")
