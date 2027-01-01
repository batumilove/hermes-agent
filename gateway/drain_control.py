"""External drain-control marker contract (dashboard → gateway).

Task 2.2 of the safe-shutdown plan (decisions.md Q-B, option A): the dashboard
has no way to call into a running gateway — there is no HTTP control channel
into the gateway process (guardrails: "there is NO external control channel
into a running gateway"). Restart/drain is driven only by the gateway reacting
to its own inputs: slash commands, process signals, and file markers it writes
itself (``.restart_notify.json``).

So the begin/cancel-drain dashboard endpoint communicates with the running
gateway the same way: it writes (or removes) a marker file, and a gateway
background watcher reacts to it. This module owns that marker contract so both
sides — the dashboard endpoint (writer) and the gateway watcher (reader) —
share one definition and can never disagree.

Contract (presence-based for the gateway, ownership-aware for controllers):

  * begin-drain  → write ``{HERMES_HOME}/.drain_request.json`` with
    ``{"action": "drain", "requested_at": <iso>, "principal": <str>,
    "epoch": <instantiation-epoch>, "suppress_notification": <bool>}``.
  * cancel-drain → remove the marker.
  * activation controllers hold a profile-scoped exclusive lock named
    ``hermes-gateway-activation-<home-hash>.lock`` in ``/run/user/<uid>`` when
    available, with a canonical ``HERMES_HOME`` fallback, for the complete
    transaction and stamp a unique ``owner_token`` into the marker. Refresh and
    cleanup validate that exact token. Dashboard/legacy writes take the same
    lock transiently, so they cannot overwrite or remove a live owned drain.
  * activation controllers additionally hold a profile-scoped drain-owner
    signal lock for the complete transaction. Routine cron admission holds only
    the activation-serialization lock, so it remains atomic against activation
    without masquerading as an external drain. If an uncoordinated writer
    removes or replaces the marker, the drain-owner lock keeps intake and cron
    paused until the owner detects the mismatch and releases deliberately.
  * The gateway watcher treats **presence of a marker stamped with the current
    instantiation epoch** as "external drain active": flip
    ``gateway_state -> "draining"`` and stop accepting new turns. Absence (or a
    marker from a *prior* instantiation) means "not draining" (revert to
    ``running`` if we had flipped it).

Why the epoch (NS-570). ``HERMES_HOME`` is a **durable** store — on Hermes
Cloud it is a persistent Fly volume (``/opt/data``). A begin-drain marker
written there *survives a machine restart*. But the disruptive lifecycle
actions a drain protects (auto-update / image migrate / env edit / profile
change) all **restart the machine**, which is exactly the signal that the drain
is over. Without the epoch, a freshly-restarted gateway re-reads the orphaned
marker on boot and parks itself right back in ``draining`` forever (NS-570: an
auto-updated instance refused every turn for ~52 min). Stamping the marker with
an identity of *this* container/VM instantiation, and ignoring a marker whose
epoch doesn't match, makes "a deliberate restart clears the drain" true by
construction — while a marker written during the *current* instantiation (the
live drain) still matches, and an s6 respawn of just the gateway (PID 1 / init
unchanged) still honours an in-flight drain.

Reading the marker never raises: a malformed/half-written file reads as
"present but contentless", which the watcher still treats as drain-active
(fail-safe toward quiescing — a corrupt begin marker must not be ignored). The
epoch check is deliberately **lenient**: it ignores a marker only on a
*definite* epoch mismatch. A marker with no epoch (legacy/corrupt/contentless),
or an environment where the epoch cannot be computed (non-Linux, no ``/proc``),
both degrade to the original presence-only behaviour — never fail-closed.

Why the max-age (#85433). The epoch handles the restart case, but it bakes in
the assumption that the action a drain protects always ends in a machine
restart. When a drain-gated action completes *without* recreating the container
and the writer never cancels the drain (writer crash, forgotten cleanup), the
orphaned marker still carries the *current* epoch — so the epoch check honours
it and the gateway bounces every inbound message forever (observed in the
field: a cloud instance refused all Telegram turns for ~3 days). The marker's
``requested_at`` timestamp is therefore also checked: a marker older than
:data:`DRAIN_REQUEST_MAX_AGE_SECONDS` reads as stale. Same leniency contract as
the epoch — only a *definite* expiry (timestamp present, parseable, and too
old) is ignored; a missing/corrupt timestamp still reads as drain-active. A
deliberately long drain has a sanctioned keep-alive: re-calling
:func:`write_drain_request` refreshes ``requested_at``.
"""
from __future__ import annotations

import contextlib
import functools
import errno
import hashlib
import json
import logging
import os
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from io import TextIOWrapper
import re
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Any, Callable, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - POSIX activation control only
    fcntl = None

if sys.platform == "win32":  # pragma: no cover - Windows only
    import msvcrt
else:
    msvcrt = None

from gateway.memory_status import _parse_iso
from hermes_constants import get_hermes_home
from utils import atomic_json_write

_log = logging.getLogger(__name__)

# ``drain_reason`` a graceful restart publishes for its after-turn wait (#139041). The owner still
# runs its in-flight turns, so a client may attach to answer a parked approval/clarify; new input is
# committed queued for the next owner and never claimed here. ``stop()`` withdraws it.
RESTART_WAIT_REASON = "restart_wait"


def open_restart_wait(runner) -> None:
    """Publish the restart's after-turn wait (``drain_reason``) unless a drain already named its own."""
    descriptor = getattr(runner, "session_runtime_descriptor", None)
    if descriptor is not None and not descriptor.get("drain_reason"):
        descriptor["drain_reason"] = RESTART_WAIT_REASON


def restart_wait_open(runner) -> bool:
    """True while *runner* is in a restart's after-turn wait (draining, not yet stopping)."""
    descriptor = getattr(runner, "session_runtime_descriptor", None) or {}
    return (bool(getattr(runner, "_draining", False)) and bool(getattr(runner, "_running", False))
            and descriptor.get("drain_reason") == RESTART_WAIT_REASON)


# The requests a client needs during that wait to find, open and answer the conversation parked on
# approval/clarify: the GET reads below (Desktop's session picker, the session detail and its
# transcript pages, and the health probes) and one write, a Webapp tab's mint of the one-use ticket
# its /api/ws dial-back needs (restart_wait_socket_ticket). Both only pass the drain's refusal; the
# listener's auth gate still runs on them. Every other write and route keeps that refusal. The
# prompt itself (approval.pending / *.respond) rides the WebSocket.
_RESTART_WAIT_READS = re.compile(
    r"/api/(?:health|status|actions/hermes-update/status|hermes/update/active-work"
    r"|profiles/sessions(?:/sidebar)?"
    r"|sessions/[^/]+(?:/messages(?:/around|/\d+)?|/timeline)?)")


def restart_wait_read(runner, method, path) -> bool:
    """True for an allowlisted read request while *runner* is in a restart's after-turn wait."""
    return (method == "GET" and bool(_RESTART_WAIT_READS.fullmatch(path or ""))
            and restart_wait_open(runner))


def restart_wait_socket_ticket(runner, method, path, query, body: bytes | None = None) -> bool:
    """True for a gateway-socket ticket mint (single or gateway-only batch) while *runner* is in
    a restart's after-turn wait.

    Exempts the request from the drain's refusal only: it does not authenticate it."""
    from urllib.parse import parse_qs
    from hermes_cli.web_session_sockets import (
        GATEWAY_SOCKET,
        BatchTicketParseError,
        parse_socket_ticket_batch,
    )
    if method != "POST" or path != "/api/webapp/socket-ticket" or not restart_wait_open(runner):
        return False
    query_sockets = parse_qs(query or "").get("socket")
    if not body:
        return query_sockets == [GATEWAY_SOCKET]
    default_socket = query_sockets[0] if query_sockets and len(query_sockets) == 1 else ""
    try:
        names = parse_socket_ticket_batch(body, default_socket)
    except BatchTicketParseError:
        return False
    if names is None:  # ``{}`` is the single-ticket query form, like no body.
        return query_sockets == [GATEWAY_SOCKET]
    return bool(names) and all(name == GATEWAY_SOCKET for name in names)

# The WebSocket verbs an interactive client may still call during that wait: attach to and read the
# parked session, answer its prompt (or interrupt the turn so the restart can finish) and commit
# queued input for the next owner. Every other verb (config.set, session.save, rollback.restore,
# process.kill, reload.*, ...) would run on an owner that is shutting down, so it is refused with
# ``runtime_draining`` exactly like the REST writes above.
RESTART_WAIT_WS_METHODS = frozenset({
    "ping", "runtime.describe", "session.resume", "session.detach", "session.events.since",
    "session.info", "session.list", "prompt.submit", "prompt.receipt", "session.interrupt",
    "approval.pending", "approval.received", "approval.respond", "clarify.respond", "clarify.lock",
    "clarify.activity",
    # The folded handshake a reconnecting interactive client opens with: it reads replay and applies
    # the connection's capabilities, what ``session.events.since`` above may already do in the wait.
    "client.hello",
    # Connection-local handshake/presence verbs: allow a socket connecting during restart-wait to
    # declare its identity and activity instead of staying permanently anonymous. ``client.capabilities``
    # is the same declaration unfolded (one seam: connection_capabilities.py); refused, a client without
    # the fold reads as one that cannot answer the parked prompt.
    "client.capabilities", "client.activity",
})


def ws_method_refused_while_draining(runner, method) -> bool:
    """True when an interactive WebSocket verb must be refused because *runner* is draining."""
    return bool(getattr(runner, "_draining", False)) and method not in RESTART_WAIT_WS_METHODS

_DRAIN_REQUEST_FILENAME = ".drain_request.json"
# Drain-gated lifecycle actions complete in minutes; an hour bounds the wedge a leaked
# marker can cause. Long drains refresh the marker instead of raising this.
# Max-age fallback for a same-epoch orphaned marker (#85433). Long-running drains refresh the marker via
# write_drain_request() (idempotent re-write bumps ``requested_at``) rather than raising this bound.
DRAIN_REQUEST_MAX_AGE_SECONDS = 3600.0
# Dedup for the expired-marker warning (the watcher re-reads every second); keyed by
# ``requested_at`` so a keep-alive re-write that later expires logs again.
_expiry_logged_for: Optional[str] = None


@functools.lru_cache(maxsize=1)
def current_instantiation_epoch() -> str:
    """Identity of THIS container / VM instantiation ("<boot_id>:<pid1_start>").

    Stable for the life of PID 1 (a gateway-only respawn keeps honouring an
    in-flight drain) but changes when the machine is recreated: boot_id on a VM
    reboot, PID 1's start time on ``docker restart``.  ``""`` when neither is
    readable (non-Linux, no ``/proc``) disables the epoch check — never fail-closed.
    """
    boot_id = pid1_start = ""
    with contextlib.suppress(OSError):
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    with contextlib.suppress(OSError, IndexError):
        # "<pid> (<comm>) <state> ...": comm may contain spaces/parens, so split on the
        # LAST ')'. starttime is field 22 (1-indexed) = tail index 19.
        pid1_start = Path("/proc/1/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[19]
    return f"{boot_id}:{pid1_start}" if (boot_id or pid1_start) else ""


def drain_request_path(home: Optional[Path] = None) -> Path:
    """Absolute path to the drain-request marker, respecting HERMES_HOME."""
    return Path(home if home is not None else get_hermes_home()) / _DRAIN_REQUEST_FILENAME


class DrainControlBusyError(RuntimeError):
    """Another controller owns the gateway activation transaction."""


class DrainControlUnavailableError(RuntimeError):
    """No activation lock location is currently usable."""


class DrainOwnershipLostError(RuntimeError):
    """An owned marker was removed or replaced during its transaction."""


def _user_runtime_dir() -> Path:
    """Return the conventional per-user runtime directory."""
    getuid = getattr(os, "getuid", None)
    if callable(getuid):
        return Path(f"/run/user/{getuid()}")
    return get_hermes_home()  # pragma: no cover - Windows compatibility


def _canonical_home(home: Optional[Path] = None) -> Path:
    base = Path(home) if home is not None else get_hermes_home()
    return base.expanduser().resolve(strict=False)


def _profile_lock_name(kind: str, canonical_home: Path) -> str:
    profile_id = hashlib.sha256(os.fsencode(str(canonical_home))).hexdigest()[:16]
    return f"hermes-gateway-{kind}-{profile_id}.lock"


def _fallback_profile_lock_path(kind: str, home: Optional[Path] = None) -> Path:
    canonical_home = _canonical_home(home)
    return canonical_home / _profile_lock_name(kind, canonical_home)


def _preferred_profile_lock_path(home: Optional[Path], kind: str) -> Path:
    canonical_home = _canonical_home(home)
    runtime_dir = _user_runtime_dir()
    try:
        runtime_usable = runtime_dir.is_dir() and os.access(
            runtime_dir, os.R_OK | os.W_OK | os.X_OK
        )
    except OSError:
        runtime_usable = False
    base = runtime_dir if runtime_usable else canonical_home
    return base / _profile_lock_name(kind, canonical_home)


def activation_lock_path(home: Optional[Path] = None) -> Path:
    """Return one canonical, profile-scoped activation lock path.

    Prefer the per-user runtime directory when it already exists and is usable.
    Otherwise place the lock in the canonical HERMES_HOME, beside the marker;
    controllers that target the same home therefore converge on the same safe
    fallback instead of interpreting an inaccessible runtime path as ownership.
    """
    return _preferred_profile_lock_path(home, "activation")


def drain_owner_lock_path(home: Optional[Path] = None) -> Path:
    """Return the profile-scoped lock used only by real drain owners."""
    return _preferred_profile_lock_path(home, "drain-owner")


def _lock_handle(handle: TextIOWrapper, *, shared: bool = False) -> None:
    if fcntl is not None:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(handle.fileno(), mode | fcntl.LOCK_NB)
        return
    if msvcrt is not None:  # pragma: no cover - Windows only
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write("\0")
            handle.flush()
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK} or getattr(
                exc, "winerror", None
            ) in {32, 33, 36}:
                raise BlockingIOError(exc.errno, str(exc)) from exc
            raise
        return
    raise OSError("no supported file-lock implementation")


def _unlock_handle(handle: TextIOWrapper) -> None:
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:  # pragma: no cover - Windows only
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _lock_handle_with_retry(handle: TextIOWrapper, *, shared: bool = False) -> None:
    """Acquire a lock despite a bounded transient inspection collision."""
    for attempt in range(3):
        try:
            _lock_handle(handle, shared=shared)
            return
        except BlockingIOError:
            if attempt == 2:
                raise
            time.sleep(0.01)


@dataclass
class _ActivationLock:
    """All usable aliases for one profile's activation lock."""

    handles: list[TextIOWrapper]

    @property
    def closed(self) -> bool:
        return all(handle.closed for handle in self.handles)


def _release_activation_lock(lock: _ActivationLock) -> None:
    first_error: Optional[OSError] = None
    for handle in reversed(lock.handles):
        if handle.closed:
            continue
        try:
            _unlock_handle(handle)
        except OSError as exc:
            if first_error is None:
                first_error = exc
        finally:
            handle.close()
    if first_error is not None:
        raise first_error


def _acquire_profile_lock(
    *,
    primary: Path,
    kind: str,
    home: Optional[Path],
    shared: bool = False,
) -> _ActivationLock:
    fallback = _fallback_profile_lock_path(kind, home)
    paths = [primary] if primary == fallback else [primary, fallback]
    last_error: Optional[OSError] = None
    handles: list[TextIOWrapper] = []
    fallback_acquired = False

    for path in paths:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = path.open("a+", encoding="utf-8")
        except OSError as exc:
            last_error = exc
            continue
        try:
            _lock_handle_with_retry(handle, shared=shared)
        except BlockingIOError as exc:
            handle.close()
            _release_activation_lock(_ActivationLock(handles))
            raise DrainControlBusyError(
                f"gateway {kind} lock is already held: {path}"
            ) from exc
        except OSError as exc:
            handle.close()
            last_error = exc
            continue
        handles.append(handle)
        if path == fallback:
            fallback_acquired = True

    if fallback_acquired:
        return _ActivationLock(handles)

    if handles:
        _release_activation_lock(_ActivationLock(handles))

    raise DrainControlUnavailableError(
        f"cannot open gateway {kind} lock: {paths[-1]}"
    ) from last_error


def _acquire_activation_lock(
    home: Optional[Path] = None, *, shared: bool = False
) -> _ActivationLock:
    return _acquire_profile_lock(
        primary=activation_lock_path(home),
        kind="activation",
        home=home,
        shared=shared,
    )


def _acquire_drain_owner_lock(
    home: Optional[Path] = None, *, shared: bool = False
) -> _ActivationLock:
    return _acquire_profile_lock(
        primary=drain_owner_lock_path(home),
        kind="drain-owner",
        home=home,
        shared=shared,
    )


@contextmanager
def _activation_probe_guard(home: Optional[Path] = None):
    """Serialize Windows probes; POSIX probes use compatible shared locks."""
    if fcntl is not None or msvcrt is None:
        yield
        return

    path = _fallback_profile_lock_path("activation", home).with_suffix(".probe.lock")
    with path.open("a+b") as handle:  # pragma: no cover - Windows only
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _profile_lock_held(
    acquire: Callable[..., _ActivationLock], kind: str, home: Optional[Path]
) -> bool:
    """Probe one profile lock: shared on POSIX, so concurrent probes never report an owner."""
    try:
        with _activation_probe_guard(home):
            _release_activation_lock(acquire(home, shared=fcntl is not None))
            return False
    except DrainControlBusyError:
        return True
    except DrainControlUnavailableError as exc:
        _log.error("drain-control: cannot inspect %s lock: %s", kind, exc)
        return False
    except OSError as exc:
        _log.error("drain-control: cannot inspect %s lock: %s", kind, exc)
        return True


def activation_lock_held(*, home: Optional[Path] = None) -> bool:
    """Return whether the activation-serialization lock is held exclusively."""
    return _profile_lock_held(_acquire_activation_lock, "activation", home)


def drain_owner_lock_held(*, home: Optional[Path] = None) -> bool:
    """Return whether a real drain owner holds its dedicated signal lock."""
    return _profile_lock_held(_acquire_drain_owner_lock, "drain-owner", home)


def _drain_payload(
    *,
    principal: str,
    suppress_notification: bool,
    owner_token: Optional[str] = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action": "drain",
        "requested_at": datetime.now(UTC).isoformat(),
        "principal": principal,
        "epoch": current_instantiation_epoch(),
        "suppress_notification": bool(suppress_notification),
    }
    if owner_token is not None:
        payload["owner_token"] = owner_token
    return payload


@dataclass
class DrainOwnership:
    """Exclusive generation-scoped ownership of one activation drain."""

    principal: str
    owner_token: str
    home: Optional[Path]
    suppress_notification: bool
    _lock_handle: Optional[_ActivationLock]
    _drain_signal_handle: Optional[_ActivationLock]

    def _require_lock(self) -> None:
        if (
            self._lock_handle is None
            or self._lock_handle.closed
            or self._drain_signal_handle is None
            or self._drain_signal_handle.closed
        ):
            raise DrainOwnershipLostError("activation ownership lock is not held")

    def assert_request_owned(self) -> dict[str, Any]:
        self._require_lock()
        body = read_drain_request(home=self.home)
        if body is None:
            raise DrainOwnershipLostError("owned drain marker was removed")
        if body.get("owner_token") != self.owner_token:
            raise DrainOwnershipLostError("owned drain marker was replaced")
        return body

    def write_request(self) -> dict[str, Any]:
        self._require_lock()
        existing = read_drain_request(home=self.home)
        existing_owner = existing.get("owner_token") if existing is not None else None
        if (
            existing is not None
            and existing_owner is not None
            and existing_owner != self.owner_token
            and not _marker_is_stale(existing)
        ):
            raise DrainOwnershipLostError("refusing to replace a drain marker owned elsewhere")
        payload = _drain_payload(
            principal=self.principal,
            suppress_notification=self.suppress_notification,
            owner_token=self.owner_token,
        )
        atomic_json_write(drain_request_path(self.home), payload)
        return payload

    def refresh_request(self) -> dict[str, Any]:
        self.assert_request_owned()
        return self.write_request()

    def clear_request(self) -> bool:
        self.assert_request_owned()
        try:
            drain_request_path(self.home).unlink()
        except FileNotFoundError as exc:
            raise DrainOwnershipLostError("owned drain marker disappeared before cleanup") from exc
        return True

    def clear_request_if_owned_or_absent(self) -> bool:
        """Clear this owner's marker, or accept that replacement already removed it.

        This is only for post-replacement reconciliation. A marker owned by
        anyone else still fails closed and is never removed.
        """
        self._require_lock()
        body = read_drain_request(home=self.home)
        if body is None:
            return False
        if body.get("owner_token") != self.owner_token:
            raise DrainOwnershipLostError("owned drain marker was replaced")
        try:
            drain_request_path(self.home).unlink()
        except FileNotFoundError:
            return False
        return True

    def release(self) -> None:
        handle = self._lock_handle
        signal_handle = self._drain_signal_handle
        self._lock_handle = None
        self._drain_signal_handle = None
        first_error: Optional[OSError] = None
        if signal_handle is not None and not signal_handle.closed:
            try:
                _release_activation_lock(signal_handle)
            except OSError as exc:
                first_error = exc
        if handle is not None and not handle.closed:
            try:
                _release_activation_lock(handle)
            except OSError as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    def __enter__(self) -> DrainOwnership:
        self._require_lock()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        # Never clear implicitly: exceptions leave the gateway drained.
        self.release()


def acquire_drain_ownership(
    *,
    principal: str,
    home: Optional[Path] = None,
    suppress_notification: bool = False,
    owner_token: Optional[str] = None,
) -> DrainOwnership:
    """Acquire the one canonical activation lock without changing the marker."""
    handle = _acquire_activation_lock(home)
    try:
        signal_handle = _acquire_drain_owner_lock(home)
    except Exception:
        _release_activation_lock(handle)
        raise
    return DrainOwnership(
        principal=principal,
        owner_token=owner_token or uuid.uuid4().hex,
        home=home,
        suppress_notification=bool(suppress_notification),
        _lock_handle=handle,
        _drain_signal_handle=signal_handle,
    )


def write_drain_request(
    *, principal: str = "drain-control", suppress_notification: bool = False, home: Optional[Path] = None
) -> dict[str, Any]:
    """Write the begin-drain marker atomically; returns the payload.

    Takes the activation lock transiently and writes atomically so the gateway
    watcher never reads a half-written file. A live owned activation holds that
    lock continuously, so competing dashboard/legacy writes fail with
    :class:`DrainControlBusyError` rather than replacing its marker.

    Idempotent: re-writing while a drain is already in progress refreshes
    ``requested_at`` — the sanctioned keep-alive for a drain that legitimately
    needs longer than :data:`DRAIN_REQUEST_MAX_AGE_SECONDS`.

    Stamps the marker with :func:`current_instantiation_epoch` so a marker that
    later survives a machine restart on the durable HERMES_HOME volume can be
    recognised as stale and ignored (NS-570).

    ``suppress_notification`` is a generic "be quiet on the shutdown that ends
    this drain" flag. When the drain culminates in a process exit (e.g. NAS
    recreates the machine for an auto-update image migration), the gateway's
    shutdown path reads it via :func:`drain_notification_suppressed` and skips
    the *home-channel* "gateway shutting down" broadcast — the operator-flavoured
    ping that would otherwise fire on every routine auto-update, potentially
    dozens of times a day. It NEVER suppresses the per-active-session interrupt
    ping. The gateway stays agnostic about *why* the drain is quiet; the policy
    of which drain causes set the flag lives entirely in the caller (NAS). The
    field defaults False so legacy/operator drains behave exactly as before.
    """
    handle = _acquire_activation_lock(home)
    try:
        payload = _drain_payload(
            principal=principal,
            suppress_notification=suppress_notification,
        )
        atomic_json_write(drain_request_path(home), payload)
        return payload
    finally:
        _release_activation_lock(handle)


def clear_drain_request(*, home: Optional[Path] = None) -> bool:
    """Remove the drain marker (cancel-drain). Returns True if one existed.

    Takes the activation lock transiently. A live owned activation therefore
    cannot be cancelled by a competing dashboard/legacy controller. Once an
    owner exits and the OS releases its lock, an operator can clear an orphaned
    marker. Best-effort: a missing file is not an error (cancel is idempotent).

    Raises :class:`DrainControlBusyError` when an activation owner has the lock,
    or :class:`DrainControlUnavailableError` when no canonical lock location can
    be used.
    """
    handle = _acquire_activation_lock(home)
    path = drain_request_path(home)
    try:
        path.unlink()
        return True
    except OSError as e:
        if not isinstance(e, FileNotFoundError):
            _log.warning("drain-control: failed to remove %s: %s", path, e)
        return False
    finally:
        _release_activation_lock(handle)


def request_drain(
    *, principal: str = "drain-control", suppress_notification: bool = False, home: Optional[Path] = None,
) -> dict[str, Any]:
    """Write the drain marker and return the canonical response shared by HTTP and socket callers."""
    payload = write_drain_request(
        principal=principal, suppress_notification=bool(suppress_notification), home=home,
    )
    return {
        "ok": True,
        "action": "drain",
        "requested_at": payload["requested_at"],
        "draining": drain_requested(home=home),
        "suppress_notification": payload["suppress_notification"],
    }


def cancel_drain(*, home: Optional[Path] = None) -> dict[str, Any]:
    """Remove the drain marker (idempotent) and return the canonical cancel response."""
    return {"ok": True, "action": "cancel", "was_draining": clear_drain_request(home=home)}


DRAIN_REQUEST_VERB = "drain-request"
DRAIN_CANCEL_VERB = "drain-cancel"
_DRAIN_REQUEST_PARAMS = frozenset({"principal", "suppress_notification"})
_DRAIN_CANCEL_PARAMS = frozenset({"principal"})
_MAX_PRINCIPAL_CHARS = 128


def _parse_drain_principal(params: dict[str, Any], default: str) -> str:
    if "principal" not in params:
        return default
    raw = params["principal"]
    if not isinstance(raw, str):
        raise ValueError("principal must be a string")
    if not raw.isprintable():
        raise ValueError("principal must be a printable string")
    value = raw.strip()
    if not value or len(value) > _MAX_PRINCIPAL_CHARS:
        raise ValueError(f"principal must be 1..{_MAX_PRINCIPAL_CHARS} characters")
    return value


def _reject_unexpected_params(params: dict[str, Any], allowed: frozenset[str], verb: str) -> None:
    extra = sorted(str(key) for key in params if key not in allowed)
    if extra:
        raise ValueError(f"unexpected {verb} parameter(s): {', '.join(extra)}")


def drain_control_handlers(home: Optional[Path] = None) -> dict[str, Any]:
    """Private control-socket handlers for ``drain-request`` and ``drain-cancel`` scoped to *home*."""
    target_home = Path(home).resolve() if home is not None else None

    def _handle_request(params: dict[str, Any], peer_subject: str) -> dict[str, Any]:
        _reject_unexpected_params(params, _DRAIN_REQUEST_PARAMS, DRAIN_REQUEST_VERB)
        principal = _parse_drain_principal(params, peer_subject or "drain-control")
        suppress = params.get("suppress_notification", False)
        if not isinstance(suppress, bool):
            raise ValueError("suppress_notification must be a boolean")
        result = request_drain(principal=principal, suppress_notification=suppress, home=target_home)
        _log.info(
            "Gateway drain BEGIN requested via control socket by %s (peer=%s, suppress_notification=%s)",
            principal, peer_subject, result["suppress_notification"],
        )
        return result

    def _handle_cancel(params: dict[str, Any], peer_subject: str) -> dict[str, Any]:
        _reject_unexpected_params(params, _DRAIN_CANCEL_PARAMS, DRAIN_CANCEL_VERB)
        principal = _parse_drain_principal(params, peer_subject or "drain-control")
        result = cancel_drain(home=target_home)
        _log.info(
            "Gateway drain CANCEL requested via control socket by %s (peer=%s, existed=%s)",
            principal, peer_subject, result["was_draining"],
        )
        return result

    return {DRAIN_REQUEST_VERB: _handle_request, DRAIN_CANCEL_VERB: _handle_cancel}


def _marker_is_expired(body: dict[str, Any]) -> bool:
    """True iff ``requested_at`` parses AND is older than the max-age.

    Missing/unparseable and future-dated (clock skew) timestamps are honoured.
    Logged once per marker, not per poll — the operator's breadcrumb for a leak.

    See #85433.
    """
    global _expiry_logged_for
    raw = body.get("requested_at")
    requested_at = _parse_iso(raw)
    if requested_at is None:
        return False
    age = (datetime.now(UTC) - requested_at).total_seconds()
    if age <= DRAIN_REQUEST_MAX_AGE_SECONDS:
        return False
    if _expiry_logged_for != raw:
        _expiry_logged_for = raw
        _log.warning(
            "drain-control: ignoring expired drain marker (requested_at=%s, age=%.0fs > max %.0fs, principal=%s) "
            "— the drain that wrote it was never cancelled; treating as stale so the gateway keeps accepting turns.",
            raw, age, DRAIN_REQUEST_MAX_AGE_SECONDS, body.get("principal"),
        )
    return True


def _active_drain_body(home: Optional[Path]) -> Optional[dict[str, Any]]:
    """Marker body if present AND not stale (definite epoch mismatch or expired), else None."""
    body = read_drain_request(home=home)
    if body is None:
        return None
    current, marker_epoch = current_instantiation_epoch(), body.get("epoch")
    if (current and marker_epoch and marker_epoch != current) or _marker_is_expired(body):
        return None
    return body


def drain_requested(*, home: Optional[Path] = None) -> bool:
    """True iff an active (present, same-epoch, unexpired) begin-drain marker exists.

    A marker whose ``epoch`` does not match the current instantiation epoch is
    treated as absent: it survived a container/VM restart (HERMES_HOME is a
    durable Fly volume on Hermes Cloud) and the lifecycle action that triggered
    the drain has already completed — honouring it would wedge the
    freshly-restarted gateway in ``draining`` (NS-570). A marker whose
    ``requested_at`` is older than :data:`DRAIN_REQUEST_MAX_AGE_SECONDS` is
    likewise treated as absent: it is a same-epoch orphan whose drain-gated
    action completed without a restart and was never cancelled (#85433). Both
    staleness checks are lenient (see :func:`_marker_epoch_is_stale` /
    :func:`_marker_is_expired`): a legacy/corrupt marker with no epoch and no
    timestamp, or an environment without ``/proc``, still reads as
    drain-active. A dedicated drain-owner lock is also a drain signal so an
    owner remains fail-closed if its marker is removed or replaced. Transient
    writers, cancellers, and routine cron admission hold only the separate
    activation serialization lock and therefore do not make the gateway enter
    draining. Lock inspection performs filesystem lock operations on each
    call.
    """
    if drain_owner_lock_held(home=home):
        return True
    return _active_drain_body(home) is not None


@contextmanager
def cron_admission(*, home: Optional[Path] = None):
    """Atomically decide and reserve one cron admission boundary.

    The activation lock is held from the drain-state decision until the caller
    has advanced/claimed the schedule and registered executor work. POSIX cron
    claims share this fence. An activation transaction therefore starts either
    before admission (and this yields ``False``) or after registration, never in
    between.
    """
    try:
        lock = _acquire_activation_lock(home, shared=fcntl is not None)
    except DrainControlBusyError:
        yield False
        return
    except (DrainControlUnavailableError, OSError) as exc:
        _log.error("drain-control: cannot reserve cron admission: %s", exc)
        yield False
        return

    try:
        yield _active_drain_body(home) is None
    finally:
        _release_activation_lock(lock)


def drain_notification_suppressed(*, home: Optional[Path] = None) -> bool:
    """True iff an ACTIVE marker asks to suppress the shutdown broadcast.

    Same activeness rule as :func:`drain_requested`, so an orphan can never silence
    a fresh gateway; a marker without the field reads False (fail toward louder).

    "Active" means exactly what :func:`drain_requested` means — a marker present AND stamped with the
    current instantiation epoch AND not past its max-age. A stale (other-epoch) marker that survived a
    machine restart on the durable HERMES_HOME volume, or an expired same-epoch orphan (#85433), is ignored
    here just as it is for drain state (NS-570): we must never let an orphaned marker's flag silence a
    *fresh* gateway's legitimate shutdown broadcast.
    """
    body = _active_drain_body(home)
    return bool(body and body.get("suppress_notification"))


def read_drain_request(*, home: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Return the marker payload, ``{}`` if present but unparseable, ``None`` if absent. Never raises."""
    path = drain_request_path(home)
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except OSError as e:
        if not isinstance(e, FileNotFoundError):
            _log.warning("drain-control: failed to read %s: %s", path, e)
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _marker_epoch_is_stale(body: dict[str, Any]) -> bool:
    """True iff ``body``'s epoch is a *definite* mismatch with this process.

    Lenient by design — returns False (i.e. "not stale, honour it") whenever it
    can't be sure:
      * the current epoch can't be computed ("" fallback, no /proc), OR
      * the marker carries no epoch (legacy marker, or a corrupt/contentless
        ``{}`` body).
    Only a marker whose epoch is present AND differs from the current
    instantiation epoch is considered stale. This preserves the
    fail-safe-toward-quiescing contract for malformed markers.
    """
    current = current_instantiation_epoch()
    if not current:
        return False
    marker_epoch = body.get("epoch")
    if not marker_epoch:
        return False
    return marker_epoch != current


def _marker_is_stale(body: dict[str, Any]) -> bool:
    """True iff the marker is definitely from a drain that is already over.

    Two independent, individually-lenient signals (either suffices):
      * epoch mismatch — the marker survived a machine restart (NS-570);
      * expiry — a same-epoch orphan outlived any legitimate drain (#85433).
    """
    return _marker_epoch_is_stale(body) or _marker_is_expired(body)
