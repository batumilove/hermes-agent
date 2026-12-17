from agent.side_effect_evidence import build_side_effect_evidence_footer as footer


def test_diagnostic_is_not_a_merge():
    assert not footer([], "GitHub returned the merge commit abcdef12 and merged state.")
    assert not footer(
        [], "GitHub returned the merge commit abcdef12 and merged state for PR #1."
    )
    assert footer(
        [],
        "GitHub returned the merge commit abcdef12 and merged state. I merged PR #1.",
    )


def merged_views():
    messages = [
        {
            "role": "tool",
            "name": "terminal",
            "_side_effect_evidence_succeeded": True,
            "_side_effect_evidence_receipts": [
                dict(
                    domain="github",
                    kind="readback",
                    action="pr_view",
                    state="MERGED",
                    outcome="succeeded",
                    tool_name="terminal",
                    repo=f"org/{name}",
                    target="pr#1",
                    revision="a" * 40,
                    turn_id="SessionX:TaskABC:d924da88",
                    review_checks=[
                        dict(
                            name="CodeRabbit",
                            conclusion="SUCCESS",
                            summary="Review rate limited",
                        ),
                        dict(name="Sandchest", conclusion="SUCCESS"),
                    ],
                )
            ],
        }
        for name in "abc"
    ]
    return messages


def test_partial_delivery():
    messages = merged_views()
    warning = footer(
        messages,
        "All three PRs are merged. Independent review passed.",
        turn_id="SessionX:TaskABC:d924da88",
    )
    assert "independent_review" in warning
    assert warning.count("- merged: done") == 3
    assert "not_done" not in warning
    assert "rate limited" in warning
    assert footer(
        messages[:1], "All three PRs are merged.", turn_id="SessionX:TaskABC:d924da88"
    )


def test_child_to_parent_delivery():
    import json
    from types import SimpleNamespace
    from agent.subagents.child_run import _build_result_entry, _SchemaOutcome
    from agent.subagents.results import _finalize_child_results
    from agent.side_effect_evidence import (
        capture_tool_evidence_receipts,
        recording_nested_evidence,
        tool_result_succeeded,
    )

    base, head = "b" * 40, "a" * 40

    def read(cmd, output):
        receipts = capture_tool_evidence_receipts(
            "terminal",
            {"command": cmd},
            json.dumps(dict(output=output, exit_code=0)),
            [],
            succeeded=True,
            turn_id="child-run",
        )
        return dict(
            role="tool",
            name="terminal",
            content=output,
            _side_effect_evidence_succeeded=True,
            _side_effect_evidence_receipts=list(receipts),
        )

    view = read(
        "gh pr view 1 --repo org/a --json number,url,baseRefOid,headRefOid",
        json.dumps(
            dict(
                number=1,
                url="https://github.com/org/a/pull/1",
                baseRefOid=base,
                headRefOid=head,
            )
        ),
    )
    diff = read(
        f"gh api repos/org/a/compare/{base}...{head} -H 'Accept: application/vnd.github.diff'",
        "diff --git a/x b/x\n@@ -1 +1 @@\n-x\n+y",
    )
    report = dict(
        repo="org/a",
        target="pr#1",
        revision=head,
        verdict="PASS",
        findings=["Checked x to y"],
    )
    child = SimpleNamespace(session_id="child", model="reviewer")
    parent = SimpleNamespace(
        session_id="parent", _current_turn_id="SessionX:TaskABC:d924da88"
    )

    def delegate(summary, reads):
        result = dict(final_response=summary, messages=reads, completed=True)
        entry = _build_result_entry(
            child, result, 0, 1, _SchemaOutcome(None, None, [], 0)
        )
        with recording_nested_evidence(turn_id="SessionX:TaskABC:d924da88") as nested:
            _finalize_child_results(
                [entry], [dict(goal="review")], [(0, {}, child)], parent
            )
            raw = json.dumps(dict(results=[entry], total_duration_seconds=1))
            success = tool_result_succeeded("delegate_task", raw)
            assert success
            receipts = capture_tool_evidence_receipts(
                "delegate_task",
                {},
                raw,
                nested,
                succeeded=success,
                turn_id="SessionX:TaskABC:d924da88",
            )
        return dict(
            role="tool",
            name="delegate_task",
            _side_effect_evidence_succeeded=True,
            _side_effect_evidence_receipts=list(receipts),
        )

    claim = f"Independent review passed for org/a#1 at head {head}."
    valid = delegate(json.dumps(report), [view, diff])
    assert not footer([valid], claim, turn_id="SessionX:TaskABC:d924da88")
    assert footer(
        [valid], claim.replace("org/a", "org/b"), turn_id="SessionX:TaskABC:d924da88"
    )
    assert footer(
        [valid], claim.replace(head, base), turn_id="SessionX:TaskABC:d924da88"
    )
    assert footer([valid], claim, turn_id="next")
    assert footer(
        [dict(valid, _side_effect_evidence_succeeded=False)],
        claim,
        turn_id="SessionX:TaskABC:d924da88",
    )
    assert footer(
        [delegate(json.dumps(dict(report, verdict="FAIL")), [view, diff])],
        claim,
        turn_id="SessionX:TaskABC:d924da88",
    )
    assert footer(
        [delegate(json.dumps(dict(report, findings=[])), [view, diff])],
        claim,
        turn_id="SessionX:TaskABC:d924da88",
    )
    assert footer(
        [dict(role="tool", name="delegate_task", content=json.dumps(report))],
        claim,
        turn_id="SessionX:TaskABC:d924da88",
    )
    assert footer(
        [delegate("PASS", [view, diff])], claim, turn_id="SessionX:TaskABC:d924da88"
    )
    assert footer(
        [delegate(json.dumps(report), [view])],
        claim,
        turn_id="SessionX:TaskABC:d924da88",
    )
    assert footer(
        [delegate(json.dumps(dict(report, revision=base)), [view, diff])],
        claim,
        turn_id="SessionX:TaskABC:d924da88",
    )
    history = [valid, dict(role="user", content="diagnose")]
    assert footer(
        history,
        "Earlier in operation sessionx:taskabc:d924da88, " + claim,
        turn_id="next",
    )
    assert footer(history, "Earlier in operation different, " + claim, turn_id="next")
    assert footer(
        history,
        "Earlier in operation SessionX:TaskABC:d924da88, " + claim.replace(head, base),
        turn_id="next",
    )
    assert not footer(
        history,
        "Earlier in operation SessionX:TaskABC:d924da88, " + claim,
        turn_id="next",
    )
    assert footer(
        history,
        "Earlier in operation SessionX:TaskABC:d924da88, " + claim + " " + claim,
        turn_id="next",
    )

    for note in ("Review rate limited", "Review skipped"):
        assert footer(
            [delegate(json.dumps(dict(report, findings=[note])), [view, diff])],
            claim,
            turn_id="SessionX:TaskABC:d924da88",
        )
    combined = "All three PRs are merged. Independent review passed."
    reviews = []
    for name in "abcd":
        repo = f"org/{name}"
        child.session_id = "child-" + name
        target = read(
            f"gh pr view 1 --repo {repo} --json number,url,baseRefOid,headRefOid",
            json.dumps(
                dict(
                    number=1,
                    url=f"https://github.com/{repo}/pull/1",
                    baseRefOid=base,
                    headRefOid=head,
                )
            ),
        )
        patch = read(
            f"gh api repos/{repo}/compare/{base}...{head} -H 'Accept: application/vnd.github.diff'",
            diff["content"],
        )
        reviews.append(delegate(json.dumps(dict(report, repo=repo)), [target, patch]))
    views = merged_views()
    views[0]["_side_effect_evidence_receipts"][0]["review_checks"].append(
        dict(name="CodeRabbit", conclusion="SUCCESS")
    )
    assert not footer(
        views + reviews[:3], combined, turn_id="SessionX:TaskABC:d924da88"
    )
    assert footer(views + reviews[1:], combined, turn_id="SessionX:TaskABC:d924da88")
    assert footer(
        views + reviews[:3],
        "All three PRs are merged (org/a#1, org/b#1, org/d#1).",
        turn_id="SessionX:TaskABC:d924da88",
    )
    grouped_claims = (
        "- All three PRs are merged\n- Independently reviewed.",
        "All three PRs are merged. Each was independently reviewed.",
        "1. All three PRs are merged.\n2. Independently reviewed.",
    )
    turn = "SessionX:TaskABC:d924da88"
    for claim in grouped_claims:
        assert not footer(views + reviews[:3], claim, turn_id=turn)
        assert "independent_review" in footer(views + reviews[:1], claim, turn_id=turn)
    views[0]["_side_effect_evidence_receipts"][0]["revision"] = base
    assert footer(views + reviews[:3], combined, turn_id="SessionX:TaskABC:d924da88")
    for msg in views:
        msg["_side_effect_evidence_receipts"][0].update(
            action="pr_merge", kind="mutation", revision=None
        )
    assert footer(views + reviews[3:], combined, turn_id="SessionX:TaskABC:d924da88")
    for claim in grouped_claims:
        assert "independent_review" in footer(views + reviews[:1], claim, turn_id=turn)
    scoped = f"All three PRs are merged. Separately, independent review passed for org/a#1 at head {head}."
    assert not footer(views + reviews[:1], scoped, turn_id=turn)



def test_failed_pending_and_inapplicable_stages():
    from agent.side_effect_evidence import (
        SideEffectReceipt,
        extract_side_effect_receipts,
    )
    from agent.outcome_reporting import build_outcome_report_from_receipts, OutcomeStage

    for status, expected in (
        ("failed", "failed"),
        ("pending", "pending"),
        ("not_applicable", "n/a"),
    ):
        rec = SideEffectReceipt.from_dict(
            dict(
                domain="github",
                action="pr_merge",
                kind="mutation",
                tool_name="terminal",
                outcome=status,
            )
        )
        assert (
            build_outcome_report_from_receipts([rec]).stages[OutcomeStage.MERGED].value
            == expected
        )
    for flag, expected in (("--auto", "pending"), ("--disable-auto", "unknown")):
        receipts = extract_side_effect_receipts(
            "terminal",
            dict(command=f"gh pr merge 1 -R org/a {flag}"),
            dict(exit_code=0),
            succeeded=True,
        )
        assert (
            build_outcome_report_from_receipts(receipts)
            .stages[OutcomeStage.MERGED]
            .value
            == expected
        )


def test_unbound_or_transformed_rollup_cannot_approve():
    import json
    from agent.side_effect_evidence import capture_tool_evidence_receipts

    check = dict(name="Code Review", conclusion="SUCCESS")
    for command, fields in [
        ("gh pr view --json statusCheckRollup", {}),
        (
            "gh pr view 1 --repo org/a --json number,headRefOid,statusCheckRollup --jq .",
            dict(number=1, headRefOid="a" * 40),
        ),
        (
            "gh pr view 1 --repo org/a --json number,headRefOid,statusCheckRollup",
            dict(number=2, headRefOid="a" * 40),
        ),
    ]:
        raw = dict(
            exit_code=0, output=json.dumps(dict(statusCheckRollup=[check], **fields))
        )
        receipts = capture_tool_evidence_receipts(
            "terminal",
            dict(command=command),
            raw,
            [],
            succeeded=True,
            turn_id="current",
        )
        msg = dict(
            role="tool",
            name="terminal",
            _side_effect_evidence_succeeded=True,
            _side_effect_evidence_receipts=receipts,
        )
        warning = footer([msg], "Independent review passed.", turn_id="current")
        assert "independent_review" in warning
        assert "independent review passed" not in warning.lower()


def test_delivery_qualifies_only_the_unverified_review(monkeypatch):
    from agent.turn_finalizer import finalize_turn
    from tests.agent.test_turn_finalizer_final_response_persistence import FakeAgent

    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *_a, **_kw: [])
    agent = FakeAgent()
    claim = "All three PRs are merged. Independent review passed."
    messages = [dict(role="user", content="report"), *merged_views()]
    result = finalize_turn(
        agent,
        final_response=claim,
        api_call_count=1,
        interrupted=False,
        failed=False,
        messages=messages,
        conversation_history=[],
        effective_task_id="TaskABC",
        turn_id="SessionX:TaskABC:d924da88",
        user_message="report",
        original_user_message="report",
        _should_review_memory=False,
        _turn_exit_reason="text_response(final)",
    )
    delivered = result["final_response"]
    assert delivered.count("- merged: done") == 3
    assert delivered.count("Side-effect evidence regulator") == 1
    assert "evidence for: independent_review." in delivered
    assert agent.persisted_messages[-1]["content"] == claim
    assert not footer([], "Earlier, all three PRs are merged.")
    assert footer([], "Earlier, all three PRs are merged. I merged PR #5.")


def test_merge_timestamp_without_state_survives_delivery():
    import json
    from agent.side_effect_evidence import capture_tool_evidence_receipts

    raw = dict(
        exit_code=0,
        output=json.dumps(
            dict(
                mergedAt="2026-12-17T00:00:00Z",
                headRefOid="a" * 40,
                mergeCommit=dict(oid="b" * 40),
                statusCheckRollup=[
                    dict(
                        name="CodeRabbit",
                        conclusion="SUCCESS",
                        summary="Review rate limited",
                    ),
                    dict(name="Sandchest", conclusion="SUCCESS"),
                ],
            )
        ),
    )
    receipts = capture_tool_evidence_receipts(
        "terminal",
        dict(
            command="gh pr view 1 --repo org/a --json mergedAt,headRefOid,mergeCommit,statusCheckRollup"
        ),
        raw,
        [],
        succeeded=True,
        turn_id="turn",
    )
    msg = dict(
        role="tool",
        name="terminal",
        _side_effect_evidence_succeeded=True,
        _side_effect_evidence_receipts=receipts,
    )
    warning = footer([msg], "Independent review passed for org/a#1.", turn_id="turn")
    assert "independent_review" in warning
    assert "- merged: done" in warning
    assert "not_done" not in warning


def test_conflicting_review_observations_are_scoped_to_one_run():
    from agent.outcome_reporting import ReviewStatus, summarize_review_checks

    green = dict(name="CodeRabbit", conclusion="SUCCESS", databaseId=123)
    limited = dict(green, summary="Review rate limited")
    claim = "Independent review passed for org/a#1 at head " + "a" * 40 + "."
    for first, second in ((green, limited), (limited, green)):
        messages = [merged_views()[0], merged_views()[0]]
        for message, check in zip(messages, (first, second)):
            message["_side_effect_evidence_receipts"][0]["review_checks"] = [check]
        warning = footer(messages, claim, turn_id="SessionX:TaskABC:d924da88")
        assert "independent_review" in warning
        assert "rate limited" in warning
        assert "- merged: done" in warning
        assert "independent review passed" not in warning.lower()

    for other in (
        dict(green, databaseId=124),
        dict(name="Code Review", conclusion="SUCCESS"),
    ):
        assert (
            summarize_review_checks([limited, other])
            == ReviewStatus.INDEPENDENT_APPROVED
        )
    for observation in (
        dict(green, databaseId=None),
        dict(green, databaseId=None, id="CR_node123"),
        dict(green, databaseId=None, id=123),
        dict(green, databaseId="123"),
        dict(green, name="CodeRabbit Review"),
    ):
        assert (
            summarize_review_checks([limited, observation])
            == ReviewStatus.NOT_REVIEWED_RATE_LIMITED
        )


def test_failed_review_about_throttling_cannot_be_overridden():
    from agent.outcome_reporting import ReviewStatus, summarize_review_checks

    failed = dict(
        name="Independent review", verdict="FAIL", conclusion="CHANGES_REQUESTED",
        findings=["Missing rate limit on throttled requests"],
    )
    green = dict(name="CodeRabbit", conclusion="SUCCESS")
    for checks in ([failed, green], [green, failed]):
        assert summarize_review_checks(checks) == ReviewStatus.CHANGES_REQUESTED


def test_auto_merge_configuration_supersedes_open_or_failed_but_not_done():
    from types import SimpleNamespace
    from agent.outcome_reporting import OutcomeStage, build_outcome_report_from_receipts

    auto = SimpleNamespace(action="pr_auto_merge_config", outcome="succeeded")
    for action, outcome, state, expected in (
        ("pr_view", "succeeded", "OPEN", "pending"),
        ("pr_create", "succeeded", "OPEN", "pending"),
        ("pr_merge", "failed", "", "pending"),
        ("pr_view", "succeeded", "MERGED", "done"),
    ):
        first = SimpleNamespace(action=action, outcome=outcome, state=state)
        report = build_outcome_report_from_receipts([first, auto])
        assert report.stages[OutcomeStage.MERGED].value == expected


def test_same_sentence_review_requires_every_merged_head():
    messages = merged_views()
    turn = "SessionX:TaskABC:d924da88"
    claim = "All three PRs are merged and independently reviewed."
    receipts = [m["_side_effect_evidence_receipts"][0] for m in messages]
    approval = dict(name="CodeRabbit", conclusion="SUCCESS")
    for receipt in receipts:
        receipt["review_checks"] = []
    receipts[0]["review_checks"] = [approval]
    assert "independent_review" in footer(messages, claim, turn_id=turn)
    for receipt in receipts[1:]:
        receipt["review_checks"] = [approval]
    assert not footer(messages, claim, turn_id=turn)
    receipts[-1].pop("revision")
    assert "independent_review" in footer(messages, claim, turn_id=turn)
