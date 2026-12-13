"""Fallback transition observers and exhaustion cooldown."""
from __future__ import annotations

import contextlib

from agent.error_classifier import FailoverReason


def _reset_fallback_episode(agent) -> None:
    """Re-arm the observer once a new fallback episode can begin."""
    agent._fallback_activated = False
    agent._fallback_index = 0
    agent._fallback_exhaustion_notified = False


def _emit_fallback_observer(name: str, **payload) -> None:
    """Telemetry at the edges is fail-open and never changes routing."""
    with contextlib.suppress(Exception):
        from hermes_cli.plugins import has_hook, invoke_hook
        if has_hook(name):
            invoke_hook(name, **payload)


def notify_primary_restored(agent) -> None:
    _reset_fallback_episode(agent)
    _emit_fallback_observer(
        "on_primary_restored", provider=agent.provider, model=agent.model,
        session_id=getattr(agent, "session_id", None) or "", platform=getattr(agent, "platform", None) or "",
    )


def notify_fallback_activated(agent, reason, old_model, old_provider, fb_model, fb_provider) -> None:
    _emit_fallback_observer(
        "on_fallback_activated", from_provider=old_provider, from_model=old_model,
        to_provider=fb_provider, to_model=fb_model, reason=getattr(reason, "value", reason),
        session_id=getattr(agent, "session_id", None) or "", platform=getattr(agent, "platform", None) or "",
    )


def _fallback_chain_exhausted(agent, reason: FailoverReason | None) -> bool:
    """Chain exhausted (always False). A non-empty chain walked on a non-rate-limit failure arms a
    short cooldown so next turn's restore_primary_runtime stays gated instead of replaying the whole
    context across every provider again."""
    if agent._fallback_chain and not getattr(agent, "_fallback_exhaustion_notified", False):
        agent._fallback_exhaustion_notified = True
        primary = getattr(agent, "_primary_runtime", None) or {}
        _emit_fallback_observer(
            "on_fallback_chain_exhausted", provider=getattr(agent, "provider", "") or "",
            model=getattr(agent, "model", "") or "", primary_provider=primary.get("provider") or "",
            primary_model=primary.get("model") or "", reason=getattr(reason, "value", reason),
            chain_length=len(agent._fallback_chain), session_id=getattr(agent, "session_id", None) or "",
            platform=getattr(agent, "platform", None) or "",
        )
    from agent.fallback_cooldown import _fallback_chain_exhausted as arm_cooldown
    return arm_cooldown(agent, reason)
