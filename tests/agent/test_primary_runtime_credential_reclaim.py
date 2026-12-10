"""A live turn can reclaim its primary credential without a provider fallback."""

from types import SimpleNamespace
from unittest.mock import Mock

from agent.primary_runtime_restore import restore_primary_runtime


def test_new_turn_reclaims_reopened_primary_credential():
    entry = SimpleNamespace(id="primary", label="Primary credential")
    pool = SimpleNamespace(reclaim=Mock(return_value=entry))
    agent = SimpleNamespace(
        _fallback_activated=False,
        _fallback_index=2,
        _credential_pool_revert_id="primary",
        _credential_pool_entry_id="rotated",
        _credential_pool=pool,
        _swap_credential=Mock(),
        model="test-model",
    )

    assert restore_primary_runtime(agent) is False

    pool.reclaim.assert_called_once_with("primary", model="test-model")
    agent._swap_credential.assert_called_once_with(entry)
    assert agent._credential_pool_revert_id is None
    assert agent._fallback_index == 0
