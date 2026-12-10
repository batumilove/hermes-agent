"""Running a turn's one-shot post-delivery callback (``BasePlatformAdapter.register_post_delivery_callback``).

Shared by the adapter task that delivered a messaging reply (``_process_message_background``) and the
session authority's drain, which settles every turn no adapter task brackets (``session_ingress``).
"""
import asyncio
import contextlib
import inspect
import logging
from typing import Any

logger = logging.getLogger("gateway.platforms.base")


def turn_run_generation(event: Any) -> int | None:
    """The run generation stamped on one turn's own event (``_hmwa_prepare_turn``; on authority routes
    ``session_ingress._hand_over_turn_marker`` hands it to the event of the lifecycle that sends the
    reply), or None. Per turn, unlike the adapter's session guard Event, which every turn running
    while one adapter task holds the guard shares."""
    generation = getattr(event, "_hermes_run_generation", None)
    return generation if isinstance(generation, int) and not isinstance(generation, bool) else None


async def run_post_delivery_callback(callback: Any, timeout: float) -> None:
    """Run *callback* (a no-op when None): bounded, errors swallowed, so a stuck or failing callback
    never holds up the session whose reply it follows."""
    if callable(callback):
        with contextlib.suppress(asyncio.TimeoutError, Exception):
            result = callback()
            if inspect.isawaitable(result):
                await asyncio.wait_for(result, timeout=timeout)


async def release_turn_marker(self, event: Any) -> None:
    """Clear the crash-recovery marker the runner handed to this delivery lifecycle
    (``_turn_marker_handoff``): only once the final reply is ledgered or nothing more is owed,
    so no kill leaves a persisted reply with neither marker nor ledger row. Idempotent."""
    handoff = getattr(event, "_gateway_post_response_handoff", None)
    if handoff is not None:
        # The durable receipt now owns recovery; the finalization barrier fences
        # the next turn. Keep its token until the worker's exact-token action runs.
        if getattr(handoff, "delivery_settled", False):
            getattr(event, "_gateway_marker_released", asyncio.Event()).set()
        return
    if getattr(event, "_turn_marker_handoff", False) and getattr(event, "_gateway_active_turn_token", None) and self.gateway_runner is not None:
        await self.gateway_runner._clear_durable_active_turn(event)
    getattr(event, "_gateway_marker_released", asyncio.Event()).set()


def finish_session_task(self, session_key: str, interrupt_event: asyncio.Event) -> None:
    """End-of-task guard/ownership reconciliation. A late ``_pending_messages`` arrival must not
    drop: re-queue it if another task already owns the session (drain handoff), else spawn the
    drain task and leave it the guard. Nothing pending: release the guard only if we still own
    it."""
    late_pending = self._pending_messages.pop(session_key, None)
    current_task = asyncio.current_task()
    if late_pending is not None:
        existing_task = self._session_tasks.get(session_key)
        if existing_task is not None and existing_task is not current_task:
            # The in-band drain (or an earlier late-arrival drain) already spawned a follow-up task that
            # owns this session. Re-queue the late-arrival event so that task picks it up — avoids
            # spawning two concurrent _process_message_background tasks for the same key (#17758
            # follow-up: prevents the create_task path from racing with itself across the
            # in-band/finally boundary).
            self._pending_messages[session_key] = late_pending
        else:
            logger.debug("[%s] Late-arrival pending message during cleanup — spawning drain task", self.name)
            self._spawn_drain_task(late_pending, session_key)
    elif current_task is not None and self._session_tasks.get(session_key) is current_task:
        self._cleanup_finished_session_task(session_key, interrupt_event)
