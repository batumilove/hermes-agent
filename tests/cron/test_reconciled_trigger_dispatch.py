"""Reconciled trigger provenance through the real jobs store and execution ledger."""
from concurrent.futures import ThreadPoolExecutor

from cron import executions, jobs, scheduler
from tools.cronjob_tools import _execute_job_now


def test_replacing_terminal_manual_attempt_consumes_its_trigger(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    job = jobs.create_job(prompt="recover", schedule="every 1h")
    marker = jobs.trigger_job(job["id"])["pending_trigger"]
    executions.finish_execution(marker["execution_id"], success=False)
    due = jobs.get_due_jobs()[0]
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = scheduler._submit_with_guard(due, pool, lambda item: item["execution_id"])
        replacement = future.result(timeout=10)
    assert replacement != marker["execution_id"]
    assert executions.get_execution(replacement)["trigger_origin"] == "manual"
    assert jobs.get_job(job["id"]).get("pending_trigger") is None


def test_direct_recovery_preserves_newer_manual_trigger(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(scheduler, "_launch_external_cron_worker", lambda _job: True)
    job = jobs.create_job(prompt="recover", schedule="every 1h")
    first = jobs.trigger_job(job["id"])["pending_trigger"]
    due = jobs.get_due_jobs()[0]
    executions.finish_execution(first["execution_id"], success=False)
    newer = jobs.trigger_job(job["id"])["pending_trigger"]
    assert scheduler.run_one_job(due)
    assert due["execution_id"] not in {first["execution_id"], newer["execution_id"]}
    assert jobs.get_job(job["id"])["pending_trigger"] == newer


def test_real_manual_script_run_publishes_terminal_provenance(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    scripts = home / "scripts"
    scripts.mkdir()
    script = scripts / "collector.py"
    script.write_text('print("collector result")\n')
    monkeypatch.setattr(scheduler, "_launch_external_cron_worker", lambda _job: False)
    job = jobs.create_job(
        prompt="", schedule="every 1h", script=str(script), no_agent=True, deliver="local",
    )
    result = _execute_job_now(job)
    assert result["success"] is True, result
    row = executions.latest_execution(job["id"])
    assert row["trigger_origin"] == "manual"
    assert row["scheduled_for"] is None
    assert row["status"] == "completed"
    assert not scheduler.is_job_running(job["id"])
    assert jobs.get_job(job["id"])["last_status"] == "ok"
