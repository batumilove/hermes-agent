from agent.side_effect_evidence import build_side_effect_evidence_footer as footer


def test_diagnostic_is_not_a_merge():
    assert not footer([], "GitHub returned the merge commit abcdef12 and merged state.")
    assert footer(
        [],
        "GitHub returned the merge commit abcdef12 and merged state. I merged PR #1.",
    )


def test_partial_delivery():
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
                    turn_id="op",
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
    warning = footer(
        messages, "All three PRs are merged. Independent review passed.", turn_id="op"
    )
    assert "independent_review" in warning
    assert warning.count("- merged: done") == 3
    assert "not_done" not in warning
    assert "rate limited" in warning
    assert footer(messages[:1], "All three PRs are merged.", turn_id="op")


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
    parent = SimpleNamespace(session_id="parent", _current_turn_id="op")

    def delegate(summary, reads):
        result = dict(final_response=summary, messages=reads, completed=True)
        entry = _build_result_entry(
            child, result, 0, 1, _SchemaOutcome(None, None, [], 0)
        )
        with recording_nested_evidence(turn_id="op") as nested:
            _finalize_child_results(
                [entry], [dict(goal="review")], [(0, {}, child)], parent
            )
            raw = json.dumps(dict(results=[entry], total_duration_seconds=1))
            success = tool_result_succeeded("delegate_task", raw)
            assert success
            receipts = capture_tool_evidence_receipts(
                "delegate_task", {}, raw, nested, succeeded=success, turn_id="op"
            )
        return dict(
            role="tool",
            name="delegate_task",
            _side_effect_evidence_succeeded=True,
            _side_effect_evidence_receipts=list(receipts),
        )

    claim = f"Independent review passed for org/a#1 at head {head}."
    valid = delegate(json.dumps(report), [view, diff])
    assert not footer([valid], claim, turn_id="op")
    assert footer([valid], claim.replace("org/a", "org/b"), turn_id="op")
    assert footer([valid], claim.replace(head, base), turn_id="op")
    assert footer([valid], claim, turn_id="next")
    assert footer(
        [dict(valid, _side_effect_evidence_succeeded=False)], claim, turn_id="op"
    )
    assert footer(
        [delegate(json.dumps(dict(report, verdict="FAIL")), [view, diff])],
        claim,
        turn_id="op",
    )
    assert footer(
        [delegate(json.dumps(dict(report, findings=[])), [view, diff])],
        claim,
        turn_id="op",
    )
    assert footer(
        [dict(role="tool", name="delegate_task", content=json.dumps(report))],
        claim,
        turn_id="op",
    )
    assert footer([delegate("PASS", [view, diff])], claim, turn_id="op")
    assert footer([delegate(json.dumps(report), [view])], claim, turn_id="op")
    assert footer(
        [delegate(json.dumps(dict(report, revision=base)), [view, diff])],
        claim,
        turn_id="op",
    )
    history = [valid, dict(role="user", content="diagnose")]
    assert footer(history, "Earlier in operation different, " + claim, turn_id="next")
    assert footer(
        history, "Earlier in operation op, " + claim.replace(head, base), turn_id="next"
    )
    assert not footer(history, "Earlier in operation op, " + claim, turn_id="next")
    assert footer(
        history, "Earlier in operation op, " + claim + " " + claim, turn_id="next"
    )
