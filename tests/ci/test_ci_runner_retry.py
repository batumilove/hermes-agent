"""Tests for scripts/ci/ci_runner_retry.py: only infrastructure cancellations are retried.

Each case is a completed CI run as the GitHub API reports it. The re-run must
happen for a macOS-only job that never got a runner and for a job cancelled at its
time limit while still checking out, and never for a real failure, a job that ran
real work, a manual cancellation, or a run with nothing infrastructure-related.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_PATH = _ROOT / "scripts" / "ci" / "ci_runner_retry.py"
_spec = importlib.util.spec_from_file_location("ci_runner_retry", _PATH)
if _spec is None or _spec.loader is None:
    raise ImportError("Failed to load ci_runner_retry.py")
_mod = importlib.util.module_from_spec(_spec)
sys.modules["ci_runner_retry"] = _mod
_spec.loader.exec_module(_mod)

classify = _mod.classify

MAC = "OS-specific tests / macOS-only tests"
STARVED_NOTES = [
    "The job was not acquired by Runner of type hosted even after multiple attempts",
    "Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times.",
]
RAN = [{"name": "Checkout code", "conclusion": "success"}]
CHECKOUT = "Run actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd # v6.0.2"
TIME_LIMIT_NOTES = ["The job has exceeded the maximum execution time of 10m0s", "The operation was canceled."]
MANUAL_CANCEL_NOTES = ["The run was canceled by @batumilove.", "The operation was canceled."]


def _stalled(cancelled=CHECKOUT, work="Reject PRs with no common ancestor on main"):
    """A job cancelled at its time limit while still checking out, as GitHub records it."""
    return [
        {"name": "Set up job", "conclusion": "success"},
        {"name": cancelled, "conclusion": "cancelled"},
        {"name": work, "conclusion": "skipped"},
        {"name": f"Post {CHECKOUT}", "conclusion": "success"},
        {"name": "Complete job", "conclusion": "success"},
    ]


def _job(job_id, name, conclusion, steps=None):
    return {"id": job_id, "name": name, "conclusion": conclusion, "steps": steps or []}


def _annotations(by_id=None):
    return lambda job_id: (by_id or {}).get(job_id, [])


def test_retries_a_starved_macos_job_behind_a_failed_aggregate():
    jobs = [
        _job(7, f"{MAC} (1/2)", "cancelled"),
        _job(8, f"{MAC} (2/2)", "success", RAN),
        _job(9, "All required checks pass", "failure"),
        _job(10, "Python tests / Run tests (1/8)", "success", RAN),
        _job(11, "CI timing report", "success", RAN),
    ]
    decision, reason = classify(jobs, _annotations({7: STARVED_NOTES}))
    assert decision == "retry"
    assert reason == f"runner-starved: {MAC} (1/2)"


def test_a_job_recorded_cancelled_before_it_existed_is_starvation_too():
    # GitHub's second attempt on 2026-12-08 recorded one macOS job as completed/cancelled
    # with no steps, no runner and no annotation.
    jobs = [_job(7, f"{MAC} (2/2)", "cancelled"), _job(9, "All required checks pass", "failure")]
    assert classify(jobs, _annotations())[0] == "retry"


def test_both_starved_macos_jobs_are_named():
    jobs = [_job(7, f"{MAC} (1/2)", "cancelled"), _job(8, f"{MAC} (2/2)", "cancelled"),
            _job(9, "All required checks pass", "failure")]
    decision, reason = classify(jobs, _annotations({7: STARVED_NOTES, 8: STARVED_NOTES}))
    assert decision == "retry"
    assert "(1/2)" in reason and "(2/2)" in reason


def test_a_real_failure_is_left_alone():
    jobs = [_job(7, f"{MAC} (1/2)", "cancelled"), _job(9, "All required checks pass", "failure"),
            _job(10, "Python lints / ruff enforcement (blocking)", "failure", RAN)]
    assert classify(jobs, _annotations({7: STARVED_NOTES}))[0] == "skip"


def test_a_macos_job_that_ran_is_left_alone():
    jobs = [_job(7, f"{MAC} (1/2)", "cancelled", RAN), _job(9, "All required checks pass", "failure")]
    decision, reason = classify(jobs, _annotations())
    assert decision == "skip"
    assert "ran and was cancelled" in reason


def test_a_macos_test_failure_is_left_alone():
    jobs = [_job(7, f"{MAC} (1/2)", "failure", RAN), _job(9, "All required checks pass", "failure")]
    assert classify(jobs, _annotations())[0] == "skip"


def test_an_aggregate_failure_with_nothing_starved_is_left_alone():
    jobs = [_job(9, "All required checks pass", "failure")]
    assert classify(jobs, _annotations())[0] == "skip"


def test_retries_a_job_that_stalled_in_checkout():
    # Run 48367575070 attempt 1: five jobs sat in actions/checkout until the job limit.
    jobs = [_job(20, "Deny unrelated histories / check-common-ancestor", "cancelled", _stalled()),
            _job(21, "Check no large binaries / Reject large binaries", "cancelled",
                 _stalled(cancelled="Checkout code", work="Judge fork additions against the accepted import")),
            _job(9, "All required checks pass", "failure")]
    decision, reason = classify(jobs, _annotations({20: TIME_LIMIT_NOTES, 21: TIME_LIMIT_NOTES}))
    assert decision == "retry"
    assert reason == ("checkout-stalled: Deny unrelated histories / check-common-ancestor; "
                      "Check no large binaries / Reject large binaries")


def test_an_always_run_status_emitter_does_not_hide_a_stall():
    # The supply-chain scan emits review_status with if: always(), so that one step
    # succeeds after the cancelled checkout (run 48367575070, attempt 1).
    steps = [{"name": "Set up job", "conclusion": "success"},
             {"name": "Checkout", "conclusion": "cancelled"},
             {"name": "Scan diff for critical patterns", "conclusion": "skipped"},
             {"name": "Emit review_status", "conclusion": "success"},
             {"name": "Fail on critical findings", "conclusion": "skipped"},
             {"name": "Post Checkout", "conclusion": "success"},
             {"name": "Complete job", "conclusion": "success"}]
    jobs = [_job(22, "Supply-chain scan / Scan PR for critical supply chain risks", "cancelled", steps),
            _job(9, "All required checks pass", "failure")]
    decision, reason = classify(jobs, _annotations({22: TIME_LIMIT_NOTES}))
    assert decision == "retry"
    assert reason == "checkout-stalled: Supply-chain scan / Scan PR for critical supply chain risks"


def test_a_real_step_that_succeeded_after_checkout_means_the_job_ran():
    steps = [{"name": CHECKOUT, "conclusion": "cancelled"}, {"name": "Run tests", "conclusion": "success"}]
    jobs = [_job(20, "Python tests / Run tests (3/8)", "cancelled", steps), _job(9, "All required checks pass", "failure")]
    assert classify(jobs, _annotations({20: TIME_LIMIT_NOTES}))[0] == "skip"


def test_runner_starvation_and_checkout_stalls_are_retried_together():
    jobs = [_job(7, f"{MAC} (1/2)", "cancelled"),
            _job(20, "Python lints / code health ratchet (blocking)", "cancelled", _stalled(work="Ratchet")),
            _job(9, "All required checks pass", "failure")]
    decision, reason = classify(jobs, _annotations({7: STARVED_NOTES, 20: TIME_LIMIT_NOTES}))
    assert decision == "retry"
    assert reason == f"runner-starved: {MAC} (1/2) — checkout-stalled: Python lints / code health ratchet (blocking)"


def test_a_job_cancelled_at_its_limit_after_real_work_started_is_left_alone():
    steps = [{"name": CHECKOUT, "conclusion": "success"}, {"name": "Run tests", "conclusion": "cancelled"},
             {"name": "Upload results", "conclusion": "skipped"}]
    jobs = [_job(20, "Python tests / Run tests (2/8)", "cancelled", steps), _job(9, "All required checks pass", "failure")]
    decision, reason = classify(jobs, _annotations({20: TIME_LIMIT_NOTES}))
    assert decision == "skip"
    assert "ran and was cancelled for another reason" in reason


def test_a_manual_cancel_during_checkout_is_left_alone():
    jobs = [_job(20, "Deny unrelated histories / check-common-ancestor", "cancelled", _stalled()),
            _job(9, "All required checks pass", "failure")]
    assert classify(jobs, _annotations({20: MANUAL_CANCEL_NOTES}))[0] == "skip"


def test_a_cancelled_job_with_no_later_step_is_not_assumed_to_be_a_stall():
    steps = [{"name": CHECKOUT, "conclusion": "cancelled"}, {"name": "Complete job", "conclusion": "success"}]
    jobs = [_job(20, "Only checks out", "cancelled", steps), _job(9, "All required checks pass", "failure")]
    assert classify(jobs, _annotations({20: TIME_LIMIT_NOTES}))[0] == "skip"


def test_a_real_failure_next_to_a_stall_is_left_alone():
    jobs = [_job(20, "Python tests / Run tests (3/8)", "failure", RAN),
            _job(21, "Check no large binaries / Reject large binaries", "cancelled", _stalled()),
            _job(9, "All required checks pass", "failure")]
    assert classify(jobs, _annotations({21: TIME_LIMIT_NOTES}))[0] == "skip"


def test_a_green_run_is_left_alone():
    jobs = [_job(7, f"{MAC} (1/2)", "success", RAN), _job(9, "All required checks pass", "success")]
    assert classify(jobs, _annotations()) == ("skip", "nothing failed")


def _workflow():
    yaml = pytest.importorskip("hermes_yaml")
    return yaml.safe_load((_ROOT / ".github" / "workflows" / "ci-runner-retry.yml").read_text(encoding="utf-8-sig"))


def test_workflow_fires_only_after_ci_completes_and_bounds_the_retries():
    doc = _workflow()
    trigger = doc.get(True, doc.get("on"))
    assert trigger["workflow_run"] == {"workflows": ["CI"], "types": ["completed"]}
    assert doc["permissions"] == {"actions": "write", "contents": "read"}
    condition = doc["jobs"]["retry"]["if"].replace(" ", "").replace("\n", "")
    assert "conclusion=='failure'" in condition
    assert "run_attempt<4" in condition


def test_workflow_reads_the_script_from_the_default_branch():
    doc = _workflow()
    step = doc["jobs"]["retry"]["steps"][0]
    assert step["with"]["ref"] == "${{ github.event.repository.default_branch }}"
    assert step["with"]["persist-credentials"] is False
