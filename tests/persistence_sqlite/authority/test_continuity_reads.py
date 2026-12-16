"""A read-only tool's result joins its session's live claim's continuity plan as a recorded ``read`` step, through
the per-profile seam the dispatch path uses: only a tool the codebase already classes as side-effect-free, only an
existing plan, never a result that is not text or is over the ledger's limit, and never at the cost of the tool call."""

from __future__ import annotations

import hashlib
import json
import time
from types import SimpleNamespace

import pytest

from hermes_constants import get_hermes_home, hermes_home_key
from tests.persistence_sqlite.authority._admission_support import EPOCH
from tests.persistence_sqlite.authority._checkpoint_support import (
    CHILD_RESULT, SESSION, claimed_with_follower, dispatch, restart, rows)
from tests.persistence_sqlite.authority._support import counted_transactions, dump
from tests.persistence_sqlite.authority.test_checkpoint_continuity import _claims, _dispatch_record

EVERY_TABLE = ("session_admissions", "checkpoint_plans", "checkpoint_steps", "async_delegations")
LIMIT = 1_048_576  # the ledger's CHECKPOINT_VALUE_MAX_BYTES
AGENT = SimpleNamespace(session_id=SESSION)
PATH_ARGS = {"path": "src/app.py", "offset": 120, "limit": 80}
OTHER_ARGS = {"path": "src/cli.py"}
CHILD_BYTES = json.dumps(CHILD_RESULT).encode()


@pytest.fixture
def seam():
    """``set_dispatch_hook`` for the test to register owners with; every owner is cleared when the test ends."""
    from gateway.session_continuity import set_dispatch_hook

    try:
        yield set_dispatch_hook
    finally:
        set_dispatch_hook(None)


def _name(tool: str, arguments: dict) -> str:
    """The step's name as the plan stores it: the tool and twelve hex digits of the SHA-256 of its arguments'
    canonical JSON."""
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return f"{tool}:{hashlib.sha256(canonical).hexdigest()[:12]}"


def _steps(store, claimed):
    return store.checkpoints.plan(admission_id=claimed["admission_id"], owner_epoch=EPOCH,
                                  generation=claimed["generation"]).steps


def _plan_with_a_completed_child(seeded, seam):
    """A claimed session whose plan holds one child, completed on the ledger and recorded by its owner: the plan a
    read can join. The owner is registered under the home key a read resolves for the agent's thread."""
    from gateway.session_continuity import child_dispatched

    path, store, claimed = seeded(lambda db, epoch: claimed_with_follower(db, epoch, follower=False))
    child_dispatched(store, EPOCH, _claims(claimed), _dispatch_record("d-1"))
    dispatch(store, "d-1", state="completed", result=CHILD_RESULT)
    store.checkpoints.record(epoch=EPOCH, admission_id=claimed["admission_id"], generation=claimed["generation"], step=0)
    seam(hermes_home_key(get_hermes_home()), store, EPOCH, _claims(claimed))
    return path, store, claimed


def test_a_read_only_result_becomes_a_recorded_read_step_of_the_plan(seeded, seam):
    from agent.continuity_reads import read_returned

    path, store, claimed = _plan_with_a_completed_child(seeded, seam)
    text = "def main():\n    return 0\n"
    assert read_returned(AGENT, "read_file", PATH_ARGS, text) == "recorded"
    assert [(step.kind, step.name) for step in _steps(store, claimed)] == [
        ("child", "d-1"), ("read", _name("read_file", PATH_ARGS))]
    # The step carries the result as UTF-8 bytes and their SHA-256 as its digest; the admission never moved.
    assert rows(path, "SELECT step, state, digest, value FROM checkpoint_steps WHERE step=1") == [
        (1, "recorded", hashlib.sha256(text.encode()).hexdigest(), text.encode())]
    assert store.admissions.get(admission_id=claimed["admission_id"]).status == "started"


def test_the_same_call_replays_one_step_and_another_call_appends_in_order(seeded, seam):
    from agent.continuity_reads import read_returned

    path, store, claimed = _plan_with_a_completed_child(seeded, seam)
    assert read_returned(AGENT, "read_file", PATH_ARGS, "first") == "recorded"
    with counted_transactions(store.holder()) as counts:
        assert read_returned(AGENT, "read_file", PATH_ARGS, "first") == "recorded"
    assert counts["write"] == 0  # the same call replays the recorded step
    # Arguments decide the step: the same tool with other arguments is another step, appended after the first.
    assert read_returned(AGENT, "read_file", OTHER_ARGS, "second") == "recorded"
    # A call repeated behind a later step replays that step too: one step per distinct call.
    with counted_transactions(store.holder()) as counts:
        assert read_returned(AGENT, "read_file", PATH_ARGS, "first") == "recorded"
    assert counts["write"] == 0
    recorded = [(0, "recorded", CHILD_BYTES), (1, "recorded", b"first"), (2, "recorded", b"second")]
    assert [(step.kind, step.name) for step in _steps(store, claimed)] == [
        ("child", "d-1"), ("read", _name("read_file", PATH_ARGS)), ("read", _name("read_file", OTHER_ARGS))]
    assert rows(path, "SELECT step, state, value FROM checkpoint_steps ORDER BY step") == recorded
    # The same call answering something else (its subject moved) conflicts: the bytes recorded first stand.
    assert read_returned(AGENT, "read_file", PATH_ARGS, "moved on") is None
    assert rows(path, "SELECT step, state, value FROM checkpoint_steps ORDER BY step") == recorded


def test_a_read_behind_a_still_running_child_is_not_recorded_and_nothing_breaks(seeded, seam, caplog):
    from agent.continuity_reads import read_returned
    from gateway.session_continuity import child_dispatched

    path, store, claimed = seeded(lambda db, epoch: claimed_with_follower(db, epoch, follower=False))
    child_dispatched(store, EPOCH, _claims(claimed), _dispatch_record("d-1"))  # the plan; d-1 still runs
    dispatch(store, "d-1", state="running")
    seam(hermes_home_key(get_hermes_home()), store, EPOCH, _claims(claimed))
    before = dump(path, ("session_admissions", "async_delegations"))
    with caplog.at_level("INFO"):
        assert read_returned(AGENT, "read_file", PATH_ARGS, "contents") is None
    assert "Continuity read" in caplog.text  # logged, never raised
    # The step took its place in the plan in order, but nothing is recorded for it while the child is open.
    assert [step.name for step in _steps(store, claimed)] == ["d-1", _name("read_file", PATH_ARGS)]
    assert rows(path, "SELECT step, state FROM checkpoint_steps") == []
    assert dump(path, ("session_admissions", "async_delegations")) == before
    # Repeating the call neither grows the plan nor records anything, and a sibling child still joins it.
    assert read_returned(AGENT, "read_file", PATH_ARGS, "contents") is None
    assert [step.name for step in _steps(store, claimed)] == ["d-1", _name("read_file", PATH_ARGS)]
    assert child_dispatched(store, EPOCH, _claims(claimed), _dispatch_record("d-2")) == "extended"
    assert store.admissions.get(admission_id=claimed["admission_id"]).status == "started"
    # Once the owner records the child, the same call fills the step the plan already holds for it.
    dispatch(store, "d-1", state="completed", result=CHILD_RESULT)
    store.checkpoints.record(epoch=EPOCH, admission_id=claimed["admission_id"], generation=claimed["generation"], step=0)
    assert read_returned(AGENT, "read_file", PATH_ARGS, "contents") == "recorded"
    assert rows(path, "SELECT step, state, value FROM checkpoint_steps WHERE step<=1 ORDER BY step") == [
        (0, "recorded", CHILD_BYTES), (1, "recorded", b"contents")]


def test_no_plan_no_owner_or_no_live_claim_records_nothing(seeded, seam, backend, scope_a):
    from agent.continuity_reads import read_returned
    from gateway.session_continuity import child_dispatched

    path, store, claimed = seeded(lambda db, epoch: claimed_with_follower(db, epoch, follower=False))
    seam(hermes_home_key(get_hermes_home()), store, EPOCH, _claims(claimed))
    # A turn that never dispatched a child has no plan, and a read does not make one.
    with counted_transactions(store.holder()) as counts:
        assert read_returned(AGENT, "read_file", PATH_ARGS, "contents") is None
    assert (counts["write"], rows(path, "SELECT COUNT(*) FROM checkpoint_plans")) == (0, [(0,)])
    # A tool the codebase classes as effect-capable is not a read, builtin, unknown, plugin or MCP: the store is
    # not even opened for it.
    child_dispatched(store, EPOCH, _claims(claimed), _dispatch_record("d-1"))
    for tool in ("write_file", "terminal", "delegate_task", "browser_click", "mcp__github__search", "plugin__x__y"):
        with counted_transactions(store.holder()) as counts:
            assert read_returned(AGENT, tool, {"command": "ls"}, "out") is None
        assert (counts["read"], counts["write"]) == (0, 0)
    assert [step.name for step in _steps(store, claimed)] == ["d-1"]
    # No live claim for the agent's session, or no owner for its profile: nothing, nothing written.
    other = SimpleNamespace(session_id="another-session")
    assert read_returned(other, "read_file", PATH_ARGS, "contents") is None
    seam(None)
    assert read_returned(AGENT, "read_file", PATH_ARGS, "contents") is None
    assert [step.name for step in _steps(store, claimed)] == ["d-1"]
    # A claim the restart lost is the ledger's to refuse, logged and never forced.
    seam(hermes_home_key(get_hermes_home()), store, EPOCH, _claims(claimed))
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    lost = dump(path, EVERY_TABLE)
    assert read_returned(AGENT, "read_file", PATH_ARGS, "contents") is None
    assert dump(path, EVERY_TABLE) == lost


def test_an_oversized_or_non_text_result_is_skipped(seeded, seam, caplog):
    from agent.continuity_reads import read_returned

    path, store, claimed = _plan_with_a_completed_child(seeded, seam)
    with caplog.at_level("INFO"):
        assert read_returned(AGENT, "read_file", PATH_ARGS, "x" * (LIMIT + 1)) is None
        # Under the limit in characters, over it once encoded.
        assert read_returned(AGENT, "read_file", PATH_ARGS, "é" * (LIMIT // 2 + 1)) is None
        for result in (None, {"content": [{"type": "image", "data": "…"}]}, ["a", "b"], b"bytes"):
            assert read_returned(AGENT, "web_search", {"query": "continuity"}, result) is None
    assert "Continuity read" in caplog.text
    assert [step.name for step in _steps(store, claimed)] == ["d-1"]  # nothing joined the plan
    assert rows(path, "SELECT step, state FROM checkpoint_steps") == [(0, "recorded")]
    # The limit itself is carried: at most CHECKPOINT_VALUE_MAX_BYTES.
    assert read_returned(AGENT, "read_file", PATH_ARGS, "x" * LIMIT) == "recorded"
    assert rows(path, "SELECT step, LENGTH(value) FROM checkpoint_steps WHERE step=1") == [(1, LIMIT)]


def test_a_busy_seam_or_a_failing_store_never_raises_into_the_tool_path(seeded, seam, caplog):
    from agent.continuity_reads import read_returned
    from gateway import session_continuity

    _path, store, claimed = _plan_with_a_completed_child(seeded, seam)
    # A sibling holds the claim's seam: the read is skipped at once, not waited for, and nothing joined the plan.
    started = time.monotonic()
    with session_continuity._claim_lock, caplog.at_level("INFO"):
        assert read_returned(AGENT, "read_file", PATH_ARGS, "contents") is None
    assert time.monotonic() - started < 2.5  # a waiting read would sit out the seam's five-second timeout
    assert "seam is busy" in caplog.text
    assert [step.name for step in _steps(store, claimed)] == ["d-1"]
    seam(hermes_home_key(get_hermes_home()), None, EPOCH, _claims(claimed))  # an owner whose store fails under it
    with caplog.at_level("WARNING"):
        assert read_returned(AGENT, "read_file", PATH_ARGS, "contents") is None
    assert "Continuity read" in caplog.text


def test_the_claim_is_found_through_the_seams_resolver_for_an_agent_on_a_lineage_tip(seeded, seam):
    from agent.continuity_reads import read_returned

    _path, store, claimed = _plan_with_a_completed_child(seeded, seam)
    seam(hermes_home_key(get_hermes_home()), store, EPOCH, _claims(claimed),
         resolve=lambda session: SESSION if session == "tip-2" else session)
    # A compression lineage's tip is the session the agent runs on; the claim map is keyed by its root.
    assert read_returned(SimpleNamespace(session_id="tip-2"), "session_search", {"query": "claim"}, "hit") == "recorded"
    assert [step.name for step in _steps(store, claimed)] == ["d-1", _name("session_search", {"query": "claim"})]


def test_boot_recovery_hands_a_recorded_read_on_as_an_artifact(seeded, seam, backend, scope_a):
    from agent.continuity_reads import read_returned
    from gateway.session_continuity import resume_recovered_plans

    _path, store, claimed = _plan_with_a_completed_child(seeded, seam)
    text = "def main(): pass\n"
    assert read_returned(AGENT, "read_file", PATH_ARGS, text) == "recorded"
    epoch = restart(store, backend, scope_a)
    assert store.admissions.recover(epoch=epoch) == 1
    # The lost turn's plan verifies in order, the read with the rest, and its bytes are an artifact to hand on.
    assert resume_recovered_plans(store, epoch) == {"progress": 2, "ready": 1}
    artifacts = store.checkpoints.artifacts(admission_id=claimed["admission_id"], owner_epoch=EPOCH,
                                            generation=claimed["generation"])
    assert [(artifact.kind, artifact.name, artifact.value) for artifact in artifacts] == [
        ("child", "d-1", CHILD_BYTES), ("read", _name("read_file", PATH_ARGS), text.encode())]
