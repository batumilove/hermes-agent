"""Readiness and claim share one bounded scan over the action table.

Both page past live running owners to reach due work behind them, claim only what is due or what a dead
owner left, and warn once when live rows saturate the scan before the limit is met.
"""

import logging
import os

import pytest

from persistence.sqlite.authority.post_response import SessionPostResponseMixin
from tests.fixtures.storage_holder import raw_holder

NOW = 1_800_000_000.0
LIVE_OWNER, DEAD_OWNER = 999_001, 999_002


@pytest.fixture
def small_pages(monkeypatch):
    monkeypatch.setattr(SessionPostResponseMixin, "_POST_RESPONSE_SCAN_PAGE_SIZE", 2)


def _seed(coord, count):
    """``count`` one-action receipts, ``scan-000`` to ``scan-<count - 1>``."""
    for number in range(count):
        coord.create_final_delivery_and_barrier(
            obligation_id=f"scan-{number:03d}", session_key=f"session-{number}", platform="telegram", chat_id="1",
            thread_id=None, content="final", actions=[{"action_kind": "after_response", "payload": {}}])


def _running_under(store, owner, *, before=None):
    """Mark every action, or those before obligation ``before``, ``running`` under ``owner``."""
    raw_holder(store)._execute_write(lambda conn: conn.execute(
        "UPDATE gateway_post_response_actions SET state='running', owner_pid=?, owner_started_at=1 "
        "WHERE (? IS NULL OR obligation_id < ?)", (owner, before, before)))


def _alive_pids(monkeypatch, coord, *pids):
    monkeypatch.setattr(coord, "_post_response_owner_alive", lambda pid, _started: pid in pids)


def test_both_scans_page_past_live_owners_to_due_and_reclaimable_work(backend, scope_a, monkeypatch, small_pages):
    monkeypatch.setattr(SessionPostResponseMixin, "_POST_RESPONSE_SCAN_CAP", 7)
    store = backend.open(scope_a)
    coord = store.coordination
    _seed(coord, 6)
    # Two pages of live rows, then a dead owner's row, then due fresh work.
    _running_under(store, LIVE_OWNER, before="scan-005")
    raw_holder(store)._execute_write(lambda conn: conn.execute(
        "UPDATE gateway_post_response_actions SET owner_pid=? WHERE obligation_id='scan-004'", (DEAD_OWNER,)))
    _alive_pids(monkeypatch, coord, LIVE_OWNER, os.getpid())

    ready = coord.list_ready_post_response_actions(now=NOW)
    assert [(a.obligation_id, a.state, a.owner_pid) for a in ready] == [
        ("scan-005", "pending", None), ("scan-004", "running", DEAD_OWNER)]
    # Due fresh work is claimed first; the dead owner's row follows only once the first is this process's.
    claimed, = coord.claim_ready_post_response_actions(limit=1, now=NOW)
    assert (claimed.obligation_id, claimed.claim_attempt) == ("scan-005", 1)
    reclaimed, = coord.claim_ready_post_response_actions(now=NOW)
    assert (reclaimed.obligation_id, reclaimed.attempts) == ("scan-004", 1)
    assert coord.list_ready_post_response_actions(now=NOW) == []
    assert coord.claim_ready_post_response_actions(now=NOW) == []


@pytest.mark.parametrize("operation, label", [
    ("list_ready_post_response_actions", "ready"), ("claim_ready_post_response_actions", "claim")])
def test_a_scan_saturated_by_live_owners_warns_once_and_takes_nothing(backend, scope_a, monkeypatch, small_pages,
                                                                      caplog, operation, label):
    monkeypatch.setattr(SessionPostResponseMixin, "_POST_RESPONSE_SCAN_CAP", 5)
    store = backend.open(scope_a)
    coord = store.coordination
    _seed(coord, 6)
    _running_under(store, LIVE_OWNER)
    _alive_pids(monkeypatch, coord, LIVE_OWNER)
    with caplog.at_level(logging.WARNING):
        assert getattr(coord, operation)(limit=1, now=NOW) == []
    assert [record.getMessage() for record in caplog.records] == [
        f"post-response {label} scan saturated bounded cap (5)"]
