"""Admission of new turns behind exact durable response finalization."""
from agent.async_utils import run_sync_in_detached_daemon_thread
from gateway.config import Platform
from gateway.run_turn_setup_guard import (
    PreagentSetupStopped, PreagentSetupTimeout, ended_setup_reply, preagent_setup_guard,
)
import asyncio
import logging
import re
logger = logging.getLogger("gateway.run")

async def _wait_for_ready_finalization(runner, db, entry):
    controller = getattr(runner, "_post_response_controller", None)
    deadline = asyncio.get_running_loop().time() + 2.0
    while await run_sync_in_detached_daemon_thread(
            db.has_post_response_barrier, entry.session_key, entry.session_id):
        if asyncio.get_running_loop().time() >= deadline:
            return False
        # The next admitted turn can arrive between the platform send and its
        # durable settlement. Wait through that transition without admitting on
        # delivery state alone: only removal of the finalization barrier opens it.
        ready = await run_sync_in_detached_daemon_thread(
            db.post_response_finalization_ready, entry.session_key, entry.session_id)
        if ready and controller is not None:
            controller.wake()
        await asyncio.sleep(0.02)
    return True

_DEFERRED_GOAL = object()


def _current_goal(origin):
    from hermes_cli.goals import GoalManager
    session_id, created, turns, round_number = origin
    manager = GoalManager(session_id=session_id)
    state = manager.state
    return state is not None and manager.is_active() and (state.created_at, state.turns_used, state.round) == (created, turns, round_number)


async def _defer_goal(runner, event, source, entry, origin):
    adapter = runner._delivery_adapter_for(source)
    retries = getattr(event, "_goal_barrier_retries", 0)
    if adapter is not None and hasattr(adapter, "_pending_messages") and retries < 12:
        if not await run_sync_in_detached_daemon_thread(_current_goal, origin):
            return _DEFERRED_GOAL
        # The adapter owns backoff and cancellation. A waiting human turn
        # gets the slot and a fresh goal judgment instead of a stale prompt.
        if entry.session_key not in adapter._pending_messages:
            event._goal_barrier_retries = retries + 1
            runner._enqueue_fifo(entry.session_key, event, adapter)
            # Observable: before this the only trace of a deferred goal turn was silence.
            logger.info("goal turn for %s deferred behind unfinished response finalization (retry %d/12)",
                        entry.session_key, retries + 1)
        return _DEFERRED_GOAL
    return "⚠️ Goal continuation blocked by unfinished delivery. Check /goal status."


async def _post_response_gate(self, event, source, is_internal):
    # Existing maintenance/control notifications must still run while draining.
    if is_internal and (event.metadata or {}).get("drain_admission") != "new_agent_turn":
        return None
    try:
        entry = await self.async_session_store.get_or_create_session(source)
        origin = getattr(event, "_goal_origin", None)
        if isinstance(origin, tuple) and entry.session_id != origin[0]:
            return _DEFERRED_GOAL
        def _scoped_coordination():
            store = self.persistence
            return store.coordination if store is not None else None
        coordination = await run_sync_in_detached_daemon_thread(_scoped_coordination)
        if coordination is not None and await run_sync_in_detached_daemon_thread(
                coordination.has_post_response_barrier, entry.session_key, entry.session_id):
            # A queued next message may arrive just before the worker finishes
            # a delivered/definitively abandoned receipt. Wait for the actual
            # barrier removal; never admit based on delivery state alone.
            if not await _wait_for_ready_finalization(self, coordination, entry):
                if source.platform == Platform.TELEGRAM:
                    obligation_id = await run_sync_in_detached_daemon_thread(
                        coordination.stranded_telegram_obligation_id, entry.session_key, entry.session_id,
                    )
                    if obligation_id is not None:
                        # Only surface IDs in the generated ledger-ID format;
                        # never interpolate arbitrary legacy IDs or payloads.
                        reference = (f" Recovery reference: {obligation_id}."
                                     if re.fullmatch(r"[0-9a-f]{24}", obligation_id) else "")
                        return (
                            "⚠️ Recovery required: Telegram delivery of the previous reply could not "
                            "be confirmed and automatic retries have ended. Your new message was not "
                            "processed. Contact your Hermes administrator to recover this session."
                            + reference
                        )
                if isinstance(origin, tuple):
                    return await _defer_goal(self, event, source, entry, origin)
                return "⏳ This session is finishing its previous response. Please resend shortly."
        if isinstance(origin, tuple) and not await run_sync_in_detached_daemon_thread(_current_goal, origin):
            return _DEFERRED_GOAL
    except Exception as exc:  # health: allow BLE001 -- Arbitrary scoped store failures must fail closed before model work; suppress sensitive session details.
        logger.warning("Session finalization admission failed (%s)", type(exc).__name__)
        return "⏳ Session finalization is unavailable. Please resend shortly."
    return None

def _external_drain_rejects(self, event, is_internal):
    return bool(self._external_drain_active and (
        not is_internal or (event.metadata or {}).get("drain_admission") == "new_agent_turn"))

def _turn_marker_handed_off(self, event):
    return bool(getattr(event, "_turn_marker_handoff", False)
                or getattr(event, "_gateway_post_response_handoff", None))

async def _claimed_turn_gate(self, event, source, is_internal, session_key, run_generation):
    # Finalization resolves the session before the ordinary agent setup guard starts.
    try:
        async with preagent_setup_guard(self, session_key):
            reply = await self._post_response_gate(event, source, is_internal)
    except (PreagentSetupTimeout, PreagentSetupStopped) as ended:
        return True, ended_setup_reply(ended, source)
    if reply is _DEFERRED_GOAL:
        return True, None
    if reply:
        return True, reply
    await self._persist_active_agents_async()
    return await self._hm_before_turn(event, source, session_key, is_internal, run_generation)
