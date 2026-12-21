"""The admin doors answer by the backend's declared ``physical_admin`` capability."""

from __future__ import annotations

from pathlib import Path

import pytest

from persistence import PermanentStoreError, StoreUnavailable
from persistence.core.admin import PHYSICAL_ADMIN, AdminUnsupported, HealthCheckUnavailable, ProfileRepairAdmin, StoreAdmin


def test_both_doors_answer_by_the_declared_capability(backend, scope_a):
    store_answers = [backend.open_store_admin(scope_a), backend.open_store_admin(scope_a, read_only=False),
                     backend.open_store_admin(Path(scope_a.hermes_home_key) / "state.db")]
    repair_answers = [backend.open_profile_repair(scope_a, read_only=True), backend.open_profile_repair(scope_a, read_only=False)]
    if backend.capabilities.physical_admin:
        # CONTRACT: a declaring backend answers every target form with a handle, never unsupported.
        assert all(isinstance(answer, StoreAdmin) for answer in store_answers)
        assert all(isinstance(answer, ProfileRepairAdmin) for answer in repair_answers)
    else:
        # CONTRACT: any other backend answers both doors with the capability and one kind of its own, the same on every answer.
        unsupported = store_answers[0]
        assert isinstance(unsupported, AdminUnsupported) and unsupported.capability == PHYSICAL_ADMIN and unsupported.backend_kind
        assert store_answers == [unsupported] * 3
        assert repair_answers == [unsupported] * 2


def test_the_unsupported_answer_is_a_value_no_handle_protocol_accepts():
    answer = AdminUnsupported(PHYSICAL_ADMIN, "in_memory")
    assert (answer.capability, answer.backend_kind) == ("physical_admin", "in_memory")
    assert answer == AdminUnsupported("physical_admin", "in_memory")
    assert hash(answer) == hash(AdminUnsupported("physical_admin", "in_memory"))
    assert not isinstance(answer, StoreAdmin) and not isinstance(answer, ProfileRepairAdmin)


def test_an_unavailable_health_check_is_a_reason_that_is_neither_healthy_nor_damage():
    answer = HealthCheckUnavailable("could not make the probe copy (database or disk is full)")
    # CONTRACT: ``opens_cleanly`` answers a probe that could not run with this ``str`` subclass, so a caller that
    # prints reasons keeps working while one that branches tells it from None (healthy) and from damage text.
    assert isinstance(answer, str) and answer == "could not make the probe copy (database or disk is full)"
    assert not isinstance("database disk image is malformed", HealthCheckUnavailable)


def test_read_only_query_honors_the_bound_and_forbids_new_databases(backend, scope_a):
    if not backend.capabilities.physical_admin:
        return
    backend.open(scope_a)
    backend.begin_epoch(scope_a, "operator-read")
    admin = backend.open_store_admin(scope_a)
    # CONTRACT: even an operator query on a live store cannot mutate it or attach a second file.
    result = admin.query_read_only("SELECT 1 AS n UNION ALL SELECT 2", max_rows=1)
    assert result.columns == ("n",) and result.rows == ((1,),) and result.truncated
    with pytest.raises(PermanentStoreError):
        admin.query_read_only("CREATE TABLE bad(x)", max_rows=1)
    with pytest.raises(PermanentStoreError):
        admin.query_read_only("ATTACH DATABASE ':memory:' AS other", max_rows=1)
    assert admin.query_read_only("SELECT 3", max_rows=1).rows == ((3,),)


def test_delivery_recovery_never_creates_a_missing_store_or_writes_on_inspection(backend, scope_a, tmp_path):
    if not backend.capabilities.physical_admin:
        return
    missing = tmp_path / "absent.db"
    # CONTRACT: writable means reopen an existing store. Missing files stay missing.
    with pytest.raises(StoreUnavailable), backend.open_store_admin(missing, read_only=False).delivery_recovery():
        pytest.fail("unexpectedly opened a missing file")
    assert not missing.exists()
    backend.open(scope_a)
    backend.begin_epoch(scope_a, "operator-recovery")
    admin = backend.open_store_admin(scope_a)
    with admin.delivery_recovery() as tx:
        assert tx.pending_requests("") == []
        with pytest.raises(PermanentStoreError):
            tx.record_request("request", "obligation", "fingerprint", "operator", 1.0, (1, 2))
    assert admin.query_read_only(
        "SELECT name FROM sqlite_master WHERE name LIKE 'delivery_recovery_%'", max_rows=2,
    ).rows == ()
