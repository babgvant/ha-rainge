"""Transport failures, ownership, and actual aiohttp connection pooling."""

import asyncio
import socket
from unittest.mock import Mock

import aiohttp
import pytest
from aiohttp import web

from custom_components.rainforest_eagle_local.api import (
    EagleAuthenticationError,
    EagleBusyError,
    EagleConnectionError,
    EagleLocalApi,
    EagleResponseError,
    EagleTimeoutError,
)

from .test_api import DEVICE_LIST, QUERY, FakeResponse, FakeSession


@pytest.mark.parametrize(
    ("error", "expected", "category"),
    [
        (
            aiohttp.ClientConnectorError(Mock(), ConnectionRefusedError()),
            EagleConnectionError,
            "tcp",
        ),
        (
            aiohttp.ClientConnectorError(Mock(), socket.gaierror()),
            EagleConnectionError,
            "dns",
        ),
        (
            aiohttp.ClientConnectorDNSError(Mock(), OSError()),
            EagleConnectionError,
            "dns",
        ),
        (aiohttp.ClientSSLError(Mock(), OSError()), EagleConnectionError, "tls"),
        # aiohttp's connection timeout covers both TCP and the TLS handshake.
        (aiohttp.ConnectionTimeoutError(), EagleTimeoutError, "connection_timeout"),
        (aiohttp.SocketTimeoutError(), EagleTimeoutError, "response_timeout"),
        (TimeoutError(), EagleTimeoutError, "request_timeout"),
        (aiohttp.ClientPayloadError(), EagleResponseError, "payload"),
    ],
)
async def test_transport_error_categories(error, expected, category):
    session = Mock()
    session.post.side_effect = error
    api = EagleLocalApi(session, "host", "id", "secret")
    with pytest.raises(expected) as exc:
        await api.async_get_devices()
    assert exc.value.category == category
    assert api.last_error_category == category
    assert api.last_request_duration is not None
    assert "secret" not in str(exc.value)
    assert not api._request_lock.locked()


@pytest.mark.parametrize("status", [401, 403, 302, 404, 500, 503])
async def test_http_errors_release_response(status):
    response = FakeResponse(b"secret", status)
    session = FakeSession([response])
    api = EagleLocalApi(session, "host", "id", "secret")
    expected = (
        EagleAuthenticationError if status in (401, 403) else EagleConnectionError
    )
    with pytest.raises(expected):
        await api.async_get_devices()
    assert response.released
    assert session.calls[0]["allow_redirects"] is False
    timeout = session.calls[0]["timeout"]
    assert timeout.total == 15
    assert timeout.sock_connect == 10
    assert timeout.sock_read == 15


@pytest.mark.parametrize(
    "payload",
    [b"not XML", b"<Wrong/>", b"x" * (1024 * 1024 + 1)],
    ids=["malformed", "unexpected_root", "oversized"],
)
async def test_bad_response_releases_connection(payload):
    response = FakeResponse(payload)
    api = EagleLocalApi(FakeSession([response]), "host", "id", "secret")
    with pytest.raises(EagleResponseError):
        await api.async_get_devices()
    assert response.released
    assert not api._request_lock.locked()


class BlockingResponse(FakeResponse):
    def __init__(self):
        super().__init__(DEVICE_LIST)
        self.entered = asyncio.Event()
        self.finish = asyncio.Event()

    async def iter_chunked(self, size):
        self.entered.set()
        await self.finish.wait()
        yield self.payload


@pytest.mark.parametrize(
    "error", [aiohttp.SocketTimeoutError(), aiohttp.ClientPayloadError()]
)
async def test_body_failure_releases_response_and_allows_recovery(error):
    class FailedBody(FakeResponse):
        async def iter_chunked(self, size):
            yield b"<Device"
            raise error

    response = FailedBody(b"")
    api = EagleLocalApi(
        FakeSession([response, FakeResponse(DEVICE_LIST)]), "host", "id", "secret"
    )
    with pytest.raises((EagleTimeoutError, EagleResponseError)):
        await api.async_get_devices()
    assert response.released
    assert not api._request_lock.locked()
    assert await api.async_get_devices()
    assert api.last_error_category is None


@pytest.mark.parametrize("shutdown", [False, True])
async def test_overlap_cancellation_and_unload(shutdown):
    response = BlockingResponse()
    session = FakeSession([response, FakeResponse(DEVICE_LIST)])
    api = EagleLocalApi(session, "HOST", "id", "secret")
    # Config probes and replacement clients share the guard, too.
    other = EagleLocalApi(session, "host", "id", "secret")
    pending = asyncio.create_task(api.async_get_devices())
    await response.entered.wait()
    for client in (api, other):
        with pytest.raises(EagleBusyError):
            await client.async_get_devices()
    assert len(session.calls) == 1
    if shutdown:
        await api.async_shutdown()
    else:
        pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert response.released
    assert not api._request_lock.locked()
    assert await other.async_get_devices()
    if shutdown:
        with pytest.raises(EagleConnectionError, match="unloaded"):
            await api.async_get_devices()


async def test_overall_deadline_cleans_up_without_wall_clock_wait(monkeypatch):
    response = BlockingResponse()
    api = EagleLocalApi(FakeSession([response]), "host", "id", "secret")
    real_timeout = asyncio.timeout
    deadline = real_timeout(None)
    monkeypatch.setattr(asyncio, "timeout", lambda _: deadline)
    pending = asyncio.create_task(api.async_get_devices())
    await response.entered.wait()
    deadline.reschedule(asyncio.get_running_loop().time() - 1)
    with pytest.raises(EagleTimeoutError):
        await pending
    assert response.released
    assert not api._request_lock.locked()


async def test_real_session_reuses_connection_and_survives_client_unload():
    transports = []

    async def handle(request):
        await request.read()
        transports.append(request.transport)
        return web.Response(body=DEVICE_LIST)

    app = web.Application()
    app.router.add_post("/cgi-bin/post_manager", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    host = f"127.0.0.1:{server.getsockname()[1]}"
    try:
        await web.SockSite(runner, server).start()
        async with aiohttp.ClientSession() as session:
            api = EagleLocalApi(session, host, "id", "code", protocol="http")
            for _ in range(3):
                await api.async_get_devices()
            await api.async_shutdown()
            assert not session.closed
            replacement = EagleLocalApi(session, host, "id", "code", protocol="http")
            await replacement.async_get_devices()
            assert len(transports) == 4
            assert all(transport is transports[0] for transport in transports)
    finally:
        await runner.cleanup()
        server.close()


@pytest.mark.parametrize(
    "payload",
    [
        QUERY.replace(b"Connected", b"Disconnected"),
        b"<Device><DeviceDetails/><Components/></Device>",
    ],
)
async def test_missing_or_disconnected_meter(payload):
    api = EagleLocalApi(
        FakeSession([FakeResponse(DEVICE_LIST), FakeResponse(payload)]),
        "host",
        "id",
        "secret",
    )
    meter = (await api.async_get_devices())[0]
    with pytest.raises(EagleResponseError) as exc:
        await api.async_get_meter_data(meter)
    assert exc.value.category == "meter_data"
