import httpx

import plugins.platforms.telegram.telegram_network as tnet


class _RecordingTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, text="ok")

    async def aclose(self) -> None:
        pass


def _factory(kwargs_log: list):
    def factory(**kwargs):
        kwargs_log.append(kwargs)
        return _RecordingTransport()

    return factory


def test_caller_limits_win_over_pool_default(monkeypatch):
    """Caller concurrency, keepalive and expiry override the pool defaults.

    Polling keepalive is selected by build_ptb_requests for the host: forcing
    zero here would defeat socket reuse and exhaust macOS ephemeral ports.
    """
    import asyncio

    kwargs_log: list = []
    for key in (
        "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy",
        "http_proxy", "all_proxy", "TELEGRAM_PROXY", "NO_PROXY", "no_proxy",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        tnet.httpx, "AsyncHTTPTransport", _factory(kwargs_log)
    )

    custom_limits = httpx.Limits(
        max_connections=42, max_keepalive_connections=10, keepalive_expiry=30.0
    )
    transport = tnet.TelegramFallbackTransport(
        ["149.154.167.220"], limits=custom_limits
    )
    # Primary and lazy fallback generations preserve the caller's limits.
    primary_limits = kwargs_log[0]["limits"]
    assert primary_limits.max_connections == custom_limits.max_connections
    assert primary_limits.max_keepalive_connections == custom_limits.max_keepalive_connections
    assert primary_limits.keepalive_expiry == custom_limits.keepalive_expiry

    # Lazily-built fallback pool must also carry the caller's limits.
    asyncio.run(transport._get_fallback("149.154.167.220"))
    assert len(kwargs_log) == 2
    assert all(
        kw["limits"].max_connections == custom_limits.max_connections
        and kw["limits"].max_keepalive_connections == custom_limits.max_keepalive_connections
        and kw["limits"].keepalive_expiry == custom_limits.keepalive_expiry
        for kw in kwargs_log
    )
