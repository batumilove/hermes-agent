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
    """Quarantined copies of refused messages (``docs/whatsapp-quarantined-inbox.md``). Only refused direct messages are retained."""

    if TYPE_CHECKING:  # the host runner provides these (authz mixin); stubs for type readers only
        def _is_user_authorized_for_source(self, source: SessionSource) -> bool: ...
        config: Any
        def _retain_background_task(self, task: asyncio.Task) -> asyncio.Task: ...
        def _intake_adapter_for(self, source: SessionSource): ...
        def _config_extra(self, platform) -> dict[str, Any]: ...
        def _authorization_home_for_source(self, source: SessionSource): ...

    async def _hm_report_ignored_dm(self, source: SessionSource) -> None:
        """Unauthorized DM under behaviour ``ignore``: nothing goes to the sender. The owner gets the
        sender's ID and the allowlist fix in the WARNING log and, once per sender, in the home channel."""
        from hermes_constants import display_hermes_home
        platform_name = source.platform.value if source.platform else "unknown"
        hint = unauthorized_owner_hint(
            platform_name, source.user_id, source.user_name or "", hermes_home=display_hermes_home(),
        )
        logger.warning("Unauthorized user (ignored): %s", hint)
        notifier = getattr(self, "_unauthorized_owner_notifier", None)
        if notifier is None:
            notifier = self._unauthorized_owner_notifier = UnauthorizedOwnerNotifier()
        if notifier.first_time(platform_name, source.user_id) and getattr(self, "config", None) is not None:
            await notifier.notify(self, source, hint)

    def _quarantine_inbox_enabled(self, platform, source: Optional[SessionSource] = None) -> bool:
        """The transport that received the message owns its inbox policy."""
        if source is not None and getattr(getattr(self, "config", None), "multiplex_profiles", False):
            adapter = self._intake_adapter_for(source)
            extra = getattr(getattr(adapter, "config", None), "extra", None)
            if isinstance(extra, dict):
                return quarantine_inbox_enabled(platform, extra)
        return quarantine_inbox_enabled(platform, self._config_extra(platform))

    async def _hm_refuse_inbox_event(self, event: MessageEvent, source: SessionSource) -> bool:
        """Keep refused content out of startup replay and pre-dispatch plugins."""
        if (getattr(event, "metadata", None) or {}).get("inbox_refused") is True:
            await self._hm_store_refused_dm(event, source)
            return True
        if not source.platform or not self._quarantine_inbox_enabled(source.platform, source):
            return False
        from gateway.profile_scope_prefetch import prefetched_profile_scopes
        async with prefetched_profile_scopes([self._authorization_home_for_source(source)]):
            if self._is_user_authorized_for_source(source):
                return False
            await self._hm_store_refused_dm(event, source)
            return True

    async def _hm_store_refused_dm(self, event: MessageEvent, source: SessionSource) -> None:
        """An enabled inbox owns the refusal even when persistence fails."""
        if source.chat_type != "dm" or not source.user_id or source.is_bot:
            return
        from gateway.quarantine_inbox import QuarantineInbox, sender_tag
        from gateway.quarantine.routing import primary_route, primary_whatsapp, sender_limit
        platform = source.platform.value
        sender_id = str(source.user_id)
        tag = sender_tag(platform, sender_id)
        from gateway.session import neutralize_untrusted_inline_text
        names = list(event.media_filenames) + [""] * len(event.media_urls)
        types = list(event.media_types) + ["unknown"] * len(event.media_urls)
        try:
            home = self._authorization_home_for_source(source) or get_hermes_home()
            wa = primary_whatsapp(self, source)
            route = primary_route(self, wa, home)
            summary = await asyncio.to_thread(
                QuarantineInbox(home, sender_limit=sender_limit(wa)).record,
                platform=platform, sender_id=sender_id,
                sender_name=neutralize_untrusted_inline_text(source.user_name or "", max_chars=_MAX_SENDER_NAME_CHARS),
                chat_type=str(source.chat_type or "dm"), message_type=event.message_type.value,
                text=event.text or "", media=list(zip(event.media_urls, types, names)),
                message_id=event.message_id, refused_media=bool((getattr(event, "metadata", None) or {}).get("inbox_media_refused")))
        except Exception:  # health: allow BLE001 -- fail closed without logging exception text containing private paths or sender data
            logger.warning("Quarantine inbox could not store a refused %s message from sender %s", platform, tag)
            return
        logger.info("Quarantined unauthorized %s message from sender %s (%s)", platform, tag, _quarantine_summary(summary))
        if wa and wa.config.extra.get("inbox_telegram_owner"):
            if route and not summary["suppressed"]:
                self._retain_background_task(asyncio.create_task(route.notice(wa)))
            return
        # The launch profile's home channel is not a safe destination for a secondary.
        if not summary["suppressed"] and not getattr(self.config, "multiplex_profiles", False):
            self._hm_queue_quarantine_notice(source, tag)

    def _hm_queue_quarantine_notice(self, source: SessionSource, tag: str) -> None:
        """A slow channel must never stall the poll batch or create an unbounded queue."""
        pending = getattr(self, "_quarantine_notice_task", None)
        if pending is not None and not pending.done():
            return
        notifier = getattr(self, "_unauthorized_owner_notifier", None)
        if notifier is None:
            notifier = self._unauthorized_owner_notifier = UnauthorizedOwnerNotifier()
        platform_name = source.platform.value if source.platform else "unknown"
        if notifier.first_time(platform_name, str(source.user_id)) and getattr(self, "config", None) is not None:
            async def send_notice() -> None:
                try:
                    async with asyncio.timeout(3):
                        await notifier.notify(self, source, quarantined_owner_notice(platform_name, tag))
                except Exception:  # health: allow BLE001 -- notification errors can contain private destination details
                    logger.warning("Quarantine owner notice unavailable")

            self._quarantine_notice_task = self._retain_background_task(asyncio.create_task(send_notice()))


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
