"""Structured partial-outcome reporting and independent-review check classification.

Separates delivery milestones (staged, published branch, open PR, merged,
installed, live verified) so partial progress is reported precisely, and
prevents green checks labelled as rate-limited/skipped or unrelated tooling
checks (such as ``npm audit``) from being treated as independent review.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Sequence


class OutcomeStage(str, Enum):
    """Ordered delivery milestones from local staging to live verification."""

    STAGED = "staged"
    PUBLISHED_BRANCH = "published_branch"
    OPEN_PR = "open_pr"
    MERGED = "merged"
    INSTALLED = "installed"
    LIVE_VERIFIED = "live_verified"


class MilestoneStatus(str, Enum):
    """Concrete status for a single delivery milestone."""

    DONE = "done"
    UNKNOWN = "unknown"
    FAILED = "failed"
    PENDING = "pending"
    NOT_APPLICABLE = "n/a"
    NOT_DONE = "not_done"
    BLOCKED = "blocked"
    SKIPPED = "skipped"


class ReviewStatus(str, Enum):
    """Independent review state derived from check runs / review decisions."""

    INDEPENDENT_APPROVED = "independent_approved"
    NOT_REVIEWED_RATE_LIMITED = "not_reviewed_rate_limited"
    NOT_REVIEWED_PENDING = "not_reviewed_pending"
    CHANGES_REQUESTED = "changes_requested"
    NOT_REVIEWED = "not_reviewed"


STAGE_LABELS: dict[OutcomeStage, str] = {
    OutcomeStage.STAGED: "staged",
    OutcomeStage.PUBLISHED_BRANCH: "published branch",
    OutcomeStage.OPEN_PR: "open PR",
    OutcomeStage.MERGED: "merged",
    OutcomeStage.INSTALLED: "installed",
    OutcomeStage.LIVE_VERIFIED: "live verified",
}

_RATE_LIMIT_RE = re.compile(
    r"\b(?:review\s+rate[\s_-]*limited|rate[\s_-]*limit(?:ed)?|quota\s+exceeded|"
    r"too\s+many\s+requests|throttled|review\s+(?:was\s+)?skipped|skipped\s+review)\b",
    re.IGNORECASE,
)
_NON_REVIEW_AUDIT_RE = re.compile(
    r"\b(?:npm|pnpm|yarn|pip|cargo|bundle|composer|security|dependency|license|vuln(?:erability)?)\s*[-_]?\s*audit\b",
    re.IGNORECASE,
)
_REVIEW_CHECK_RE = re.compile(
    r"\b(?:code[\s_-]*review|pr[\s_-]*review|pull[\s_-]*request[\s_-]*review|"
    r"independent[\s_-]*review|peer[\s_-]*review|human[\s_-]*review|"
    r"reviewer|coderabbit|copilot[\s_-]*review|greptile|codex[\s_-]*review)\b",
    re.IGNORECASE,
)
_CHANGES_REQUESTED_RE = re.compile(
    r"\b(?:changes[\s_-]*requested|action[\s_-]*required|failed|failure|rejected|blocked)\b",
    re.IGNORECASE,
)
_PENDING_STATES = frozenset({"IN_PROGRESS", "QUEUED", "PENDING", "EXPECTED", "WAITING"})
_SUCCESS_STATES = frozenset({"SUCCESS", "PASSED", "APPROVED", "COMPLETED"})


@dataclass(frozen=True)
class ReviewCheckClassification:
    """Normalized verdict for one PR/CI review check."""

    name: str
    status: ReviewStatus
    is_independent_review: bool
    reason: str


def classify_review_check(check: Mapping[str, Any]) -> ReviewCheckClassification:
    """Classify a single check run or commit status.

    A check with conclusion/state ``SUCCESS`` whose name, title, summary, or
    description indicates rate limiting, or an unrelated security/dependency
    audit check (e.g. ``npm audit``), is NEVER independent review.
    """
    name = str(check.get("name") or check.get("context") or check.get("title") or "check").strip()
    conclusion = str(check.get("conclusion") or check.get("state") or "").strip().upper()
    run_status = str(check.get("status") or "").strip().upper()
    blob = " ".join(
        str(check.get(key) or "")
        for key in ("name", "context", "title", "summary", "description", "output", "findings")
    )

    # A completed negative review can itself discuss rate limiting or audits.
    if conclusion in {"CHANGES_REQUESTED", "FAIL"} or check.get("verdict") == "FAIL":
        return ReviewCheckClassification(
            name=name,
            status=ReviewStatus.CHANGES_REQUESTED,
            is_independent_review=False,
            reason="review explicitly requested changes",
        )

    if _RATE_LIMIT_RE.search(blob):
        return ReviewCheckClassification(
            name=name,
            status=ReviewStatus.NOT_REVIEWED_RATE_LIMITED,
            is_independent_review=False,
            reason="check reported rate limited; not independent review",
        )

    if _NON_REVIEW_AUDIT_RE.search(blob):
        return ReviewCheckClassification(
            name=name,
            status=ReviewStatus.NOT_REVIEWED,
            is_independent_review=False,
            reason="automated dependency/security audit is not independent code review",
        )

    if run_status in _PENDING_STATES or conclusion in _PENDING_STATES:
        return ReviewCheckClassification(
            name=name,
            status=ReviewStatus.NOT_REVIEWED_PENDING,
            is_independent_review=False,
            reason="review check is still pending",
        )

    if conclusion in {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED"} or (
        _CHANGES_REQUESTED_RE.search(blob) and conclusion not in _SUCCESS_STATES
    ):
        return ReviewCheckClassification(
            name=name,
            status=ReviewStatus.CHANGES_REQUESTED,
            is_independent_review=False,
            reason=f"review check did not pass ({conclusion or run_status or 'failed'})",
        )

    if conclusion in {"SKIPPED", "NEUTRAL", "STALE"}:
        return ReviewCheckClassification(
            name=name,
            status=ReviewStatus.NOT_REVIEWED,
            is_independent_review=False,
            reason=f"review check was {conclusion.lower()}; not independent review",
        )

    if conclusion in _SUCCESS_STATES and _REVIEW_CHECK_RE.search(name):
        return ReviewCheckClassification(
            name=name,
            status=ReviewStatus.INDEPENDENT_APPROVED,
            is_independent_review=True,
            reason="independent review check succeeded",
        )

    return ReviewCheckClassification(
        name=name,
        status=ReviewStatus.NOT_REVIEWED,
        is_independent_review=False,
        reason="check is not an independent review approval",
    )


def _review_identity(check: Mapping[str, Any], name: str) -> tuple[str, str, str]:
    """Return source, run ID and fallback label within one PR revision."""
    if check.get("session") and check.get("run") and check.get("reviewer"):
        return "delegate", str((check["session"], check["run"])), name
    # GraphQL databaseId and the REST check-run id refer to the same run.
    run = check.get("databaseId") or check.get("check_run_id") or check.get("id")
    label = re.sub(r"[\s_-]+", "", name.casefold())
    if label.startswith("coderabbit"):
        label = "coderabbit"
    run_id = str(run or "").strip() if isinstance(run, (int, str)) and not isinstance(run, bool) else ""
    return "github", run_id, label


def _same_review_run(left: tuple[str, str, str], right: tuple[str, str, str]) -> bool:
    source, run, label = left
    other_source, other_run, other_label = right
    if source != other_source:
        return False
    # A GraphQL node ID and a numeric database ID cannot establish distinct runs.
    if run and other_run and run.isdecimal() == other_run.isdecimal():
        return run == other_run
    return label == other_label


def summarize_review_checks(checks: Sequence[Mapping[str, Any]]) -> ReviewStatus:
    """Resolve contradictory observations before accepting a distinct approval."""
    pending = False
    approvals = []
    limited = []
    for check in checks:
        if not isinstance(check, Mapping):
            continue
        result = classify_review_check(check)
        pending |= result.status == ReviewStatus.NOT_REVIEWED_PENDING
        if result.status == ReviewStatus.CHANGES_REQUESTED:
            return ReviewStatus.CHANGES_REQUESTED
        if result.status == ReviewStatus.NOT_REVIEWED_RATE_LIMITED:
            limited.append(_review_identity(check, result.name))
        elif result.is_independent_review:
            approvals.append(_review_identity(check, result.name))

    # A sparse green read cannot overrule a more informative rate-limit read.
    # Without two comparable IDs, require a different source or check label.
    for approval in approvals:
        if not any(_same_review_run(approval, blocked) for blocked in limited):
            return ReviewStatus.INDEPENDENT_APPROVED
    if limited:
        return ReviewStatus.NOT_REVIEWED_RATE_LIMITED
    if pending:
        return ReviewStatus.NOT_REVIEWED_PENDING
    return ReviewStatus.NOT_REVIEWED


@dataclass(frozen=True)
class PartialOutcomeReport:
    """Explicit per-milestone delivery report with independent review status."""

    stages: Mapping[OutcomeStage, MilestoneStatus]
    review_status: ReviewStatus = ReviewStatus.NOT_REVIEWED
    notes: Mapping[OutcomeStage, str] = field(default_factory=dict)
    review_note: str = ""


_REVIEW_STATUS_TEXT: dict[ReviewStatus, str] = {
    ReviewStatus.INDEPENDENT_APPROVED: "independent review passed",
    ReviewStatus.NOT_REVIEWED_RATE_LIMITED: "rate limited (not independent review)",
    ReviewStatus.NOT_REVIEWED_PENDING: "pending (not independent review)",
    ReviewStatus.CHANGES_REQUESTED: "changes requested (not approved)",
    ReviewStatus.NOT_REVIEWED: "not independently reviewed",
}


def build_outcome_report_from_receipts(receipts: Sequence[Any]) -> PartialOutcomeReport:
    """Derive a conservative six-stage PartialOutcomeReport from current-turn receipts."""
    stages: dict[OutcomeStage, MilestoneStatus] = {
        stage: MilestoneStatus.UNKNOWN for stage in OutcomeStage
    }
    notes: dict[OutcomeStage, str] = {}
    checks: list[Mapping[str, Any]] = []

    for rec in receipts:
        action = str(getattr(rec, "action", "") or "")
        outcome = getattr(rec, "outcome", None)
        if outcome != "succeeded":
            stage = {"pr_merge": OutcomeStage.MERGED, "pr_create": OutcomeStage.OPEN_PR,
                     "branch_push": OutcomeStage.PUBLISHED_BRANCH}.get(action)
            if stage and stages[stage] != MilestoneStatus.DONE:
                stages[stage] = {"failed": MilestoneStatus.FAILED, "blocked": MilestoneStatus.BLOCKED,
                                 "pending": MilestoneStatus.PENDING, "not_applicable": MilestoneStatus.NOT_APPLICABLE
                                 }.get(outcome, MilestoneStatus.UNKNOWN)
            continue
        if action == "pr_auto_merge_disabled" and stages[OutcomeStage.MERGED] == MilestoneStatus.PENDING:
            stages[OutcomeStage.MERGED] = MilestoneStatus.UNKNOWN
        if action == "pr_auto_merge_config" and stages[OutcomeStage.MERGED] != MilestoneStatus.DONE:
            stages[OutcomeStage.MERGED] = MilestoneStatus.PENDING
        state = str(getattr(rec, "state", "") or "").upper()
        target = getattr(rec, "target", None)
        repo = getattr(rec, "repo", None)
        ref_note = " ".join(part for part in (repo, target) if part)
        if action == "branch_push":
            stages[OutcomeStage.PUBLISHED_BRANCH] = MilestoneStatus.DONE
            if ref_note:
                notes[OutcomeStage.PUBLISHED_BRANCH] = ref_note
        elif action == "pr_create" or (action == "pr_view" and state == "OPEN"):
            stages[OutcomeStage.OPEN_PR] = MilestoneStatus.DONE
            if state == "OPEN" and stages[OutcomeStage.MERGED] == MilestoneStatus.UNKNOWN:
                stages[OutcomeStage.MERGED] = MilestoneStatus.NOT_DONE
            if ref_note:
                notes[OutcomeStage.OPEN_PR] = ref_note
        elif action == "pr_merge" or (action == "pr_view" and state == "MERGED"):
            stages[OutcomeStage.MERGED] = MilestoneStatus.DONE
            if ref_note:
                notes[OutcomeStage.MERGED] = ref_note
        rec_checks = getattr(rec, "review_checks", ())
        if rec_checks:
            checks.extend(c for c in rec_checks if isinstance(c, Mapping))

    return PartialOutcomeReport(
        stages=stages,
        review_status=summarize_review_checks(checks),
        notes=notes,
    )


def format_partial_outcome_report(report: PartialOutcomeReport) -> str:
    """Render all six milestones and the independent-review status explicitly."""
    lines: list[str] = ["Outcome status:"]
    for stage in OutcomeStage:
        status = report.stages.get(stage, MilestoneStatus.UNKNOWN)
        label = STAGE_LABELS[stage]
        note = str(report.notes.get(stage) or "").strip()
        suffix = f" ({note})" if note else ""
        lines.append(f"- {label}: {status.value}{suffix}")
    review_text = _REVIEW_STATUS_TEXT.get(report.review_status, report.review_status.value)
    if report.review_note:
        review_text = f"{review_text} — {report.review_note}"
    lines.append(f"- independent review: {review_text}")
    return "\n".join(lines)
