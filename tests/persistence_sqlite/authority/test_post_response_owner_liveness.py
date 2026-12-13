"""Reclaim a post-response action only when its recorded owner is known to be gone."""

from gateway import status
from persistence.sqlite.authority.post_response import SessionPostResponseMixin

owner_alive = SessionPostResponseMixin._post_response_owner_alive


def _raising(error):
    def _probe(_pid):
        raise error

    return _probe


def test_unreadable_start_time_falls_back_to_pid_existence(monkeypatch):
    monkeypatch.setattr(status, "get_process_start_time", _raising(OSError()))
    monkeypatch.setattr(status, "_pid_exists", lambda _pid: False)
    assert not owner_alive(123, 100)
    monkeypatch.setattr(status, "_pid_exists", lambda _pid: True)
    assert owner_alive(123, 100)
    monkeypatch.delattr(status, "get_process_start_time")
    monkeypatch.setattr(status, "_pid_exists", lambda _pid: False)
    assert not owner_alive(123, 100)


def test_failed_or_missing_liveness_probe_never_reclaims(monkeypatch):
    monkeypatch.setattr(status, "get_process_start_time", lambda _pid: 100)
    monkeypatch.setattr(status, "_pid_exists", _raising(OSError()))
    assert owner_alive(123, 100)
    assert owner_alive(123, None)
    assert owner_alive(123, "junk")
    monkeypatch.delattr(status, "_pid_exists")
    assert owner_alive(123, 100)
    monkeypatch.setattr(status, "get_process_start_time", lambda _pid: None)
    assert owner_alive(123, 100)


def test_recycled_pid_is_dead_without_consulting_the_probe(monkeypatch):
    monkeypatch.setattr(status, "get_process_start_time", lambda _pid: 101)
    monkeypatch.setattr(status, "_pid_exists", _raising(AssertionError("probe must not run")))
    assert not owner_alive(123, 100)
