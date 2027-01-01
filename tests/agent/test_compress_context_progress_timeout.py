"""Fork-specific progress-timeout regressions, adapted to the moved compaction modules.

Upstream replaced the legacy ``test_compress_context_progress_timeout.py`` suite with
property tests under ``tests/agent/compaction/``.  This file keeps only the fork's
extra assertions so they remain runnable against the refactored modules.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from agent.compaction.persistence.locks import resolve_context_compression_timeouts


def test_runtime_idle_cannot_undercut_effective_aux_timeout(monkeypatch):
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {
            "compression": {
                "context_timeout_seconds": 120,
                "context_total_ceiling_seconds": 600,
            }
        },
    )
    monkeypatch.setattr(
        "agent.auxiliary_client._effective_aux_timeout",
        lambda task, timeout: 180.0,
    )

    idle, ceiling = resolve_context_compression_timeouts()

    assert idle == 180.0
    assert ceiling == 600.0


def test_stalled_timeout_warning_reports_missing_progress_signal(monkeypatch):
    """Fork wording: a stall means no progress signal, not that the model was silent."""
    from agent.compaction import _stall_record
    from agent.compaction.turn.runtime_bridge import _report_compression_timeout

    monkeypatch.setattr(
        _stall_record, "_record_host_timeout_failure", lambda *args, **kwargs: None
    )
    agent = SimpleNamespace(
        _emit_warning=MagicMock(),
        _touch_activity=MagicMock(),
        context_compressor=SimpleNamespace(record_timeout_failure=MagicMock()),
    )

    _report_compression_timeout(
        agent,
        idle=120.0,
        waited=120.0,
        since_progress=120.0,
        total_ceiling=600.0,
        total_exhausted=False,
        progress_observed=False,
    )

    warning = agent._emit_warning.call_args.args[0]
    assert "without an observable progress signal" in warning
    assert "no output from the summary model" not in warning
