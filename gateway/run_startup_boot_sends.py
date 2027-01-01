"""Bounded boot-path send task for the gateway startup sequence."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

logger = logging.getLogger("gateway.run")


class GatewayStartupBootSendsMixin:
    if TYPE_CHECKING:
        from typing import Callable

        _early_peer_writes: list[tuple] | None

        async def _claim_pending_obligations(self) -> list: ...
        async def _redeliver_claimed_obligations(self, claimed: list, *, relay_adapter=None) -> int: ...
        async def _rollback_delivery_claims(self, claimed): ...
        def _late_failure_callback(self, message: str, *, level: int = logging.WARNING) -> Callable[[asyncio.Task], None]: ...

    async def _await_startup_boot_sends(self, *, planned_restart_notification_pending: bool, settle: bool = False) -> None:
        """Run boot-path sends without letting them pin the inbound restore gate (one Telegram
        flood-control sleep must not freeze inbound on every platform): same bounded wait as the
        resume gate, sends finish in the background on timeout. The ledger claim + ``resume_pending``
        clear run INLINE before the send task exists — deferring it let a hung notification expire the
        gate with zero rows claimed, so answered turns were replayed AND redelivered.

        ``_send_restart_notification`` and ``_redeliver_pending_obligations`` used to be awaited inline
        *before* ``_finish_startup_restore`` released the gate. See #91969.
        """
        from gateway.run import _startup_restore_drain_timeout_secs
        if settle:
            from gateway.run_restored_delivery import boot_owes_a_message
            if planned_restart_notification_pending or await boot_owes_a_message(self):
                await asyncio.sleep(1.0)  # let fresh adapters settle first (helps Discord thread deliveries)

        claim_ready = asyncio.Event()

        async def _boot_sends() -> None:
            claimed: list[dict] = []
            early: list[tuple] = []
            try:
                claimed = await self._claim_pending_obligations()
                early, self._early_peer_writes = self._early_peer_writes or [], None
                # The resume scheduler may run only after claims are durable and
                # their resume flags have been cleared.
                claim_ready.set()
                await self._send_restart_notification()
                if planned_restart_notification_pending:
                    await self._replay_pending_planned_restart_notification()
                await self._redeliver_claimed_obligations(claimed)
                for adapter, chat_id, text in early:  # wrote before the rows held for them were this process's
                    await adapter.redeliver_after_peer_wrote(chat_id, text)
            except asyncio.CancelledError:
                if claimed:
                    await self._rollback_delivery_claims(claimed)
                raise
            finally:
                # Shutdown may cancel this worker while its claim awaits.
                # Never strand the startup scheduler on claim_ready.wait().
                claim_ready.set()

        boot_task = asyncio.create_task(_boot_sends())
        tasks = getattr(self, "_background_tasks", None)
        if tasks is None:
            self._background_tasks = set()
            tasks = self._background_tasks
        tasks.add(boot_task)
        boot_task.add_done_callback(tasks.discard)
        # A task cancelled before its coroutine's first instruction never runs
        # _boot_sends()'s finally block. The done callback closes that narrow
        # pre-start cancellation window so startup cannot wait forever.
        boot_task.add_done_callback(lambda _done: claim_ready.set())
        boot_task.add_done_callback(self._late_failure_callback("background boot-path send failed", level=logging.DEBUG))

        # Shield the worker-owned claim/send workflow from caller
        # cancellation. If startup is cancelled while SQLite is still
        # sweeping, the task continues to clear resume flags and redeliver the
        # claimed response instead of abandoning a half-completed claim.
        await asyncio.shield(claim_ready.wait())
        timeout = _startup_restore_drain_timeout_secs()
        if timeout > 0:
            _done, pending = await asyncio.wait({boot_task}, timeout=timeout)
            if pending:
                logger.warning(
                    "Boot-path sends still running after %.0fs; releasing "
                    "inbound gate so other platforms are not frozen. "
                    "Restart notification / obligation redelivery continue "
                    "in the background.",
                    timeout,
                )
        else:
            await asyncio.shield(boot_task)
