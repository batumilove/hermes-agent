"""Fork regressions for Relay compaction mark scope ownership.

Upstream moved Relay compaction marks to ``agent.compaction.ui.display`` and replaced
the legacy suite with property tests under ``tests/agent/compaction/``.  This file
keeps the fork's concurrent-turn and routed-profile callback-scope regressions adapted
to the relocated module.
"""

from __future__ import annotations

import contextvars
from typing import Any

import pytest

from agent import relay_runtime
from agent.compaction.ui import display as compaction_display
from agent.compaction.ui.display import emit_compaction_mark
from agent.relay_runtime import RelayRuntime, RelaySessionCoordinator


class _Handle:
    def __init__(self, name: str) -> None:
        self.name = name


class _Scope:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def push(self, name: str, _scope_type: Any, **_kwargs: Any) -> _Handle:
        return _Handle(name)

    def pop(self, _handle: _Handle, **_kwargs: Any) -> None:
        return None

    def event(self, name: str, **kwargs: Any) -> None:
        self.events.append({"name": name, **kwargs})


class _Plugin:
    def report(self) -> None:
        return None


class _Relay:
    class ScopeType:
        Function = "function"
        Agent = "agent"

    def __init__(self) -> None:
        self.scope = _Scope()
        self.plugin = _Plugin()

    def get_scope_stack(self) -> None:
        return None


class _Registry:
    def __init__(self, host: Any) -> None:
        self.host = host

    def for_profile(self, _profile_key: str | None = None, *, create: bool = True) -> Any:
        return self.host


@pytest.fixture
def relay(monkeypatch):
    """A Relay host for the active profile, reachable through the host registry."""
    fake = _Relay()
    runtime = RelayRuntime(relay=fake, profile_key=relay_runtime.current_profile_key())
    monkeypatch.setattr(relay_runtime, "HOST_REGISTRY", _Registry(runtime))
    coordinator = RelaySessionCoordinator(registry=_Registry(runtime))
    coordinator._prepare_session = lambda _host, _context: None
    yield fake, runtime, coordinator
    runtime.shutdown()


def _committed(session_id: str) -> dict[str, Any]:
    return compaction_display.attempt_payload(
        {"session_id": session_id, "commit_status": "committed", "route": "hermes", "trigger_source": "pre_api"}
    )


def test_concurrent_turn_compactions_mark_their_own_turn_scopes(relay):
    """Concurrent turns have separate Relay contexts; each mark belongs to its caller."""
    fake, runtime, coordinator = relay
    lease = coordinator.acquire_conversation(profile_key=runtime.profile_key, session_id="s1", platform="cli")
    live = coordinator.begin_turn(lease, turn_id="live", task_id="task")
    fork = coordinator.begin_turn(lease, turn_id="fork", task_id="task")
    try:
        assert emit_compaction_mark("s1", "compaction", _committed("s1")) is True
        assert fake.scope.events[-1]["handle"] is fork.handle
        coordinator.end_turn(fork, outcome="success")
        assert emit_compaction_mark("s1", "compaction", _committed("s1")) is True
        assert fake.scope.events[-1]["handle"] is live.handle
    finally:
        coordinator.end_turn(fork, outcome="success")
        coordinator.end_turn(live, outcome="success")

    assert len(fake.scope.events) == 2


def test_mark_on_reused_native_stack_preserves_routed_profile_callback_scope(relay, monkeypatch):
    from hermes_constants import get_hermes_home, get_hermes_home_override, reset_hermes_home_override, set_hermes_home_override

    fake, runtime, coordinator = relay
    lease = coordinator.acquire_conversation(profile_key=runtime.profile_key, session_id="s1", platform="cli")
    turn = coordinator.begin_turn(lease, turn_id="t1", task_id="task")
    turn.idle_logical_llm_contexts["primary"] = contextvars.Context()
    home = get_hermes_home()
    token = set_hermes_home_override(home)
    seen = []
    original = fake.scope.event

    def event(name, **kwargs):
        seen.append(get_hermes_home_override())
        return original(name, **kwargs)

    monkeypatch.setattr(fake.scope, "event", event)
    try:
        assert emit_compaction_mark("s1", "compaction", _committed("s1"))
        assert seen == [str(home)]
    finally:
        reset_hermes_home_override(token)
        coordinator.end_turn(turn, outcome="success")
