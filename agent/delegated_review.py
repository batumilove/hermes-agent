"""Host-side evidence for structured, read-only delegated PR reviews."""

import json
import re


def review_input(command, output):
    """Only literal, unfiltered GitHub reads can establish the assessed diff."""
    view = re.fullmatch(
        r"gh pr view ([1-9]\d*) --repo ([\w.-]+/[\w.-]+) --json number,url,baseRefOid,headRefOid",
        command,
    )
    if view:
        number, repo = view.groups()
        try:
            data = json.loads(output)
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("number") != int(number):
            return None
        if data.get("url") != f"https://github.com/{repo}/pull/{number}":
            return None
        base, head = data.get("baseRefOid"), data.get("headRefOid")
        if all(
            isinstance(x, str) and re.fullmatch("[0-9a-f]{40}", x) for x in (base, head)
        ):
            return dict(
                action="review_target",
                repo=repo.lower(),
                target=f"pr#{number}",
                revision=head,
                state=base,
            )
    diff = re.fullmatch(
        r"gh api repos/([\w.-]+/[\w.-]+)/compare/([a-f0-9]{40})\.\.\.([a-f0-9]{40}) "
        r"-H 'Accept: application/vnd.github.diff'",
        command,
    )
    if diff and output.startswith("diff --git ") and re.search(r"(?m)^@@ .*@@", output):
        repo, base, head = diff.groups()
        return dict(action="review_diff", repo=repo.lower(), revision=head, state=base)


def assessed_review(child, result):
    """Require both reads in one child turn and reject any additional tool activity."""
    from agent.side_effect_evidence import _current_turn_tool_messages

    try:
        report = json.loads(result.get("final_response") or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(report, dict) or report.get("verdict") not in ("PASS", "FAIL"):
        return None
    findings = report.get("findings")
    if (
        not isinstance(findings, list)
        or not findings
        or not all(isinstance(item, str) and item.strip() for item in findings)
    ):
        return None
    messages = _current_turn_tool_messages(result.get("messages") or [])
    if len(messages) != 2:
        return None
    inputs = []
    for msg in messages:
        if (
            msg.get("name") != "terminal"
            or msg.get("_side_effect_evidence_succeeded") is not True
        ):
            return None
        reads = [
            r
            for r in msg.get("_side_effect_evidence_receipts") or []
            if isinstance(r, dict)
            and r.get("domain") == "review_input"
            and r.get("outcome") == "succeeded"
            and not r.get("nested")
        ]
        if len(reads) != 1:
            return None
        inputs.append(reads[0])
    view, diff = inputs
    if view["action"] != "review_target" or diff["action"] != "review_diff":
        return None
    if not all(
        view.get(k) and view[k] == diff.get(k)
        for k in ("turn_id", "repo", "revision", "state")
    ):
        return None
    if any(report.get(k) != view.get(k) for k in ("repo", "target", "revision")):
        return None
    reviewer = getattr(child, "model", None)
    session = getattr(child, "session_id", None)
    if not reviewer or not session:
        return None
    return dict(
        reviewer=reviewer,
        session=session,
        run=view["turn_id"],
        base=view["state"].lower(),
        verdict=report["verdict"],
        findings=findings,
        repo=view["repo"],
        target=view["target"],
        revision=view["revision"],
    )
