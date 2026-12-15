"""The coordination repository and the raw holder run one post-response implementation on the bound store.

Production reaches the barrier verbs through ``store.coordination``; the holder carries the same verbs for
raw access. Both must write the bound profile's store and answer the same way, while only the repository
translates the store's failures into the contract's error family.
"""

import sqlite3

import pytest

from persistence import PersistenceError
from tests.fixtures.storage_holder import raw_holder

NOW = 1_800_000_000.0


def _receipt(session_key="session"):
    return dict(obligation_id="receipt", session_key=session_key, session_lineage="lineage", platform="telegram",
                chat_id="1", thread_id=None, content="final",
                actions=[{"action_kind": "after_response", "payload": {"step": 1}}, {"action_kind": "after_response"}])


def test_each_surface_drives_the_whole_barrier_on_its_own_store(backend, scope_a, scope_b):
    through_repository = backend.open(scope_a).coordination
    through_holder = raw_holder(backend.open(scope_b))
    for coord, key in ((through_repository, "repository-session"), (through_holder, "holder-session")):
        receipt = coord.create_final_delivery_and_barrier(**_receipt(key))
        assert coord.create_final_delivery_and_barrier(**_receipt(key)) == receipt
        assert coord.has_post_response_barrier(key, "lineage")
        assert coord.mark_final_delivery_attempting("receipt")
        assert coord.settle_final_delivery("receipt", delivered=True, expected_attempts=1)
        assert coord.is_final_delivery_delivered("receipt") and coord.is_final_delivery_finalizable("receipt")
        first, = coord.claim_ready_post_response_actions(now=NOW)
        assert (first.ordinal, first.claim_attempt) == (0, 1)
        assert coord.fail_post_response_action(first.action_key, claimed_attempt=1, error="transient", now=NOW)
        assert coord.list_ready_post_response_actions(now=NOW) == []
        retry, = coord.claim_ready_post_response_actions(now=NOW + 2)
        assert (retry.action_key, retry.claim_attempt) == (first.action_key, 2)
        assert not coord.complete_post_response_action(first.action_key, claimed_attempt=1, now=NOW + 2)
        assert coord.complete_post_response_action(retry.action_key, claimed_attempt=2, now=NOW + 2)
        second, = coord.claim_ready_post_response_actions(now=NOW + 2)
        assert second.ordinal == 1
        assert coord.complete_post_response_action(second.action_key, claimed_attempt=second.claim_attempt, now=NOW + 2)
        assert not coord.has_post_response_barrier(key, "lineage")
        assert [d["state"] for d in coord.get_post_response_barrier_diagnostics("receipt")] == ["done", "done"]
    # Each surface wrote its own profile's store.
    assert backend.open(scope_a).coordination.has_post_response_barrier("holder-session", "lineage") is False
    assert backend.open(scope_b).coordination.has_post_response_barrier("repository-session", "lineage") is False


def test_the_repository_answers_typed_failures_where_the_holder_answers_raw(backend, scope_a, scope_b):
    for scope in (scope_a, scope_b):
        raw_holder(backend.open(scope))._execute_write(lambda conn: conn.execute(
            """CREATE TRIGGER refuse_action BEFORE INSERT ON gateway_post_response_actions
               BEGIN SELECT RAISE(ABORT, 'injected write failure'); END"""))
    with pytest.raises(PersistenceError) as typed:
        backend.open(scope_a).coordination.create_final_delivery_and_barrier(**_receipt())
    assert isinstance(typed.value.__cause__, sqlite3.IntegrityError)
    with pytest.raises(sqlite3.IntegrityError, match="injected write failure"):
        raw_holder(backend.open(scope_b)).create_final_delivery_and_barrier(**_receipt())
    for scope in (scope_a, scope_b):
        with raw_holder(backend.open(scope))._read_ctx() as conn:
            assert conn.execute("SELECT COUNT(*) FROM delivery_obligations").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM gateway_post_response_actions").fetchone()[0] == 0


def test_a_failed_barrier_read_is_typed_through_the_repository_and_raw_through_the_holder(backend, scope_a, scope_b):
    for scope in (scope_a, scope_b):
        raw_holder(backend.open(scope))._execute_write(lambda conn: conn.execute("DROP TABLE gateway_post_response_actions"))
    with pytest.raises(PersistenceError) as typed:
        backend.open(scope_a).coordination.has_post_response_barrier("session", "lineage")
    assert isinstance(typed.value.__cause__, sqlite3.OperationalError)
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        raw_holder(backend.open(scope_b)).has_post_response_barrier("session", "lineage")
