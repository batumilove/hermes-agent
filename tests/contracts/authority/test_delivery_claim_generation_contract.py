"""Recovery snapshots can refund only the exact unconsumed delivery claim."""

import json

import pytest

from persistence.authority.coordination import OwnerStamp, RecordedOwner, RetryDue

OLD = OwnerStamp(11, 111)
ME = OwnerStamp(22, 222)


def record(coord):
    coord.record_delivery_obligation(
        obligation_id="receipt", session_key="key", platform="slack", chat_id="C1", thread_id=None,
        content="reply", owner=OLD, routing_metadata={"nested": {"value": 1}}, patience_s=0,
    )


def cancellation(claim):
    return {"obligation_id": claim.obligation_id, "attempts": claim.attempts, "adopted": claim.adopted,
            "_prior_state": claim.prior_state, "_prior_owner_pid": claim.prior_owner.pid,
            "_prior_owner_started_at": claim.prior_owner.started_at, "_prior_last_error": claim.prior_last_error,
            "_prior_updated_at": claim.prior_updated_at}


@pytest.mark.parametrize("flood", [False, True])
def test_recovery_context_restores_the_prior_owner_and_attempt_budget(backend, scope_a, scope_b, monkeypatch, flood):
    monkeypatch.setattr("time.time", lambda: 100.0)
    coord = backend.open(scope_a).coordination
    record(coord)
    if flood:
        coord.mark_obligation_failed(obligation_id="receipt", error="flood_control:30")
    prior = coord.list_delivery_obligations()[0]
    claim = coord.sweep_recoverable_obligations(
        owner=ME, dead_owners=frozenset({RecordedOwner(11, 111)}), now=101, include_recovery_context=True)[0]
    assert claim.routing_metadata == {"nested": {"value": 1}}
    claim.routing_metadata["nested"]["value"] = 2
    assert json.loads(coord.list_delivery_obligations()[0]["routing_metadata"]) == {"nested": {"value": 1}}
    assert claim.adopted is flood
    assert backend.open(scope_b).coordination.release_recoverable_obligation_claims([cancellation(claim)], owner=ME) == 0
    assert coord.release_recoverable_obligation_claims([cancellation(claim)], owner=OLD) == 0
    assert coord.release_recoverable_obligation_claims([cancellation(claim)], owner=ME, patience_s=0) == 1
    assert coord.list_delivery_obligations()[0] == prior


def test_stale_claim_cannot_settle_or_rewind_a_new_generation(backend, scope_a, monkeypatch):
    monkeypatch.setattr("time.time", lambda: 100.0)
    coord = backend.open(scope_a).coordination
    record(coord)
    first = coord.sweep_recoverable_obligations(
        owner=ME, dead_owners=frozenset({RecordedOwner(11, 111)}), now=101, include_recovery_context=True)[0]
    assert coord.transition_delivery_obligation(obligation_id="receipt", state="failed", error="network",
                                                owner=ME, expected_attempts=first.attempts)
    candidate = coord.list_runtime_retry_candidates("slack", owner=ME)[0]
    retry = coord.sweep_failed_obligations_for_runtime(
        "slack", owner=ME, now=102, due=[RetryDue(candidate.obligation_id, candidate.updated_at, candidate.last_error,
                                               candidate.attempts, 101)], include_recovery_context=True)[0]
    assert retry.prior_state == "failed" and retry.prior_last_error == "network"
    assert retry.attempts == first.attempts + 1
    assert not coord.transition_delivery_obligation(obligation_id="receipt", state="delivered", owner=ME,
                                                   expected_attempts=first.attempts)
    assert coord.release_recoverable_obligation_claims([cancellation(first)], owner=ME) == 0
    assert coord.transition_delivery_obligation(obligation_id="receipt", state="delivered", owner=ME,
                                               expected_attempts=retry.attempts)
    assert coord.release_recoverable_obligation_claims([cancellation(retry)], owner=ME) == 0
    assert not coord.transition_delivery_obligation(obligation_id="receipt", state="attempting", owner=ME,
                                                   expected_attempts=retry.attempts)
    with pytest.raises(ValueError):
        coord.transition_delivery_obligation(obligation_id="receipt", state="bad")
    with pytest.raises(ValueError):
        coord.transition_delivery_obligation(obligation_id="receipt", state="failed", expected_attempts=retry.attempts)
