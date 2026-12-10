#!/usr/bin/env python3
"""Re-run a CI run whose only failures are infrastructure cancellations.

Two signatures, both met on 2026-12-08/09 while GitHub's hosted runners were degraded:

  - **Runner starvation.** The arm64 macOS runners were capacity-constrained for hours, so
    ``OS-specific tests / macOS-only tests`` ended cancelled ("The job was not acquired by
    Runner of type hosted even after multiple attempts") before any step ran.
  - **Checkout stalls.** Jobs on ordinary runners sat in their checkout step until the job
    time limit cancelled them ("The job has exceeded the maximum execution time"), with no
    later step run.

Either one fails the aggregate ``All required checks pass`` check, so each blocked merge
waited for a person to press "re-run failed jobs". A lone re-run job acquired a runner and
completed quickly every time.

This runs from ``.github/workflows/ci-runner-retry.yml``, a ``workflow_run`` workflow
that fires once the CI run has completed (so ``gh run rerun`` is accepted) and always
reads this script from the default branch, never from the pull request head.

  - :func:`classify` (pure, testable) takes the run's job dicts and an annotation
    lookup and returns ``(decision, reason)`` with decision ``"retry"`` or ``"skip"``.
  - :func:`main` resolves the run through the GitHub API, leaves alone a run that a
    newer CI run for the same branch has superseded, and re-runs the failed jobs.

Only those two signatures are retried, and only with nothing else failed except the
aggregate jobs that depend on them. A cancellation for any other reason, including a
manual one, is left alone.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

MACOS_PREFIX = "OS-specific tests / macOS-only tests"
AGGREGATES = ("All required checks pass", "CI timing report")
STARVED = "not acquired by Runner"
TIME_LIMIT = "exceeded the maximum execution time"
CHECKOUT_STEP = re.compile(r"check.?out", re.IGNORECASE)
REPORT_STEP = re.compile(r"review_status", re.IGNORECASE)
BOOKKEEPING_STEP = ("Post ", "Complete job")


def stalled_in_checkout(job: dict) -> bool:
    """Whether a job was cancelled inside its checkout step before any real step ran.

    GitHub records the checkout step as ``cancelled`` and every later step as ``skipped``,
    except an always-run ``review_status`` emitter and the post and completion steps, none
    of which count as work.
    """
    steps = job.get("steps") or []
    first = next((i for i, step in enumerate(steps) if CHECKOUT_STEP.search(step.get("name", ""))), None)
    if first is None:
        return False
    later = [step for step in steps[first + 1:] if not step.get("name", "").startswith(BOOKKEEPING_STEP)]
    return bool(later) and all(
        step.get("conclusion") == "skipped"
        or (step.get("conclusion") == "success" and REPORT_STEP.search(step.get("name", "")))
        for step in later)


def classify(jobs: list[dict], annotations) -> tuple[str, str]:
    """Whether a completed CI run may be re-run.

    ``jobs`` are the raw API job dicts of the run's latest attempt. ``annotations``
    maps a job id to the messages of its check-run annotations.
    """
    failed = [job for job in jobs if job.get("conclusion") not in ("success", "skipped")]
    if not failed:
        return "skip", "nothing failed"
    infrastructure: list[tuple[str, str]] = []
    for job in failed:
        name = job["name"]
        if name in AGGREGATES:
            continue
        if job.get("conclusion") != "cancelled":
            return "skip", f"{name} ended {job['conclusion']}, not cancelled"
        notes = [message for message in annotations(job["id"])]
        # GitHub can also record a re-queued job as cancelled before it exists, with no
        # steps and no annotation; that is starvation as well.
        if name.startswith(MACOS_PREFIX) and (not job.get("steps") or any(STARVED in m for m in notes)):
            infrastructure.append(("runner-starved", name))
        elif any(TIME_LIMIT in message for message in notes) and stalled_in_checkout(job):
            infrastructure.append(("checkout-stalled", name))
        else:
            return "skip", f"{name} ran and was cancelled for another reason"
    if not infrastructure:
        return "skip", "only aggregate jobs failed"
    parts = []
    for kind in ("runner-starved", "checkout-stalled"):
        names = [name for found, name in infrastructure if found == kind]
        if names:
            parts.append(f"{kind}: " + "; ".join(names))
    return "retry", " — ".join(parts)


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
