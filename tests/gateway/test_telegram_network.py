"""Tests for plugins.platforms.telegram.telegram_network – fallback transport layer.

Background
----------
api.telegram.org resolves to an IP (e.g. 149.154.166.110) that is unreachable
from some networks.  The workaround: route TCP through a different IP in the
same Telegram-owned 149.154.160.0/20 block (e.g. 149.154.167.220) while
keeping TLS SNI and the Host header as api.telegram.org so Telegram's edge
servers still accept the request.  This is the programmatic equivalent of:

    curl --resolve api.telegram.org:443:149.154.167.220 https://api.telegram.org/bot<token>/getMe

The TelegramFallbackTransport implements this: try known IPv4 Telegram API
IPs first (so a blackholed IPv6 AAAA for the hostname cannot hang
initialize — #87015), then fall through to the dual-stack hostname last,
and "stick" to whichever path works.
"""

import asyncio
import contextlib
import logging
import socket
import threading

import httpx
import pytest
from tests.waiting import async_wait_until

import plugins.platforms.telegram.telegram_network as tnet

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _FakePool:
    def __init__(self):
        self._network_backend = object()


class FakeTransport(httpx.AsyncBaseTransport):
    """Records calls and raises / returns based on a host→action mapping."""

    def __init__(self, calls, behavior):
        self.calls = calls
        self.behavior = behavior
        self.closed = False
        self._pool = _FakePool()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(
            {
                "url_host": request.url.host,
                "host_header": request.headers.get("host"),
                "sni_hostname": request.extensions.get("sni_hostname"),
                "path": request.url.path,
            }
        )
        action = self.behavior.get(request.url.host, "ok")
        if action == "timeout":
            raise httpx.ConnectTimeout("timed out")
        if action == "connect_error":
            raise httpx.ConnectError("connect error")
        if isinstance(action, Exception):
            raise action
        return httpx.Response(200, request=request, stream=httpx.ByteStream(b"ok"))

    async def aclose(self) -> None:
        self.closed = True


class _TrackingStream(httpx.AsyncByteStream):
    def __init__(self):
        self.closed = False

    async def __aiter__(self):
        yield b"ok"

    async def aclose(self):
        self.closed = True


class _CancellationTrackingTransport(httpx.AsyncBaseTransport):
    """Hold a request open and record whether caller cancellation reaches it."""

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False
        self.stream = _TrackingStream()
        self._pool = _FakePool()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return httpx.Response(200, request=request, stream=self.stream)

    async def aclose(self) -> None:
        return None


class _DiagnosticSocket:
    def getsockname(self):
        return ("127.0.0.1", 43210)


class _DiagnosticNetworkStream:
    def __init__(self):
        self.closed = False

    def get_extra_info(self, name):
        if name == "socket":
            return _DiagnosticSocket()
        return None

    async def aclose(self):
        self.closed = True


class _CloseFailingByteStream(httpx.AsyncByteStream):
    def __init__(self):
        self.close_calls = 0

    async def __aiter__(self):
        yield b"ok"

    async def aclose(self):
        self.close_calls += 1
        raise RuntimeError("stream close broken")


class _RawSocketTracker:
    """Wraps a real socket to count .close() calls without actually closing."""

    def __init__(self, real_sock: socket.socket):
        self._sock = real_sock
        self.close_calls = 0

    def getsockname(self):
        return self._sock.getsockname()

    def close(self):
        self.close_calls += 1
        self._sock.close()

    def fileno(self):
        return self._sock.fileno()


class _AcloseFailingNetworkStream:
    """Network stream whose aclose() always fails, exposing a raw socket."""

    def __init__(self, raw_socket: _RawSocketTracker):
        self.raw_socket = raw_socket
        self.aclose_calls = 0

    def get_extra_info(self, name):
        if name == "socket":
            return self.raw_socket
        return None

    async def aclose(self):
        self.aclose_calls += 1
        raise RuntimeError("network stream aclose broken")


class _CancelFirstSocketByteStream(httpx.AsyncByteStream):
    """Own a real TCP socket; first close is cancelled, second closes it."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.close_calls = 0

    async def __aiter__(self):
        if False:
            yield b""

    async def aclose(self):
        self.close_calls += 1
        if self.close_calls == 1:
            raise asyncio.CancelledError
        self.sock.close()

    def get_extra_info(self, name):
        if name == "socket":
            return self.sock
        return None


class _IdempotentInterruptedSocketByteStream(httpx.AsyncByteStream):
    """Model httpcore: mark closed before cancellable pool/socket cleanup."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.close_calls = 0
        self.close_started = asyncio.Event()
        self.release_close = asyncio.Event()
        self.cleanup_finished = asyncio.Event()
        self.cleanup_completed = False
        self._closed = False

    async def __aiter__(self):
        if False:
            yield b""

    async def aclose(self):
        self.close_calls += 1
        if self._closed:
            return
        self._closed = True
        self.close_started.set()
        await self.release_close.wait()
        self.sock.close()
        self.cleanup_completed = True
        self.cleanup_finished.set()

    def get_extra_info(self, name):
        if name == "socket":
            return self.sock
        return None

class _IdempotentLateFailingByteStream(httpx.AsyncByteStream):
    """Mark closed, then fail after an externally-cancelled shield waiter left."""

    def __init__(self):
        self.close_calls = 0
        self.close_started = asyncio.Event()
        self.release_close = asyncio.Event()
        self._closed = False

    async def __aiter__(self):
        if False:
            yield b""

    async def aclose(self):
        self.close_calls += 1
        if self._closed:
            return
        self._closed = True
        self.close_started.set()
        await self.release_close.wait()
        raise RuntimeError("late close failure")


class _SingleResponseTransport(httpx.AsyncBaseTransport):
    def __init__(self, response: httpx.Response):
        self.response = response

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return self.response


class _RawDiagnosticStream:
    def __init__(
        self,
        *,
        tls_error: BaseException | None = None,
        close_error: BaseException | None = None,
    ):
        self.closed = False
        self.tls_error = tls_error
        self.close_error = close_error

    async def read(self, _max_bytes, timeout=None):
        return b""

    async def write(self, _buffer, timeout=None):
        return None

    async def aclose(self):
        self.closed = True
        if self.close_error is not None:
            raise self.close_error

    async def start_tls(self, _ssl_context, _server_hostname=None, _timeout=None):
        if self.tls_error is not None:
            raise self.tls_error
        return self

    def get_extra_info(self, name):
        if name == "socket":
            return _DiagnosticSocket()
        return None


class _RepeatedCancellationSocketStream:
    """Own a real socket and hold one selected operation and close open."""

    def __init__(self, sock: socket.socket, operation: str):
        self.sock = sock
        self.operation = operation
        self.operation_started = asyncio.Event()
        self.close_started = asyncio.Event()
        self.release_close = asyncio.Event()

    async def _block_if_selected(self, operation: str) -> None:
        if self.operation != operation:
            return
        self.operation_started.set()
        await asyncio.Event().wait()

    async def read(self, _max_bytes, timeout=None):
        await self._block_if_selected("read")
        return b""

    async def write(self, _buffer, timeout=None):
        await self._block_if_selected("write")

    async def aclose(self):
        self.close_started.set()
        await self.release_close.wait()
        self.sock.close()

    async def start_tls(self, _ssl_context, _server_hostname=None, _timeout=None):
        await self._block_if_selected("start_tls")
        return self

    def get_extra_info(self, name):
        if name == "socket":
            return self.sock
        return None


class _RawDiagnosticBackend:
    def __init__(self, stream):
        self.stream = stream

    async def connect_tcp(self, *args, **kwargs):
        return self.stream

    async def connect_unix_socket(self, *args, **kwargs):
        return self.stream

    async def sleep(self, _seconds):
        return None


class _BlockingConnectBackend:
    """Create a stream, then hold connect_tcp before returning ownership."""

    def __init__(self, stream):
        self.stream = stream
        self.connect_started = asyncio.Event()
        self.release_connect = asyncio.Event()

    async def connect_tcp(self, *args, **kwargs):
        self.connect_started.set()
        await self.release_connect.wait()
        return self.stream

    async def connect_unix_socket(self, *args, **kwargs):
        return await self.connect_tcp(*args, **kwargs)

    async def sleep(self, _seconds):
        return None


class _DiagnosticTrackingStream(_TrackingStream):
    def __init__(self, *, close_error: Exception | None = None):
        super().__init__()
        self.close_error = close_error

    async def aclose(self):
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


class _DiagnosticTransport(httpx.AsyncBaseTransport):
    def __init__(self, *, close_error: Exception | None = None):
        self._pool = _FakePool()
        self.stream = _DiagnosticTrackingStream(close_error=close_error)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            stream=self.stream,
            extensions={"network_stream": _DiagnosticNetworkStream()},
        )

    async def aclose(self) -> None:
        return None


def test_new_transport_wraps_expected_httpcore_backend():
    transport = tnet._new_async_http_transport()
    assert isinstance(
        transport._pool._network_backend,
        tnet._CancellationSafeNetworkBackend,
    )


def test_new_transport_fails_closed_when_httpcore_shape_changes(monkeypatch):
    class UnsupportedTransport:
        pass

    monkeypatch.setattr(
        tnet.httpx,
        "AsyncHTTPTransport",
        lambda **_kwargs: UnsupportedTransport(),
    )

    with pytest.raises(RuntimeError, match=r"_pool\._network_backend"):
        tnet._new_async_http_transport()


def test_new_transport_accepts_injected_async_base_transport(monkeypatch):
    class CustomTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return httpx.Response(200, request=request)

    custom = CustomTransport()
    monkeypatch.setattr(
        tnet.httpx,
        "AsyncHTTPTransport",
        lambda **_kwargs: custom,
    )

    assert tnet._new_async_http_transport() is custom


def _fake_transport_factory(calls, behavior):
    """Returns a factory that creates FakeTransport instances."""
    instances = []

    def factory(**kwargs):
        t = FakeTransport(calls, behavior)
        instances.append(t)
        return t

    factory.instances = instances
    return factory

def _telegram_request(path="/botTOKEN/getMe"):
    return httpx.Request("GET", f"https://api.telegram.org{path}")


class _LifecycleLogCapture(logging.Handler):
    def __init__(self, stream_getter):
        super().__init__(level=logging.NOTSET)
        self.stream_getter = stream_getter
        self.records = []
        self._old_level = logging.NOTSET

    def emit(self, record):
        self.records.append((record, self.stream_getter().closed))

    def __enter__(self):
        self._old_level = tnet.logger.level
        tnet.logger.setLevel(logging.DEBUG)
        tnet.logger.addHandler(self)
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback):
        tnet.logger.removeHandler(self)
        tnet.logger.setLevel(self._old_level)


def _record_payload(record):
    formatted = logging.Formatter(
        "%(name)s %(levelname)s %(message)s"
    ).format(record)
    return "\n".join(
        (
            formatted,
            repr(record.__dict__),
            repr(record.args),
            repr(record.exc_info),
            repr(record.exc_text),
        )
    )


def _assert_records_redacted(captured, forbidden):
    for record, _stream_closed in captured:
        payload = _record_payload(record)
        assert all(value not in payload for value in forbidden)


def _assert_lifecycle_record(record, *, event, owner, route):
    fields = [part for part in record.getMessage().split() if "=" in part]
    event_fields = [field for field in fields if field.startswith("event=")]
    owner_fields = [field for field in fields if field.startswith("owner=")]
    route_fields = [field for field in fields if field.startswith("route=")]
    port_fields = [field for field in fields if field.startswith("local_port=")]
    assert event_fields == [f"event={event}"]
    assert owner_fields == [f"owner={owner}"]
    assert route_fields == [f"route={route}"]
    assert port_fields == ["local_port=43210"]


def _diagnostic_request():
    # Construct a syntactically realistic, inert token without storing a
    # token-shaped literal that repository secret scanners would flag.
    token = "1234567890:" + "AAE" + "abcdefghijklmnopqrstuvwxyz" + "123456"
    query = "secret_query=QUERY_CANARY"
    request = httpx.Request(
        "GET", f"https://api.telegram.org/bot{token}/getUpdates?{query}"
    )
    forbidden = (
        str(request.url),
        request.url.host,
        request.url.path,
        request.url.query.decode(),
        token,
        query,
        "getUpdates",
    )
    return request, forbidden


def test_socket_lifecycle_is_visible_at_default_gateway_stderr_level(caplog):
    with caplog.at_level(logging.WARNING, logger=tnet.logger.name):
        tnet._log_socket_lifecycle(
            event="socket-opened",
            owner="general",
            route="primary",
            local_port="43210",
        )
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.WARNING
    _assert_lifecycle_record(
        caplog.records[0], event="socket-opened", owner="general", route="primary"
    )


@pytest.mark.asyncio
async def test_socket_diagnostics_cover_pre_response_network_lifecycle(monkeypatch):
    """A socket must be attributable before any HTTP response exists."""
    stream = _RawDiagnosticStream()
    backend = _RawDiagnosticBackend(stream)

    class Transport:
        def __init__(self):
            self._pool = _FakePool()
            self._pool._network_backend = backend

    monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", lambda **_kwargs: Transport())
    transport = tnet._new_async_http_transport(
        socket_diagnostics=True,
        diagnostic_owner="polling",
        diagnostic_route="primary",
    )
    wrapped_backend = transport._pool._network_backend

    with _LifecycleLogCapture(lambda: stream) as capture:
        token = tnet._diagnostic_request_id.set("42")
        try:
            raw_stream = await wrapped_backend.connect_tcp("api.telegram.org", 443)
            tls_stream = await raw_stream.start_tls(object(), "api.telegram.org", 1.0)
            await tls_stream.aclose()
        finally:
            tnet._diagnostic_request_id.reset(token)

    assert [record.getMessage().split(" event=", 1)[1].split()[0] for record, _ in capture.records] == [
        "socket-opened",
        "socket-close-started",
        "socket-closed",
    ]
    for record, _closed in capture.records:
        assert "request_id=42" in record.getMessage()
        event = record.getMessage().split(" event=", 1)[1].split()[0]
        _assert_lifecycle_record(
            record,
            event=event,
            owner="polling",
            route="primary",
        )
    payload = "\n".join(_record_payload(record) for record, _ in capture.records)
    assert "api.telegram.org" not in payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_route",
    [
        "https://api.telegram.org/bot/endpoint?credential=CANARY",
        "api.telegram.org?query=CANARY",
        "primary\ncredential=CANARY",
        "127.0.0.1",
        "100.64.0.1",
    ],
)
async def test_pre_response_diagnostic_route_is_allowlisted(bad_route):
    stream = _RawDiagnosticStream()
    backend = tnet._DiagnosticCancellationSafeNetworkBackend(
        _RawDiagnosticBackend(stream), owner="general", route=bad_route
    )

    with _LifecycleLogCapture(lambda: stream) as capture:
        wrapped = await backend.connect_tcp("api.telegram.org", 443)
        await wrapped.aclose()

    messages = [record.getMessage() for record, _ in capture.records]
    assert messages
    assert all("route=unknown" in message for message in messages)
    assert bad_route not in "\n".join(messages)


@pytest.mark.parametrize("invalid_port", [0, -1, 65536, "43210", True, None])
def test_pre_response_diagnostic_local_port_requires_valid_integer(invalid_port):
    class Socket:
        def getsockname(self):
            return ("127.0.0.1", invalid_port)

    class Stream:
        def get_extra_info(self, name):
            return Socket() if name == "socket" else None

    assert tnet._stream_local_port(Stream()) == "unknown"


def test_pre_response_diagnostic_local_port_accepts_valid_integer():
    class Socket:
        def getsockname(self):
            return ("127.0.0.1", 43210)

    class Stream:
        def get_extra_info(self, name):
            return Socket() if name == "socket" else None

    assert tnet._stream_local_port(Stream()) == "43210"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "args"),
    [
        ("connect_tcp", ("api.telegram.org", 443)),
        ("connect_unix_socket", ("/tmp/telegram-test.sock",)),
    ],
)
async def test_cancelled_connect_closes_stream_returned_after_caller_exits(
    method_name, args
):
    stream = _RawDiagnosticStream()
    backend = _BlockingConnectBackend(stream)
    wrapped = tnet._CancellationSafeNetworkBackend(backend)

    task = asyncio.create_task(getattr(wrapped, method_name)(*args))
    await asyncio.wait_for(backend.connect_started.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    backend.release_connect.set()
    for _ in range(20):
        if stream.closed:
            break
        await asyncio.sleep(0)

    assert stream.closed is True


class _BlackholedConnectBackend:
    """Simulate a TCP connect whose SYN is blackholed: it never completes."""

    def __init__(self):
        self.connect_started = asyncio.Event()

    async def connect_tcp(self, *args, **kwargs):
        self.connect_started.set()
        await asyncio.Event().wait()

    async def connect_unix_socket(self, *args, **kwargs):
        return await self.connect_tcp(*args, **kwargs)

    async def sleep(self, _seconds):
        return None


@pytest.mark.asyncio
async def test_blackholed_connect_times_out_within_deadline(monkeypatch):
    """#95159: the cancellation-safe shield must not wedge on a blackholed SYN.

    A sticky Telegram DC IP that silently drops SYNs leaves the shielded
    backend connect_tcp pending forever; caller cancellation (httpx's own
    connect timeout) is deflected by the shield, so the getUpdates pool
    never observes a failure and never retries. The shield itself must be
    bounded: after the deadline, _connect raises TimeoutError while leaving
    the done-callback cleanup path intact for the eventual socket.
    """
    monkeypatch.setenv("HERMES_TELEGRAM_TCP_CONNECT_DEADLINE", "0.1")
    monkeypatch.setattr(tnet, "_TCP_CONNECT_DEADLINE", 0.1)

    stream = _RawDiagnosticStream()
    backend = _BlockingConnectBackend(stream)  # holds connect open, like a blackholed SYN
    wrapped = tnet._CancellationSafeNetworkBackend(backend)

    task = asyncio.create_task(wrapped.connect_tcp("149.154.167.220", 443))
    await asyncio.wait_for(backend.connect_started.wait(), timeout=1.0)

    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(asyncio.TimeoutError):
        await task
    elapsed = loop.time() - started
    # Bounded well below any plausible caller timeout; generous enough to
    # avoid flake on a loaded runner.
    assert elapsed < 5.0

    # The abandoned connect is retained for the done-callback cleanup path:
    # when the SYN eventually "completes", the stream must still be closed.
    backend.release_connect.set()
    for _ in range(50):
        if stream.closed:
            break
        await asyncio.sleep(0)
    assert stream.closed is True


@pytest.mark.asyncio
async def test_connect_deadline_env_overrides_default(monkeypatch):
    """The deadline is parsed once at module level, like _DOH_TIMEOUT."""
    monkeypatch.setenv("HERMES_TELEGRAM_TCP_CONNECT_DEADLINE", "0.05")
    assert tnet._parse_tcp_connect_deadline() == pytest.approx(0.05)


@pytest.mark.asyncio
async def test_cancelled_connect_cleanup_does_not_retain_request_registry():
    stream = _RawDiagnosticStream()
    backend = _BlockingConnectBackend(stream)
    wrapped = tnet._CancellationSafeNetworkBackend(backend)
    request_streams = []
    token = tnet._request_network_streams.set(request_streams)

    try:
        task = asyncio.create_task(wrapped.connect_tcp("api.telegram.org", 443))
        await asyncio.wait_for(backend.connect_started.wait(), timeout=1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        tnet._request_network_streams.reset(token)

    backend.release_connect.set()
    for _ in range(20):
        if stream.closed:
            break
        await asyncio.sleep(0)

    assert stream.closed is True
    assert request_streams == []


@pytest.mark.asyncio
async def test_cancelled_diagnostic_connect_balances_abandoned_stream_lifecycle():
    stream = _RawDiagnosticStream()
    backend = _BlockingConnectBackend(stream)
    wrapped = tnet._DiagnosticCancellationSafeNetworkBackend(
        backend, owner="general", route="primary"
    )

    with _LifecycleLogCapture(lambda: stream) as capture:
        task = asyncio.create_task(wrapped.connect_tcp("api.telegram.org", 443))
        await asyncio.wait_for(backend.connect_started.wait(), timeout=1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        backend.release_connect.set()
        for _ in range(20):
            if stream.closed and len(capture.records) == 3:
                break
            await asyncio.sleep(0)

    assert stream.closed is True
    events = [
        record.getMessage().split(" event=", 1)[1].split()[0]
        for record, _ in capture.records
    ]
    assert events == ["socket-opened", "socket-close-started", "socket-closed"]


@pytest.mark.asyncio
async def test_socket_diagnostics_close_pre_response_socket_on_tls_cancellation(monkeypatch):
    stream = _RawDiagnosticStream(tls_error=asyncio.CancelledError())
    backend = _RawDiagnosticBackend(stream)

    class Transport:
        def __init__(self):
            self._pool = _FakePool()
            self._pool._network_backend = backend

    monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", lambda **_kwargs: Transport())
    transport = tnet._new_async_http_transport(
        socket_diagnostics=True,
        diagnostic_owner="general",
        diagnostic_route="149.154.167.220",
    )

    with _LifecycleLogCapture(lambda: stream) as capture:
        raw_stream = await transport._pool._network_backend.connect_tcp(
            "149.154.167.220", 443
        )
        with pytest.raises(asyncio.CancelledError):
            await raw_stream.start_tls(object(), "api.telegram.org", 1.0)

    assert stream.closed is True
    assert [record.getMessage().split(" event=", 1)[1].split()[0] for record, _ in capture.records] == [
        "socket-opened",
        "socket-close-started",
        "socket-closed",
    ]
    for record, _closed in capture.records:
        assert "owner=general" in record.getMessage()
        assert "route=149.154.167.220" in record.getMessage()
        assert "local_port=43210" in record.getMessage()


@pytest.mark.asyncio
async def test_pre_response_socket_close_error_is_logged_exactly_once(monkeypatch):
    stream = _RawDiagnosticStream(close_error=RuntimeError("close canary"))
    backend = _RawDiagnosticBackend(stream)

    class Transport:
        def __init__(self):
            self._pool = _FakePool()
            self._pool._network_backend = backend

    monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", lambda **_kwargs: Transport())
    transport = tnet._new_async_http_transport(
        socket_diagnostics=True,
        diagnostic_owner="general",
        diagnostic_route="primary",
    )

    with _LifecycleLogCapture(lambda: stream) as capture:
        raw_stream = await transport._pool._network_backend.connect_tcp(
            "api.telegram.org", 443
        )
        with pytest.raises(RuntimeError, match="close canary"):
            await raw_stream.aclose()
        with pytest.raises(RuntimeError, match="close canary"):
            await raw_stream.aclose()

    messages = [record.getMessage() for record, _ in capture.records]
    assert sum("event=socket-opened" in message for message in messages) == 1
    assert sum("event=socket-close-started" in message for message in messages) == 1
    assert sum("event=socket-close-error" in message for message in messages) == 1
    assert "close canary" not in "\n".join(messages)


@pytest.mark.asyncio
async def test_pre_response_socket_diagnostics_are_default_off(monkeypatch):
    stream = _RawDiagnosticStream()
    backend = _RawDiagnosticBackend(stream)

    class Transport:
        def __init__(self):
            self._pool = _FakePool()
            self._pool._network_backend = backend

    monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", lambda **_kwargs: Transport())
    transport = tnet._new_async_http_transport()
    assert type(transport._pool._network_backend) is tnet._CancellationSafeNetworkBackend

    with _LifecycleLogCapture(lambda: stream) as capture:
        raw_stream = await transport._pool._network_backend.connect_tcp(
            "api.telegram.org", 443
        )
        assert type(raw_stream) is tnet._CancellationSafeNetworkStream
        assert not hasattr(raw_stream, "_lifecycle")
        await raw_stream.aclose()

    assert capture.records == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sticky_ip", "expected_route", "selected_index"),
    [
        (None, "primary", 0),
        ("149.154.167.220", "149.154.167.220", 1),
    ],
)
async def test_socket_diagnostics_bind_owner_route_and_local_port_without_url(
    monkeypatch, sticky_ip, expected_route, selected_index
):
    """Opt-in diagnostics must identify a socket without logging request data."""
    instances = []

    def factory(**_kwargs):
        instance = _DiagnosticTransport()
        instances.append(instance)
        return instance

    monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", factory)
    transport = tnet.TelegramFallbackTransport(
        ["149.154.167.220"],
        owner_role="general",
        socket_diagnostics=True,
    )
    transport._sticky_ip = sticky_ip
    request, forbidden = _diagnostic_request()
    if sticky_ip is not None:
        await transport._get_fallback(sticky_ip)
    selected_stream = instances[selected_index].stream

    with _LifecycleLogCapture(lambda: selected_stream) as capture:
        response = await transport.handle_async_request(request)

        assert selected_stream.closed is False
        assert len(capture.records) == 2
        started_record, started_closed_state = capture.records[0]
        assert "event=request-started" in started_record.getMessage()
        assert started_closed_state is False
        created_record, created_closed_state = capture.records[1]
        assert created_closed_state is False
        _assert_lifecycle_record(
            created_record,
            event="response-created",
            owner="general",
            route=expected_route,
        )
        _assert_records_redacted(capture.records, forbidden)

        await response.aclose()

        assert selected_stream.closed is True
        assert len(capture.records) == 3
        closed_record, closed_state = capture.records[2]
        assert closed_state is True
        _assert_lifecycle_record(
            closed_record,
            event="response-closed",
            owner="general",
            route=expected_route,
        )
        _assert_records_redacted(capture.records, forbidden)


@pytest.mark.asyncio
async def test_socket_diagnostics_are_disabled_by_default(monkeypatch):
    instances = []

    def factory(**_kwargs):
        instance = _DiagnosticTransport()
        instances.append(instance)
        return instance

    monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", factory)
    transport = tnet.TelegramFallbackTransport(["149.154.167.220"])
    transport._sticky_ip = "149.154.167.220"
    request, _forbidden = _diagnostic_request()
    await transport._get_fallback("149.154.167.220")
    selected_stream = instances[1].stream

    with _LifecycleLogCapture(lambda: selected_stream) as capture:
        response = await transport.handle_async_request(request)
        await response.aclose()

    assert capture.records == []


@pytest.mark.asyncio
async def test_socket_close_error_diagnostic_redacts_request_and_exception(monkeypatch):
    close_error = "SECRET_CLOSE_ERROR_CANARY"
    instances = []

    def factory(**_kwargs):
        instance = _DiagnosticTransport(close_error=RuntimeError(close_error))
        instances.append(instance)
        return instance

    monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", factory)
    transport = tnet.TelegramFallbackTransport(
        ["149.154.167.220"],
        owner_role="polling",
        socket_diagnostics=True,
    )
    transport._sticky_ip = "149.154.167.220"
    request, forbidden = _diagnostic_request()
    await transport._get_fallback("149.154.167.220")
    selected_stream = instances[1].stream

    with _LifecycleLogCapture(lambda: selected_stream) as capture:
        response = await transport.handle_async_request(request)

        assert selected_stream.closed is False
        assert len(capture.records) == 2
        started_record, started_closed_state = capture.records[0]
        assert "event=request-started" in started_record.getMessage()
        assert started_closed_state is False
        created_record, created_closed_state = capture.records[1]
        assert created_closed_state is False
        _assert_lifecycle_record(
            created_record,
            event="response-created",
            owner="polling",
            route="149.154.167.220",
        )

        with pytest.raises(RuntimeError, match=close_error):
            await response.aclose()

        assert selected_stream.closed is True
        lifecycle_records = [
            item for item in capture.records if "event=" in item[0].getMessage()
        ]
        assert len(lifecycle_records) == 3
        error_record, error_closed_state = lifecycle_records[2]
        assert error_closed_state is True
        _assert_lifecycle_record(
            error_record,
            event="response-close-error",
            owner="polling",
            route="149.154.167.220",
        )
        _assert_records_redacted(capture.records, forbidden + (close_error,))


class _ErrorThenSuccessInnerStream(httpx.AsyncByteStream):
    """Inner stream: first aclose() raises, second succeeds."""

    def __init__(self, error: Exception):
        self._error = error
        self.close_calls = 0
        self.closed = False

    async def __aiter__(self):
        if False:
            yield b""

    async def aclose(self):
        self.close_calls += 1
        if self.close_calls == 1:
            raise self._error
        self.closed = True


@pytest.mark.asyncio
async def test_diagnostic_response_close_error_then_success_logs_both_events():
    """A failed close followed by a successful retry must emit both events.

    The _DiagnosticResponseStream must use separate bookkeeping for error
    and closed so a later successful retry still reports response-closed.
    Exactly one response-close-error and exactly one response-closed, with
    no request data in the log.
    """
    inner = _ErrorThenSuccessInnerStream(RuntimeError("transient close failure"))
    diag_stream = tnet._DiagnosticResponseStream(
        inner,
        owner="general",
        route="primary",
        local_port="43210",
        request_id="42",
    )

    with _LifecycleLogCapture(lambda: inner) as capture:
        # First close raises.
        with pytest.raises(RuntimeError, match="transient close failure"):
            await diag_stream.aclose()
        # Second close succeeds.
        await diag_stream.aclose()

    messages = [record.getMessage() for record, _ in capture.records]
    assert sum("event=response-close-error" in m for m in messages) == 1
    assert sum("event=response-closed" in m for m in messages) == 1
    assert all("request_id=42" in message for message in messages)
    assert inner.close_calls == 2
    _assert_records_redacted(capture.records, ("transient close failure",))


@pytest.mark.asyncio
async def test_retrying_close_reports_terminal_success_through_diagnostics(monkeypatch):
    """The detached production retry must emit the terminal success event."""
    inner = _ErrorThenSuccessInnerStream(RuntimeError("transient close failure"))
    request = httpx.Request("POST", "https://api.telegram.org/botREDACTED/sendMessage")
    raw_response = httpx.Response(200, request=request, stream=inner)
    route_transport = _SingleResponseTransport(raw_response)
    monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", lambda **kwargs: route_transport)
    fallback_transport = tnet.TelegramFallbackTransport(
        [],
        owner_role="general",
        socket_diagnostics=True,
    )

    try:
        with _LifecycleLogCapture(lambda: inner) as capture:
            response = await fallback_transport.handle_async_request(request)
            with pytest.raises(RuntimeError, match="transient close failure"):
                await response.aclose()
            for _ in range(20):
                if not tnet._abandoned_response_cleanups:
                    break
                await asyncio.sleep(0)
    finally:
        await fallback_transport.aclose()

    messages = [record.getMessage() for record, _ in capture.records]
    request_ids = {
        message.split("request_id=", 1)[1].split(" ", 1)[0]
        for message in messages
    }
    assert inner.close_calls == 2
    assert not tnet._abandoned_response_cleanups
    assert sum("event=response-created" in message for message in messages) == 1
    assert sum("event=response-close-error" in message for message in messages) == 1
    assert sum("event=response-closed" in message for message in messages) == 1
    assert len(request_ids) == 1
    _assert_records_redacted(capture.records, ("REDACTED", "transient close failure"))


class _SlowBodyServer:
    """Threaded TCP server that accepts one connection and stalls mid-body."""

    def __init__(self, body: bytes = b"x" * 256, sent_bytes: int = 1):
        self.body = body
        self.sent_bytes = sent_bytes
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(1)
        self.port = self._sock.getsockname()[1]
        self._connected = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except Exception:
            pass

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                self._sock.settimeout(0.5)
                conn, _addr = self._sock.accept()
            except TimeoutError:
                continue
            except Exception:
                break
            self._connected.set()
            try:
                request = b""
                while b"\r\n\r\n" not in request:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    request += chunk
                headers = (
                    b"HTTP/1.1 200 OK\r\n"
                    + f"Content-Length: {len(self.body)}\r\n".encode()
                    + b"\r\n"
                )
                conn.sendall(headers)
                conn.sendall(self.body[: self.sent_bytes])
                # Stall; the client will be cancelled while reading the rest.
                self._stop.wait(30.0)
            finally:
                conn.close()

    def wait_for_connection(self, timeout: float = 2.0) -> None:
        self._connected.wait(timeout)


class _PeerFinServer:
    """Accept one real TCP connection, send FIN, and stop."""

    def __init__(self):
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(1)
        self.port = self._sock.getsockname()[1]
        self._closed_peer = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def connect(self) -> socket.socket:
        client = socket.create_connection(("127.0.0.1", self.port), timeout=2.0)
        assert self._closed_peer.wait(2.0)
        client.settimeout(2.0)
        assert client.recv(1) == b""
        return client

    def stop(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def _serve(self) -> None:
        try:
            conn, _addr = self._sock.accept()
            conn.close()
        finally:
            self._closed_peer.set()


def _tcp_state_for_ports(local_port: int, remote_port: int) -> str | None:
    """Read the kernel TCP state for one localhost connection from /proc."""
    try:
        with open("/proc/net/tcp", encoding="ascii") as proc_tcp:
            rows = proc_tcp.readlines()[1:]
    except OSError:
        pytest.skip("Linux /proc/net/tcp is required for CLOSE_WAIT proof")
    local_suffix = f":{local_port:04X}"
    remote_suffix = f":{remote_port:04X}"
    for row in rows:
        fields = row.split()
        if fields[1].endswith(local_suffix) and fields[2].endswith(remote_suffix):
            return fields[3]
    return None


async def _wait_for_tcp_state(
    local_port: int,
    remote_port: int,
    expected: str | None,
    *,
    timeout: float = 2.0,
) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if _tcp_state_for_ports(local_port, remote_port) == expected:
            return
        await asyncio.sleep(0.01)
    actual = _tcp_state_for_ports(local_port, remote_port)
    assert actual == expected


# ═══════════════════════════════════════════════════════════════════════════
# IP parsing & validation
# ═══════════════════════════════════════════════════════════════════════════

class TestParseFallbackIpEnv:
    def test_filters_invalid_and_ipv6(self):
        ips = tnet.parse_fallback_ip_env("149.154.167.220, bad, 2001:67c:4e8:f004::9,149.154.167.220")
        assert ips == ["149.154.167.220", "149.154.167.220"]

    def test_none_returns_empty(self):
        assert tnet.parse_fallback_ip_env(None) == []

# ═══════════════════════════════════════════════════════════════════════════
# Request rewriting
# ═══════════════════════════════════════════════════════════════════════════

class TestRewriteRequestForIp:
    def test_preserves_host_and_sni(self):
        request = _telegram_request()
        rewritten = tnet._rewrite_request_for_ip(request, "149.154.167.220")

        assert rewritten.url.host == "149.154.167.220"
        assert rewritten.headers["host"] == "api.telegram.org"
        assert rewritten.extensions["sni_hostname"] == "api.telegram.org"
        assert rewritten.url.path == "/botTOKEN/getMe"

# ═══════════════════════════════════════════════════════════════════════════
# Fallback transport – core behavior
# ═══════════════════════════════════════════════════════════════════════════


class TestFallbackTransport:

    @pytest.mark.asyncio
    async def test_ipv4_literal_tried_before_hostname_and_becomes_sticky(self, monkeypatch):
        calls = []
        behavior = {"api.telegram.org": "timeout", "149.154.167.220": "ok"}
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", _fake_transport_factory(calls, behavior))

        transport = tnet.TelegramFallbackTransport(["149.154.167.220"])
        resp = await transport.handle_async_request(_telegram_request())

        assert resp.status_code == 200
        assert transport._sticky_ip == "149.154.167.220"
        assert [c["url_host"] for c in calls] == ["149.154.167.220"]
        assert calls[0]["host_header"] == "api.telegram.org"
        assert calls[0]["sni_hostname"] == "api.telegram.org"

        # Second request goes straight to sticky IP
        calls.clear()
        resp2 = await transport.handle_async_request(_telegram_request())
        assert resp2.status_code == 200
        assert calls[0]["url_host"] == "149.154.167.220"


    @pytest.mark.asyncio
    async def test_sticky_ip_tried_first_but_falls_through_if_stale(self, monkeypatch):
        """If the sticky IP stops working, the transport retries others."""
        calls = []
        behavior = {
            "api.telegram.org": "timeout",
            "149.154.167.220": "ok",
            "149.154.167.221": "ok",
        }
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", _fake_transport_factory(calls, behavior))

        transport = tnet.TelegramFallbackTransport(["149.154.167.220", "149.154.167.221"])

        # First request: .220 works immediately (IPv4-first) → becomes sticky
        await transport.handle_async_request(_telegram_request())
        assert transport._sticky_ip == "149.154.167.220"

        # Now .220 goes bad too
        calls.clear()
        behavior["149.154.167.220"] = "timeout"

        resp = await transport.handle_async_request(_telegram_request())
        assert resp.status_code == 200
        # Sticky .220 fails → remaining IPv4 .221 works. Hostname is last
        # and is never needed.
        assert [c["url_host"] for c in calls] == ["149.154.167.220", "149.154.167.221"]
        assert transport._sticky_ip == "149.154.167.221"


    @pytest.mark.asyncio
    async def test_hostname_tried_last_when_ipv4_fails(self, monkeypatch):
        """IPv6-only / seed-IP-blocked hosts still reach the hostname last."""
        calls = []
        behavior = {"149.154.167.220": "timeout", "api.telegram.org": "ok"}
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", _fake_transport_factory(calls, behavior))
        transport = tnet.TelegramFallbackTransport(["149.154.167.220"])
        resp = await transport.handle_async_request(_telegram_request())
        assert resp.status_code == 200
        assert [c["url_host"] for c in calls] == ["149.154.167.220", "api.telegram.org"]
        assert transport._sticky_ip is None


    @pytest.mark.asyncio
    async def test_recovered_request_logs_failures_at_info_not_warning(self, monkeypatch, caplog):
        """A pinned-IP failure that recovers on the next IP in the same
        request must not log WARNING; WARNING is reserved for all-paths
        exhaustion (#152898)."""
        calls = []
        behavior = {
            "api.telegram.org": "timeout",
            "149.154.167.220": "ok",
            "149.154.167.221": "ok",
        }
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", _fake_transport_factory(calls, behavior))
        transport = tnet.TelegramFallbackTransport(["149.154.167.220", "149.154.167.221"])

        await transport.handle_async_request(_telegram_request())
        assert transport._sticky_ip == "149.154.167.220"

        behavior["149.154.167.220"] = "timeout"
        calls.clear()
        with caplog.at_level(logging.INFO, logger=tnet.__name__):
            resp = await transport.handle_async_request(_telegram_request())
        assert resp.status_code == 200
        assert [c["url_host"] for c in calls] == ["149.154.167.220", "149.154.167.221"]
        assert transport._sticky_ip == "149.154.167.221"
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert any(
            "149.154.167.220" in r.getMessage() and r.levelno == logging.INFO
            for r in caplog.records
        )

    @pytest.mark.asyncio
    async def test_all_paths_failing_logs_one_warning(self, monkeypatch, caplog):
        """When every path fails, the walk logs a single WARNING naming all
        of them (#152898)."""
        calls = []
        behavior = {
            "149.154.167.220": "timeout",
            "149.154.167.221": "timeout",
            "api.telegram.org": "timeout",
        }
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", _fake_transport_factory(calls, behavior))
        transport = tnet.TelegramFallbackTransport(["149.154.167.220", "149.154.167.221"])
        with caplog.at_level(logging.INFO, logger=tnet.__name__):
            with pytest.raises(httpx.ConnectTimeout):
                await transport.handle_async_request(_telegram_request())
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "149.154.167.220" in warnings[0].getMessage()
        assert "149.154.167.221" in warnings[0].getMessage()
        assert "api.telegram.org" in warnings[0].getMessage()

    @pytest.mark.asyncio
    async def test_non_retryable_error_after_a_failed_path_still_logs_the_warning(self, monkeypatch, caplog):
        """IP 1 times out on connect, IP 2 read-times out: the request fails, so the earlier
        connect failure (INFO so far) must reach the WARNING too (#153448 review)."""
        calls = []
        behavior = {"149.154.167.220": "timeout", "149.154.167.221": httpx.ReadTimeout("read timed out")}
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", _fake_transport_factory(calls, behavior))
        transport = tnet.TelegramFallbackTransport(["149.154.167.220", "149.154.167.221"])
        with caplog.at_level(logging.INFO, logger=tnet.__name__):
            with pytest.raises(httpx.ReadTimeout):
                await transport.handle_async_request(_telegram_request())
        assert [c["url_host"] for c in calls] == ["149.154.167.220", "149.154.167.221"]
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "149.154.167.220" in warnings[0] and "149.154.167.221" in warnings[0]
        assert "all paths" not in warnings[0]

    @pytest.mark.asyncio
    async def test_budget_exhaustion_does_not_claim_untried_paths_failed(self, monkeypatch, caplog):
        """A slow pool reset consumes the stock 15s connect budget, leaving later
        pinned IPs and the hostname untried (#152898)."""

        class Clock:
            now = 0.0

            def monotonic(self):
                return self.now

        clock = Clock()
        monkeypatch.setattr(tnet, "time", clock)
        calls = []
        behavior = {"149.154.167.220": "timeout"}
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", _fake_transport_factory(calls, behavior))
        transport = tnet.TelegramFallbackTransport(
            ["149.154.167.220", "149.154.167.221"],
            connect_budget=tnet._WALK_CONNECT_BUDGET_S,
        )

        async def slow_pool_reset(_ip, _transport):
            clock.now = tnet._WALK_CONNECT_BUDGET_S + 1.0

        monkeypatch.setattr(transport, "_reset_fallback", slow_pool_reset)
        with caplog.at_level(logging.INFO, logger=tnet.__name__):
            with pytest.raises(httpx.ConnectTimeout):
                await transport.handle_async_request(_telegram_request())

        assert [call["url_host"] for call in calls] == ["149.154.167.220"]
        warnings = [
            record for record in caplog.records
            if record.name == tnet.__name__ and record.levelno == logging.WARNING
        ]
        assert len(warnings) == 1
        message = warnings[0].getMessage()
        assert "connect budget exhausted before all paths were tried" in message
        assert "149.154.167.220" in message
        assert "149.154.167.221" not in message
        assert "api.telegram.org" not in message

class TestFallbackTransportPassthrough:
    """Requests that don't need fallback behavior."""

    @pytest.mark.asyncio
    async def test_non_telegram_host_bypasses_fallback(self, monkeypatch):
        calls = []
        behavior = {}
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", _fake_transport_factory(calls, behavior))

        transport = tnet.TelegramFallbackTransport(["149.154.167.220"])
        request = httpx.Request("GET", "https://example.com/path")
        resp = await transport.handle_async_request(request)

        assert resp.status_code == 200
        assert calls[0]["url_host"] == "example.com"
        assert transport._sticky_ip is tnet._UNSET

class TestFallbackTransportInit:

    def test_uses_proxy_env_for_primary_and_fallback_transports(self, monkeypatch):
        seen_kwargs = []

        def factory(**kwargs):
            seen_kwargs.append(kwargs.copy())
            return FakeTransport([], {})

        for key in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy", "TELEGRAM_PROXY", "NO_PROXY", "no_proxy"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", factory)

        transport = tnet.TelegramFallbackTransport(["149.154.167.220"])
        asyncio.run(transport._get_fallback("149.154.167.220"))

        assert transport._fallback_ips == ["149.154.167.220"]
        assert len(seen_kwargs) == 2
        assert all(kwargs["proxy"] == "http://proxy.example:8080" for kwargs in seen_kwargs)

    def test_no_proxy_bypasses_fallback_ip_cidr(self, monkeypatch):
        seen_kwargs = []

        def factory(**kwargs):
            seen_kwargs.append(kwargs.copy())
            return FakeTransport([], {})

        for key in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy", "TELEGRAM_PROXY", "NO_PROXY", "no_proxy"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
        monkeypatch.setenv("NO_PROXY", "149.154.160.0/20")
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", factory)

        transport = tnet.TelegramFallbackTransport(["149.154.167.220"])
        asyncio.run(transport._get_fallback("149.154.167.220"))

        assert transport._fallback_ips == ["149.154.167.220"]
        assert len(seen_kwargs) == 2
        assert all("proxy" not in kwargs for kwargs in seen_kwargs)

    def test_preserves_concurrency_and_keepalive_limits(self, monkeypatch):
        """Inner fallback pools retain the caller's connection budgets.

        Upstream #107880 replaces forced zero keepalive with bounded reuse;
        retired generations own cleanup without exhausting ephemeral ports.
        """
        seen_kwargs = []

        def factory(**kwargs):
            seen_kwargs.append(kwargs.copy())
            return FakeTransport([], {})

        for key in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy", "TELEGRAM_PROXY", "NO_PROXY", "no_proxy"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", factory)

        custom_limits = httpx.Limits(
            max_connections=42,
            max_keepalive_connections=10,
            keepalive_expiry=30.0,
        )
        transport = tnet.TelegramFallbackTransport(
            ["149.154.167.220"], limits=custom_limits
        )
        asyncio.run(transport._get_fallback("149.154.167.220"))

        # 1 primary + 1 fallback = 2 AsyncHTTPTransport instances
        assert len(seen_kwargs) == 2
        for kw in seen_kwargs:
            assert "limits" in kw
            limits = kw["limits"]
            assert limits.max_connections == custom_limits.max_connections
            assert limits.max_keepalive_connections == custom_limits.max_keepalive_connections
            assert limits.keepalive_expiry == custom_limits.keepalive_expiry
            assert "socket_options" in kw
            assert any(
                opt[0] == socket.SOL_SOCKET
                and opt[1] == socket.SO_KEEPALIVE
                and opt[2] == 1
                for opt in kw["socket_options"]
            )

    def test_default_limits_remain_bounded_with_idle_keepalive(self, monkeypatch):
        seen_kwargs = []

        def factory(**kwargs):
            seen_kwargs.append(kwargs.copy())
            return FakeTransport([], {})

        for key in (
            "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy",
            "http_proxy", "all_proxy", "TELEGRAM_PROXY", "NO_PROXY", "no_proxy",
        ):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", factory)

        transport = tnet.TelegramFallbackTransport(["149.154.167.220"])
        asyncio.run(transport._get_fallback("149.154.167.220"))

        assert len(seen_kwargs) == 2
        for kw in seen_kwargs:
            limits = kw["limits"]
            assert limits.max_connections == 8
            assert limits.max_keepalive_connections == tnet.TelegramFallbackTransport._POOL_LIMITS.max_keepalive_connections
            assert limits.keepalive_expiry == 5.0


    @pytest.mark.asyncio
    async def test_wedged_fallback_pool_is_reset_after_connect_timeout(
        self, monkeypatch
    ):
        """#95159: a wedged sticky route must not wedge the shared pool.

        When a fallback route raises a connect timeout, the retry must build a
        fresh transport instead of reusing the pool whose shielded connect
        wedged, and the sticky IP must rotate away so the next request
        re-walks the candidate routes rather than pinning the dead DC IP.
        """
        calls = []
        behavior = {
            "149.154.167.220": "ok",
            "149.154.167.221": "ok",
        }
        factory = _fake_transport_factory(calls, behavior)
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", factory)

        transport = tnet.TelegramFallbackTransport(
            ["149.154.167.220", "149.154.167.221"]
        )
        # First request: .220 works, becomes sticky; finish its generation lease.
        first_response = await transport.handle_async_request(_telegram_request())
        await first_response.aclose()
        assert transport._sticky_ip == "149.154.167.220"
        wedged_pool = transport._fallbacks["149.154.167.220"]
        assert wedged_pool is not None

        # Now .220 blackholes: the sticky route times out and the request must
        # still complete via .221 within this single handle_async_request call.
        behavior["149.154.167.220"] = "timeout"
        resp = await transport.handle_async_request(_telegram_request())
        assert resp.status_code == 200
        assert [c["url_host"] for c in calls[-2:]] == [
            "149.154.167.220",
            "149.154.167.221",
        ]

        # The wedged fallback pool was closed and discarded, not reused. It is
        # not rebuilt until .220 is attempted again, so it is simply gone.
        assert wedged_pool._inner.closed is True
        assert "149.154.167.220" not in transport._fallbacks

        # The sticky IP rotated to the route that actually worked.
        assert transport._sticky_ip == "149.154.167.221"
        await resp.aclose()
        await transport.aclose()


class TestFallbackTransportClose:
    @pytest.mark.asyncio
    async def test_aclose_closes_all_transports(self, monkeypatch):
        factory = _fake_transport_factory([], {})
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", factory)

        transport = tnet.TelegramFallbackTransport(["149.154.167.220", "149.154.167.221"])
        await transport._get_fallback("149.154.167.220")
        await transport._get_fallback("149.154.167.221")
        await transport.aclose()

        # 1 primary + 2 fallback transports
        assert len(factory.instances) == 3
        assert all(t.closed for t in factory.instances)

# ═══════════════════════════════════════════════════════════════════════════
# Config layer – TELEGRAM_FALLBACK_IPS env → config.extra
# ═══════════════════════════════════════════════════════════════════════════

class TestConfigFallbackIps:
    def test_env_var_populates_config_extra(self, monkeypatch):
        from gateway.config import GatewayConfig, Platform, PlatformConfig, _apply_env_overrides

        monkeypatch.setenv("TELEGRAM_FALLBACK_IPS", "149.154.167.220,149.154.167.221")
        config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(enabled=True, token="tok")})
        _apply_env_overrides(config)

        assert config.platforms[Platform.TELEGRAM].extra["fallback_ips"] == [
            "149.154.167.220", "149.154.167.221",
        ]

# ═══════════════════════════════════════════════════════════════════════════
# Adapter layer – _fallback_ips() reads config correctly
# ═══════════════════════════════════════════════════════════════════════════

class TestAdapterFallbackIps:
    def _make_adapter(self, extra=None):
        import sys
        from unittest.mock import MagicMock

        # Ensure telegram mock is in place
        if "telegram" not in sys.modules or not hasattr(sys.modules["telegram"], "__file__"):
            mod = MagicMock()
            mod.ext.ContextTypes.DEFAULT_TYPE = type(None)
            mod.constants.ParseMode.MARKDOWN_V2 = "MarkdownV2"
            mod.constants.ChatType.GROUP = "group"
            mod.constants.ChatType.SUPERGROUP = "supergroup"
            mod.constants.ChatType.CHANNEL = "channel"
            mod.constants.ChatType.PRIVATE = "private"
            for name in ("telegram", "telegram.ext", "telegram.constants", "telegram.request"):
                sys.modules.setdefault(name, mod)

        from gateway.config import PlatformConfig
        from plugins.platforms.telegram.adapter import TelegramAdapter

        config = PlatformConfig(enabled=True, token="test-token")
        if extra:
            config.extra.update(extra)
        return TelegramAdapter(config)

    def test_list_in_extra(self):
        adapter = self._make_adapter(extra={"fallback_ips": ["149.154.167.220"]})
        assert adapter._fallback_ips() == ["149.154.167.220"]

    def test_csv_string_in_extra(self):
        adapter = self._make_adapter(extra={"fallback_ips": "149.154.167.220,149.154.167.221"})
        assert adapter._fallback_ips() == ["149.154.167.220", "149.154.167.221"]

# ═══════════════════════════════════════════════════════════════════════════
# DoH auto-discovery
# ═══════════════════════════════════════════════════════════════════════════

def _doh_answer(*ips: str) -> dict:
    """Build a minimal DoH JSON response with A records."""
    return {"Answer": [{"type": 1, "data": ip} for ip in ips]}

class FakeDoHClient:
    """Mock httpx.AsyncClient for DoH queries."""

    def __init__(self, responses: dict):
        # responses: URL prefix → (status, json_body) | Exception
        self._responses = responses
        self.requests_made: list[dict] = []

    @staticmethod
    def _make_response(status, body, url):
        """A streamed httpx.Response with a request attached (needed for raise_for_status)."""
        import json as _json
        return httpx.Response(status, stream=httpx.ByteStream(_json.dumps(body).encode()), request=httpx.Request("GET", url))

    @contextlib.asynccontextmanager
    async def stream(self, method, url, *, params=None, headers=None, **kwargs):
        self.requests_made.append({"url": url, "params": params, "headers": headers})
        for prefix, action in self._responses.items():
            if url.startswith(prefix):
                if isinstance(action, Exception):
                    raise action
                status, body = action
                yield self._make_response(status, body, url)
                return
        yield self._make_response(200, {}, url)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

class TestDiscoverFallbackIps:
    """Tests for discover_fallback_ips() — DoH-based auto-discovery."""

    def _patch_doh(self, monkeypatch, responses, system_dns_ips=None):
        """Wire up fake DoH client and system DNS."""
        client = FakeDoHClient(responses)
        monkeypatch.setattr(tnet.httpx, "AsyncClient", lambda **kw: client)

        if system_dns_ips is not None:
            addrs = [(None, None, None, None, (ip, 443)) for ip in system_dns_ips]
            monkeypatch.setattr(tnet.socket, "getaddrinfo", lambda *a, **kw: addrs)
        else:
            def _fail(*a, **kw):
                raise OSError("dns failed")
            monkeypatch.setattr(tnet.socket, "getaddrinfo", _fail)
        return client

    @pytest.mark.asyncio
    async def test_google_and_cloudflare_ips_collected(self, monkeypatch):
        self._patch_doh(monkeypatch, {
            "https://dns.google": (200, _doh_answer("149.154.167.220")),
            "https://cloudflare-dns.com": (200, _doh_answer("149.154.167.221")),
        }, system_dns_ips=["149.154.166.110"])

        ips = await tnet.discover_fallback_ips()
        assert "149.154.167.220" in ips
        assert "149.154.167.221" in ips

    @pytest.mark.asyncio
    async def test_system_dns_ip_kept_when_doh_confirms(self, monkeypatch):
        """DoH-confirmed IPs are kept even when they match system DNS (#14520).

        The system-DNS IP is often the most reliable path; including it as a
        fallback lets the IP-rewrite retry recover from transient primary-path
        failures instead of jumping straight to the hardcoded seed list.
        """
        self._patch_doh(monkeypatch, {
            "https://dns.google": (200, _doh_answer("149.154.166.110", "149.154.167.220")),
            "https://cloudflare-dns.com": (200, _doh_answer("149.154.166.110")),
        }, system_dns_ips=["149.154.166.110"])

        ips = await tnet.discover_fallback_ips()
        assert ips == ["149.154.166.110", "149.154.167.220"]

    @pytest.mark.asyncio
    async def test_doh_results_deduplicated(self, monkeypatch):
        self._patch_doh(monkeypatch, {
            "https://dns.google": (200, _doh_answer("149.154.167.220")),
            "https://cloudflare-dns.com": (200, _doh_answer("149.154.167.220")),
        }, system_dns_ips=["149.154.166.110"])

        ips = await tnet.discover_fallback_ips()
        assert ips == ["149.154.167.220", "149.154.166.110"]

    @pytest.mark.asyncio
    async def test_all_doh_ips_same_as_system_dns_kept(self, monkeypatch):
        """DoH agrees with system DNS — that IP stays first (#14520); the seeds
        follow it so a dead lone edge cannot strand the fallback path."""
        self._patch_doh(monkeypatch, {
            "https://dns.google": (200, _doh_answer("149.154.166.110")),
            "https://cloudflare-dns.com": (200, _doh_answer("149.154.166.110")),
        }, system_dns_ips=["149.154.166.110"])

        ips = await tnet.discover_fallback_ips()
        assert ips == ["149.154.166.110", "149.154.167.220"]

    @pytest.mark.asyncio
    async def test_hung_system_dns_does_not_gate_doh_results(self, monkeypatch):
        """#63309: socket.getaddrinfo has no timeout of its own — a wedged OS
        resolver must not stall discovery. DoH answers must come back promptly
        even while the system-DNS worker thread is still hanging."""
        import time as _time

        self._patch_doh(monkeypatch, {
            "https://dns.google": (200, _doh_answer("149.154.167.220")),
            "https://cloudflare-dns.com": (200, _doh_answer()),
        }, system_dns_ips=["149.154.166.110"])
        monkeypatch.setattr(tnet, "_DOH_TIMEOUT", 0.2)

        release_dns = threading.Event()

        def _hung_getaddrinfo(*a, **kw):
            release_dns.wait()
            raise OSError("resolver wedged")

        monkeypatch.setattr(tnet.socket, "getaddrinfo", _hung_getaddrinfo)

        start = _time.monotonic()
        try:
            ips = await tnet.discover_fallback_ips()
        finally:
            release_dns.set()
        elapsed = _time.monotonic() - start

        assert ips == ["149.154.167.220", "149.154.166.110"]
        assert elapsed < 1.4, f"discovery gated on hung system DNS ({elapsed:.2f}s)"


@pytest.mark.asyncio
async def test_cleanup_debug_trace_preserves_locations_without_request_secrets(caplog):
    request, forbidden = _diagnostic_request()
    inner = _ErrorThenSuccessInnerStream(RuntimeError(str(request.url)))
    stream = tnet._RetryingCloseResponseStream(inner)
    with caplog.at_level(logging.DEBUG, logger=tnet.cleanup_logger.name):
        with pytest.raises(RuntimeError):
            await stream.aclose()
        await async_wait_until(lambda: inner.closed, timeout=2, what="retry closed inner stream")
    records = [record for record in caplog.records if record.name == tnet.cleanup_logger.name]
    assert records
    for record in records:
        payload = _record_payload(record)
        assert all(value not in payload for value in forbidden)
        assert "telegram_network.py:" in payload
        assert record.exc_info[1].__context__ is None
        assert record.exc_info[2] is None


# ═══════════════════════════════════════════════════════════════════════════
# A path that dies after the request was written is retired, never resent (#156504)
# ═══════════════════════════════════════════════════════════════════════════

class _StalledBody(httpx.AsyncByteStream):
    async def __aiter__(self):
        raise httpx.ReadTimeout("stale connection after headers")
        yield b""  # keep this an async iterator

    async def aclose(self):
        pass


def _pool_factory(first_fallback):
    """Pools in creation order: [0] primary, [1] first fallback (``first_fallback`` decides how it
    fails), then fresh healthy ones."""
    pools = []

    class Pool(httpx.AsyncBaseTransport):
        def __init__(self, index):
            self.index, self.closed, self.calls = index, False, 0

        async def handle_async_request(self, request):
            self.calls += 1
            if self.index == 1:
                return first_fallback(request)
            return httpx.Response(200, request=request, content=b'{"ok":true}')

        async def aclose(self):
            self.closed = True

    def factory(**_kwargs):
        pools.append(Pool(len(pools)))
        return pools[-1]

    return factory, pools


class TestPostSendFailureRetiresPath:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("fail", ["before_headers", "in_body"])
    async def test_dead_socket_is_retired_not_resent_and_the_retry_gets_a_fresh_pool(self, monkeypatch, fail):
        def first_fallback(request):
            if fail == "before_headers":
                raise httpx.ReadTimeout("half-closed keep-alive socket")
            return httpx.Response(200, request=request, stream=_StalledBody())

        factory, pools = _pool_factory(first_fallback)
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", factory)
        transport = tnet.TelegramFallbackTransport(["149.154.166.110", "149.154.167.220"], proxy=None)
        request = _telegram_request("/botTOKEN/sendMessage")

        first = None
        with pytest.raises(httpx.ReadTimeout):
            first = await transport.handle_async_request(request)
            await first.aread()
        if first is not None:
            await first.aclose()  # the caller closing the response returns the generation's lease
        for _ in range(3):
            await asyncio.sleep(0)  # the retired generation closes on a spawned task
        # Never resent on another path: Telegram may already have the message.
        assert [p.calls for p in pools] == [0, 1]
        assert pools[1].closed and transport._sticky_ip is tnet._UNSET

        retried = await transport.handle_async_request(request)
        assert await retried.aread() == b'{"ok":true}'
        assert pools[1].calls == 1 and pools[2].calls == 1
        await transport.aclose()

    @pytest.mark.asyncio
    async def test_pool_timeout_never_sent_so_the_walk_moves_on(self, monkeypatch):
        def first_fallback(request):
            raise httpx.PoolTimeout("connection pool is full")

        factory, pools = _pool_factory(first_fallback)
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", factory)
        transport = tnet.TelegramFallbackTransport(["149.154.166.110", "149.154.167.220"], proxy=None)

        resp = await transport.handle_async_request(_telegram_request())

        assert resp.status_code == 200
        assert pools[1].closed and transport._sticky_ip == "149.154.167.220"
        await transport.aclose()

    @pytest.mark.asyncio
    async def test_late_body_failure_keeps_the_pin_a_replacement_pool_earned(self, monkeypatch):
        factory, pools = _pool_factory(lambda request: httpx.Response(200, request=request, stream=_StalledBody()))
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", factory)
        transport = tnet.TelegramFallbackTransport(["149.154.166.110", "149.154.167.220"], proxy=None)
        stalled = await transport.handle_async_request(_telegram_request())
        failed_generation = transport._fallbacks["149.154.166.110"]
        # The path's generation is replaced and the replacement succeeds before the old body fails.
        await transport._reset_fallback("149.154.166.110", failed_generation)
        assert (await transport.handle_async_request(_telegram_request())).status_code == 200

        with pytest.raises(httpx.ReadTimeout):
            await stalled.aread()

        assert transport._sticky_ip == "149.154.166.110"
        assert transport._fallbacks["149.154.166.110"] is not failed_generation and not pools[2].closed
        await transport.aclose()

    @pytest.mark.asyncio
    async def test_write_error_retires_pool_without_replaying_media(self, monkeypatch):
        """A broken media upload must use a fresh pool on the caller's next attempt."""
        def failed_write(_request):
            raise httpx.WriteError("stale keep-alive socket while writing")

        factory, pools = _pool_factory(failed_write)
        monkeypatch.setattr(tnet.httpx, "AsyncHTTPTransport", factory)
        transport = tnet.TelegramFallbackTransport(
            ["149.154.166.110"], proxy=None, connect_budget=tnet._WALK_CONNECT_BUDGET_S,
        )
        request = httpx.Request(
            "POST", "https://api.telegram.org/botTOKEN/sendVoice", content=b"audio",
        )

        with pytest.raises(httpx.WriteError):
            await transport.handle_async_request(request)

        # Do not resend this ambiguous POST inside the transport.
        assert [p.calls for p in pools] == [0, 1]
        assert pools[1].closed

        # The caller's separate retry gets a new generation, not the dead socket.
        retried = await transport.handle_async_request(request)
        assert await retried.aread() == b'{"ok":true}'
        await retried.aclose()
        assert [p.calls for p in pools] == [0, 1, 1]
        await transport.aclose()
