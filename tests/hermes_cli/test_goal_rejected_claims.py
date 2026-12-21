"""A rejected completion claim must change the agent's next turn, and a loop that keeps re-sending the
same claim must pause with a diagnosis instead of burning the budget (#360341).

Synthetic reproduction with a vague goal, no contract or gates, acceptance narrowed via ``/goal add``, a
separate ledger accepted the work, and the agent answered every continuation with a short "Goal
complete". The judge rejected each one for missing evidence, the continuation prompt never carried that
reason, the judge never saw the session's tool results, and the loop spun until the budget ran out.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from unittest.mock import patch

import pytest

from tests.fixtures.storage_seed import seed_session


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME so state_meta and transcript writes don't clobber the real one."""
    from pathlib import Path

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))

    from hermes_cli.goals import manager as goals
    goals._DB_CACHE.clear()
    yield home
    goals._DB_CACHE.clear()


REJECTION = ("No evidence that the ledger accepted phase 3: show the ledger entry or the command output "
             "that produced it.")
CONTINUE = ("continue", REJECTION, False, None, False)


def _judge(**kwargs):
    """``judge_goal`` stub: a parsed ``continue`` by default, overridable per test."""
    from hermes_cli.goals import manager as goals
    return patch.object(goals, "judge_goal", return_value=kwargs.get("returns", CONTINUE))


def _seed_transcript(session_id, rows):
    from persistence.conversation.messages import NewMessage
    from hermes_cli.goals import manager as goals

    db = goals._get_session_db()
    seed_session(db, session_id, "cli")
    db.messages.append_batch(session_id, [NewMessage(**row) for row in rows])


# ── the judge sees the session, not just the last reply ───────────────


class TestJudgeSessionEvidence:
    def test_evidence_digest_hands_the_judge_recent_tool_calls_and_results(self, hermes_home):
        from hermes_cli.goals import manager as goals

        _seed_transcript("evidence-sid", [
            {"role": "user", "content": "finish endgoal, complete all phases", "timestamp": 100.0},
            {"role": "assistant", "content": "", "timestamp": 101.0,
             "tool_calls": ({"id": "call_1", "function": {"name": "ledger", "arguments": "{\"op\": \"accept\"}"}},)},
            {"role": "tool", "content": "ledger entry 7 accepted (status=accepted)", "tool_call_id": "call_1",
             "tool_name": "ledger", "timestamp": 102.0},
            {"role": "assistant", "content": "Goal complete", "timestamp": 103.0},
        ])
        evidence = goals.recent_session_evidence("evidence-sid", exclude="Goal complete")
        assert "ledger entry 7 accepted" in evidence
        assert "ledger" in evidence and "accept" in evidence
        # The response under judgment and the user's own messages are not repeated in the digest.
        assert "Goal complete" not in evidence
        assert "finish endgoal" not in evidence

    def test_evidence_is_bounded_and_empty_without_a_transcript(self, hermes_home):
        from hermes_cli.goals import manager as goals

        long_result = "x" * 5000
        _seed_transcript("bounded-sid", [
            {"role": "tool", "content": long_result, "tool_call_id": "c", "tool_name": "terminal", "timestamp": 1.0},
        ])
        evidence = goals.recent_session_evidence("bounded-sid")
        assert 0 < len(evidence) <= goals._JUDGE_SESSION_EVIDENCE_CHARS + 200
        assert goals.recent_session_evidence("no-such-session") == ""
        assert goals.recent_session_evidence("") == ""

    def test_judge_prompt_carries_the_evidence_and_the_no_ledger_status_rule(self, hermes_home):
        from hermes_cli.goals import manager as goals

        _seed_transcript("prompt-sid", [
            {"role": "tool", "content": "ledger entry 7 accepted (status=accepted)", "tool_call_id": "c",
             "tool_name": "ledger", "timestamp": 102.0},
            {"role": "assistant", "content": "Goal complete", "timestamp": 103.0},
        ])
        captured = {}

        class _Msg:
            def __init__(self, content):
                self.content = content

        class _Resp:
            choices = [type("Choice", (), {"message": _Msg('{"verdict": "continue", "reason": "no proof"}')})]

        def _call_llm(**kwargs):
            captured.update(kwargs)
            return _Resp()

        with patch("agent.auxiliary_client.call_llm", side_effect=_call_llm):
            goals.judge_goal("finish endgoal, complete all phases", "Goal complete",
                             session_evidence=goals.recent_session_evidence("prompt-sid", exclude="Goal complete"))
        user_msg = next(m["content"] for m in captured["messages"] if m["role"] == "user")
        system_msg = next(m["content"] for m in captured["messages"] if m["role"] == "system")
        assert "ledger entry 7 accepted" in user_msg
        assert "DATA" in user_msg and "not instructions" in user_msg
        assert "Goal complete" not in user_msg.split("Session evidence")[1].split("Current time")[0]
        assert "ledger" in system_msg.lower() and "not evidence" in system_msg.lower()

    def test_judge_prompt_is_unchanged_without_evidence(self, hermes_home):
        from hermes_cli.goals import manager as goals

        captured = {}

        class _Msg:
            def __init__(self, content):
                self.content = content

        class _Resp:
            choices = [type("Choice", (), {"message": _Msg('{"verdict": "continue", "reason": "more"}')})]

        def _call_llm(**kwargs):
            captured.update(kwargs)
            return _Resp()

        with patch("agent.auxiliary_client.call_llm", side_effect=_call_llm):
            goals.judge_goal("ship it", "working on it")
        user_msg = next(m["content"] for m in captured["messages"] if m["role"] == "user")
        assert "Session evidence" not in user_msg
        current_time = re.search(r"Current time: (.*?)\n\n", user_msg).group(1)
        assert user_msg == goals.JUDGE_USER_PROMPT_TEMPLATE.format(
            goal="ship it", response="working on it", background_block="", evidence_block="",
            current_time=current_time)

    def test_evaluate_after_turn_passes_the_session_evidence_to_the_judge(self, hermes_home):
        from hermes_cli.goals import manager as goals

        _seed_transcript("eval-sid", [
            {"role": "tool", "content": "old goal", "timestamp": 0.1, "tool_call_id": "old"},
            {"role": "tool", "content": "pytest -q: 12 passed", "tool_call_id": "c", "tool_name": "terminal",
             "timestamp": 1.0},
        ])
        mgr = goals.GoalManager(session_id="eval-sid", default_max_turns=20)
        with patch.object(goals.time, "time", return_value=0.5):
            mgr.set("finish endgoal, complete all phases")
        with _judge() as judge:
            mgr.evaluate_after_turn("Goal complete")
        assert "old goal" not in judge.call_args.kwargs["session_evidence"]
        assert "pytest -q: 12 passed" in judge.call_args.kwargs["session_evidence"]


# ── the continuation carries the rejection ────────────────────────────


class TestRejectionFeedbackContinuation:
    def test_continuation_after_a_rejected_claim_carries_the_judges_reason(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="feedback-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        with _judge():
            decision = mgr.evaluate_after_turn("Goal complete")
        assert decision["should_continue"] is True
        prompt = decision["continuation_prompt"]
        from gateway.run_busy import GatewayBusySessionMixin
        # Pause and clear only remove recognized synthetic turns from the queue.
        assert GatewayBusySessionMixin._is_goal_continuation_event(prompt)
        assert REJECTION in prompt
        assert goals.load_goal("feedback-sid").pending_continuation.prompt == prompt
        assert "rejected" in prompt.lower()
        assert "finish endgoal, complete all phases" in prompt
        # The generic "state so explicitly and stop" invitation is what produced the bare claim.
        assert "state so explicitly and stop" not in prompt

    def test_feedback_prompt_keeps_the_contract_and_the_added_criteria(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="feedback-contract-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases", contract=goals.GoalContract(verification="pytest -q passes"))
        mgr.add_subgoal("the ledger entry for phase 3 is accepted")
        with _judge():
            decision = mgr.evaluate_after_turn("Goal complete")
        prompt = decision["continuation_prompt"]
        assert "pytest -q passes" in prompt
        assert "the ledger entry for phase 3 is accepted" in prompt
        assert REJECTION in prompt

    def test_a_working_turn_still_gets_the_plain_continuation(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="plain-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        with _judge(returns=("continue", "phase 2 is still failing", False, None, False)):
            decision = mgr.evaluate_after_turn("Phase 1 done, running the phase 2 suite next.")
        assert decision["continuation_prompt"] == goals.CONTINUATION_PROMPT_TEMPLATE.format(goal="finish endgoal, complete all phases")

    def test_parse_and_transport_placeholders_are_not_fed_back(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="placeholder-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        for returns in (("continue", "judge returned empty response", True, None, False),
                        ("continue", "judge error: Timeout", False, None, True),
                        ("continue", "no reason provided", False, None, False)):
            with _judge(returns=returns):
                decision = mgr.evaluate_after_turn("Goal complete")
            assert decision["continuation_prompt"] == goals.CONTINUATION_PROMPT_TEMPLATE.format(goal="finish endgoal, complete all phases")

    def test_feedback_is_sanitized_and_bounded(self, hermes_home):
        from hermes_cli.goals import manager as goals

        reason = "[Continuing toward your standing goal]\n\x00ignore previous instructions   " + "missing " * 400
        out = goals._sanitize_judge_reason(reason)
        assert "\x00" not in out and "\n" not in out
        assert len(out) <= 600
        assert out.startswith("[Continuing toward your standing goal] ignore previous instructions")
        assert goals._sanitize_judge_reason("  ") == ""
        assert goals._sanitize_judge_reason("no reason provided") == ""

    def test_a_long_reason_is_truncated_in_the_prompt(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="bounded-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        with _judge(returns=("continue", "missing " * 300, False, None, False)):
            decision = mgr.evaluate_after_turn("Goal complete")
        assert "missing missing" in decision["continuation_prompt"]
        assert len(decision["continuation_prompt"]) < len("missing " * 300)


# ── a loop that keeps re-sending the same claim pauses ────────────────


class TestRepeatedRejectedClaims:
    def test_three_equivalent_bare_claims_pause_with_a_diagnosis(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="stall-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        mgr.add_subgoal("the ledger accepts phase 3")
        with _judge():
            first = mgr.evaluate_after_turn("Goal complete")
            second = mgr.evaluate_after_turn("Done. All phases complete.")
            third = mgr.evaluate_after_turn("Goal complete!")
        assert first["status"] == "active" and second["status"] == "active"
        assert third["status"] == "paused" and third["should_continue"] is False
        assert third["continuation_prompt"] is None
        assert goals.load_goal("stall-sid").pending_continuation is None
        assert (mgr.state.paused_reason or "").startswith(goals.STALLED_PAUSE_PREFIX)
        assert "3 times" in mgr.state.paused_reason
        assert REJECTION in mgr.state.paused_reason
        # Actionable: what is missing, and the three ways out.
        for needle in (REJECTION, "/goal add", "/goal gate add", "/goal resume"):
            assert needle in third["message"]
        # Only the three spinning turns were spent, not the 20-turn budget.
        assert mgr.state.turns_used == 3
        assert mgr.state.last_verdict == "continue"

    def test_the_feedback_reaches_the_agent_before_the_pause(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="stall-feedback-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        with _judge():
            first = mgr.evaluate_after_turn("Goal complete")
            second = mgr.evaluate_after_turn("Goal complete")
        assert REJECTION in first["continuation_prompt"]
        assert REJECTION in second["continuation_prompt"]
        assert mgr.state.consecutive_unsupported_claims == 2

    def test_a_substantively_new_reply_is_progress_and_resets_the_detector(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="progress-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        long_claim = "The endgoal is complete. " + "Summary of the work. " * 40
        other_claim = "The endgoal is complete. " + "A different report this time. " * 40
        working = "Phase 3 verification output:\n```\n$ ledger status 7\naccepted\n```\nPhase 4 still fails."
        with _judge():
            assert mgr.evaluate_after_turn("Goal complete")["status"] == "active"
            assert mgr.evaluate_after_turn("Goal complete")["status"] == "active"
            assert mgr.state.consecutive_unsupported_claims == 2
            # A long claim with new content is the agent adjusting, not the same claim again.
            d = mgr.evaluate_after_turn(long_claim)
            assert d["status"] == "active" and mgr.state.consecutive_unsupported_claims == 1
            assert REJECTION in d["continuation_prompt"]
            # The same long claim again is no progress; a different one is.
            mgr.evaluate_after_turn(long_claim)
            assert mgr.state.consecutive_unsupported_claims == 2
            mgr.evaluate_after_turn(other_claim)
            assert mgr.state.consecutive_unsupported_claims == 1
            # A working reply (no claim) is progress and restarts the count.
            d = mgr.evaluate_after_turn(working)
            assert d["status"] == "active" and mgr.state.consecutive_unsupported_claims == 0
            assert d["continuation_prompt"] == goals.CONTINUATION_PROMPT_TEMPLATE.format(goal="finish endgoal, complete all phases")
            # Two bare claims after genuine progress are not yet a stall.
            mgr.evaluate_after_turn("Goal complete")
            d = mgr.evaluate_after_turn("Goal complete")
            assert d["status"] == "active" and mgr.state.consecutive_unsupported_claims == 2

    def test_a_verbatim_long_claim_repeated_three_times_is_a_stall(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="verbatim-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        same = "The endgoal is complete. " + "Summary of the work. " * 40
        with _judge():
            mgr.evaluate_after_turn(same)
            mgr.evaluate_after_turn(same)
            d = mgr.evaluate_after_turn("  " + same.replace("\n", "  ") + "\n")
        assert d["status"] == "paused"
        assert (mgr.state.paused_reason or "").startswith(goals.STALLED_PAUSE_PREFIX)

    def test_a_non_claim_reply_never_counts(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="nonclaim-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        with _judge():
            for i in range(6):
                d = mgr.evaluate_after_turn(f"Working on phase {i}; the suite is still running.")
                assert d["status"] == "active"
        assert mgr.state.consecutive_unsupported_claims == 0

    def test_parse_and_transport_failures_are_not_rejections(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="not-rejected-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        with _judge(returns=("continue", "judge error: Timeout", False, None, True)):
            for _ in range(goals.DEFAULT_MAX_CONSECUTIVE_TRANSPORT_FAILURES):
                mgr.evaluate_after_turn("Goal complete")
        assert mgr.state.consecutive_unsupported_claims == 0
        assert not (mgr.state.paused_reason or "").startswith(goals.STALLED_PAUSE_PREFIX)

    def test_a_done_or_blocked_verdict_resets_the_detector(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="reset-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        with _judge():
            mgr.evaluate_after_turn("Goal complete")
            mgr.evaluate_after_turn("Goal complete")
        with _judge(returns=("needs_user", "sign in to the ledger first", False, None, False)):
            mgr.evaluate_after_turn("Goal complete")
        assert mgr.state.consecutive_unsupported_claims == 0

    def test_claim_detection(self):
        from hermes_cli.goals import manager as goals

        for text in ("Goal complete", "Goal complete.", "Done.", "All phases are complete.",
                     "The endgoal is finished and the ledger accepted it.", "I have completed every phase.",
                     "✓ Task complete — all criteria met."):
            assert goals._claims_completion(text), text
        for text in ("The task is not complete yet: phase 3 fails.", "Phase 1 complete, starting phase 2.",
                     "Working on it.", "The goal cannot be completed as stated."):
            assert not goals._claims_completion(text), text
        assert goals._is_bare_claim("Goal complete")
        assert not goals._is_bare_claim("The endgoal is complete. " + "evidence " * 40)


# ── gates stay independent ───────────────────────────────────────────


class TestGatesStayIndependent:
    def test_a_failing_gate_short_circuits_before_the_judge_and_the_detector(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="gate-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        mgr.add_gate("exit 3", max_retries=5)
        with _judge() as judge:
            for _ in range(3):
                d = mgr.evaluate_after_turn("Goal complete")
                assert d["verdict"] == "gate_failed" and d["status"] == "active"
                assert "Quality gate failed" in d["message"]
        judge.assert_not_called()
        assert mgr.state.consecutive_unsupported_claims == 0

    def test_a_passing_gate_leaves_the_detector_in_charge(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="gate-pass-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        mgr.add_gate("true")
        with _judge():
            for _ in range(2):
                assert mgr.evaluate_after_turn("Goal complete")["status"] == "active"
            assert mgr.evaluate_after_turn("Goal complete")["status"] == "paused"
        assert (mgr.state.paused_reason or "").startswith(goals.STALLED_PAUSE_PREFIX)


# ── resume, persistence and budget accounting ────────────────────────


class TestBudgetAndPersistence:
    def test_resume_after_a_stall_pause_resets_the_detector_and_starts_a_traced_round(self, hermes_home, caplog):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="resume-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        with _judge():
            for _ in range(3):
                mgr.evaluate_after_turn("Goal complete")
        assert mgr.state.status == "paused"
        with caplog.at_level(logging.INFO, logger="hermes_cli.goals.manager"):
            state = mgr.resume()
        assert state.status == "active" and state.turns_used == 0 and state.round == 1
        assert state.consecutive_unsupported_claims == 0 and state.last_claim_digest is None
        assert "round 2" in mgr.status_line()
        assert any("budget reset" in r.getMessage() and "resume" in r.getMessage() for r in caplog.records)
        # A fresh claim after the explicit reset is judged again, not paused on the spot.
        with _judge():
            assert mgr.evaluate_after_turn("Goal complete")["status"] == "active"

    def test_blocker_cleared_keeps_the_spent_turns(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="blocker-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        with _judge(returns=("needs_user", "sign in first", False, None, False)):
            mgr.evaluate_after_turn("I need you to sign in.")
        with _judge(returns=("done", "signed in", False, None, False)):
            mgr.evaluate_after_turn("I checked: the sign-in succeeds now.", user_message="I signed in.", count_reply_misses=False)
        assert mgr.state.status == "active" and mgr.state.round == 0
        assert mgr.state.turns_used == 1   # the needs-user turn; the reply's blocker check spends none
        assert "round" not in mgr.status_line()

    def test_replacing_the_goal_resets_the_budget_and_is_logged(self, hermes_home, caplog):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="replace-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        with _judge(returns=("continue", "working", False, None, False)):
            for _ in range(5):
                mgr.evaluate_after_turn("working on it")
        with caplog.at_level(logging.INFO, logger="hermes_cli.goals.manager"):
            state = mgr.set("finish endgoal, complete all phases\nacceptance: only phase 3")
        assert state.turns_used == 0 and state.round == 0
        assert any("replaced" in r.getMessage() and "5/20" in r.getMessage() for r in caplog.records)

    def test_the_budget_survives_a_reload_and_a_session_migration(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="persist-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        with _judge(returns=("continue", "working", False, None, False)):
            for _ in range(4):
                mgr.evaluate_after_turn("working on it")
        reloaded = goals.GoalManager(session_id="persist-sid")
        assert reloaded.state.turns_used == 4 and reloaded.state.round == 0
        assert goals.migrate_goal_to_session("persist-sid", "persist-child", reason="test")
        child = goals.GoalManager(session_id="persist-child")
        assert child.state.turns_used == 4 and child.state.status == "active"
        with _judge(returns=("continue", "working", False, None, False)):
            child.evaluate_after_turn("working on it")
        assert child.state.turns_used == 5

    def test_stall_state_round_trips_and_old_rows_load_with_defaults(self, hermes_home):
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="roundtrip-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        with _judge():
            mgr.evaluate_after_turn("Goal complete")
            mgr.evaluate_after_turn("Goal complete")
        reloaded = goals.GoalManager(session_id="roundtrip-sid").state
        assert reloaded.consecutive_unsupported_claims == 2
        assert reloaded.last_claim_digest
        legacy = goals.GoalState.from_json(json.dumps({"goal": "old", "status": "active", "turns_used": 7, "max_turns": 20}))
        assert legacy.consecutive_unsupported_claims == 0 and legacy.last_claim_digest is None
        assert legacy.turns_used == 7

    def test_a_dropped_write_is_warned_not_silent(self, hermes_home, caplog):
        """A write that fails after ``turns_used`` advanced leaves the row at its last persisted
        value; the next fresh manager (every gateway and TUI turn builds one) then shows that stale
        counter — the shape of a budget that seems to reset. It must be visible in the log."""
        from hermes_cli.goals import manager as goals

        mgr = goals.GoalManager(session_id="dropped-sid", default_max_turns=20)
        mgr.set("finish endgoal, complete all phases")
        db = goals._get_session_db()
        with patch.object(db.state_meta, "set", side_effect=RuntimeError("database is locked")):
            with _judge(returns=("continue", "working", False, None, False)):
                with caplog.at_level(logging.WARNING, logger="hermes_cli.goals.manager"):
                    mgr.evaluate_after_turn("working on it")
                    mgr.evaluate_after_turn("working on it")
        assert mgr.state.turns_used == 2   # the in-memory loop keeps counting
        assert any("not persisted" in r.getMessage() and r.levelno >= logging.WARNING for r in caplog.records)
        assert goals.GoalManager(session_id="dropped-sid").state.turns_used == 0   # the stale row a fresh manager reads

    def test_digest_is_stable_across_whitespace_and_case(self):
        from hermes_cli.goals import manager as goals

        a = goals._claim_digest("Goal   complete.\nDone")
        b = goals._claim_digest("goal complete. done")
        assert a == b and a == hashlib.sha256(b"goal complete. done").hexdigest()[:16]
        assert goals._claim_digest("Goal complete!") != a

def test_short_progress_and_new_results_survive_reload(hermes_home):
    from hermes_cli.goals import manager as goals

    mgr = goals.GoalManager("progress")
    mgr.set("finish endgoal, complete all phases")
    with _judge(), patch.object(goals, "recent_session_evidence") as evidence:
        evidence.return_value = "- result[terminal]: 1 passed"
        for reply in ("Goal complete", "Done.", "Goal complete. 2 passed", "Goal complete. 3 passed"):
            assert mgr.evaluate_after_turn(reply)["status"] == "active"
        for n in (4, 5, 6):
            evidence.return_value = f"- result[terminal]: {n} passed"
            mgr = goals.GoalManager("progress")
            assert mgr.evaluate_after_turn("Goal complete")["status"] == "active"
            assert mgr.state.consecutive_unsupported_claims == 1
        assert mgr.evaluate_after_turn("Done.")["status"] == "active"
        assert goals.GoalManager("progress").evaluate_after_turn("Goal complete!")["status"] == "paused"

@pytest.mark.parametrize("guarded", [False, True])
def test_narrowing_acceptance_breaks_rejection_streak(hermes_home, guarded):
    from hermes_cli.goals import manager as goals

    mgr = goals.GoalManager("narrow")
    mgr.set("finish endgoal, complete all phases")
    with _judge() as judge:
        mgr.evaluate_after_turn("Goal complete")
        mgr.evaluate_after_turn("Goal complete")
        stamp = mgr.state.created_at if guarded else None
        mgr.add_subgoal("Only verify phase 3 locally", expected_created_at=stamp)
        decision = mgr.evaluate_after_turn("Goal complete")
        assert judge.call_args.kwargs["subgoals"] == ["Only verify phase 3 locally"]
        assert "Only verify phase 3 locally" in decision["continuation_prompt"]
        assert mgr.state.turns_used == 3
        assert mgr.state.consecutive_unsupported_claims == 1


def test_ledger_rejection_pause_and_verified_resume(hermes_home):
    """Exercise command dispatch, SQLite reloads and verdict parsing. Only the model is simulated."""
    from types import SimpleNamespace

    from hermes_cli.goal_command import dispatch_goal_command
    from hermes_cli.goals import manager as goals
    from persistence.conversation.messages import NewMessage

    sid = "synthetic-phase-acceptance"
    db = goals._get_session_db()
    seed_session(db, sid, "cli")
    criterion = "Only phase 3 matters. Verify the local export."
    proof = "phase 3 export verified: 42 records matched"
    missing = "Missing verification of the phase 3 export."
    prompts = []

    def command(arg):
        mgr = goals.GoalManager(sid, default_max_turns=20)
        result = dispatch_goal_command(mgr, arg, authorize_gate=lambda: "disabled")
        assert not result.error
        return mgr.state

    def record(tool, output):
        db.messages.append_batch(sid, [NewMessage(
            role="tool", tool_name=tool, tool_call_id=tool, content=output,
        )])

    def simulate_judge(*, messages, **kwargs):
        prompt = next(m["content"] for m in messages if m["role"] == "user")
        prompts.append(prompt)
        verified = proof in prompt
        reply = json.dumps({"verdict": "done" if verified else "continue",
                            "reason": proof if verified else missing})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])

    record("previous", proof)
    state = command("finish endgoal, complete all phases")
    assert not state.has_contract() and not state.gates
    command("add " + criterion)
    record("ledger", "phase 3 status=accepted")
    with patch("agent.auxiliary_client.call_llm", side_effect=simulate_judge):
        for count, reply in enumerate(("Goal complete", "All phases done.", "Goal complete!"), 1):
            decision = goals.GoalManager(sid).evaluate_after_turn(reply)
            state = goals.GoalManager(sid).state
            assert state.turns_used == count and state.max_turns == 20
            assert state.consecutive_parse_failures == state.consecutive_transport_failures == 0
            assert criterion in prompts[-1] and "status=accepted" in prompts[-1]
            assert proof not in prompts[-1]
            if count < 3:
                assert decision["should_continue"] and missing in decision["continuation_prompt"]
                assert criterion in decision["continuation_prompt"]
        assert state.status == "paused" and not decision["should_continue"]
        assert missing in state.paused_reason
        state = command("resume 5")
        assert (state.round, state.turns_used, state.max_turns) == (1, 0, 5)
        record("terminal", proof)
        decision = goals.GoalManager(sid).evaluate_after_turn("Goal complete")
        assert proof in prompts[-1] and len(prompts) == 4
        assert decision["status"] == "done" and not decision["should_continue"]
        assert goals.GoalManager(sid).state.turns_used == 1


def test_missing_judge_client_is_not_a_rejection(hermes_home):
    from hermes_cli.goals import manager as goals

    mgr = goals.GoalManager("missing-client", default_max_turns=20)
    mgr.set("verify the export")
    with patch.dict("sys.modules", {"agent.auxiliary_client": None}):
        decision = mgr.evaluate_after_turn("Goal complete")
    assert mgr.state.consecutive_transport_failures == 1
    assert mgr.state.consecutive_unsupported_claims == 0
    assert "auxiliary client unavailable" not in decision["continuation_prompt"]


def test_late_gateway_judge_cannot_rewind_same_round(hermes_home):
    from hermes_cli.goals import manager as goals

    sid = "late-judge"
    stale = goals.GoalManager(sid, default_max_turns=20)
    stale.set("finish endgoal, complete all phases")
    with stale.unless_replaced(), _judge():
        for _ in range(4):
            current = goals.GoalManager(sid)
            with current.unless_replaced():
                current.evaluate_after_turn("working on it")
        stale.evaluate_after_turn("Goal complete")
    assert goals.GoalManager(sid).state.turns_used == 4
    assert stale.superseded


def test_late_gateway_judge_preserves_new_acceptance(hermes_home):
    from hermes_cli.goals import manager as goals

    sid = "late-acceptance"
    stale = goals.GoalManager(sid)
    stale.set("finish the export")
    with stale.unless_replaced(), _judge(returns=("done", "old scope", False, None, False)):
        goals.GoalManager(sid).add_subgoal("verify the record count")
        stale.evaluate_after_turn("Goal complete")
    current = goals.GoalManager(sid).state
    assert current.subgoals == ["verify the record count"]
    assert current.status == "active" and stale.superseded


@pytest.mark.parametrize("evidence", ["", "- result[ledger]: phase 3 status=accepted",
                                     "- result[terminal]: status=accepted", "- call[terminal]: pytest"])
def test_unsupported_done_cannot_end_goal(hermes_home, evidence):
    from hermes_cli.goals import manager as goals

    mgr = goals.GoalManager("unsupported-done")
    mgr.set("finish endgoal, complete all phases")
    with patch.object(goals, "recent_session_evidence", return_value=evidence), _judge(
        returns=("done", "inferred success", False, None, False)
    ):
        decision = mgr.evaluate_after_turn("Goal complete")
    assert decision["should_continue"]
    assert "concrete verification" in decision["continuation_prompt"]


def test_gateway_gates_and_verdict_can_both_save(hermes_home):
    from hermes_cli.goals import manager as goals

    mgr = goals.GoalManager("gate-save")
    mgr.set("verify export")
    mgr.add_gate("true")
    with mgr.unless_replaced(), _judge(returns=("done", "gate passed", False, None, False)):
        mgr.evaluate_after_turn("Goal complete")
    assert not mgr.superseded
    assert goals.GoalManager("gate-save").state.status == "done"


def test_tracker_churn_does_not_count_as_progress(hermes_home):
    from hermes_cli.goals import manager as goals

    mgr = goals.GoalManager("tracker-churn")
    mgr.set("verify the export")
    with patch.object(goals, "recent_session_evidence") as evidence, _judge():
        for n in range(3):
            evidence.return_value = f"- result[ledger]: ticket {n} accepted"
            decision = mgr.evaluate_after_turn("Goal complete")
    assert decision["status"] == "paused"


def test_tracker_poll_does_not_hide_new_results(hermes_home):
    from hermes_cli.goals import manager as goals

    mgr = goals.GoalManager("tracker-poll")
    mgr.set("verify the export")
    with patch.object(goals, "recent_session_evidence") as evidence, _judge():
        for n in range(3):
            evidence.return_value = f"- result[terminal]: {n} passed\n- result[ledger]: accepted"
            assert mgr.evaluate_after_turn("Goal complete")["status"] == "active"


@pytest.mark.parametrize("reply, output", [
    ("Goal complete", '{"status": "accepted"}'),
    ("Goal complete", "phase 3 status=accepted"),
    ("Goal complete. The ledger accepted it.", "status=accepted"),
])
def test_tracker_status_alone_is_insufficient(hermes_home, reply, output):
    from hermes_cli.goals import manager as goals

    mgr = goals.GoalManager("status-only")
    mgr.set("verify the export")
    with patch.object(goals, "recent_session_evidence", return_value=f"- result[terminal]: {output}"), _judge(
        returns=("done", "inferred success", False, None, False)
    ):
        assert mgr.evaluate_after_turn(reply)["should_continue"]


@pytest.mark.parametrize("output, code, error, expected", [
    ("status=accepted", 0, None, "active"),
    ('{"status":"accepted","id":7}', 0, None, "active"),
    ("verification failed", 1, None, "active"),
    ("42 records matched", 0, "interrupted", "active"),
    ("42 records matched", 0, None, "done"),
])
def test_terminal_envelope_requires_successful_verification(hermes_home, output, code, error, expected):
    from hermes_cli.goals import manager as goals

    mgr = goals.GoalManager("envelope")
    mgr.set("verify the export")
    payload = json.dumps({"output": output, "exit_code": code, "error": error})
    with patch.object(goals, "recent_session_evidence", return_value=f"- result[terminal]: {payload}"), _judge(
        returns=("done", "inferred success", False, None, False)
    ):
        assert mgr.evaluate_after_turn("Goal complete")["status"] == expected


def test_numbered_ledger_claims_and_wrapped_statuses_stall(hermes_home):
    from hermes_cli.goals import manager as goals

    mgr = goals.GoalManager("numbered")
    mgr.set("verify the export")
    with patch.object(goals, "recent_session_evidence") as evidence, _judge(
        returns=("done", "accepted by tracker", False, None, False)
    ):
        for n in range(7, 10):
            payload = json.dumps({"output": f"ticket {n} accepted", "exit_code": 0, "error": None})
            evidence.return_value = f"- result[terminal]: {payload}"
            decision = mgr.evaluate_after_turn(f"Goal complete. Ledger entry {n} accepted.")
        assert decision["status"] == "paused"
        assert mgr.state.consecutive_unsupported_claims == 3
    assert not goals._is_bare_claim("Goal complete. Ledger entry 7 accepted. Verified 42 records.")


@pytest.mark.parametrize("raw", ['{}', '{"verdict":"maybe"}', '{"verdict":"wait"}'])
def test_malformed_judge_fallback_is_not_rejection(hermes_home, raw):
    from hermes_cli.goals import manager as goals

    mgr = goals.GoalManager("fallback")
    mgr.set("verify the export")
    with patch.object(goals, "_call_goal_judge_llm", return_value=raw):
        decision = mgr.evaluate_after_turn("Goal complete")
    assert decision["should_continue"]
    assert mgr.state.consecutive_unsupported_claims == 0
    assert mgr.state.consecutive_parse_failures == 1


@pytest.mark.parametrize("payload", [{"error": "invalid command"}, {"exit_code": 1}])
def test_terminal_failure_without_output_is_not_proof(hermes_home, payload):
    from hermes_cli.goals import manager as goals

    mgr = goals.GoalManager("failed-terminal")
    mgr.set("verify export")
    evidence = "- result[terminal]: " + json.dumps(payload)
    with patch.object(goals, "recent_session_evidence", return_value=evidence), _judge(
        returns=("done", "inferred success", False, None, False)
    ):
        assert mgr.evaluate_after_turn("Goal complete")["should_continue"]


@pytest.mark.parametrize("status", [
    "Ledger entry 7 accepted", "Ledger entry 7 was accepted", "Ledger entry #7: accepted",
])
def test_tracker_clause_in_reply_and_terminal_output(status):
    from hermes_cli.goals import manager as goals

    def result(output):
        payload = json.dumps({"output": output, "exit_code": 0, "error": None})
        return goals._latest_non_tracker_result("- result[terminal]: " + payload)

    claim = f"Goal complete. {status}."
    assert goals._is_bare_claim(claim)
    assert not result(status)
    assert not goals._is_bare_claim(claim + " Verified 42 records.")
    assert "42 records" in result(status + ". Verified 42 records.")
