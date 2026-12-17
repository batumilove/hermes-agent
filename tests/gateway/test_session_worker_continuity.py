"""A managed worker's ``delegation.dispatch`` joins its claim's continuity plan: once the owner-side ledger handler
holds the dispatch, the delegation reaches the profile's dispatch hook under the store's home key, and no refused or
failed checkpoint raises into the worker's RPC."""

import os
from types import SimpleNamespace

import psutil
import pytest

from hermes_cli.process_identity import worker_birth
from persistence.authority.checkpoints import CheckpointStep
from persistence.core.errors import AuthorityRefusal
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle

HOME = "home-x"


def _claimed(handle, session_id="s"):
    """A live claim on ``session_id``: the owner's epoch and the admission row it claimed."""
    seed_session(handle, session_id, "cli")
    epoch = handle.runtime.begin_epoch(instance_id="owner")
    handle.admissions.admit(epoch=epoch, principal_id="p", session_id=session_id, request_id="req-1", payload={"text": "hi"})
    return epoch, handle.admissions.claim(epoch=epoch, session_id=session_id)


def _dispatch(delegation_id="d-1", session_id="s"):
    """A ``delegation.dispatch`` payload as a compute worker sends it, and the record the hook reads from it."""
    payload = dict(delegation_id=delegation_id, task={"goal": "inert"}, dispatched_at=1.0, parent_session_id=session_id,
                   session_key="", origin_ui_session_id="", origin_session_id="")
    record = {key: payload[key] for key in ("delegation_id", "parent_session_id", "origin_session_id", "session_key",
                                            "dispatched_at")} | {"_home": HOME}
    return payload, record


@pytest.fixture
def hooked(monkeypatch):
    """The handler's store: a fake ``worker_executions`` capturing ``dispatch_delegation`` under the home key
    ``home-x``, with every call the hook makes recorded after it."""
    from gateway import session_continuity

    calls = []
    store = SimpleNamespace(worker_executions=SimpleNamespace(
        dispatch_delegation=lambda **kwargs: calls.append(("ledger", kwargs))),
        scope=SimpleNamespace(hermes_home_key=HOME))
    child_dispatched = session_continuity.child_dispatched

    def spy(store, epoch, claims, record, resolve=lambda session_id: session_id, now=None, lock=None):
        calls.append(("hook", store, epoch, claims, dict(record)))
        return child_dispatched(store, epoch, claims, record, resolve, now, lock=lock)

    monkeypatch.setattr(session_continuity, "child_dispatched", spy)
    yield store, calls
    session_continuity.set_dispatch_hook(None)


def _persist(store, epoch, generation, payload):
    from gateway.session_worker_delegation import persist_worker_delegation

    return persist_worker_delegation(store, epoch=epoch, execution_id="worker", session_id="s", generation=generation,
                                     sequence=1, operation="delegation.dispatch", payload=payload,
                                     worker_pid=os.getpid(), worker_birth=worker_birth(psutil.Process()))


def test_a_worker_dispatch_joins_its_claims_plan_after_the_ledger_holds_it(tmp_path, hooked):
    from gateway.session_continuity import set_dispatch_hook
    from persistence.workers.delegations import WorkerDelegationPayload

    store, calls = hooked
    handle = storage_handle(tmp_path)
    epoch, claimed = _claimed(handle)
    claims = {"s": (claimed.admission_id, claimed.generation)}
    set_dispatch_hook(HOME, handle, epoch, claims)
    payload, record = _dispatch()
    assert _persist(store, epoch, claimed.generation, payload) == {"value": None}
    # The ledger took the dispatch as before, and only then did the hook see the record under the store's home key.
    ledger = calls[0][1]
    assert calls[0][0] == "ledger" and ledger["dispatch"] == WorkerDelegationPayload(payload)
    assert (ledger["epoch"], ledger["execution_id"], ledger["session_id"], ledger["generation"], ledger["sequence"]) == (
        epoch, "worker", "s", claimed.generation, 1)
    assert ledger["probe_refused"] is None
    assert calls[1] == ("hook", handle, epoch, claims, record)
    plan = handle.checkpoints.plan(admission_id=claimed.admission_id, owner_epoch=epoch, generation=claimed.generation)
    assert plan.steps == (CheckpointStep("child", "d-1"),)


def test_a_refused_checkpoint_is_logged_and_the_worker_rpc_still_answers(tmp_path, hooked, caplog):
    from gateway.session_continuity import set_dispatch_hook

    store, calls = hooked
    handle = storage_handle(tmp_path)
    epoch, claimed = _claimed(handle)
    # A claim at a generation the ledger does not hold is fenced: refused, logged, nothing written.
    set_dispatch_hook(HOME, handle, epoch, {"s": (claimed.admission_id, claimed.generation + 1)})
    with caplog.at_level("WARNING"):
        assert _persist(store, epoch, claimed.generation, _dispatch()[0]) == {"value": None}
    assert "stale_generation" in caplog.text
    assert [name for name, *_ in calls] == ["ledger", "hook"]
    for generation in (claimed.generation, claimed.generation + 1):
        assert handle.checkpoints.plan(admission_id=claimed.admission_id, owner_epoch=epoch, generation=generation) is None


def test_a_failed_checkpoint_is_logged_and_the_worker_rpc_still_answers(hooked, caplog):
    from gateway.session_continuity import set_dispatch_hook

    store, calls = hooked

    def fail(**kwargs):
        raise RuntimeError("storage down")

    set_dispatch_hook(HOME, SimpleNamespace(checkpoints=SimpleNamespace(extend=fail, register=fail)), 3, {"s": ("adm", 0)})
    with caplog.at_level("WARNING"):
        assert _persist(store, 3, 0, _dispatch()[0]) == {"value": None}
    assert "Continuity dispatch hook failed" in caplog.text
    # A store that names no profile: the record cannot be keyed, which is logged the same way.
    del store.scope
    with caplog.at_level("WARNING"):
        assert _persist(store, 3, 0, _dispatch()[0]) == {"value": None}
    assert caplog.text.count("Continuity dispatch hook failed") == 2
    # The first reached the hook's store; the second could not even key the record.
    assert [name for name, *_ in calls] == ["ledger", "hook", "ledger"]


def test_a_refused_ledger_dispatch_never_reaches_the_hook(tmp_path, hooked):
    from gateway.session_continuity import set_dispatch_hook

    store, calls = hooked
    handle = storage_handle(tmp_path)
    epoch, claimed = _claimed(handle)
    set_dispatch_hook(HOME, handle, epoch, {"s": (claimed.admission_id, claimed.generation)})

    def refusing(**kwargs):
        calls.append(("ledger", kwargs))
        raise AuthorityRefusal("permission_denied")

    store.worker_executions.dispatch_delegation = refusing
    with pytest.raises(AuthorityRefusal, match="permission_denied"):
        _persist(store, epoch, claimed.generation, _dispatch()[0])
    assert [name for name, *_ in calls] == ["ledger"]
    assert handle.checkpoints.plan(admission_id=claimed.admission_id, owner_epoch=epoch,
                                   generation=claimed.generation) is None
