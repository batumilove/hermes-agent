"""A run whose result cannot be delivered must reach the owner through a lane that does not
depend on the failed target (cron.scheduler._alert_delivery_failure); the run's own delivery
error stays recorded for bookkeeping and the daily watchdog.
"""

import pytest

import cron.scheduler as sched
import cron.scheduler_delivery as sd


class _Sent:
    def __init__(self):
        self.calls = []
        self.marked = []


@pytest.fixture
def sent(monkeypatch):
    box = _Sent()
    monkeypatch.setattr(sched, "_upsert_incident_for_failure",
                        lambda job, error, output_file=None: (False, "inc-1"))
    monkeypatch.setattr(sched, "_mark_incident_alerted", box.marked.append)
    monkeypatch.setattr(sd, "_iter_home_target_platforms", lambda: iter(["mattermost", "telegram"]))
    monkeypatch.setattr(sd, "_get_home_target_chat_id",
                        lambda p: {"telegram": "42", "mattermost": ""}.get(p, ""))
    monkeypatch.setattr(
        sd, "_deliver_result",
        lambda job, content, adapters=None, loop=None, *, for_failure=False:
            box.calls.append((job, content, for_failure)) or None)
    return box


def _job(**extra):
    return {"id": "job1", "name": "Woot", "deliver": "mattermost:wu4s", "execution_id": "ex1",
            "fire_claim": {"by": "x"}, **extra}


def test_alert_leaves_through_telegram_home_when_target_failed(sent):
    job = _job()
    sched._alert_delivery_failure(job, "Mattermost HTTP 403", run_ok=True, output_file="/o.md",
                                  adapters=None, loop=None)
    assert job["deliver"] == "mattermost:wu4s" and "execution_id" in job  # the real job is untouched
    ((alert_job, content, for_failure),) = sent.calls
    assert alert_job["deliver"] == "telegram" and for_failure is False
    assert "execution_id" not in alert_job and "fire_claim" not in alert_job
    assert "Woot" in content and "403" in content and "/o.md" in content and "report" in content
    assert sent.marked == ["inc-1"]


def test_failure_deliver_lane_wins_and_names_a_lost_failure_notice(sent):
    sched._alert_delivery_failure(_job(failure_deliver="telegram:999"), "x", run_ok=False,
                                  output_file=None, adapters=None, loop=None)
    ((alert_job, content, _),) = sent.calls
    assert alert_job["deliver"] == "telegram:999" and "failure_deliver" not in alert_job
    assert "failure notice" in content and "/o.md" not in content


def test_withheld_incident_sends_nothing(sent, monkeypatch):
    monkeypatch.setattr(sched, "_upsert_incident_for_failure",
                        lambda job, error, output_file=None: (True, None))
    sched._alert_delivery_failure(_job(), "x", run_ok=True, output_file=None, adapters=None, loop=None)
    assert sent.calls == [] and sent.marked == []


def test_alert_never_raises_and_does_not_mark_alerted(sent, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("telegram down")
    monkeypatch.setattr(sd, "_deliver_result", boom)
    sched._alert_delivery_failure(_job(), "x", run_ok=True, output_file=None, adapters=None, loop=None)
    assert sent.marked == []


def test_falls_back_to_every_home_channel_without_a_telegram_home(sent, monkeypatch):
    monkeypatch.setattr(sd, "_get_home_target_chat_id", lambda p: "")
    sched._alert_delivery_failure(_job(), "x", run_ok=True, output_file=None, adapters=None, loop=None)
    ((alert_job, _, _),) = sent.calls
    assert alert_job["deliver"] == "all"
