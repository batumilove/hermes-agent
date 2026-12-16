"""The post-response worker keeps one open store per registered DB and claims without the writer when idle.

Every ``_db_scope`` on a store nobody else holds opens a writable SessionDB (connection, WAL pragmas,
the full schema reconciliation) and closes it with a PASSIVE checkpoint. The worker entered that scope
for every registered profile on every claim pass — once per second while idle, and once per action
while draining — so on a disk-pressured host finalization spent seconds per action reopening cold
profile stores, and the idle poll was a continuous writer on every profile's ``state.db``.

Contracts pinned here:
  * a claim pass with nothing ready takes no write transaction (no BEGIN IMMEDIATE, no write count);
  * the worker opens each registered store once and reuses that handle across scope entries;
  * shutdown and a store that stops being valid release the handle it kept.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from gateway.config import GatewayConfig
from gateway.post_response import PostResponseWorker
from gateway.run import GatewayRunner
from gateway.session import SessionStore
from persistence_assembly import open_persistence, profile_scope
from persistence.sqlite import _registry as registry
from tests.fixtures.storage_holder import raw_holder
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


def _live_paths() -> set[Path]:
    return {Path(holder.db_path) for holder in registry.live_shared_session_dbs()}


@pytest.fixture
def worker_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for name in ("alpha", "beta"):
        profile = home / "profiles" / name
        profile.mkdir(parents=True)
        (profile / "config.yaml").write_text(f"terminal:\n  cwd: {profile}\n")
        with open_persistence(profile_scope(home=profile), eager=True) as seeded:
            seeded.coordination.has_post_response_barrier("warm", "warm")
    return home


def _runner(home: Path) -> GatewayRunner:
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(sessions_dir=home / "sessions")
    runner.session_store = SessionStore(home / "sessions", runner.config)
    return runner


def _drained_barrier(handle, *, obligation_id: str, actions: int) -> None:
    handle.coordination.create_final_delivery_and_barrier(
        obligation_id=obligation_id, session_key="key", session_lineage="key",
        platform="slack", chat_id="C", thread_id=None, content="final",
        actions=[{"action_kind": "update_session", "payload": {"session_key": "key", "n": n}}
                 for n in range(actions)],
    )
    assert handle.coordination.mark_final_delivery_attempting(obligation_id)
    assert handle.coordination.settle_final_delivery(obligation_id, delivered=True, expected_attempts=1)


def _drain(store) -> int:
    """Claim and complete every ready action in ordinal order; returns how many completed."""
    done = 0
    while True:
        claimed = store.claim_ready_post_response_actions(limit=1)
        if not claimed:
            return done
        for action in claimed:
            assert store.complete_post_response_action(
                action.action_key, claimed_attempt=action.claim_attempt,
                owner_pid=action.owner_pid, owner_started_at=action.owner_started_at)
            done += 1


@pytest.fixture
def idle_store(tmp_path):
    """A store whose only barrier is already done, so every claim pass finds nothing."""
    handle = storage_handle(tmp_path)
    store = raw_holder(handle)
    _drained_barrier(handle, obligation_id="idle", actions=2)
    assert _drain(store) == 2
    assert not store.has_post_response_barrier("key", "key")
    return store


def test_claim_pass_with_nothing_ready_takes_no_write_transaction(idle_store):
    before = idle_store._write_count

    assert idle_store.claim_ready_post_response_actions(limit=1) == []
    assert idle_store.claim_ready_post_response_actions(limit=5) == []
    assert idle_store._write_count == before, (
        "an idle claim pass must not BEGIN IMMEDIATE or count as a write: at one pass per registered "
        "store per second it checkpointed every profile's WAL and contended with live turn writes"
    )


def test_claim_pass_with_ready_work_still_takes_exactly_one_write(tmp_path):
    handle = storage_handle(tmp_path)
    store = raw_holder(handle)
    _drained_barrier(handle, obligation_id="ready", actions=1)
    before = store._write_count

    ready = store.list_ready_post_response_actions()
    assert len(ready) == 1
    claimed = store.claim_ready_post_response_actions(limit=1)
    assert [action.action_key for action in claimed] == [ready[0].action_key]
    assert store._write_count == before + 1
    assert store.claim_ready_post_response_actions(limit=1) == []
    assert store._write_count == before + 1, "the empty follow-up pass must not write"


def test_reclaim_of_a_dead_owner_is_still_claimed_after_the_readiness_peek(tmp_path, monkeypatch):
    """A ``running`` row whose owner died is ready work: the peek must not hide it from the claim."""
    handle = storage_handle(tmp_path)
    store = raw_holder(handle)
    _drained_barrier(handle, obligation_id="dead-owner", actions=1)
    claimed = store.claim_ready_post_response_actions(limit=1)
    assert len(claimed) == 1
    monkeypatch.setattr(store, "_post_response_owner_alive", lambda pid, started: False)

    reclaimed = store.claim_ready_post_response_actions(limit=1)

    assert [action.action_key for action in reclaimed] == [claimed[0].action_key]
    assert reclaimed[0].claim_attempt == claimed[0].claim_attempt + 1


def test_worker_opens_each_registered_store_once_and_keeps_it(worker_home, monkeypatch):
    """Three registered stores, two scope entries each: three holder opens, all still open while the worker lives.

    Before: six opens and six PASSIVE-checkpoint closes; a cold profile paid the full schema
    reconciliation on every entry, so a K-action turn on P profiles reopened stores up to K*P times."""
    home = worker_home
    paths = [home / "state.db", home / "profiles" / "alpha" / "state.db",
             home / "profiles" / "beta" / "state.db"]
    runner = _runner(home)
    opens = []
    real_open = registry._open_holder

    def counting_open(path):
        opens.append(Path(path))
        return real_open(path)

    monkeypatch.setattr(registry, "_open_holder", counting_open)
    try:
        worker = PostResponseWorker(runner)
        try:
            for _ in range(2):
                for path in paths:
                    with worker._db_scope(path) as store:
                        store.coordination.has_post_response_barrier("key", "key")
            assert sorted(opens) == sorted(set(opens)), f"a store was reopened: {opens}"
            assert set(opens) <= {path.resolve() for path in paths}
            assert {p.resolve() for p in _live_paths()} >= {p.resolve() for p in paths}
            runner.session_store.close_all_db_handles()
            assert {p.resolve() for p in _live_paths()} == {p.resolve() for p in paths}, (
                "the worker's own handles must keep every registered store open"
            )
        finally:
            assert worker.shutdown(2.0)
        assert not any(p.resolve() in _live_paths() for p in paths[1:]), (
            "shutdown must release the handles the worker kept"
        )
    finally:
        runner.session_store.close_all_db_handles()


def test_worker_drops_the_kept_store_once_its_path_stops_being_valid(worker_home):
    home = worker_home
    profile = home / "profiles" / "beta"
    path = profile / "state.db"
    runner = _runner(home)
    worker = PostResponseWorker(runner)
    try:
        with worker._db_scope(path) as store:
            store.coordination.has_post_response_barrier("key", "key")
        assert path.resolve() in _live_paths()

        shutil.rmtree(profile)

        with pytest.raises(OSError):
            with worker._db_scope(path):
                pass
        assert path.resolve() not in _live_paths(), "an invalid store must not stay pinned open"
        with worker._db_scope(home / "state.db") as store:
            assert store.coordination.has_post_response_barrier("key", "key") is False
    finally:
        assert worker.shutdown(2.0)
        runner.session_store.close_all_db_handles()


def test_worker_scope_still_binds_and_restores_the_profile(worker_home):
    """Reusing the handle must not reuse the scope: each entry binds the store's own profile and restores the caller."""
    from agent.secret_scope import get_secret
    from hermes_constants import get_hermes_home

    home = worker_home
    alpha = home / "profiles" / "alpha"
    (alpha / ".env").write_text("ALPHA_ONLY=alpha-secret\n")
    runner = _runner(home)
    worker = PostResponseWorker(runner)
    try:
        with worker._db_scope(alpha / "state.db"):
            assert get_hermes_home() == alpha
            assert get_secret("ALPHA_ONLY") == "alpha-secret"
        assert get_hermes_home() == home
        with worker._db_scope(alpha / "state.db"):
            assert get_hermes_home() == alpha
        assert get_hermes_home() == home
    finally:
        assert worker.shutdown(2.0)
        runner.session_store.close_all_db_handles()


def test_stop_during_empty_claim_skips_remaining_profiles(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner = _runner(tmp_path)
    worker = PostResponseWorker(runner)
    paths = [tmp_path / "state.db", tmp_path / "profiles/second/state.db"]
    visits = []

    @contextmanager
    def scope(path):
        def claim(*, limit):
            visits.append(path)
            worker.request_stop()
            return []

        yield SimpleNamespace(coordination=SimpleNamespace(claim_ready_post_response_actions=claim))

    monkeypatch.setattr(worker, "_round_robin_db_paths", lambda: paths)
    monkeypatch.setattr(worker, "_db_scope", scope)
    monkeypatch.setattr(worker._recovery, "poll", lambda paths: None)
    try:
        worker._run()
        assert visits == paths[:1]
    finally:
        runner.session_store.close_all_db_handles()
