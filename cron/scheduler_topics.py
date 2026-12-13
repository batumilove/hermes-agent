"""Continuable cron thread persistence and surface selection."""

import contextlib
import logging

logger = logging.getLogger("cron.scheduler")


def _persist_cron_thread_binding(job: dict, platform_name: str, chat_id: str, thread_id: str) -> None:
    """Pin a freshly-created continuable thread into the job's origin target.

    Without this, a ``deliver: origin`` job whose ``origin.thread_id`` is null
    opens a NEW named topic on every non-silent delivery (topic spam) and the
    null-thread fallback can deliver into the chat's warm flat session instead
    of a dedicated lane. Persisting the created thread makes the second and
    later deliveries explicit routed targets (the scheduler's "never override
    an explicit origin thread" guard then skips thread creation entirely).

    Best-effort: a persistence failure never fails a delivery that already
    succeeded — it is logged and the next delivery retries the pin.
    """
    try:
        from cron.jobs import update_job

        origin = dict(job.get("origin") or {})
        if str(origin.get("thread_id") or ""):
            return  # already pinned — never override an explicit thread
        if str(origin.get("platform", "")).lower() != str(platform_name).lower():
            return
        if str(origin.get("chat_id", "")) != str(chat_id):
            return
        origin["thread_id"] = str(thread_id)
        update_job(job["id"], {"origin": origin})
        logger.info(
            "Job '%s': pinned continuable thread %s:%s:%s into origin",
            job.get("id", "?"), platform_name, chat_id, thread_id,
        )
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as e:
        logger.warning(
            "Job '%s': failed to pin continuable thread %s:%s:%s into origin: %s",
            job.get("id", "?"), platform_name, chat_id, thread_id, e,
        )

def _resolve_cron_surface_mode(pconfig, logical_platform_name: str) -> str:
    """Return ``"in_channel"`` or ``"thread"`` (default) for a platform config.

    Native: flat ``platforms.<p>.extra.cron_continuable_surface``. Relay-fronted:
    ``platforms.relay.extra.<logical>.cron_continuable_surface`` (same sub-block as the relay's
    Slack knobs); the sub-block wins and is scoped to its logical platform. Unlike
    _relay_slack_extra, a sub-block that omits the knob falls back to the flat key (deliberate —
    the flat key must keep working), so a flat value applies to EVERY platform the relay fronts.
    """
    with contextlib.suppress(Exception):
        extra = getattr(pconfig, "extra", None) or {}
        sub = extra.get(str(logical_platform_name or "").lower())
        raw = sub.get("cron_continuable_surface") if isinstance(sub, dict) else None
        if raw is None:
            raw = extra.get("cron_continuable_surface")
        if raw is not None and str(raw).strip().lower() == "in_channel":
            return "in_channel"
    return "thread"
