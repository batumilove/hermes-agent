"""Tests for scripts/ci/ci_runner_retry.py: only runner starvation is retried.

Each case is a completed CI run as the GitHub API reports it. The re-run must
happen for a macOS-only job that never got a runner, and never for a real
failure, a macOS job that ran, or a run with nothing starved.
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
