"""P3 tests: judge rigor (partial progress, unavailable evidence, transport failures)
and production-like multi-goal workloads (concurrency, long turns, interruption, restart)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.run_goal_continuation import recover_pending_goal_continuations
from gateway.session import SessionEntry, SessionSource, build_session_key
from hermes_cli.goals import manager as goals
from hermes_cli.goals.manager import (
    DEFAULT_MAX_CONSECUTIVE_TRANSPORT_FAILURES,
    GoalManager,
    _parse_judge_response,
    judge_goal,
)


@pytest.fixture
def isolated_homes(tmp_path, monkeypatch):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    home_a = tmp_path / "profile-a"
    home_b = tmp_path / "profile-b"
    home_a.mkdir()
    home_b.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home_a))
    token = set_hermes_home_override(str(home_a))
    goals._DB_CACHE.clear()
    goals._get_session_db()
    yield home_a, home_b
    try:
        reset_hermes_home_override(token)
    except Exception:
        pass
    goals._DB_CACHE.clear()


def test_auxiliary_client_import_failure_counts_as_transport_failure_and_pauses(isolated_homes):
    """Unavailable auxiliary client must set transport_failed=True and auto-pause instead of
    burning the entire turn budget."""
    import builtins

    real_import = builtins.__import__

    def _block_aux(name, *args, **kwargs):
        if name == "agent.auxiliary_client":
            raise ImportError("auxiliary client disabled")
        return real_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=_block_aux):
        verdict, _reason, parse_failed, wait_dir, transport_failed = judge_goal(
            "complete deployment", "step 1 done"
        )
    assert verdict == "continue"
    assert parse_failed is False
    assert wait_dir is None
    assert transport_failed is True

    mgr = GoalManager("sess-aux-import-fail", default_max_turns=20)
    mgr.set("complete deployment")
    with patch("builtins.__import__", side_effect=_block_aux):
        last_dec = None
        for i in range(DEFAULT_MAX_CONSECUTIVE_TRANSPORT_FAILURES):
            last_dec = mgr.evaluate_after_turn(f"attempt {i}")
    assert last_dec is not None
    assert last_dec["status"] == "paused"
    assert last_dec["should_continue"] is False
    assert mgr.state.turns_used == DEFAULT_MAX_CONSECUTIVE_TRANSPORT_FAILURES


@pytest.mark.parametrize(
    "raw_reply",
    [
        '{"verdict": "partially_done", "done": true, "reason": "step 1 of 3 complete"}',
        '{"verdict": "in_progress", "done": true, "reason": "still running"}',
        '{"verdict": "unknown_status", "reason": "could not verify"}',
        "Looks done to me, though tests were not run.",
        "",
    ],
)
def test_parse_judge_response_never_accepts_ambiguous_or_non_json_as_done(raw_reply):
    verdict, _reason, _parse_failed, _wait = _parse_judge_response(raw_reply)
    assert verdict != "done"


def test_judge_prompt_explicitly_guards_partial_progress_unavailable_evidence_and_transport_errors(isolated_homes):
    """Verify the prompt sent to call_llm instructs the judge never to mark partial progress,
    unavailable evidence, or transport/tool failures as DONE."""
    captured: list[list[dict[str, str]]] = []

    def fake_call_llm(*, task, messages, **kwargs):
        captured.append(messages)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"verdict":"continue","reason":"partial"}'))]
        )

    with patch("agent.auxiliary_client.call_llm", side_effect=fake_call_llm):
        verdict, *_ = judge_goal("verify all tests pass", "I started running tests but hit a 503 timeout")

    assert verdict == "continue"
    assert len(captured) == 1
    sys_prompt = captured[0][0]["content"].lower()
    assert "partial" in sys_prompt
    assert "evidence" in sys_prompt
    assert "transport" in sys_prompt or "timeout" in sys_prompt


def test_check_blocker_never_accepts_transport_or_parse_failure_as_cleared(isolated_homes):
    sid = "sess-blocker-transport"
    mgr = GoalManager(sid)
    mgr.set("deploy after approval")
    with patch(
        "hermes_cli.goals.manager.judge_goal",
        return_value=("needs_user", "approve production deploy", False, None, False),
    ):
        dec = mgr.evaluate_after_turn("waiting for approval")
    assert dec["status"] == "paused"
    assert mgr.awaiting_user()

    # Transport error during check_blocker -> stays paused, never cleared/done
    with patch(
        "hermes_cli.goals.manager.judge_goal",
        return_value=("continue", "judge error: TimeoutError", False, None, True),
    ) as judge:
        dec2 = mgr.check_blocker("Checking.", user_message="I approve.")
    judge.assert_called_once()
    assert dec2["status"] == "paused"
    assert dec2["should_continue"] is False


class _WorkloadRunner(GatewayRunner):
    persistence: object = None


@pytest.mark.asyncio
async def test_multi_goal_workload_isolation_interruption_and_restart_recovery(isolated_homes):
    """Simulate 6 concurrent goals across 2 profiles with interleaved turns, human interruption,
    pause/replace, and a gateway restart mid-loop."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    home_a, home_b = isolated_homes

    entries: dict[str, SessionEntry] = {}
    sources: dict[str, SessionSource] = {}
    for idx in range(6):
        src = SessionSource(
            platform=Platform.TELEGRAM,
            user_id=f"U{idx}",
            chat_id="9000",
            user_name=f"user-{idx}",
            chat_type="group",
            thread_id=str(100 + idx),
            profile="default" if idx < 3 else "profile-b",
        )
        sid = f"workload-sess-{idx}"
        key = build_session_key(src)
        sources[sid] = src
        entries[sid] = SessionEntry(
            session_key=key,
            session_id=sid,
            created_at=datetime.now(),
            updated_at=datetime.now(),
            platform=Platform.TELEGRAM,
            chat_type="group",
            origin=src,
        )

    # Seed 3 goals in profile A and 3 goals in profile B
    for idx in range(6):
        sid = f"workload-sess-{idx}"
        target_home = home_a if idx < 3 else home_b
        tok = set_hermes_home_override(str(target_home))
        try:
            goals._get_session_db()
            mgr = GoalManager(sid, default_max_turns=10)
            mgr.set(f"objective {idx}")
            with patch(
                "hermes_cli.goals.manager.judge_goal",
                return_value=("continue", f"step 1 of goal {idx}", False, None, False),
            ):
                mgr.evaluate_after_turn(f"completed step 1 for {idx}")
        finally:
            reset_hermes_home_override(tok)

    # Mutate specific goals before "restart":
    # - sess-1 paused by operator
    # - sess-2 replaced by new goal
    tok_a = set_hermes_home_override(str(home_a))
    try:
        GoalManager("workload-sess-1").pause("operator paused")
        GoalManager("workload-sess-2").set("brand new objective 2")
    finally:
        reset_hermes_home_override(tok_a)

    # Simulate gateway restart: fresh runner recovers profile A and profile B independently
    adapter = SimpleNamespace(_pending_messages={}, _active_sessions={})
    # sess-0 has a human message waiting -> must yield to human priority
    adapter._pending_messages[entries["workload-sess-0"].session_key] = MessageEvent(
        text="human steering", message_type=MessageType.TEXT, source=sources["workload-sess-0"]
    )

    runner = object.__new__(_WorkloadRunner)
    runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="x")})
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner.session_store = MagicMock()
    runner.session_store.lookup_by_session_id.side_effect = lambda s: entries.get(s)
    runner.session_store._generate_session_key.side_effect = lambda src: build_session_key(src)
    runner._restored_source = lambda e: e.origin
    runner._prime_revived_route = lambda adp, s: None
    runner._send_goal_status_notice = AsyncMock()
    runner._running_agents = {}
    runner.persistence = SimpleNamespace(
        coordination=SimpleNamespace(
            has_post_response_barrier=lambda _k, _s=None: False,
            stranded_telegram_obligation_id=lambda _k, _s: None,
        )
    )

    admitted_calls: list[tuple[str, str]] = []

    async def fake_admit(_r, _a, _s, text, producer, metadata=None, *, request_id=None, replay=None, **_kw):
        admitted_calls.append((producer, request_id))
        return True

    fake_authority = SimpleNamespace(profile_id="default", logical_owner=lambda s: s)
    fake_store = SimpleNamespace(admissions=SimpleNamespace(list=lambda session_id, pending_only=True: []))

    with (
        patch("gateway.session_authorities.active_authority", return_value=fake_authority),
        patch("gateway.session_persistence.authority_persistence", return_value=fake_store),
        patch("gateway.session_automation.admit_route_wake", side_effect=fake_admit),
    ):
        # Recover profile A: only sess-0 is pending (sess-1 paused, sess-2 replaced), and sess-0 yields to human
        tok_a = set_hermes_home_override(str(home_a))
        try:
            res_a = await recover_pending_goal_continuations(runner, profile="default", now=9000.0)
        finally:
            reset_hermes_home_override(tok_a)
        assert res_a == [("workload-sess-0", "deferred_human_priority")]
        assert admitted_calls == []

        # Recover profile B: sess-3, sess-4, sess-5 all recover cleanly and independently!
        tok_b = set_hermes_home_override(str(home_b))
        try:
            res_b = await recover_pending_goal_continuations(runner, profile="profile-b", now=9000.0)
        finally:
            reset_hermes_home_override(tok_b)
        assert sorted(res_b) == [
            ("workload-sess-3", "admitted"),
            ("workload-sess-4", "admitted"),
            ("workload-sess-5", "admitted"),
        ]
        assert len(admitted_calls) == 3
        # Every admitted continuation has a unique deterministic identity
        assert len({req_id for _p, req_id in admitted_calls}) == 3
