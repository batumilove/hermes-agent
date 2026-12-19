"""Recover silent requests inside the original turn, never by launching a second agent."""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass

from agent.model_wait import current

logger = logging.getLogger(__name__)


@dataclass
class RecoveryWatchdog:
    timeout: float
    local_override: bool = False
    failures: int = 0
    incident: str = ""

    def observe(self, reason: str):
        self.failures += 1
        self.incident = reason

    def settled(self, admission_id, outcome):
        if not self.incident:
            return
        level = (
            logging.INFO
            if outcome == "completed"
            or (
                outcome in {"interrupted", "cancelled"}
                and self.incident not in {"turn_inactivity", "cron_inactivity"}
            )
            else logging.ERROR
        )
        logger.log(
            level,
            "Recovery watchdog admission=%s last_incident=%s incidents=%d outcome=%s",
            admission_id,
            self.incident,
            self.failures,
            outcome,
        )


def build_watchdog(*, cron):
    """Reserve half the inactivity window for reconnect, backoff and fallback."""
    from agent.turn_liveness import resolve_turn_liveness_settings
    from hermes_cli.config import load_config_readonly

    try:
        config = load_config_readonly() or {}
        timeout, _ = resolve_turn_liveness_settings(config)
        if timeout is None:
            return None
        if cron:
            from cron.scheduler import _cron_inactivity_seconds

            outer = _cron_inactivity_seconds()
        else:
            outer = float(os.getenv("HERMES_AGENT_TIMEOUT", "1800"))
        if math.isfinite(outer) and outer > 0:
            timeout = min(timeout, outer)
        cfg = config.get("agent") if isinstance(config, dict) else None
        local = cfg.get("local_stream_stale_timeout") if isinstance(cfg, dict) else None
        return RecoveryWatchdog(timeout / 2, local_override=local not in (None, 900))
    except (ValueError, TypeError, OSError):
        logger.warning(
            "Cannot resolve recovery watchdog settings, retaining transport defaults"
        )
        return None


def watch_for(agent):
    turn = current.get()
    if (
        turn is None
        or turn.watchdog is None
        or getattr(agent, "is_subagent", False)
        or getattr(agent, "session_id", None) != turn.session
    ):
        return None
    return turn.watchdog


def request_deadline(agent, native, *, streaming=False):
    """Shorten only implicit request deadlines while the SQLite recovery window is armed.

    The transport owns cancellation, late-response retirement and client cleanup.
    Never interrupt an agent from another thread or override an explicit timeout.
    """
    watch = watch_for(agent)
    turn = current.get()
    if (
        watch is None
        or turn is None
        or not turn.eligible
        or getattr(agent, "_pending_model_turn", None) is not turn
        or getattr(agent, "_interrupt_requested", False)
        or getattr(agent, "api_mode", None) == "codex_responses"
        or not isinstance(native, (int, float))
        or native <= 0
        or native <= watch.timeout
    ):
        return native
    from agent.chat_completion_helpers import get_provider_stale_timeout

    if streaming and watch.local_override:
        from agent.chat_completion_helpers import waits_like_local

        if waits_like_local(agent.base_url, agent.provider):
            return native
    if get_provider_stale_timeout(agent.provider, agent.model) is not None:
        return native
    keys = (
        ("HERMES_STREAM_STALE_TIMEOUT", "HERMES_LOCAL_STREAM_STALE_TIMEOUT")
        if streaming
        else ("HERMES_API_CALL_STALE_TIMEOUT", "HERMES_CODEX_HARD_TIMEOUT_SECONDS")
    )
    if any(os.getenv(k) for k in keys):
        return native
    return watch.timeout


def provider_failure(agent, classified):
    from agent.error_classifier import TRANSIENT_REASONS

    watch = watch_for(agent)
    if watch and classified.reason in TRANSIENT_REASONS:
        watch.observe(classified.reason.value)


def transport_incident(agent, reason):
    watch = watch_for(agent)
    if watch:
        watch.observe(reason)
