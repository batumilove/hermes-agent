from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.gateway.test_session_model_reset import _make_event, _make_runner


@pytest.mark.asyncio
async def test_new_command_awaits_async_session_finalization(monkeypatch):
    from hermes_cli import lifecycle

    runner = _make_runner()
    finalize_async = AsyncMock(return_value=[])
    finalize_sync = MagicMock(return_value=[])
    monkeypatch.setattr(
        lifecycle,
        "finalize_session_async",
        finalize_async,
        raising=False,
    )
    monkeypatch.setattr(lifecycle, "finalize_session", finalize_sync)

    await runner._handle_reset_command(_make_event("/new"))

    finalize_async.assert_awaited_once_with(
        session_id="sess-1",
        platform="telegram",
        reason="new_session",
        old_session_id="sess-1",
        new_session_id="sess-1",
    )
    finalize_sync.assert_not_called()
