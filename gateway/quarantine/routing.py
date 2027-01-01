"""Bind owner operations to one pair of live primary transports."""

import asyncio
import logging
from time import monotonic
from functools import partial

from gateway.config import Platform
from gateway.platforms.helpers import authorization_ready
from gateway.session import SessionSource
from gateway.quarantine.owner import OwnerInbox
from gateway.quarantine_inbox import QuarantineInbox, SENDER_STORED_LIMIT
from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)


def _limit(extra, name, default, ceiling):
    value = extra.get(name)
    return value if type(value) is int and 1 <= value <= ceiling else default


class OwnerRoute:
    def __init__(self, runner, telegram):
        self.runner = runner
        self.telegram = telegram
        self.home = get_hermes_home()
        self.next_notice = 0
        self.service = None
        self.notifying = False
        self.transport = None

    def _binding(self):
        adapters = self.runner.adapters
        wa = adapters.get(Platform.WHATSAPP)
        if wa is None or adapters.get(Platform.TELEGRAM) is not self.telegram:
            return None
        extra = wa.config.extra
        owner = str(extra.get("inbox_telegram_owner", ""))
        if not owner.isascii() or not owner.isdigit() or owner.startswith("0"):
            return None
        if extra.get("unauthorized_dm_inbox") is not True:
            return None
        home = self.runner.config.get_home_channel(Platform.TELEGRAM)
        if not home or str(home.chat_id) != owner:
            return None
        return wa, owner

    async def _authorized(self, owner):
        await authorization_ready(self.telegram)
        source = SessionSource(platform=Platform.TELEGRAM, chat_type="dm", chat_id=owner, user_id=owner)
        identity = self.runner._canonicalize(source, primary_home=self.home)
        if identity is None or identity.runtime_home != self.home:
            return False
        return self.telegram._is_sender_authorized(owner, "dm", owner) is True

    async def command(self, user, text):
        from gateway.run import _async_profile_runtime_scope
        binding = self._binding()
        if not binding or user != binding[1]:
            return ""
        wa, owner = binding
        async with _async_profile_runtime_scope(self.home):
            if not await self._authorized(owner) or self._binding() != binding:
                return ""
            if self.service is None or self.transport is not wa or self.service.owner != owner:
                self.transport = wa
                self.service = OwnerInbox(QuarantineInbox(self.home), owner, partial(self._send, wa, owner))
            return await self.service.command(user, text)

    async def _send(self, wa, owner, sender, body):
        if not await self._authorized(owner) or self._binding() != (wa, owner):
            raise RuntimeError("Owner route changed")
        return await wa.send_inbox_reply(sender, body)

    async def notice(self, wa):
        if self.notifying:
            return
        self.notifying = True
        try:
            await self._deliver(wa)
        except Exception:  # health: allow BLE001 -- never log transport errors containing owner data
            logger.warning("Private inbox alert unavailable")
        finally:
            self.notifying = False

    async def _deliver(self, wa):
        from gateway.run import _async_profile_runtime_scope
        inbox = QuarantineInbox(self.home)
        through = 0
        while True:
            count, latest = await asyncio.to_thread(inbox.pending, through)
            if not count:
                return
            await asyncio.sleep(max(0, self.next_notice - monotonic()))
            async with _async_profile_runtime_scope(self.home):
                binding = self._binding()
                if not binding or binding[0] is not wa or not await self._authorized(binding[1]):
                    return
                self.next_notice = monotonic() + _limit(wa.config.extra, "inbox_alert_seconds", 60, 86400)
                await asyncio.wait_for(self.telegram.send_inbox_notice(
                    binding[1], f"{count} new WhatsApp sender(s). Latest #{latest}\n"
                    f"/wainbox read {latest}\n/wainbox reply {latest} TEXT\n"
                    f"/wainbox archive {latest}\n/wainbox block {latest}\n/wainbox list"),
                    timeout=10)
                through = latest


def wire_owner(runner, adapter):
    adapter._inbox_route = OwnerRoute(runner, adapter)


def primary_whatsapp(runner, source):
    if source.platform != Platform.WHATSAPP:
        return None
    wa = (getattr(runner, "adapters", None) or {}).get(Platform.WHATSAPP)
    return wa if getattr(wa, "config", None) and runner._intake_adapter_for(source) is wa else None


def primary_route(runner, wa, home):
    if wa is None:
        return None
    telegram = runner.adapters.get(Platform.TELEGRAM)
    route = getattr(telegram, "_inbox_route", None)
    return route if isinstance(route, OwnerRoute) and route.home == home else None


def sender_limit(wa):
    return _limit(wa.config.extra, "inbox_sender_limit", SENDER_STORED_LIMIT, 100) if wa else SENDER_STORED_LIMIT
