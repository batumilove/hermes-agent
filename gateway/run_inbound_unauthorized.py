"""Copy and owner-side signalling for unauthorized inbound senders.

Two audiences, two rules:

* The **stranger** gets either a pairing code (behaviour ``pair``) or nothing at all (behaviour
  ``ignore``: an allowlist is configured, so any reply would leak that the bot exists).
* The **owner** is the one who can fix a mis-typed allowlist, so an ignored DM is logged at
  WARNING with the sender's ID and the allowlist / pairing-mode fix, and surfaced once per
  (platform, user) per gateway process in the platform's home channel when one is configured.
  No pairing request is minted for an ignored sender: strangers must not create server state
  when the owner has restricted access.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from typing import TYPE_CHECKING, Any, Optional

from agent.i18n import t
from gateway.pairing import CODE_TTL_SECONDS, _allowlist_env_for_platform
from hermes_constants import get_hermes_home

if TYPE_CHECKING:  # string annotations only; never imported at runtime (cycle)
    from gateway.platforms.event import MessageEvent
    from gateway.session import SessionSource

# Display names come from the stranger. Bound them and keep the mention/markdown surface small in
# the owner's channel: a name is never a reason to render a link, mention or new section.
_MAX_SENDER_NAME_CHARS = 64
# Distinct (platform, user_id) senders remembered per process; a bot rotating IDs evicts the oldest
# instead of growing the set without limit.
_MAX_SEEN_SENDERS = 2048

logger = logging.getLogger("gateway.run")


def pairing_profile_arg(pairing_store) -> str:
    """``-p <profile> `` when the store belongs to a non-default profile, else ``""``."""
    store_profile = getattr(pairing_store, "profile", None)
    if isinstance(store_profile, str) and store_profile and store_profile != "default":
        return f"-p {store_profile} "
    return ""


def pairing_code_reply(platform_name: str, code: str, profile_arg: str = "") -> str:
    """The DM a first-time sender receives: what happened, how long the code lives, what to do
    whether they are the owner or a guest, and that they must message again after approval."""
    hours = max(1, CODE_TTL_SECONDS // 3600)
    validity = t("gateway.pairing.validity_hour" if hours == 1 else "gateway.pairing.validity_hours", hours=hours)
    approve_cmd = f"hermes {profile_arg}pairing approve {platform_name} {code}"
    return t("gateway.pairing.code_reply", code=code, validity=validity, approve_cmd=approve_cmd)


def pairing_rate_limited_reply() -> str:
    return t("gateway.pairing.rate_limited")


def unauthorized_owner_hint(
    platform_name: str, user_id: str, user_name: str = "", *, hermes_home: str,
) -> str:
    """One-line hint for the owner (log + home channel): who was dropped and how to let them in.
    No pairing request is minted for an ignored sender (a configured allowlist means the owner chose
    to restrict access), so the ways in are the allowlist itself or switching the platform to
    pairing mode."""
    from gateway.session import neutralize_untrusted_inline_text

    safe_name = neutralize_untrusted_inline_text(user_name or "", max_chars=_MAX_SENDER_NAME_CHARS)
    # Mention and link sigils are stripped so a hostile display name cannot ping the channel or
    # smuggle a link; the ID next to it is the value the owner actually acts on.
    safe_name = "".join(ch for ch in safe_name if ch not in "@<>[]()`*_~#").strip()
    who = f"{safe_name} ({user_id})" if safe_name else str(user_id)
    env_var = _allowlist_env_for_platform(platform_name)
    allowlist = (
        t("gateway.unauthorized.owner_hint_env", env_var=env_var, home=hermes_home)
        if env_var else t("gateway.unauthorized.owner_hint_generic")
    )
    return t("gateway.unauthorized.owner_notice", platform=platform_name, who=who, allowlist=allowlist, home=hermes_home)


def quarantined_owner_notice(platform_name: str, tag: str) -> str:
    """The home-channel push for a message the quarantine inbox stored: a fixed template plus the
    opaque sender tag, so no attacker-controlled substring (name, JID) reaches the channel."""
    return t("gateway.quarantine.owner_notice", platform=platform_name, tag=tag)


def quarantine_inbox_enabled(platform, extra: dict) -> bool:
    """``platforms.<p>.unauthorized_dm_inbox`` is truthy (``true``/``yes``/``1``; a string ``false``
    stays off). Off when the key is absent: today's behaviour."""
    value = extra.get("unauthorized_dm_inbox")
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    return isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on"}


class GatewayInboundQuarantineMixin:
    """Quarantined copies of refused messages (``docs/whatsapp-quarantined-inbox.md``). Bound onto
    ``GatewayRunner`` through ``GatewayInboundMixin``; ``_hm_admit_event``'s deny branch is the only
    caller, so an authorized sender can never be stored."""

    if TYPE_CHECKING:  # the host runner provides these (authz mixin); stubs for type readers only
        def _config_extra(self, platform) -> dict[str, Any]: ...
        def _authorization_home_for_source(self, source: SessionSource): ...

    def _quarantine_inbox_enabled(self, platform) -> bool:
        """``platform`` is the ``Platform`` enum the config is keyed by."""
        return quarantine_inbox_enabled(platform, self._config_extra(platform))

    async def _hm_quarantine_unauthorized(self, event: MessageEvent, source: SessionSource) -> Optional[dict[str, Any]]:
        """Store a refused message when its platform enabled the inbox; ``None`` when off. Best-effort:
        a storage failure is logged with its traceback and the refusal stands unchanged."""
        from gateway.quarantine_inbox import QuarantineInbox, sender_tag

        if not source.platform or not self._quarantine_inbox_enabled(source.platform):
            return None
        platform = source.platform.value
        sender_id = str(source.user_id)
        tag = sender_tag(platform, sender_id)
        from gateway.session import neutralize_untrusted_inline_text
        names = (list(event.media_filenames) + [""] * len(event.media_urls))[: len(event.media_urls)]
        try:
            summary = await asyncio.to_thread(
                QuarantineInbox(self._authorization_home_for_source(source) or get_hermes_home()).record,
                platform=platform, sender_id=sender_id,
                sender_name=neutralize_untrusted_inline_text(source.user_name or "", max_chars=_MAX_SENDER_NAME_CHARS),
                chat_type=str(source.chat_type or "dm"), message_type=event.message_type.value,
                text=event.text or "", media=list(zip(event.media_urls, event.media_types, names)),
                message_id=event.message_id)
        except Exception:  # the refusal must never depend on this store
            logger.warning("Quarantine inbox could not store a refused %s message from sender %s", platform, tag, exc_info=True)
            return None
        logger.info("Quarantined unauthorized %s message from sender %s (%s)", platform, tag, _quarantine_summary(summary))
        return summary

    async def _hm_report_quarantined_dm(self, source: SessionSource, tag: str) -> None:
        """Replaces ``_hm_report_ignored_dm`` once the inbox holds the message: the same once per
        (platform, sender) home-channel push, carrying the tag instead of the JID and display name."""
        notifier = getattr(self, "_unauthorized_owner_notifier", None)
        if notifier is None:
            notifier = self._unauthorized_owner_notifier = UnauthorizedOwnerNotifier()
        platform_name = source.platform.value if source.platform else "unknown"
        if notifier.first_time(platform_name, str(source.user_id)) and getattr(self, "config", None) is not None:
            await notifier.notify(self, source, quarantined_owner_notice(platform_name, tag))


def _quarantine_summary(summary: dict[str, Any]) -> str:
    kind = str(summary["message_type"])
    if summary["suppressed"]:
        kind += ", suppressed"
    if summary["media"]:
        kind += f", {summary['media']} media, {summary['kept']} kept"
    return kind


class UnauthorizedOwnerNotifier:
    """Tells the owner's home channel about the first drop of each unrecognized DM sender.

    One notice per (platform, user_id) per gateway process: the first drop is the useful signal (an
    owner who typo'd their own ID); repeats would only let a stranger spam the home channel.
    """

    def __init__(self, max_seen: int = _MAX_SEEN_SENDERS) -> None:
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._max_seen = max(1, int(max_seen))

    def first_time(self, platform_name: str, user_id: str) -> bool:
        key = (platform_name, str(user_id))
        if key in self._seen:
            self._seen.move_to_end(key)
            return False
        self._seen[key] = None
        while len(self._seen) > self._max_seen:
            self._seen.popitem(last=False)
        return True

    async def notify(self, runner, source, hint: str) -> None:
        """Best-effort post to the source platform's home channel; silent when none is configured."""
        for platform, _cfg, home, transport in runner._home_channel_transports():
            if platform != source.platform:
                continue
            if str(home.chat_id) == str(source.chat_id):
                # The stranger's DM *is* the home channel (misconfiguration); posting there would
                # answer the unauthorized user, which the ignore behaviour exists to prevent.
                return
            # Automatic operator diagnostic on the home channel; same boundary as the state.db warning.
            from gateway.warning_notifications import present_notification
            await present_notification(
                lambda: runner._send_home_channel_message(
                    platform, home, transport, f"⚠️ {hint}", "unauthorized-sender notice failed for %s:%s: %s",
                ),
                platform=platform,
            )
            return
