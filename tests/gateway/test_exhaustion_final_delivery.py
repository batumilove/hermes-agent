"""An overflow replay preserves the fresh route and delivers its own durable notice."""

import asyncio

import pytest

from tests.fixtures.storage_holder import raw_holder
from tests.gateway.test_post_response_delivery import (
    CaptureSlackAdapter,
    _close_runner,
    _deliver,
    _entry,
    _runner,
    _source,
    phase2_env as _shared_phase2_env,
)


@pytest.fixture(name="phase2_env")
def receipt_home(tmp_path, monkeypatch):
    return _shared_phase2_env.__wrapped__(tmp_path, monkeypatch)


@pytest.mark.asyncio
async def test_replayed_overflow_delivers_both_notices_without_rebinding_ended_sessions(phase2_env):
    adapter = CaptureSlackAdapter()
    runner = _runner(phase2_env, adapter)
    source = _source()
    original = _entry(runner, source).session_id
    executed = []

    async def overflow(**kwargs):
        executed.append(kwargs["session_id"])
        assert len(executed) <= 2, "an exhausted replay must not replay again"
        return {
            "final_response": "context too long",
            "failed": True,
            "compression_exhausted": True,
            "session_id": kwargs["session_id"],
            "messages": [],
            "api_calls": 1,
        }

    runner._run_agent.side_effect = overflow
    try:
        event = await _deliver(adapter, source, message_id="overflow-request")
        pending = list(adapter._session_tasks.values())
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending), timeout=10)
        assert len(adapter.sent) == 2, "each failed attempt owes its reset notice"
        assert all("auto-reset" in content.lower() for _, content, _, _ in adapter.sent)
        assert executed[0] == original and executed[1] != original
        fresh = _entry(runner, source).session_id
        assert fresh not in executed, "finalization must retain the last reset's fresh route"
        assert event.message_id == "overflow-request"
        assert event.ledger_message_id is None, "the original delivery identity must survive requeueing"
        with raw_holder(runner.session_store.persistence)._read_ctx() as conn:
            receipts = conn.execute("SELECT state FROM delivery_obligations").fetchall()
            sessions = conn.execute("SELECT id, end_reason FROM sessions ORDER BY started_at").fetchall()
        assert [row[0] for row in receipts] == ["delivered", "delivered"]
        assert [(row[0], row[1]) for row in sessions] == [
            (executed[0], "session_reset"), (executed[1], "session_reset"), (fresh, None),
        ]
    finally:
        _close_runner(runner)
