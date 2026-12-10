"""Deferred receipt work binds its owning profile and restores the caller after failure."""

from types import SimpleNamespace

import pytest

from agent.secret_scope import get_secret
from gateway.config import GatewayConfig
from gateway.post_response import PostResponseWorker
from gateway.run import GatewayRunner
from gateway.session import SessionStore
from hermes_constants import get_hermes_home
from hermes_scope import current_scope, current_state
from persistence_assembly import open_persistence, profile_scope
from terminal_backends.terminal_scope import terminal_env


@pytest.fixture
def receipt_owner(tmp_path, monkeypatch):
    home = tmp_path / "home"
    owner = home / "profiles" / "receipt-owner"
    owner.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    (owner / ".env").write_text("OPENAI_API_KEY=receipt-owner-secret\n")
    (owner / "config.yaml").write_text(f"terminal:\n  cwd: {owner}\n")
    with open_persistence(profile_scope(home=owner)) as persistence:
        persistence.coordination.create_final_delivery_and_barrier(
            obligation_id="receipt", session_key="route", session_lineage="session",
            platform="telegram", chat_id="chat", thread_id=None, content="final", adapter_profile="owner", actions=[],
        )
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.session_store = SessionStore(home / "sessions", GatewayConfig())
    try:
        yield runner, home, owner
    finally:
        runner.session_store.close_all_db_handles()


def _assert_owner(owner):
    assert current_scope() is not None
    assert current_scope().agent == str(owner)
    assert get_hermes_home() == owner
    assert get_secret("OPENAI_API_KEY") == "receipt-owner-secret"
    assert terminal_env("TERMINAL_CWD") == str(owner)


def test_worker_restores_profile_state_after_action_failure(receipt_owner):
    runner, home, owner = receipt_owner
    worker = PostResponseWorker(runner)
    before = current_state()
    try:
        with pytest.raises(RuntimeError, match="action failed"):
            with worker._db_scope(owner / "state.db") as persistence:
                _assert_owner(owner)
                assert persistence.scope.profile_dir == owner
                raise RuntimeError("action failed")
        assert current_state() == before
        assert get_hermes_home() == home
    finally:
        assert worker.shutdown(0.1)


def test_receipt_attempt_and_settlement_bind_the_captured_profile(receipt_owner, monkeypatch):
    runner, home, owner = receipt_owner
    original = SessionStore.persistence
    reads = []

    def scoped_persistence(store):
        _assert_owner(owner)
        reads.append(owner)
        return original.__get__(store)

    monkeypatch.setattr(SessionStore, "persistence", property(scoped_persistence))
    handoff = SimpleNamespace(post_response_db_path=owner / "state.db", obligation_id="receipt")
    before = current_state()
    assert runner._mark_final_response_handoff_attempting(handoff)
    assert current_state() == before
    assert runner._settle_final_response_handoff(handoff, delivered=True)
    assert current_state() == before
    assert get_hermes_home() == home
    assert reads == [owner, owner]
