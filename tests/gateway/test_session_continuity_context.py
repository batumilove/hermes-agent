"""A lost turn's recovered results ride the session's next message as evidence: the note is built from verified
artifacts only, bounded, honest about what it shows, and appended to the sidecar notes of every turn of a session
that has them. Evidence, never an instruction or an authorization."""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from tests.fixtures.storage_seed import seed_session

from tests.gateway.test_session_continuity_boot import _lost_turn_with_a_completed_child


def _booted_store(tmp_path, monkeypatch):
    """A real store whose first owner lost a turn with a completed child, booted again: the plan recovered."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_continuity import set_dispatch_hook

    async def scenario():
        runner = GatewayRunner(GatewayConfig())
        try:
            first = await initialize_session_authority(runner, profile_id="default", instance_id="first")
            store = first.persistence
            seed_session(store, "s", "cli")
            claimed = _lost_turn_with_a_completed_child(store, "s", "d-1", first.epoch)
            seed_session(store, "quiet", "cli")
            await initialize_session_authority(runner, profile_id="default", instance_id="second")
            return store, claimed
        finally:
            set_dispatch_hook(None)

    return asyncio.run(scenario())


def test_the_next_turn_gets_the_recovered_results_as_evidence(tmp_path, monkeypatch):
    from gateway.session_continuity_context import recovered_continuity_note

    store, claimed = _booted_store(tmp_path, monkeypatch)
    note = recovered_continuity_note(store, "s")
    assert note.startswith("Before this conversation's earlier turn was interrupted")
    assert "task d-1: " + json.dumps({"answer": "done"}, ensure_ascii=False) in note
    assert "use them and do not dispatch the same tasks again" in note
    # A session with nothing recovered gets nothing, at the cost of one listing.
    assert recovered_continuity_note(store, "quiet") is None
    assert store.admissions.get(admission_id=claimed.admission_id).status == "unknown"  # the barrier never moved


def test_the_note_is_bounded_and_honest_about_what_it_shows(monkeypatch):
    from persistence.authority.checkpoints import Artifact
    from gateway import session_continuity
    from gateway.session_continuity_context import MAX_ARTIFACTS, MAX_NOTE_CHARS, MAX_RESULT_CHARS, recovered_continuity_note

    big = json.dumps({"answer": "x" * 5000}).encode()
    artifacts = tuple(Artifact(step=i, kind="child", name=f"d-{i}", value=big) for i in range(12)) + (
        Artifact(step=12, kind="child", name="d-bin", value=b"\xff\xfe not text"),
        Artifact(step=13, kind="child", name="d-raw", value=b"plain text, not json"))
    monkeypatch.setattr(session_continuity, "recovered_artifacts",
                        lambda store, root: [(SimpleNamespace(admission_id="a"), artifacts)])
    store = SimpleNamespace(lineage=SimpleNamespace(conversation_root=lambda session_id: session_id))
    note = recovered_continuity_note(store, "s")
    assert len(note) <= MAX_NOTE_CHARS
    # A value that is not text is named by its digest; one that is text but not JSON is shown as it is.
    small = tuple(Artifact(step=i, kind="child", name=n, value=v) for i, (n, v) in enumerate(
        [("d-bin", b"\xff\xfe not text"), ("d-raw", b"plain text, not json")]))
    monkeypatch.setattr(session_continuity, "recovered_artifacts", lambda store, root: [(None, small)])
    honest = recovered_continuity_note(store, "s")
    assert "not text; sha256 " in honest and "plain text, not json" in honest
    assert 0 < note.count("\n- task ") <= MAX_ARTIFACTS and "more recovered results" in note
    assert "x" * (MAX_RESULT_CHARS + 1) not in note  # every result is cut to its bound
    assert "…" in note.split("\n- task ")[1]  # a long result is cut, and the cut is marked
    # Every line is whole: no task line is cut in the middle by the note's own bound.
    assert all(line.endswith("]") or len(line) < MAX_RESULT_CHARS for line in note.split("\n")[1:] if "task" in line)


def test_a_compression_tip_finds_its_roots_recovered_results(tmp_path, monkeypatch):
    from persistence.conversation.sessions import NewSession
    from gateway.session_continuity_context import recovered_continuity_note

    store, _claimed = _booted_store(tmp_path, monkeypatch)
    # The agent runs on the lineage's tip after a compression; the lost turn and its plan belong to the root.
    store.sessions.create(NewSession(session_id="tip", source="cli", parent_session_id="s"))
    assert store.lineage.conversation_root("tip") == "s"
    assert "task d-1" in recovered_continuity_note(store, "tip")


def test_the_turn_prepare_hook_appends_the_note_and_never_fails_the_turn(monkeypatch):
    from gateway.run_turn_prepare import GatewayTurnPrepareMixin
    from gateway import session_continuity_context

    runner = SimpleNamespace(persistence=object())
    notes = []
    monkeypatch.setattr(session_continuity_context, "recovered_continuity_note", lambda store, session_id: "the note")
    asyncio.run(GatewayTurnPrepareMixin._hmwa_recovered_continuity_note(runner, SimpleNamespace(session_id="s"), notes))
    assert notes == ["the note"]
    # Nothing recovered: nothing appended. A store failure: logged, nothing appended, no exception.
    monkeypatch.setattr(session_continuity_context, "recovered_continuity_note", lambda store, session_id: None)
    asyncio.run(GatewayTurnPrepareMixin._hmwa_recovered_continuity_note(runner, SimpleNamespace(session_id="s"), notes))
    assert notes == ["the note"]

    def refuse(store, session_id):
        raise RuntimeError("store down")

    monkeypatch.setattr(session_continuity_context, "recovered_continuity_note", refuse)
    asyncio.run(GatewayTurnPrepareMixin._hmwa_recovered_continuity_note(runner, SimpleNamespace(session_id="s"), notes))
    assert notes == ["the note"]
