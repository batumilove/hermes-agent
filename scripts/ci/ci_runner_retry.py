#!/usr/bin/env python3
"""Re-run a CI run whose only failures are macOS jobs GitHub never gave a runner.

On 2026-12-08/09 GitHub's hosted arm64 macOS runners were capacity-constrained for
hours. Every pull request's CI run ended with ``OS-specific tests / macOS-only tests``
cancelled ("The job was not acquired by Runner of type hosted even after multiple
attempts"), and with it the aggregate ``All required checks pass`` check, so each
blocked merge waited for a person to press "re-run failed jobs". A lone re-run job
acquired a runner quickly every time.

This runs from ``.github/workflows/ci-runner-retry.yml``, a ``workflow_run`` workflow
that fires once the CI run has completed (so ``gh run rerun`` is accepted) and always
reads this script from the default branch, never from the pull request head.

  - :func:`classify` (pure, testable) takes the run's job dicts and an annotation
    lookup and returns ``(decision, reason)`` with decision ``"retry"`` or ``"skip"``.
  - :func:`main` resolves the run through the GitHub API, leaves alone a run that a
    newer CI run for the same branch has superseded, and re-runs the failed jobs.

Only the exact starvation signature is retried: macOS-only jobs cancelled before any
step ran, with nothing else failed except the aggregate jobs that depend on them.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

MACOS_PREFIX = "OS-specific tests / macOS-only tests"
AGGREGATES = ("All required checks pass", "CI timing report")
STARVED = "not acquired by Runner"


def classify(jobs: list[dict], annotations) -> tuple[str, str]:
    """Whether a completed CI run may be re-run.

    ``jobs`` are the raw API job dicts of the run's latest attempt. ``annotations``
    maps a job id to the messages of its check-run annotations.
    """
    failed = [job for job in jobs if job.get("conclusion") not in ("success", "skipped")]
    if not failed:
        return "skip", "nothing failed"
    other = [job["name"] for job in failed
             if job["name"] not in AGGREGATES and not job["name"].startswith(MACOS_PREFIX)]
    if other:
        return "skip", "not runner starvation: " + "; ".join(other)
    starved = []
    for job in failed:
        if job["name"] in AGGREGATES:
            continue
        if job.get("conclusion") != "cancelled":
            return "skip", f"{job['name']} ended {job['conclusion']}, not cancelled"
        # GitHub can also record a re-queued job as cancelled before it exists, with no
        # steps and no annotation; that is starvation as well.
        if not any(STARVED in message for message in annotations(job["id"])) and job.get("steps"):
            return "skip", f"{job['name']} ran and was cancelled for another reason"
        starved.append(job["name"])
    if not starved:
        return "skip", "only aggregate jobs failed"
    return "retry", "runner-starved: " + "; ".join(starved)


def gh(*args: str) -> str:
    done = subprocess.run(["gh", *args], check=True, capture_output=True, timeout=60)
    return done.stdout.decode("utf-8", errors="replace")


def api(path: str):
    return json.loads(gh("api", path))


def main() -> int:
    run_id, repo, branch = os.environ["CI_RUN_ID"], os.environ["REPO"], os.environ["CI_BRANCH"]
    newest = json.loads(gh("run", "list", "--repo", repo, "--workflow", "ci.yaml", "--branch", branch,
                           "--limit", "1", "--json", "databaseId"))
    if newest and str(newest[0]["databaseId"]) != run_id:
        print(f"skip: superseded by CI run {newest[0]['databaseId']}")
        return 0
    jobs = api(f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100")["jobs"]
    decision, reason = classify(
        jobs, lambda job_id: [item.get("message", "") for item in
                              api(f"repos/{repo}/check-runs/{job_id}/annotations")])
    print(f"{decision}: {reason}")
    if decision != "retry":
        return 0
    gh("run", "rerun", run_id, "--repo", repo, "--failed")
    print(f"re-run requested for CI run {run_id}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyError, OSError, subprocess.SubprocessError) as exc:
        print(f"ci runner retry: {exc}", file=sys.stderr)
        sys.exit(1)
