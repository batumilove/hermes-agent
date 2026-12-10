"""VM owner alerts share the same durable queue and target exclusions as ordinary cron notices."""

import json

import pytest

from cron import delivery_outcome, delivery_queue, scheduler_delivery


@pytest.mark.parametrize(("failed", "explicit", "homes", "expected"), [
    ("slack:report", "", ["matrix", "telegram"], "telegram"),
    ("telegram:home-telegram", "", ["telegram", "matrix"], "matrix"),
    ("slack:report", "slack:owner", ["telegram"], "slack:owner"),
    ("slack:report", "slack:report", ["telegram"], None),
    ("slack:report", "", [], None),
])
def test_delivery_refusal_queues_one_owner_notice(monkeypatch, tmp_path, failed, explicit, homes, expected):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(delivery_queue, "DELIVERY_DB", tmp_path / "cron" / "deliveries.db")
    monkeypatch.setattr(scheduler_delivery, "_iter_home_target_platforms", lambda: iter(homes))
    monkeypatch.setattr(scheduler_delivery, "_get_home_target_chat_id",
                        lambda platform: f"home-{platform}" if platform in homes else "")
    job = {"id": "job", "name": "report", "deliver": failed, "failure_deliver": explicit}
    for execution in ("first", "second"):
        delivery_outcome.record_delivery_result(job, execution, "platform refused delivery")
    row = delivery_queue.get_status("first:delivery-failure")
    if expected is None:
        assert row is None
    else:
        notice = json.loads(row["job_json"])
        assert notice["failure_deliver"] == expected
        assert row["for_failure"] and "output is saved" in row["content"]
        if not explicit:
            assert notice["attach_to_session"] is False
    assert delivery_queue.get_status("second:delivery-failure") is None
    assert job["deliver"] == failed and job["failure_deliver"] == explicit
