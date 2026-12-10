"""Compatibility and pin regressions for the deliberately narrow candidate."""
from pathlib import Path
from types import SimpleNamespace
import pytest

ROOT = Path(__file__).resolve().parents[2]

@pytest.mark.parametrize('actual', ['a' * 40, 'b' * 40, None])
def test_noop_cannot_replace_selected_pin(actual, tmp_path, monkeypatch):
    from hermes_cli import update_cmd

    completed = []
    main = SimpleNamespace(PROJECT_ROOT=tmp_path)
    monkeypatch.setattr(update_cmd, '_m', lambda: main)
    monkeypatch.setattr(update_cmd, '_capture_head_sha', lambda *a: actual)
    monkeypatch.setattr(update_cmd, '_complete_source_update', completed.append)
    monkeypatch.setattr(update_cmd, '_record_stop', lambda *a: None)
    monkeypatch.setattr(update_cmd._commit, 'claim_no_move_commit_or_refuse', lambda: None)
    request = {'expected_sha': 'a' * 40, 'selected_source_sha': 'a' * 40}
    plan = SimpleNamespace(auto_stash_ref=None, parked_branch_switched=False, upstream_checked=True)
    if actual == 'a' * 40:
        update_cmd._finish_already_up_to_date(
            ['git'], 'main', 'main', plan, gw_input_fn=None, completion_request=request)
        assert completed == [request]
        assert request['expected_sha'] == 'a' * 40
        return
    with pytest.raises(SystemExit):
        update_cmd._finish_already_up_to_date(
            ['git'], 'main', 'main', plan, gw_input_fn=None, completion_request=request)
    assert completed == []
    assert request['expected_sha'] == 'a' * 40


def test_no_speculative_dependency_build_or_blanket_transaction_denials():
    source = (ROOT / 'hermes_cli/update_cmd.py').read_text()
    for speculative in ('prepare_target_dependencies', 'transaction_refusal', 'fleet_identity_refusal', 'unsupported_branch_switch'):
        assert speculative not in source


def test_inventory_does_not_turn_missing_ledger_home_into_fleet_denial():
    assert 'bind_runtime_scope' not in (ROOT / 'hermes_cli/update_inventory.py').read_text()
