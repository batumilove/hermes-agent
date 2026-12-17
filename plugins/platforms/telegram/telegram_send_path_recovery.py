"""Wake the existing scoped delivery-ledger sweep when Telegram polling heals."""

import asyncio
import logging

logger = logging.getLogger(__name__)


# Allow a just-refused send to finish recording its receipt before the edge sweep.
_SWEEP_SETTLE_SECONDS = 1.0


class TelegramSendPathRecoveryMixin:
    def _schedule_send_path_recovery(self, *, db_path=None) -> None:
        schedule_send_path_recovery(self, db_path=db_path)


def mark_send_path_recovered(adapter) -> None:
    if not adapter._send_path_degraded:
        return
    adapter._send_path_degraded = False
    if getattr(adapter, "_running", False) and not adapter.has_fatal_error:
        adapter._write_runtime_status_safe(
            "connected", platform_state="connected", error_code=None, error_message=None,
        )
        schedule_send_path_recovery(adapter)
        replay = getattr(getattr(adapter, "gateway_runner", None), "_schedule_restart_notice_replay", None)
        if callable(replay):
            replay()


def schedule_send_path_recovery(adapter, *, db_path=None) -> None:
    """Coalesce wakes; retain receipt DB scopes that arrive during a sweep."""
    runner = getattr(adapter, "gateway_runner", None)
    redeliver = getattr(runner, "_redeliver_failed_obligations_for_platform", None)
    if not callable(redeliver):
        return
    pending = adapter.__dict__.setdefault("_send_path_recovery_pending", {})
    if db_path is not None or _ready(adapter):
        pending[db_path] = None
    if not _ready(adapter):
        return
    task = getattr(adapter, "_send_path_recovery_task", None)
    if task is not None and not task.done():
        return
    profile = getattr(adapter, "_owner_profile", None)

    async def sweep():
        try:
            await asyncio.sleep(_SWEEP_SETTLE_SECONDS)
            while pending and _ready(adapter):
                # A polling edge sees registered DBs, but a late receipt also
                # names its exact scope (which need not be in that snapshot).
                scope = next(iter(pending))
                del pending[scope]
                kwargs = {"db_path": scope} if scope is not None else {}
                try:
                    await redeliver(adapter.platform, profile=profile, **kwargs)
                except asyncio.CancelledError:
                    if scope is not None:
                        pending[scope] = None
                    raise
                if not _ready(adapter) and scope is not None:
                    pending[scope] = None
        except Exception:
            logger.debug("Telegram send-path recovery sweep failed", exc_info=True)

    task = adapter._send_path_recovery_task = asyncio.create_task(
        sweep(), name=f"telegram-send-path-recovery:{adapter.name}",
    )
    adapter._background_tasks.add(task)
    task.add_done_callback(adapter._background_tasks.discard)


def _ready(adapter) -> bool:
    return (getattr(adapter, "_running", False) and not adapter._teardown_started
            and not adapter.send_path_degraded and not adapter.has_fatal_error)
