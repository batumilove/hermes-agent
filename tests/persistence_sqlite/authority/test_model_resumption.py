"""Only a proved, unresolved wait at a lost owner may cross the FIFO barrier."""

import time
from types import SimpleNamespace

import pytest

from agent.model_wait import PendingTurn, current, model_wait, tool_round
from gateway.session_resumption import resume_waiting_turns
from persistence import AuthorityRefusal
from tests.persistence_sqlite.authority._checkpoint_support import (
    SESSION,
    child_step,
    claimed_with_follower,
    dispatch,
    effect_step,
    register_plan,
)


def key(row):
    return {k: row[k] for k in ("admission_id", "generation")}


def test_bounded_and_idempotent(seeded, monkeypatch):
    _, store, row = seeded(claimed_with_follower)
    wait = key(row)
    epoch = row["owner_epoch"]
    for attempt in range(3):
        store.checkpoints.model_wait(epoch=epoch, **wait, waiting=True)
        assert not store.checkpoints.resume_model_wait(epoch=epoch, **wait)
        previous = epoch
        epoch = store.runtime.begin_epoch(instance_id=f"reboot{attempt}")
        store.admissions.recover(epoch=epoch)
        with pytest.raises(AuthorityRefusal):
            store.checkpoints.resume_model_wait(epoch=previous, **wait)
        monkeypatch.delenv("HERMES_UNATTENDED_RESUME", raising=False)
        resume_waiting_turns(store, epoch)
        assert store.admissions.list(session_id=SESSION)[0].status == "unknown"
        monkeypatch.setenv("HERMES_UNATTENDED_RESUME", "1")
        resume_waiting_turns(store, epoch)
        resume_waiting_turns(store, epoch)
        head, follower = store.admissions.list(session_id=SESSION)
        assert head.admission_id == row["admission_id"] and follower.status == "queued"
        if attempt == 2:
            assert head.status == "unknown"
            return
        assert head.status == "queued"
        claimed = store.admissions.claim(epoch=epoch, session_id=SESSION)
        assert claimed.generation > wait["generation"]
        wait["generation"] = claimed.generation


@pytest.mark.parametrize(
    "scenario",
    [
        "stop",
        "stop-before",
        "finished",
        "mutation",
        "unknown-tool",
        "approval",
        "child",
        "untracked-child",
        "pending-child",
        "expired",
        "effect",
        "model-only",
        "missing-read",
        "changed-input",
        "streamed",
    ],
)
def test_resumption_fences(seeded, scenario):
    def seed(db, epoch):
        row = claimed_with_follower(db, epoch)
        repo = db.store.checkpoints
        claim = dict(epoch=epoch, **key(row))
        if scenario in ("child", "pending-child", "effect", "expired"):
            step = (
                effect_step("send", b"receipt")
                if scenario == "effect"
                else child_step("child")
            )
            now = time.time()
            deadline = now - 1 if scenario == "expired" else now + 300
            register_plan(db, row, [step], expires=deadline, now=now - 5)
            if scenario == "child":
                dispatch(
                    db.store, "child", state="completed", result={"answer": "verified"}
                )
        if scenario == "stop-before":
            repo.prevent_resumption(**claim)
        if scenario in ("mutation", "unknown-tool", "approval", "missing-read"):
            turn = PendingTurn(repo, claim, SESSION)
            token = current.set(turn)
            try:
                agent = SimpleNamespace(session_id=SESSION)
                name = {
                    "missing-read": "read_file",
                    "mutation": "write_file",
                    "approval": "clarify",
                }.get(scenario, "other")
                with tool_round(
                    agent, [SimpleNamespace(function=SimpleNamespace(name=name))]
                ):
                    pass
                if not turn.eligible:
                    return row
            finally:
                current.reset(token)
        repo.model_wait(**claim, waiting=True, children=int("child" in scenario))
        if scenario == "changed-input":
            repo._store.holder()._execute_write(
                lambda conn: conn.execute(
                    "UPDATE session_admissions SET payload_json='{}' WHERE admission_id=?",
                    (row["admission_id"],),
                )
            )
        if scenario == "streamed":
            from agent.stream_delivery import StreamDeliveryMixin

            class Stream(StreamDeliveryMixin):
                stream_delta_callback = staticmethod(lambda text: None)
                _stream_callback = None
                _pending_model_turn = PendingTurn(repo, claim, SESSION)

            stream = Stream()
            assert stream._deliver_to_stream_callbacks("visible")
        if scenario == "stop":
            repo.prevent_resumption(**claim)
        if scenario == "finished":
            repo.model_wait(**claim, waiting=False)
        return row

    _, store, row = seeded(seed)
    epoch = store.runtime.begin_epoch(instance_id="next")
    store.admissions.recover(epoch=epoch)
    from gateway.session_continuity import resume_admission_plan

    resume_admission_plan(store, epoch, **key(row))
    allowed = scenario in ("child", "model-only")
    assert store.checkpoints.resume_model_wait(epoch=epoch, **key(row)) is allowed
    assert store.admissions.list(session_id=SESSION)[0].status == (
        "queued" if allowed else "unknown"
    )


def test_revalidate_after_queue_before_restoring_evidence(seeded):
    _, store, row = seeded(claimed_with_follower)
    repo = store.checkpoints
    repo.model_wait(epoch=row["owner_epoch"], **key(row), waiting=True)
    epoch = store.runtime.begin_epoch(instance_id="after")
    store.admissions.recover(epoch=epoch)
    assert repo.resume_model_wait(epoch=epoch, **key(row))
    claimed = store.admissions.claim(epoch=epoch, session_id=SESSION)
    claim = dict(
        epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation
    )
    assert repo.resumed_evidence(**claim) == ((),)
    repo._store.holder()._execute_write(
        lambda conn: conn.execute(
            "UPDATE session_admissions SET principal_id='changed' WHERE admission_id=?",
            (claimed.admission_id,),
        )
    )
    with pytest.raises(AuthorityRefusal, match="admission_conflict"):
        repo.resumed_evidence(**claim)


@pytest.mark.parametrize("recorded", [True, False])
def test_read_evidence_required_and_restored_atomically(seeded, recorded):
    from agent.continuity_reads import _step_name
    from gateway.session_resumption import _restore
    from tests.persistence_sqlite.authority._checkpoint_support import read_step

    args = {"path": "inventory.txt"}
    name = _step_name("read_file", args)
    assert name is not None
    step = read_step(name)

    def seed(db, epoch):
        row = claimed_with_follower(db, epoch)
        claim = dict(epoch=epoch, **key(row))
        now = time.time()
        register_plan(db, row, [step], now=now, expires=now + 3600)
        if recorded:
            db.store.checkpoints.record_read(
                **claim, step=step, value=b"original", now=now
            )
        db.store.checkpoints.model_wait(**claim, waiting=True)
        return row

    _, store, row = seeded(seed)
    epoch = store.runtime.begin_epoch(instance_id="after")
    store.admissions.recover(epoch=epoch)
    repo = store.checkpoints
    assert repo.resume_model_wait(epoch=epoch, **key(row)) is recorded
    if not recorded:
        return
    claimed = store.admissions.claim(epoch=epoch, session_id=SESSION)
    turn = PendingTurn(
        repo,
        dict(
            epoch=epoch,
            admission_id=claimed.admission_id,
            generation=claimed.generation,
        ),
        SESSION,
    )
    _restore(turn)
    turn.eligible = False
    assert turn.before_tool("read_file", args) == "original"
    assert turn.before_tool("read_file", args) is None
    repo.prevent_resumption(epoch=epoch, **key(row))
    repo._store.holder()._execute_write(
        lambda conn: conn.execute(
            "UPDATE checkpoint_steps SET value=? WHERE admission_id=?",
            (b"changed", claimed.admission_id),
        )
    )
    with pytest.raises(AuthorityRefusal, match="admission_conflict"):
        _restore(turn)


@pytest.mark.parametrize("action", ["spawn", "continue", "", " SPAWN "])
def test_delegation_is_counted_and_recovery_blocks_repeat(action):
    import json

    turn = PendingTurn(SimpleNamespace(model_wait=lambda **kw: None), {}, SESSION)
    token = current.set(turn)
    args = {"action": action}
    fn = SimpleNamespace(name="delegate_task", arguments=json.dumps(args))
    try:
        with tool_round(
            SimpleNamespace(session_id=SESSION), [SimpleNamespace(function=fn)]
        ):
            assert turn.children == 1 and turn.eligible
            assert turn.before_tool(fn.name, args) is None
            turn.recovered_child = True
            assert (
                "already completed"
                in json.loads(turn.before_tool(fn.name, args))["error"]
            )
    finally:
        current.reset(token)


@pytest.mark.parametrize("name", ["web_search", "browser_console", "vision_analyze"])
def test_external_reads_do_not_arm(name):
    turn = PendingTurn(None, {}, SESSION)
    token = current.set(turn)
    try:
        with tool_round(
            SimpleNamespace(session_id=SESSION),
            [SimpleNamespace(function=SimpleNamespace(name=name))],
        ):
            assert not turn.eligible
    finally:
        current.reset(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["uninterrupted", "stop", "hold_error", "wait_error", "cancel"])
async def test_stop_survives_queue_hold_failure_and_owner_loss(seeded, monkeypatch, action):
    """A rejected hold cannot turn an accepted Stop into an unattended retry."""
    import asyncio
    from gateway import session_managed_worker
    from gateway.session_authority import LiveSession, SessionAuthority
    from gateway.session_contract import SessionActor, SessionRef

    monkeypatch.setenv("HERMES_UNATTENDED_RESUME", "1")
    _, store, row = seeded(claimed_with_follower)
    epoch, generation = row["owner_epoch"], row["generation"]
    store.checkpoints.model_wait(epoch=epoch, **key(row), waiting=True)
    authority = SessionAuthority(
        SimpleNamespace(_draining=False), profile_id="owned",
        instance_id="owner", epoch=epoch, persistence=store,
    )
    authority.sessions[SESSION] = LiveSession(None, "route")
    authority.claims[SESSION] = (row["admission_id"], generation)
    authority.executing[SESSION] = generation
    actor = SessionActor("human", "owned", frozenset({"session:control"}), "cli")
    ref = SessionRef("owned", SESSION)
    events = []
    agent = SimpleNamespace(hard_interrupt=lambda: events.append("stop"))
    authority.adopted[SESSION] = (generation, agent)

    def arm_hold(stopped):
        assert stopped is True
        events.append("hold")
        if action == "hold_error":
            raise RuntimeError("hold_error")

    async def wait_for_hold(*_):
        events.append("wait")
        if action == "wait_error":
            raise RuntimeError("wait_error")
        if action == "cancel":
            raise asyncio.CancelledError

    monkeypatch.setattr(session_managed_worker, "wait_for_hold_stop", wait_for_hold)
    if action != "uninterrupted":
        stop = authority.interrupt(actor, ref, generation, on_stopped=arm_hold)
        if action == "stop":
            await stop
        elif action == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await stop
        else:
            with pytest.raises(RuntimeError, match=action):
                await stop
        assert events == (["stop", "hold"] if action == "hold_error" else ["stop", "hold", "wait"])

    successor = store.runtime.begin_epoch(instance_id="successor")
    store.admissions.recover(epoch=successor)
    resume_waiting_turns(store, successor)
    head, follower = store.admissions.list(session_id=SESSION)
    assert head.admission_id == row["admission_id"] and follower.status == "queued"
    assert head.status == ("queued" if action == "uninterrupted" else "unknown")
