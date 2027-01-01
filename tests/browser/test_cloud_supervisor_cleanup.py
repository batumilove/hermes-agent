"""Cloud browser teardown must retire task aliases before closing the provider session."""
from unittest.mock import Mock

import pytest

from browser import session, session_cloud, session_lifecycle, supervisor
from hermes_constants import hermes_home_key
from tools import browser_use_cli


@pytest.fixture
def cloud(monkeypatch):
    registry = supervisor._SupervisorRegistry()
    monkeypatch.setattr(supervisor, "SUPERVISOR_REGISTRY", registry)
    monkeypatch.setattr(session_lifecycle, "SUPERVISOR_REGISTRY", registry)
    monkeypatch.setattr(supervisor.CDPSupervisor, "start", lambda self, **kw: None)
    stopped = []
    monkeypatch.setattr(supervisor.CDPSupervisor, "stop", lambda self: stopped.append(self))
    monkeypatch.setattr(session, "_active_sessions", {})
    monkeypatch.setattr(session_lifecycle, "start_cleanup_thread", lambda: None)
    monkeypatch.setattr(browser_use_cli, "_served_profile_tag", hermes_home_key)
    for name in ("_session_last_activity", "_session_owner_homes", "_cleanup_failures"):
        monkeypatch.setattr(session, name, {})
    provider = Mock()
    endpoint = "wss://browser.invalid/session"
    provider.create_session.return_value = {"bb_session_id": "cloud", "cdp_url": endpoint}
    monkeypatch.setattr(session_cloud, "get_cloud_provider", lambda: provider)
    monkeypatch.setattr("browser.session_cdp.get_cdp_override", lambda: "")
    key = browser_use_cli._backend_cache_key("task")
    session.get_session_info(key)
    browser_use_cli._attach_vault_supervisor({"BU_CDP_WS": endpoint}, "task")
    assert registry.get(key) and registry.get("task")
    return registry, key, provider, stopped, endpoint


def _cleanup(key, mode):
    if mode == "inactive":
        session_lifecycle._cleanup_one_inactive(key, 140)
    elif mode == "forced":
        session_lifecycle._force_reap(key)
    else:
        session_lifecycle.cleanup_single_session(key)


@pytest.mark.parametrize("mode", ["explicit", "inactive", "forced"])
def test_release_stops_both_supervisors_before_cloud_close(cloud, mode):
    registry, key, provider, stopped, _endpoint = cloud
    expected = {registry.get(key), registry.get("task")}
    at_close = []
    provider.close_session.side_effect = lambda _: at_close.append(set(stopped))
    _cleanup(key, mode)
    assert at_close == [expected]
    assert registry.get("task") is None
    assert registry.get(key) is None


def test_release_preserves_other_home_and_replacement(cloud, monkeypatch):
    registry, key, provider, stopped, endpoint = cloud
    replacement = registry.get_or_start("task", "wss://browser.invalid/new")
    monkeypatch.setattr("hermes_constants.hermes_home_key", lambda: "other")
    monkeypatch.setattr(supervisor, "hermes_home_key", lambda: "other")
    other = registry.get_or_start("other-task", endpoint)
    session_lifecycle.cleanup_single_session(key)
    provider.close_session.assert_called_once_with("cloud")
    assert registry.get("task") is replacement and replacement not in stopped
    assert registry.get("other-task") is other and other not in stopped


def test_shared_endpoint_keeps_sibling_alias(cloud):
    registry, key, provider, stopped, endpoint = cloud
    sibling = registry.get_or_start("sibling", endpoint)
    session._active_sessions["sibling"] = {
        "home_key": hermes_home_key(), "cdp_url": endpoint, "bb_session_id": "sibling",
    }
    session_lifecycle.cleanup_single_session(key)
    assert registry.get("sibling") is sibling and sibling not in stopped
    provider.close_session.assert_called_once_with("cloud")


@pytest.mark.parametrize("mode", ["explicit", "inactive", "forced"])
def test_replacement_during_stop_survives(cloud, monkeypatch, mode):
    registry, key, provider, stopped, _endpoint = cloud
    old = registry.get(key)
    replacement = {}

    def replace_on_stop(current):
        stopped.append(current)
        if current is old:
            replacement["session"] = {"bb_session_id": "new", "cdp_url": "wss://browser.invalid/new"}
            session._active_sessions[key] = replacement["session"]
            session_lifecycle.update_session_activity(key)
            registry.get_or_start(key, replacement["session"]["cdp_url"])

    monkeypatch.setattr(supervisor.CDPSupervisor, "stop", replace_on_stop)
    _cleanup(key, mode)
    provider.close_session.assert_called_once_with("cloud")
    assert key in session._session_last_activity and key in session._session_owner_homes
    assert session._active_sessions[key] is replacement["session"]
    assert registry.get(key) not in (None, old)
