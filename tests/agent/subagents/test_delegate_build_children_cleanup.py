"""A mid-batch build failure must release the siblings already built.

``delegate_task`` builds every child before any runner starts. Child construction reserves a
transcript file, a session row and other per-child resources; a full disk can fail that reservation
for child N after children 0..N-1 are built. Those siblings are never handed to a runner, so
nothing else closes them: the failure path has to detach and close them itself or each one leaks
its reservations for the life of the parent process.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.subagents import spawn
from persistence.core.errors import DiskFull


def _route() -> SimpleNamespace:
    """The shape ``_route_overrides`` reads from a resolved task route."""
    return SimpleNamespace(
        error=None,
        creds={"provider": "p", "base_url": "b", "api_key": "k", "api_mode": "m",
               "request_overrides": None, "command": None, "args": None, "model": "model"},
        routing_cfg={}, reasoning_effort=None, profile_home=None,
        report=lambda: None,
    )


def test_disk_full_building_a_later_child_closes_the_siblings_already_built(monkeypatch):
    built = []
    parent = SimpleNamespace(session_id="parent", _active_children=[])

    def build(*, task_index, **_kwargs):
        if task_index == 1:
            raise DiskFull("database or disk is full")
        child = SimpleNamespace(name=f"child-{task_index}", close=Mock())
        parent._active_children.append(child)
        built.append(child)
        return child

    monkeypatch.setattr(spawn, "_build_child_preserving_parent_tools", build)
    monkeypatch.setattr(spawn, "pin_child_service_tier", lambda child, creds: None)

    task_list = [{"goal": "first"}, {"goal": "second"}]
    with pytest.raises(DiskFull):
        spawn._build_children(
            task_list, [None, None], [_route(), _route()], top_role="leaf", max_iterations=5,
            parent_agent=parent, live_deleg_id=None, live_writers=[],
        )

    assert len(built) == 1, "the first child was never built, so the cleanup path is untested"
    assert parent._active_children == []
    built[0].close.assert_called_once_with()


@pytest.mark.parametrize(
    "failure, tool_error",
    [(ValueError("owner refused this child"), True), (DiskFull("database or disk is full"), False)],
    ids=["value-error", "other-exception"],
)
def test_a_post_build_failure_closes_the_child_it_was_setting_up(monkeypatch, failure, tool_error):
    """Setup after the build (tier pinning, a route report, a resumed route) can fail for child ``i``.
    That child holds the same reservations as its siblings and is never handed to a runner, so the
    cleanup must release it too — appending only after the whole block left it leaking."""
    built = []
    parent = SimpleNamespace(session_id="parent", _active_children=[])

    def build(*, task_index, **_kwargs):
        child = SimpleNamespace(name=f"child-{task_index}", close=Mock())
        parent._active_children.append(child)
        built.append(child)
        return child

    def pin_fails(child, creds):
        raise failure

    monkeypatch.setattr(spawn, "_build_child_preserving_parent_tools", build)
    monkeypatch.setattr(spawn, "pin_child_service_tier", pin_fails)

    args = ([{"goal": "only"}], [None], [_route()])
    kwargs = {"top_role": "leaf", "max_iterations": 5, "parent_agent": parent,
              "live_deleg_id": None, "live_writers": []}
    if tool_error:
        children, error = spawn._build_children(*args, **kwargs)
        assert children == [] and error == str(failure)
    else:
        with pytest.raises(DiskFull):
            spawn._build_children(*args, **kwargs)

    assert len(built) == 1, "the child was never built, so the cleanup path is untested"
    assert parent._active_children == []
    built[0].close.assert_called_once_with()


def test_only_an_owner_refusal_still_returns_a_tool_error(monkeypatch):
    """A ``ValueError`` refusal keeps its contract (an error string, not an exception); storage
    failures propagate after cleanup."""

    def build(**_kwargs):
        raise ValueError("owner refused this child")

    monkeypatch.setattr(spawn, "_build_child_preserving_parent_tools", build)

    children, error = spawn._build_children(
        [{"goal": "only"}], [None], [_route()], top_role="leaf",
        max_iterations=5, parent_agent=object(), live_deleg_id=None, live_writers=[],
    )

    assert children == [] and "refused" in error
