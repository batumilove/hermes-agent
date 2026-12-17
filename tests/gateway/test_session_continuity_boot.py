"""Boot recovery runs the continuity pass: a lost turn's plan is advanced before any admission settles, the owner
registers its dispatch hook for the profile, and nothing of the admission moves."""

import asyncio
import contextlib
import json
import time
from types import SimpleNamespace

import pytest
from tests.fixtures.storage_seed import seed_session


def _lost_turn_with_a_completed_child(store, session_id, delegation_id, epoch, principal="p"):
    """Claim a turn on ``session_id`` under ``epoch``, register its plan with one child step, complete the child."""
    from persistence.authority.checkpoints import CheckpointStep
    from persistence.authority.coordination import OwnerStamp

    store.admissions.admit(epoch=epoch, principal_id=principal, session_id=session_id, request_id="req-1", payload={"text": "hi"})
    claimed = store.admissions.claim(epoch=epoch, session_id=session_id)
    store.checkpoints.register(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                               steps=[CheckpointStep("child", delegation_id)], expires_at=time.time() + 3600)
    store.coordination.record_delegation_dispatch(
        delegation_id=delegation_id, origin_session="agent:main:telegram:dm:1:s", origin_ui_session_id="",
        parent_session_id=session_id, dispatched_at=1.0, owner=OwnerStamp(pid=1, started_at=1), task={},
        origin_session_id=session_id)
    store.coordination.record_delegation_completion(
        delegation_id=delegation_id, state="completed", completed_at=2.0, event={}, result={"answer": "done"})
    return claimed


def test_boot_advances_a_lost_turns_plan_before_anything_settles_and_registers_the_hook(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    async def scenario():
        from gateway import session_continuity
        from gateway.config import GatewayConfig
        from gateway.run import GatewayRunner
        from gateway.session_authority import initialize_session_authority
        from gateway.session_continuity import set_dispatch_hook
        from persistence import UnknownExecution

        runner = GatewayRunner(GatewayConfig())
        try:
            first = await initialize_session_authority(runner, profile_id="default", instance_id="first")
            store = first.persistence
            seed_session(store, "s", "cli")
            claimed = _lost_turn_with_a_completed_child(store, "s", "d-1", first.epoch)
            # The first owner is lost: a new owner boots on the same store and runs the real boot recovery.
            second = await initialize_session_authority(runner, profile_id="default", instance_id="second")
            assert second.epoch > first.epoch
            assert second.persistence.admissions.get(admission_id=claimed.admission_id).status == "unknown"
            # The plan advanced over its verified evidence before anything settled: the child's result is an artifact.
            artifacts = store.checkpoints.artifacts(admission_id=claimed.admission_id, owner_epoch=first.epoch,
                                                    generation=claimed.generation)
            assert [(a.kind, a.name, a.value) for a in artifacts] == [("child", "d-1", json.dumps({"answer": "done"}).encode())]
            # The barrier is the person's still, and the owner registered its dispatch hook for this profile.
            with pytest.raises(UnknownExecution):
                second.persistence.admissions.claim(epoch=second.epoch, session_id="s")
            assert session_continuity._owners[store.scope.hermes_home_key][2] is second.claims
            # A claim the owner stamps is in its claim map for the hook, in the same step as its execution stamp.
            live = SimpleNamespace(event_stream=SimpleNamespace(lock=contextlib.nullcontext(), publish=lambda *a, **k: None),
                                   held_requests=set())
            monkeypatch.setattr(second, "_publish_pending", lambda ref: None)
            second._stamp_claim(SimpleNamespace(session_id="s"), live, {"admission_id": claimed.admission_id, "generation": 7,
                                                                        "payload": {"text": "hi"}})
            assert second.claims == {"s": (claimed.admission_id, 7)}
        finally:
            set_dispatch_hook(None)

    asyncio.run(scenario())


def test_boot_recovers_an_unattended_lost_turns_results_before_settling_it_interrupted(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    async def scenario():
        from gateway.config import GatewayConfig
        from gateway.run import GatewayRunner
        from gateway.session_authority import initialize_session_authority
        from gateway.session_continuity import set_dispatch_hook
        from gateway.session_continuity_context import recovered_continuity_note
        from persistence.authority.vocabulary import CRON_PRINCIPAL_ID

        runner = GatewayRunner(GatewayConfig())
        try:
            first = await initialize_session_authority(runner, profile_id="default", instance_id="first")
            store = first.persistence
            seed_session(store, "cron", "cli")
            claimed = _lost_turn_with_a_completed_child(store, "cron", "d-1", first.epoch, principal=CRON_PRINCIPAL_ID)
            # Nobody can resend a cron turn: boot settles it interrupted, after its plan recovered the child's result.
            second = await initialize_session_authority(runner, profile_id="default", instance_id="second")
            row = second.persistence.admissions.get(admission_id=claimed.admission_id)
            assert (row.status, row.outcome) == ("terminal", "interrupted")
            artifacts = store.checkpoints.artifacts(admission_id=claimed.admission_id, owner_epoch=first.epoch,
                                                    generation=claimed.generation)
            assert [a.value for a in artifacts] == [json.dumps({"answer": "done"}).encode()]
            # The next automation turn on that session is handed the evidence.
            assert "task d-1" in recovered_continuity_note(store, "cron")
        finally:
            set_dispatch_hook(None)

    asyncio.run(scenario())


def test_boot_goes_on_when_the_store_refuses_the_resume_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from gateway import session_continuity

    def refuse(store, epoch, *args, **kwargs):
        raise RuntimeError("store down")

    monkeypatch.setattr(session_continuity, "resume_recovered_plans", refuse)

    async def scenario():
        from gateway.config import GatewayConfig
        from gateway.run import GatewayRunner
        from gateway.session_authority import initialize_session_authority
        from gateway.session_continuity import set_dispatch_hook

        runner = GatewayRunner(GatewayConfig())
        try:
            authority = await initialize_session_authority(runner, profile_id="default", instance_id="first")
            assert authority.persistence is not None  # boot finished; the next boot retries the pass
        finally:
            set_dispatch_hook(None)

    asyncio.run(scenario())


def test_a_discard_resumes_the_lost_turns_plan_before_it_settles(tmp_path, monkeypatch):
    """A plan boot's budget deferred (or whose child finished after boot) is advanced by the person's own Discard,
    right before the admission turns terminal and its plan would be held published for good."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    async def scenario():
        from gateway.config import GatewayConfig
        from gateway.run import GatewayRunner
        from gateway.session_authority import initialize_session_authority
        from gateway.session_continuity import set_dispatch_hook
        import time as clock

        runner = GatewayRunner(GatewayConfig())
        try:
            first = await initialize_session_authority(runner, profile_id="default", instance_id="first")
            store = first.persistence
            seed_session(store, "s", "cli")
            store.admissions.admit(epoch=first.epoch, principal_id="p", session_id="s", request_id="req-1", payload={"text": "hi"})
            claimed = store.admissions.claim(epoch=first.epoch, session_id="s")
            from persistence.authority.checkpoints import CheckpointStep
            from persistence.authority.coordination import OwnerStamp

            store.checkpoints.register(epoch=first.epoch, admission_id=claimed.admission_id, generation=claimed.generation,
                                       steps=[CheckpointStep("child", "d-1")], expires_at=clock.time() + 3600)
            store.coordination.record_delegation_dispatch(
                delegation_id="d-1", origin_session="agent:main:telegram:dm:1:s", origin_ui_session_id="", parent_session_id="s",
                dispatched_at=1.0, owner=OwnerStamp(pid=1, started_at=1), task={}, origin_session_id="s")  # still running at boot
            second = await initialize_session_authority(runner, profile_id="default", instance_id="second")
            monkeypatch.setattr(second, "_resolved_unknown", lambda *a, **k: asyncio.sleep(0))  # no live session here
            assert store.admissions.get(admission_id=claimed.admission_id).status == "unknown"
            # The child finishes after boot; the person discards the lost turn: its result is recovered first.
            store.coordination.record_delegation_completion(delegation_id="d-1", state="completed", completed_at=2.0, event={},
                                                            result={"answer": "late"})
            await second.resolve_unknown_as_owner(SimpleNamespace(session_id="s"), claimed.admission_id, claimed.generation)
            assert store.admissions.get(admission_id=claimed.admission_id).status == "terminal"
            artifacts = store.checkpoints.artifacts(admission_id=claimed.admission_id, owner_epoch=first.epoch,
                                                    generation=claimed.generation)
            assert [(a.kind, a.value) for a in artifacts] == [("child", json.dumps({"answer": "late"}).encode())]
        finally:
            set_dispatch_hook(None)

    asyncio.run(scenario())
