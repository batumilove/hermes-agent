"""Daemon admission honors the reversible fork maintenance gate."""
from types import SimpleNamespace

import pytest

from gateway.session_authority import SessionAuthority
from persistence.core.errors import AuthorityRefusal
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.authority._admission_store import admit_session_input, claim_session_input
from persistence.sqlite.authority._runtime_ends import begin_runtime_epoch
from persistence.sqlite.conversation._store.sessions import create_session
from tests.persistence_sqlite.core._lent_store import lent_store


def test_external_drain_fences_transaction_and_preserves_queued_input(tmp_path):
    db = StoreHolder(tmp_path / "state.db")
    try:
        create_session(db, "s", source="cli")
        epoch = begin_runtime_epoch(db, instance_id="owner")
        runner = SimpleNamespace(_draining=False, _external_drain_active=False)
        authority = SessionAuthority(runner, profile_id="p", instance_id="owner", persistence=lent_store(db), epoch=epoch)
        row, _ = admit_session_input(db, epoch=epoch, principal_id="human", session_id="s",
                                  request_id="one", payload={})
        guard = authority.gate_refusal
        runner._external_drain_active = True
        with pytest.raises(AuthorityRefusal, match="runtime_draining"):
            authority._require_admission_open()
        with pytest.raises(AuthorityRefusal, match="runtime_draining"):
            claim_session_input(db, epoch=epoch, session_id="s", gate=guard)
        runner._external_drain_active = False
        authority._require_admission_open()
        claimed = claim_session_input(db, epoch=epoch, session_id="s", gate=guard)
        assert claimed["admission_id"] == row["admission_id"]
        runner._draining = True
        with pytest.raises(AuthorityRefusal, match="runtime_draining"):
            authority._require_admission_open()
    finally:
        db.close()


def test_release_wakes_existing_queues_but_never_reopens_shutdown(tmp_path):
    db = StoreHolder(tmp_path / "state.db")
    try:
        runner = SimpleNamespace(_draining=False, _external_drain_active=True)
        authority = SessionAuthority(runner, profile_id="p", instance_id="owner", persistence=lent_store(db),
                                     epoch=begin_runtime_epoch(db, instance_id="owner"))
        authority.sessions["s"] = object()
        scheduled = []
        authority._schedule = scheduled.append
        authority.resume_after_external_drain()
        assert scheduled == []
        runner._external_drain_active = False
        authority.resume_after_external_drain()
        assert [ref.session_id for ref in scheduled] == ["s"]
        runner._draining = True
        authority.resume_after_external_drain()
        assert len(scheduled) == 1
    finally:
        db.close()
