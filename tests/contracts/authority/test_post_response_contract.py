"""Final response receipts preserve ordered, profile-bound, generation-fenced work."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from persistence.authority.coordination import OBLIGATION_RETENTION_SECONDS


def delivery(**overrides):
    return dict(obligation_id="receipt", session_key="private-key", session_lineage="private-lineage",
                platform="slack", chat_id="C1", thread_id="T1", content="response",
                actions=[{"kind": "after_response", "payload": {"step": [1]}}, {"kind": "finalize_turn"}],
                **overrides)


def test_receipt_retry_validates_the_whole_immutable_barrier(backend, scope_a, scope_b):
    coord = backend.open(scope_a).coordination
    spec = delivery(turn_token="turn-1")
    receipt = coord.create_final_delivery_and_barrier(**spec)
    assert coord.mark_final_delivery_attempting(receipt.obligation_id)
    first = coord.claim_ready_post_response_actions()[0]
    assert coord.create_final_delivery_and_barrier(**spec) == receipt
    assert coord.list_delivery_obligations()[0]["attempts"] == 1
    assert coord.get_post_response_barrier_diagnostics("receipt")[0]["state"] == "running"
    for replacement in ({"turn_token": "turn-2"}, {"turn_token": None},
                        {"content": "different"}, {"session_lineage": "other"}, {"actions": []},
                        {"actions": [{"kind": "after_response", "payload": {"step": [2]}}]}):
        with pytest.raises(ValueError, match="does not match retry"):
            coord.create_final_delivery_and_barrier(**{**spec, **replacement})
    assert coord.complete_post_response_action(first.action_key, claimed_attempt=first.claim_attempt)
    assert coord.has_post_response_barrier("different-key", "private-lineage")
    assert not backend.open(scope_b).coordination.has_post_response_barrier("private-key", "private-lineage")
    spec["actions"][0]["payload"]["step"].append(2)
    assert first.payload == {"step": [1]}


def test_invalid_action_leaves_neither_a_receipt_nor_partial_actions(backend, scope_a):
    coord = backend.open(scope_a).coordination
    spec = delivery()
    spec["actions"].append({"kind": ""})
    with pytest.raises(ValueError):
        coord.create_final_delivery_and_barrier(**spec)
    assert coord.list_delivery_obligations() == ()
    assert coord.get_post_response_barrier_diagnostics("receipt") == []
    assert not coord.has_post_response_barrier("private-key", "private-lineage")


def test_actions_are_ordered_and_only_the_current_claim_can_finish(backend, scope_a):
    coord = backend.open(scope_a).coordination
    coord.create_final_delivery_and_barrier(**delivery())
    first = coord.claim_ready_post_response_actions(now=100)[0]
    assert first.ordinal == 0 and first.claim_attempt == 1
    assert coord.claim_ready_post_response_actions(now=100) == []
    assert not coord.complete_post_response_action(first.action_key, claimed_attempt=0)
    assert not coord.complete_post_response_action(first.action_key, claimed_attempt=1, owner_pid=-1)
    assert coord.fail_post_response_action(first.action_key, claimed_attempt=1, error="private-key", now=100)
    diagnostic = coord.get_post_response_barrier_diagnostics("receipt")[0]
    assert diagnostic["last_error"].startswith("sha256:") and "private-key" not in repr(diagnostic)
    assert coord.list_ready_post_response_actions(now=100) == []
    retry = coord.claim_ready_post_response_actions(now=101)[0]
    assert retry.claim_attempt == 2
    assert not coord.fail_post_response_action(first.action_key, claimed_attempt=1)
    assert not coord.complete_post_response_action(first.action_key, claimed_attempt=1)
    assert coord.complete_post_response_action(retry.action_key, claimed_attempt=2)
    assert coord.list_ready_post_response_actions(now=102) == []
    assert not coord.post_response_finalization_ready("private-key", "private-lineage")
    assert coord.mark_final_delivery_attempting("receipt")
    assert not coord.mark_final_delivery_attempting("receipt")
    assert not coord.settle_final_delivery("receipt", delivered=True, expected_attempts=0)
    assert coord.settle_final_delivery("receipt", delivered=True, expected_attempts=1)
    assert coord.is_final_delivery_delivered("receipt")
    assert coord.post_response_finalization_ready("private-key", "private-lineage")
    final = coord.claim_ready_post_response_actions(now=103)[0]
    assert final.ordinal == 1
    assert coord.complete_post_response_action(final.action_key, claimed_attempt=final.claim_attempt)
    assert not coord.has_post_response_barrier("private-key", "private-lineage")


@pytest.mark.parametrize("error,finalizable", [(None, False), ("chat not found", True), ("bot blocked", True),
                                             ("flood_control:12", False), ("flood_control:nan", False)])
def test_finalization_requires_delivery_or_a_permanently_dead_target(backend, scope_a, error, finalizable):
    coord = backend.open(scope_a).coordination
    spec = delivery()
    spec["actions"] = [{"kind": "finalize_turn"}]
    coord.create_final_delivery_and_barrier(**spec)
    assert not coord.settle_final_delivery("receipt", delivered=True)
    assert coord.mark_final_delivery_attempting("receipt")
    assert coord.settle_final_delivery("receipt", delivered=False, error="private failure", operational_error=error)
    assert not coord.is_final_delivery_delivered("receipt")
    assert coord.is_final_delivery_finalizable("receipt") is finalizable
    assert coord.post_response_finalization_ready("private-key", "private-lineage") is finalizable
    assert bool(coord.list_ready_post_response_actions()) is finalizable
    assert "private failure" not in repr(coord.list_delivery_obligations())


def test_blocked_actions_keep_the_barrier_and_receipt_during_pruning(backend, scope_a):
    coord = backend.open(scope_a).coordination
    coord.create_final_delivery_and_barrier(**delivery())
    assert coord.mark_final_delivery_attempting("receipt")
    assert coord.settle_final_delivery("receipt", delivered=True)
    first = coord.claim_ready_post_response_actions(now=100, max_attempts=1)[0]
    assert coord.fail_post_response_action(first.action_key, claimed_attempt=1, max_attempts=1, now=100)
    coord.prune_delivery_obligations(now=coord.list_delivery_obligations()[0]["updated_at"] + OBLIGATION_RETENTION_SECONDS + 1)
    assert coord.list_delivery_obligations()[0]["obligation_id"] == "receipt"
    assert coord.get_post_response_barrier_diagnostics("receipt")[0]["state"] == "blocked"
    assert coord.has_post_response_barrier("private-key", "private-lineage")
    assert coord.claim_ready_post_response_actions(now=1000) == []


def test_concurrent_claimers_share_one_action_generation(backend, scope_a):
    coord = backend.open(scope_a).coordination
    coord.create_final_delivery_and_barrier(**delivery())
    with ThreadPoolExecutor(max_workers=4) as executor:
        claims = list(executor.map(lambda _: coord.claim_ready_post_response_actions(), range(4)))
    assert len([action for batch in claims for action in batch]) == 1


def test_reclaims_a_prior_process_incarnation_without_accepting_its_completion(backend, scope_a, monkeypatch):
    coord = backend.open(scope_a).coordination
    coord.create_final_delivery_and_barrier(**delivery())
    first = coord.claim_ready_post_response_actions()[0]
    # Same PID, different start stamp: the old process no longer owns this action.
    monkeypatch.setattr("gateway.status.get_process_start_time", lambda _pid: (first.owner_started_at or 0) + 1)
    monkeypatch.setattr("gateway.status._pid_exists", lambda _pid: True)
    ready = coord.list_ready_post_response_actions()
    assert len(ready) == 1 and ready[0].attempts == 1
    retry = coord.claim_ready_post_response_actions()[0]
    assert retry.attempts == 2
    assert not coord.complete_post_response_action(first.action_key, claimed_attempt=first.claim_attempt,
                                                  owner_pid=first.owner_pid, owner_started_at=first.owner_started_at)
    assert coord.complete_post_response_action(retry.action_key, claimed_attempt=retry.claim_attempt,
                                               owner_pid=retry.owner_pid, owner_started_at=retry.owner_started_at)
