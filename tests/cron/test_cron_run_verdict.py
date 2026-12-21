"""The completion verdict of a cron run rides the job copy the gateway's cron session holds."""

import itertools
from concurrent.futures import Future
from unittest.mock import MagicMock, patch

import pytest

from cron.scheduler import _run_agent_with_watchdog


@pytest.mark.parametrize("verdict", [None, {"status": "unverified", "summary": "Completion not verified: `x` was not written."}])
def test_run_verdict_rides_the_job_copy_for_the_cron_session_frame(verdict):
    """The gateway's cron session reads the completion verdict off the job dict it handed in, so a
    fire's message.complete can name an unverified turn (gateway/session_cron.py)."""
    job = {"id": "verdict-job"}
    fake_future = Future()
    fake_future.set_result({"final_response": "ok", **({"completion_verification": verdict} if verdict else {})})
    fake_pool = MagicMock()
    fake_pool.submit.return_value = fake_future
    with patch("cron.scheduler.concurrent.futures.ThreadPoolExecutor", return_value=fake_pool), \
         patch("cron.scheduler.concurrent.futures.wait", side_effect=[(set(), set()), ({fake_future}, set())]), \
         patch("cron.scheduler.time.monotonic", side_effect=itertools.count(step=61.0).__next__):
        _run_agent_with_watchdog(MagicMock(), "hello", job, job["id"], "verdict", "cron:verdict-job:test", None)

    assert job.get("_completion_verification") == verdict
