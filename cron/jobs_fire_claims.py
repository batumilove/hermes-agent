"""Manual trigger consumption and exact-owner fire claim rollback."""

from typing import Any


def _validate_schedule_repeat_invariant(
    schedule: dict[str, Any],
    repeat: int | dict[str, Any] | None,
) -> None:
    """Reject an impossible repeat budget on a one-shot schedule.

    A ``once`` schedule has only one eligible occurrence. Storing a larger
    repeat count is misleading: the scheduler completes the job after that
    occurrence and never consumes the remaining budget.
    """
    if schedule.get("kind") != "once":
        return
    times = repeat.get("times") if isinstance(repeat, dict) else repeat
    if times is not None and times > 1:
        raise ValueError(
            "one-shot schedules run exactly once; use an interval schedule "
            "such as 'every 10m' for repeated jobs."
        )


def manual_trigger_apply(jobs, i, record, *, job_id: str, extra_prompt):
    """Schedule a durably-attributed manual occurrence for one job record."""
    from cron.executions import create_execution, get_execution
    if _jobs.is_terminal_job(record):
        name = record.get("name", job_id)
        raise ValueError(
            f"Cannot run: job '{name}' is {record.get('state')} (terminal). "
            f"Create a new occurrence with 'hermes cron resume {name} --run-now' or '--at <ISO-8601>'."
        )
    pending = record.get("pending_trigger")
    if isinstance(pending, dict):
        existing = get_execution(str(pending.get("execution_id") or ""))
        if (existing and existing["job_id"] == record["id"]
                and existing["trigger_origin"] == "manual"
                and existing["status"] in {"claimed", "running"}):
            record["manual_run_prompt"] = extra_prompt or None
            jobs[i] = record
            _jobs.save_jobs(jobs)
            return _jobs._normalize_job_record(record)
    at = _jobs._hermes_now().isoformat()
    execution = create_execution(record["id"], source="manual", trigger_origin="manual", triggered_at=at)
    updated = dict(record, enabled=True, state="scheduled", paused_at=None, paused_reason=None,
                   next_run_at=at, manual_run_at=at, manual_run_prompt=extra_prompt or None,
                   pending_trigger={"origin": "manual", "at": at, "execution_id": execution["id"]},
                   **{_jobs.extra_fire.RESTORE_KEY: _jobs.extra_fire.restore_target(record)})
    updated.pop("pending_slot", None)
    updated.pop(_jobs.SKIP_MISSED_ON_RESUME, None)
    jobs[i] = updated
    _jobs.save_jobs(jobs)
    return _jobs._normalize_job_record(updated)


def apply_execution_trigger_fields(job: dict[str, Any], now) -> None:
    """Stamp dispatch trigger metadata before a due job is fired."""
    pending = job.get("pending_trigger")
    if isinstance(pending, dict) and pending.get("origin") == "manual":
        job["_execution_trigger_origin"] = "manual"
        job["_execution_triggered_at"] = pending.get("at")
        job["_execution_scheduled_for"] = None
        job["_execution_id"] = pending.get("execution_id")
        return
    job["_execution_trigger_origin"] = "unknown" if pending is not None else "scheduled"
    job["_execution_triggered_at"] = now.isoformat()
    job["_execution_scheduled_for"] = job.get("next_run_at")


def clear_pending_trigger(job_id: str, expected_execution_id: str) -> bool:
    """Consume only the manual trigger whose audit row was adopted by this run."""
    def apply(jobs, _i, job):
        marker = job.get("pending_trigger")
        if not isinstance(marker, dict) or marker.get("execution_id") != expected_execution_id:
            return False
        job.pop("pending_trigger", None)
        _jobs.save_jobs(jobs)
        return True
    return _jobs._with_job(job_id, apply, False)


def release_fire_claim(job_id: str, *, expected_owner: str) -> bool:
    """Re-arm the exact claimed slot if audit persistence failed before dispatch."""
    def apply(jobs, _i, job):
        claim = job.get("fire_claim")
        if not isinstance(claim, dict) or claim.get("by") != expected_owner:
            return False
        if "scheduled_for" in claim:
            job["next_run_at"] = claim["scheduled_for"]
        job["fire_claim"] = None
        _jobs.save_jobs(jobs)
        return True
    return _jobs._with_job(job_id, apply, False)


from cron import jobs as _jobs
