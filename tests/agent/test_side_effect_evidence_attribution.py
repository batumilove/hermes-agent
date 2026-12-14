"""Attribution, deduplication, and outcome-reporting contracts for side-effect evidence.

Covers HERMES-EVIDENCE-387509-R1:
- Direct and nested (`execute_code`) receipt attribution with target, action,
  turn, outcome, and revision binding.
- Separation of prior-action status readback (`gh pr view`) from proof of new
  mutation (`gh pr create`).
- Rejection of wrong repo, stale/failed/truncated reads, quoted claims, and
  fabricated stdout.
- Per-response warning deduplication across transforms/footers/retries without
  hiding distinct failures or future warnings.
- Precise partial-outcome reporting and rate-limited review check classification.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent.outcome_reporting import (
    MilestoneStatus,
    OutcomeStage,
    PartialOutcomeReport,
    ReviewStatus,
    classify_review_check,
    format_partial_outcome_report,
)
from agent.side_effect_evidence import (
    capture_tool_evidence_receipts,
    build_side_effect_evidence_footer,
    deduplicate_response_warnings,
    evaluate_side_effect_evidence,
    extract_side_effect_receipts,
    record_nested_tool_evidence,
    recording_nested_evidence,
)
from agent.turn_finalizer import finalize_turn
from tests.agent.test_turn_finalizer_final_response_persistence import FakeAgent


WARNING = "Side-effect evidence regulator"


def _terminal_msg(command: str, result: dict, *, turn_id: str = "turn-1") -> dict:
    receipts = extract_side_effect_receipts(
        "terminal",
        {"command": command},
        result,
        succeeded=result.get("exit_code") == 0 and not result.get("error"),
        turn_id=turn_id,
    )
    return {
        "role": "tool",
        "name": "terminal",
        "content": json.dumps(result),
        "_side_effect_evidence_succeeded": result.get("exit_code") == 0 and not result.get("error"),
        "_side_effect_evidence_receipts": [r.to_dict() for r in receipts],
    }


def _gh_pr_view_payload(
    *,
    repo: str = "batumilove/hermes-agent",
    number: int = 584,
    state: str = "OPEN",
    head: str = "0c7459cc06e39bb37739e3d39288d7e9b43149f9",
    checks: list[dict] | None = None,
) -> dict:
    body: dict = {
        "number": number,
        "state": state,
        "url": f"https://github.com/{repo}/pull/{number}",
        "headRefOid": head,
        "headRefName": "fix/goal-retry",
    }
    if checks is not None:
        body["statusCheckRollup"] = checks
    return {"output": json.dumps(body), "exit_code": 0, "error": None}


def test_direct_gh_pr_view_satisfies_status_readback_not_new_mutation():
    """gh pr view OPEN proves status readback for that repo/PR/head, NOT a new PR creation."""
    cmd = "gh pr view 584 --repo batumilove/hermes-agent --json number,state,url,headRefOid,headRefName"
    messages = [
        {"role": "user", "content": "check PR 584"},
        _terminal_msg(cmd, _gh_pr_view_payload(), turn_id="turn-1"),
    ]

    # Status readback of an existing PR with matching repo, PR, and head must pass cleanly.
    readback_reply = (
        "Verified PR #584 in batumilove/hermes-agent is OPEN at head "
        "0c7459cc06e39bb37739e3d39288d7e9b43149f9."
    )
    decision_readback = evaluate_side_effect_evidence(messages, readback_reply, turn_id="turn-1")
    assert not decision_readback.requires_evidence

    # Claiming a NEW mutation ("I opened/created PR #584") must STILL fail closed on a read-only view.
    mutation_claim = (
        "I created PR #584 in batumilove/hermes-agent at head "
        "0c7459cc06e39bb37739e3d39288d7e9b43149f9."
    )
    decision_mutation = evaluate_side_effect_evidence(messages, mutation_claim, turn_id="turn-1")
    assert decision_mutation.requires_evidence
    assert "github" in decision_mutation.missing_evidence_for


def test_direct_gh_pr_create_satisfies_matching_mutation_and_rejects_mismatches():
    """A real gh pr create receipt binds repo and PR number; mismatches fail closed."""
    cmd = "gh pr create --repo batumilove/hermes-agent --title 'Fix' --body 'Body'"
    result = {
        "output": "https://github.com/batumilove/hermes-agent/pull/585\n",
        "exit_code": 0,
        "error": None,
    }
    messages = [
        {"role": "user", "content": "open PR"},
        _terminal_msg(cmd, result, turn_id="turn-1"),
    ]

    ok_decision = evaluate_side_effect_evidence(
        messages,
        "I opened PR #585 in batumilove/hermes-agent.",
        turn_id="turn-1",
    )
    assert not ok_decision.requires_evidence

    # Wrong repo must be rejected.
    wrong_repo = evaluate_side_effect_evidence(
        messages,
        "I opened PR #585 in otherorg/other-repo.",
        turn_id="turn-1",
    )
    assert wrong_repo.requires_evidence
    assert "github" in wrong_repo.missing_evidence_for

    # Wrong PR number must be rejected.
    wrong_pr = evaluate_side_effect_evidence(
        messages,
        "I opened PR #999 in batumilove/hermes-agent.",
        turn_id="turn-1",
    )
    assert wrong_pr.requires_evidence
    assert "github" in wrong_pr.missing_evidence_for

    # Stale turn_id must be rejected.
    stale_turn = evaluate_side_effect_evidence(
        messages,
        "I opened PR #585 in batumilove/hermes-agent.",
        turn_id="turn-2",
    )
    assert stale_turn.requires_evidence
    assert "github" in stale_turn.missing_evidence_for


def test_nested_execute_code_rpc_receipt_is_trusted_while_fabricated_stdout_is_rejected():
    """Nested host-side RPC calls inside execute_code produce trusted receipts; print() does not."""
    with recording_nested_evidence(turn_id="turn-1") as collected:
        record_nested_tool_evidence(
            "terminal",
            {"command": "gh pr create --repo batumilove/hermes-agent --title x --body y"},
            json.dumps({
                "output": "https://github.com/batumilove/hermes-agent/pull/586\n",
                "exit_code": 0,
                "error": None,
            }),
        )

    nested_msg = {
        "role": "tool",
        "name": "execute_code",
        "content": json.dumps({"status": "success", "exit_code": 0, "output": "done"}),
        "_side_effect_evidence_succeeded": True,
        "_side_effect_evidence_receipts": [r.to_dict() for r in collected],
    }
    messages = [{"role": "user", "content": "open PR"}, nested_msg]
    decision = evaluate_side_effect_evidence(
        messages, "I created PR #586 in batumilove/hermes-agent.", turn_id="turn-1"
    )
    assert not decision.requires_evidence

    # Fabricated stdout via echo or execute_code print() produces NO github receipt.
    echo_msg = _terminal_msg(
        'echo "https://github.com/batumilove/hermes-agent/pull/586"',
        {"output": "https://github.com/batumilove/hermes-agent/pull/586\n", "exit_code": 0, "error": None},
        turn_id="turn-1",
    )
    fabricated_exec = {
        "role": "tool",
        "name": "execute_code",
        "content": json.dumps({
            "status": "success",
            "exit_code": 0,
            "output": "https://github.com/batumilove/hermes-agent/pull/586\n",
        }),
        "_side_effect_evidence_succeeded": True,
        "_side_effect_evidence_receipts": [],
    }
    for fake_msg in (echo_msg, fabricated_exec):
        fake_decision = evaluate_side_effect_evidence(
            [{"role": "user", "content": "open PR"}, fake_msg],
            "I created PR #586 in batumilove/hermes-agent.",
            turn_id="turn-1",
        )
        assert fake_decision.requires_evidence
        assert "github" in fake_decision.missing_evidence_for


def test_truncated_and_failed_github_reads_are_rejected():
    """Truncated, failed, wrong-repo, wrong-head, and fabricated reads must fail closed on readback claims."""
    cmd = "gh pr view 584 --repo batumilove/hermes-agent --json number,state,url,headRefOid"
    truncated_result = {**_gh_pr_view_payload(), "truncated": True}
    failed_result = {"output": "HTTP 404", "exit_code": 1, "error": None}
    wrong_repo_result = _gh_pr_view_payload(repo="otherorg/wrong-repo")
    wrong_head_result = _gh_pr_view_payload(head="deadbeef1234567890abcdef1234567890abcdef")

    for bad_result in (truncated_result, failed_result):
        receipts = extract_side_effect_receipts(
            "terminal",
            {"command": cmd},
            bad_result,
            succeeded=bad_result.get("exit_code") == 0,
            turn_id="turn-1",
        )
        assert all(r.outcome != "succeeded" for r in receipts)

    readback_claim = (
        "Verified PR #584 in batumilove/hermes-agent is OPEN at head "
        "0c7459cc06e39bb37739e3d39288d7e9b43149f9."
    )
    for bad_msg in (
        _terminal_msg(cmd, truncated_result, turn_id="turn-1"),
        _terminal_msg(cmd, failed_result, turn_id="turn-1"),
        _terminal_msg(cmd, wrong_repo_result, turn_id="turn-1"),
        _terminal_msg(cmd, wrong_head_result, turn_id="turn-1"),
        _terminal_msg(f"echo '{_gh_pr_view_payload()['output']}'", _gh_pr_view_payload(), turn_id="turn-1"),
    ):
        decision = evaluate_side_effect_evidence(
            [{"role": "user", "content": "check PR"}, bad_msg],
            readback_claim,
            turn_id="turn-1",
        )
        assert decision.requires_evidence
        assert "github" in decision.missing_evidence_for


def test_quoted_claims_and_cited_warnings_do_not_trigger_false_positives():
    """Quoting the regulator warning, a command, or a blockquote is not a fresh side-effect claim."""
    quoted_reply = (
        'The incident log showed: "Side-effect evidence regulator: this response claims external or '
        'state-changing action(s) without current-turn evidence for: github".\n\n'
        '> "I created PR #584 and deployed to production."\n\n'
        "Example command: `gh pr create --title 'opened PR #584'`.\n"
        "```\nI opened PR #584 on github.\n```"
    )
    decision = evaluate_side_effect_evidence(
        [{"role": "user", "content": "summarize incident"}],
        quoted_reply,
    )
    assert not decision.requires_evidence


def test_duplicate_warning_around_failed_file_footer_is_deduplicated_per_response(monkeypatch):
    """Exact incident repro: plugin warning + failed-file warning must NOT append regulator twice."""
    claim = "I created PR #584 on GitHub."
    existing_warning = build_side_effect_evidence_footer([], claim)
    assert WARNING in existing_warning

    def invoke_hook(name, **_kwargs):
        if name == "transform_llm_output":
            return [claim + "\n\n" + existing_warning]
        return []

    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", invoke_hook)

    agent = FakeAgent()
    agent._turn_failed_file_mutations = {
        "gateway/AGENTS.md": {
            "tool": "patch",
            "error_preview": "BLOCKED: approval prompt timed out without a user response.",
        }
    }
    agent._file_mutation_verifier_enabled = lambda: True
    agent._file_mutations_still_failed = lambda failed: failed
    agent._format_file_mutation_failure_footer = (
        lambda failed: "⚠️ Note: 1 file edit failed during this turn:\n- `gateway/AGENTS.md` (patch): timed out"
    )

    result = finalize_turn(
        agent,
        final_response=claim,
        api_call_count=1,
        interrupted=False,
        failed=False,
        messages=[{"role": "user", "content": "update"}],
        conversation_history=[],
        effective_task_id="task",
        turn_id="turn-1",
        user_message="update",
        original_user_message="update",
        _should_review_memory=False,
        _turn_exit_reason="text_response(final)",
    )

    final_text = result["final_response"]
    assert final_text.count(WARNING) == 1
    assert "gateway/AGENTS.md" in final_text

    # Future turn must still emit the warning (dedup is per-response only).
    next_footer = build_side_effect_evidence_footer(
        [{"role": "user", "content": "next turn"}], claim
    )
    assert WARNING in next_footer


def test_deduplicate_response_warnings_preserves_distinct_warnings():
    w_gh = "⚠️ Side-effect evidence regulator: missing github."
    w_deploy = "⚠️ Side-effect evidence regulator: missing deploy."
    w_file = "⚠️ Note: 1 file edit failed: gateway/AGENTS.md"
    combined = f"Body.\n\n{w_gh}\n\n{w_file}\n\n{w_gh}\n\n{w_deploy}\n\n{w_file}"
    deduped = deduplicate_response_warnings(combined)
    assert deduped.count(w_gh) == 1
    assert deduped.count(w_file) == 1
    assert deduped.count(w_deploy) == 1


def test_rate_limited_green_check_is_not_independent_review():
    """A SUCCESS check labelled 'review rate limited' must NOT count as independent review."""
    check = {
        "name": "Code Review",
        "conclusion": "SUCCESS",
        "status": "COMPLETED",
        "title": "review rate limited",
    }
    classified = classify_review_check(check)
    assert classified.status == ReviewStatus.NOT_REVIEWED_RATE_LIMITED
    assert classified.is_independent_review is False

    # And claiming independent review passed with only that check must fail closed!
    cmd = "gh pr view 584 --repo batumilove/hermes-agent --json number,state,url,headRefOid,statusCheckRollup"
    messages = [
        {"role": "user", "content": "check review"},
        _terminal_msg(cmd, _gh_pr_view_payload(checks=[check]), turn_id="turn-1"),
    ]
    decision = evaluate_side_effect_evidence(
        messages,
        "Independent review passed for PR #584 in batumilove/hermes-agent.",
        turn_id="turn-1",
    )
    assert decision.requires_evidence
    assert "independent_review" in decision.missing_evidence_for


def test_partial_outcome_report_formats_all_six_milestones_precisely():
    report = PartialOutcomeReport(
        stages={
            OutcomeStage.STAGED: MilestoneStatus.DONE,
            OutcomeStage.PUBLISHED_BRANCH: MilestoneStatus.NOT_DONE,
            OutcomeStage.OPEN_PR: MilestoneStatus.NOT_DONE,
            OutcomeStage.MERGED: MilestoneStatus.NOT_DONE,
            OutcomeStage.INSTALLED: MilestoneStatus.NOT_DONE,
            OutcomeStage.LIVE_VERIFIED: MilestoneStatus.NOT_DONE,
        },
        review_status=ReviewStatus.NOT_REVIEWED_RATE_LIMITED,
        notes={OutcomeStage.STAGED: "local branch fix/hermes-evidence-387509-r1"},
    )
    rendered = format_partial_outcome_report(report)
    for label in ("staged", "published branch", "open PR", "merged", "installed", "live verified"):
        assert label in rendered
    assert "not independent review" in rendered.lower() or "rate limited" in rendered.lower()


def test_compound_shell_commands_fail_closed_for_github_receipts():
    """true || gh pr merge ... and gh pr merge ...; true must never mint merge evidence."""
    for cmd in (
        "true || gh pr merge 4 -R batumilove/hermes-agent",
        "gh pr merge 4 -R batumilove/hermes-agent || true",
        "gh pr merge 4 -R batumilove/hermes-agent; true",
        "echo fake | gh pr view 4 -R batumilove/hermes-agent",
    ):
        msg = _terminal_msg(cmd, {"output": "", "exit_code": 0, "error": None}, turn_id="turn-1")
        decision = evaluate_side_effect_evidence(
            [{"role": "user", "content": "merge"}, msg],
            "I merged PR #4 in batumilove/hermes-agent.",
            turn_id="turn-1",
        )
        assert decision.requires_evidence
        assert "github" in decision.missing_evidence_for


def test_action_state_and_missing_fields_are_strictly_bound():
    """Creation != merge, OPEN != MERGED, and missing repo/revision/turn_id never wildcard."""
    create_msg = _terminal_msg(
        "gh pr create --repo batumilove/hermes-agent --title t --body b",
        {"output": "https://github.com/batumilove/hermes-agent/pull/4\n", "exit_code": 0, "error": None},
        turn_id="turn-1",
    )
    # Creation receipt cannot satisfy a merge claim.
    merge_on_create = evaluate_side_effect_evidence(
        [{"role": "user", "content": "merge"}, create_msg],
        "I merged PR #4 in batumilove/hermes-agent.",
        turn_id="turn-1",
    )
    assert merge_on_create.requires_evidence and "github" in merge_on_create.missing_evidence_for

    # OPEN readback cannot satisfy a verified-MERGED claim.
    open_view = _terminal_msg(
        "gh pr view 4 --repo batumilove/hermes-agent --json number,state,url,headRefOid",
        _gh_pr_view_payload(number=4, state="OPEN"),
        turn_id="turn-1",
    )
    merged_readback = evaluate_side_effect_evidence(
        [{"role": "user", "content": "check"}, open_view],
        "Verified PR #4 in batumilove/hermes-agent is MERGED.",
        turn_id="turn-1",
    )
    assert merged_readback.requires_evidence and "github" in merged_readback.missing_evidence_for

    # Receipt with missing revision cannot satisfy an explicit revision claim.
    no_rev_claim = evaluate_side_effect_evidence(
        [{"role": "user", "content": "open"}, create_msg],
        "I created PR #4 in batumilove/hermes-agent at head 0c7459cc.",
        turn_id="turn-1",
    )
    assert no_rev_claim.requires_evidence and "github" in no_rev_claim.missing_evidence_for


def test_push_claims_and_cross_sentence_pr_isolation():
    """Push claims require branch_push evidence; sentence 1's PR #4 cannot satisfy sentence 2's PR #5."""
    no_push = evaluate_side_effect_evidence(
        [{"role": "user", "content": "push"}],
        "I pushed branch fix/foo to origin.",
        turn_id="turn-1",
    )
    assert no_push.requires_evidence and "github" in no_push.missing_evidence_for

    push_msg = _terminal_msg(
        "git push -u origin fix/foo",
        {"output": "To github.com:batumilove/hermes-agent.git\n", "exit_code": 0, "error": None},
        turn_id="turn-1",
    )
    with_push = evaluate_side_effect_evidence(
        [{"role": "user", "content": "push"}, push_msg],
        "I pushed branch fix/foo to origin.",
        turn_id="turn-1",
    )
    assert not with_push.requires_evidence

    create_pr4 = _terminal_msg(
        "gh pr create --repo batumilove/hermes-agent --title t --body b",
        {"output": "https://github.com/batumilove/hermes-agent/pull/4\n", "exit_code": 0, "error": None},
        turn_id="turn-1",
    )
    cross_sentence = evaluate_side_effect_evidence(
        [{"role": "user", "content": "work"}, create_pr4],
        "I created PR #4 in batumilove/hermes-agent. I merged PR #5.",
        turn_id="turn-1",
    )
    assert cross_sentence.requires_evidence and "github" in cross_sentence.missing_evidence_for


def test_npm_audit_and_unrelated_pr_checks_do_not_prove_independent_review():
    """npm audit is not code review; PR #4's review check cannot prove PR #5's review."""
    npm_audit = classify_review_check({"name": "npm audit", "conclusion": "SUCCESS", "status": "COMPLETED"})
    assert npm_audit.is_independent_review is False
    assert npm_audit.status == ReviewStatus.NOT_REVIEWED

    pr4_approved = _terminal_msg(
        "gh pr view 4 --repo batumilove/hermes-agent --json number,state,url,headRefOid,statusCheckRollup",
        _gh_pr_view_payload(
            number=4,
            checks=[{"name": "Code Review", "conclusion": "SUCCESS", "status": "COMPLETED"}],
        ),
        turn_id="turn-1",
    )
    wrong_pr_review = evaluate_side_effect_evidence(
        [{"role": "user", "content": "check"}, pr4_approved],
        "Independent review passed for PR #5 in batumilove/hermes-agent.",
        turn_id="turn-1",
    )
    assert wrong_pr_review.requires_evidence and "independent_review" in wrong_pr_review.missing_evidence_for


def test_footer_includes_six_stage_partial_outcome_report_on_overclaim():
    """Production footer includes six-stage Outcome status when over-claiming with partial receipts."""
    open_view = _terminal_msg(
        "gh pr view 584 --repo batumilove/hermes-agent --json number,state,url,headRefOid,statusCheckRollup",
        _gh_pr_view_payload(
            number=584,
            state="OPEN",
            checks=[{"name": "Code Review", "conclusion": "SUCCESS", "title": "review rate limited"}],
        ),
        turn_id="turn-1",
    )
    footer = build_side_effect_evidence_footer(
        [{"role": "user", "content": "ship"}, open_view],
        "I merged PR #584 in batumilove/hermes-agent.",
        turn_id="turn-1",
    )
    assert "Outcome status:" in footer
    assert "- open PR: done" in footer
    assert "- merged: not_done" in footer
    assert "rate limited (not independent review)" in footer


def test_negated_readback_and_warning_dedup_whitespace_preservation():
    """Negated readback does not warn; single-newline warnings dedup; ordinary text is untouched."""
    negated = evaluate_side_effect_evidence(
        [{"role": "user", "content": "check"}],
        "I could not verify PR #4 in batumilove/hermes-agent.",
        turn_id="turn-1",
    )
    assert not negated.requires_evidence

    single_nl = "Done.\n⚠️ Side-effect evidence regulator: missing github.\n⚠️ Side-effect evidence regulator: missing github."
    deduped = deduplicate_response_warnings(single_nl)
    assert deduped.count("Side-effect evidence regulator") == 1

    ordinary = "Paragraph 1\n\n\nParagraph 2   \n"
    assert deduplicate_response_warnings(ordinary) == ordinary


def test_second_review_edge_cases_all_fail_closed():
    """Attached &, --help/--auto, legacy github action binding, multi-PR/branch binding, trailing text, typographic negation."""
    # 1. Attached background operator &
    attached_amp = _terminal_msg(
        "gh pr merge 4 -R batumilove/hermes-agent --squash& true",
        {"output": "", "exit_code": 0, "error": None},
        turn_id="turn-1",
    )
    assert evaluate_side_effect_evidence(
        [{"role": "user", "content": "merge"}, attached_amp],
        "I merged PR #4 in batumilove/hermes-agent.",
        turn_id="turn-1",
    ).requires_evidence

    # 2. --help and --auto do not prove completed merge
    for flag in ("--help", "--auto"):
        msg = _terminal_msg(
            f"gh pr merge 4 -R batumilove/hermes-agent {flag}",
            {"output": "ok", "exit_code": 0, "error": None},
            turn_id="turn-1",
        )
        assert evaluate_side_effect_evidence(
            [{"role": "user", "content": "merge"}, msg],
            "I merged PR #4 in batumilove/hermes-agent.",
            turn_id="turn-1",
        ).requires_evidence

    # 3. Legacy github_create_pr cannot satisfy a merge claim
    legacy_create = {
        "role": "tool",
        "name": "github_create_pr",
        "content": json.dumps({"url": "https://github.com/batumilove/hermes-agent/pull/4"}),
        "_side_effect_evidence_succeeded": True,
    }
    assert evaluate_side_effect_evidence(
        [{"role": "user", "content": "merge"}, legacy_create],
        "I merged PR #4 in batumilove/hermes-agent.",
        turn_id="turn-1",
    ).requires_evidence

    # 4. Branch main != fix/foo, and multi-PR "PR #4 and PR #5" requires both
    push_fix = _terminal_msg(
        "git push origin fix/foo",
        {"output": "To github.com:batumilove/hermes-agent.git\n", "exit_code": 0, "error": None},
        turn_id="turn-1",
    )
    assert evaluate_side_effect_evidence(
        [{"role": "user", "content": "push"}, push_fix],
        "I pushed branch main to origin.",
        turn_id="turn-1",
    ).requires_evidence

    merge_pr4 = _terminal_msg(
        "gh pr merge 4 -R batumilove/hermes-agent",
        {"output": "https://github.com/batumilove/hermes-agent/pull/4\n", "exit_code": 0, "error": None},
        turn_id="turn-1",
    )
    assert evaluate_side_effect_evidence(
        [{"role": "user", "content": "merge"}, merge_pr4],
        "I merged PR #4 and PR #5 in batumilove/hermes-agent.",
        turn_id="turn-1",
    ).requires_evidence

    # 5. Outcome report does not claim PR #4's approval for PR #5, and state-less pr_view != open PR: done
    pr4_approved = _terminal_msg(
        "gh pr view 4 --repo batumilove/hermes-agent --json number,state,url,headRefOid,statusCheckRollup",
        _gh_pr_view_payload(
            number=4,
            checks=[{"name": "Code Review", "conclusion": "SUCCESS", "status": "COMPLETED"}],
        ),
        turn_id="turn-1",
    )
    footer_pr5 = build_side_effect_evidence_footer(
        [{"role": "user", "content": "review"}, pr4_approved],
        "Independent review passed for PR #5 in batumilove/hermes-agent.",
        turn_id="turn-1",
    )
    assert "independent review passed" not in footer_pr5.lower()

    # 6. Warning dedup with trailing ordinary text
    trailing = "⚠ warning\n⚠ warning\nDone."
    assert deduplicate_response_warnings(trailing) == "⚠ warning\nDone."

    # 7. Typographic apostrophe in negated readback
    assert not evaluate_side_effect_evidence(
        [{"role": "user", "content": "check"}],
        "I couldn\u2019t verify PR #4 in batumilove/hermes-agent.",
        turn_id="turn-1",
    ).requires_evidence


def test_third_review_edge_cases_all_fail_closed():
    """--disable-auto/--auto=true/--help=true, stale github receipt, issue!=PR, coordinated #5, backtick branch, footer dedup."""
    from agent.side_effect_evidence import append_warning_once

    # 1. --disable-auto, --auto=true, --help=true do not prove merge
    for flag in ("--disable-auto", "--auto=true", "--help=true"):
        msg = _terminal_msg(
            f"gh pr merge 4 -R batumilove/hermes-agent {flag}",
            {"output": "ok", "exit_code": 0, "error": None},
            turn_id="turn-1",
        )
        assert evaluate_side_effect_evidence(
            [{"role": "user", "content": "merge"}, msg],
            "I merged PR #4 in batumilove/hermes-agent.",
            turn_id="turn-1",
        ).requires_evidence

    # 2. Stale github_create_pr receipt must NOT leave generic github evidence behind
    stale_gh = {
        "role": "tool",
        "name": "github_create_pr",
        "content": json.dumps({"url": "https://github.com/batumilove/hermes-agent/pull/4"}),
        "_side_effect_evidence_succeeded": True,
        "_side_effect_evidence_receipts": [
            {
                "domain": "github",
                "action": "pr_create",
                "kind": "mutation",
                "outcome": "succeeded",
                "tool_name": "github_create_pr",
                "turn_id": "turn-0",
                "repo": "batumilove/hermes-agent",
                "target": "pr#4",
                "nested": False,
            }
        ],
    }
    assert evaluate_side_effect_evidence(
        [{"role": "user", "content": "merge"}, stale_gh],
        "I merged PR #4 in batumilove/hermes-agent.",
        turn_id="turn-1",
    ).requires_evidence

    # 3. github_create_issue cannot satisfy "I opened a PR"
    issue_create = {
        "role": "tool",
        "name": "github_create_issue",
        "content": json.dumps({"url": "https://github.com/batumilove/hermes-agent/issues/1"}),
        "_side_effect_evidence_succeeded": True,
    }
    assert evaluate_side_effect_evidence(
        [{"role": "user", "content": "open"}, issue_create],
        "I opened a PR.",
        turn_id="turn-1",
    ).requires_evidence

    # 4. Coordinated "PR #4 and #5" + backticked branch `main`
    merge_pr4 = _terminal_msg(
        "gh pr merge 4 -R batumilove/hermes-agent",
        {"output": "https://github.com/batumilove/hermes-agent/pull/4\n", "exit_code": 0, "error": None},
        turn_id="turn-1",
    )
    assert evaluate_side_effect_evidence(
        [{"role": "user", "content": "merge"}, merge_pr4],
        "I merged PR #4 and #5 in batumilove/hermes-agent.",
        turn_id="turn-1",
    ).requires_evidence

    push_fix = _terminal_msg(
        "git push origin fix/foo",
        {"output": "To github.com:batumilove/hermes-agent.git\n", "exit_code": 0, "error": None},
        turn_id="turn-1",
    )
    assert evaluate_side_effect_evidence(
        [{"role": "user", "content": "push"}, push_fix],
        "I pushed branch `main` to origin.",
        turn_id="turn-1",
    ).requires_evidence

    # 5. Multi-sentence "PR #4 is open. Independent review passed for PR #5." does not print PR #4 approval
    pr4_approved = _terminal_msg(
        "gh pr view 4 --repo batumilove/hermes-agent --json number,state,url,headRefOid,statusCheckRollup",
        _gh_pr_view_payload(
            number=4,
            checks=[{"name": "Code Review", "conclusion": "SUCCESS", "status": "COMPLETED"}],
        ),
        turn_id="turn-1",
    )
    footer = build_side_effect_evidence_footer(
        [{"role": "user", "content": "check"}, pr4_approved],
        "PR #4 is open. Independent review passed for PR #5.",
        turn_id="turn-1",
    )
    assert "independent review passed" not in footer.lower()

    # 6. Reapplying identical regulator footer containing Outcome status does not duplicate Outcome status
    open_view = _terminal_msg(
        "gh pr view 584 --repo batumilove/hermes-agent --json number,state,url,headRefOid,statusCheckRollup",
        _gh_pr_view_payload(
            number=584,
            state="OPEN",
            checks=[{"name": "Code Review", "conclusion": "SUCCESS", "title": "review rate limited"}],
        ),
        turn_id="turn-1",
    )
    full_footer = build_side_effect_evidence_footer(
        [{"role": "user", "content": "ship"}, open_view],
        "I merged PR #584 in batumilove/hermes-agent.",
        turn_id="turn-1",
    )
    once = append_warning_once("I merged PR #584 in batumilove/hermes-agent.", full_footer)
    twice = append_warning_once(once, full_footer)
    assert twice.count("Outcome status:") == 1
    assert twice.count("Side-effect evidence regulator") == 1

    # 7. Multiple inline-code spans preserve every target
    assert evaluate_side_effect_evidence(
        [{"role": "user", "content": "push"}, push_fix],
        "I pushed branch `main` to `origin`.",
        turn_id="turn-1",
    ).requires_evidence
    assert evaluate_side_effect_evidence(
        [{"role": "user", "content": "merge"}, merge_pr4],
        "I merged PR `#4` and `#5` in `batumilove/hermes-agent`.",
        turn_id="turn-1",
    ).requires_evidence

    # 8. Reversed sentence order & different head revision in footer scoping
    rev_order = build_side_effect_evidence_footer(
        [{"role": "user", "content": "check"}, pr4_approved],
        "Independent review passed for PR #5. PR #4 is open.",
        turn_id="turn-1",
    )
    assert "independent review passed" not in rev_order.lower()

    wrong_rev = build_side_effect_evidence_footer(
        [{"role": "user", "content": "check"}, pr4_approved],
        "Independent review passed for PR #4 at head deadbeef.",
        turn_id="turn-1",
    )
    assert "independent review passed" not in wrong_rev.lower()

    # 9. In-word dots (v1.2) do not split sentence, and paired (target, rev) prevents cross-claim leakage
    dot_rev = evaluate_side_effect_evidence(
        [{"role": "user", "content": "check"}, pr4_approved],
        "Independent review passed for PR #4 (v1.2) at head deadbeef.",
        turn_id="turn-1",
    )
    assert dot_rev.requires_evidence and "independent_review" in dot_rev.missing_evidence_for

    paired_footer = build_side_effect_evidence_footer(
        [{"role": "user", "content": "check"}, pr4_approved],
        "Independent review passed for PR #4 at head deadbeef. Independent review passed for PR #5 at head 0c7459cc06.",
        turn_id="turn-1",
    )
    assert "independent review passed" not in paired_footer.lower()

    # 10. Single sentence with multiple PRs & revisions + satisfied PR #4 alongside unsatisfied PR #5
    multi_rev_footer = build_side_effect_evidence_footer(
        [{"role": "user", "content": "check"}, pr4_approved],
        "Independent review passed for PR #5 at head 0c7459cc06 and PR #4 at head deadbeef.",
        turn_id="turn-1",
    )
    assert "independent review passed" not in multi_rev_footer.lower()

    mixed_satisfied_footer = build_side_effect_evidence_footer(
        [{"role": "user", "content": "check"}, pr4_approved],
        "Independent review passed for PR #4 at head 0c7459cc06. Independent review passed for PR #5.",
        turn_id="turn-1",
    )
    assert "independent review passed" not in mixed_satisfied_footer.lower()

    # 11. Coordinated bare #5 with distinct rev + repeated PR #4 with distinct revs
    bare_coord = evaluate_side_effect_evidence(
        [{"role": "user", "content": "check"}, pr4_approved],
        "Independent review passed for PR #4 at head 0c7459cc06 and #5 at head deadbeef.",
        turn_id="turn-1",
    )
    assert bare_coord.requires_evidence and "independent_review" in bare_coord.missing_evidence_for

    repeated_pr = evaluate_side_effect_evidence(
        [{"role": "user", "content": "check"}, pr4_approved],
        "Independent review passed for PR #4 at head 0c7459cc06 and PR #4 at head deadbeef.",
        turn_id="turn-1",
    )
    assert repeated_pr.requires_evidence and "independent_review" in repeated_pr.missing_evidence_for

    # 12. Leading revision before target + repo-qualified repeated targets
    rev_before = evaluate_side_effect_evidence(
        [{"role": "user", "content": "check"}, pr4_approved],
        "Independent review passed for head deadbeef of PR #4 and head 0c7459cc06 of PR #4.",
        turn_id="turn-1",
    )
    assert rev_before.requires_evidence and "independent_review" in rev_before.missing_evidence_for

    repo_qual = evaluate_side_effect_evidence(
        [{"role": "user", "content": "check"}, pr4_approved],
        "Independent review passed for batumilove/hermes-agent#4 at head 0c7459cc06 and batumilove/hermes-agent#4 at head deadbeef.",
        turn_id="turn-1",
    )
    assert repo_qual.requires_evidence and "independent_review" in repo_qual.missing_evidence_for

    # 13. Single rev with multiple repo-qualified targets + targetless multiple revisions
    multi_repo_single_rev = evaluate_side_effect_evidence(
        [{"role": "user", "content": "check"}, pr4_approved],
        "Independent review passed for batumilove/hermes-agent#4 at head 0c7459cc06 and batumilove/hermes-agent#5.",
        turn_id="turn-1",
    )
    assert multi_repo_single_rev.requires_evidence and "independent_review" in multi_repo_single_rev.missing_evidence_for

    targetless_revs = evaluate_side_effect_evidence(
        [{"role": "user", "content": "check"}, pr4_approved],
        "Independent review passed for head 0c7459cc06 and head deadbeef.",
        turn_id="turn-1",
    )
    assert targetless_revs.requires_evidence and "independent_review" in targetless_revs.missing_evidence_for

    # 14. Explicitly shared trailing revision applies to all preceding targets
    pr5_deadbeef = _terminal_msg(
        "gh pr view 5 --repo batumilove/hermes-agent --json number,state,url,headRefOid,statusCheckRollup",
        _gh_pr_view_payload(
            number=5,
            head="deadbeef1234567890abcdef1234567890abcdef",
            checks=[{"name": "Code Review", "conclusion": "SUCCESS", "status": "COMPLETED"}],
        ),
        turn_id="turn-1",
    )
    shared_rev = evaluate_side_effect_evidence(
        [{"role": "user", "content": "check"}, pr4_approved, pr5_deadbeef],
        "Independent review passed for PR #4 and PR #5, both at head deadbeef.",
        turn_id="turn-1",
    )
    assert shared_rev.requires_evidence and "independent_review" in shared_rev.missing_evidence_for

    # Separate independent clauses do NOT share PR #5's trailing revision with PR #4.
    independent_clauses = evaluate_side_effect_evidence(
        [{"role": "user", "content": "check"}, pr4_approved, pr5_deadbeef],
        "Independent review passed for PR #4, and independent review passed for PR #5 at head deadbeef.",
        turn_id="turn-1",
    )
    assert not independent_clauses.requires_evidence


def test_tuple_receipts_and_repo_trailing_punctuation_are_accepted():
    """Direct tuple output from capture_tool_evidence_receipts and repo slugs followed by punctuation."""
    raw_out = json.dumps(
        {
            "output": json.dumps({"number": 589, "state": "OPEN", "headRefOid": "210142c4e23"}),
            "exit_code": 0,
        }
    )
    receipts_tuple = capture_tool_evidence_receipts(
        "terminal",
        {"command": "gh pr view 589 --repo batumilove/hermes-agent --json number,state,headRefOid"},
        raw_out,
        nested_receipts=[],
        succeeded=True,
        turn_id="turn-tuple",
    )
    assert isinstance(receipts_tuple, tuple)
    msg = {
        "role": "tool",
        "name": "terminal",
        "content": raw_out,
        "_side_effect_evidence_succeeded": True,
        "_side_effect_evidence_receipts": receipts_tuple,
    }
    for response in (
        "Checked PR #589 in batumilove/hermes-agent: state is OPEN at head 210142c4e23.",
        "Checked PR #589 in batumilove/hermes-agent, state is OPEN at head 210142c4e23.",
        "Checked PR #589 in batumilove/hermes-agent; state is OPEN at head 210142c4e23.",
    ):
        decision = evaluate_side_effect_evidence(
            [{"role": "user", "content": "check"}, msg],
            response,
            turn_id="turn-tuple",
        )
        assert not decision.requires_evidence, (response, decision)
