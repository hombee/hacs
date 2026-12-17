"""Loopback-only tests for the actual aiohttp WebSocket transport."""

from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import pytest
from aiohttp import ClientError, WSMsgType, web
from aiohttp.test_utils import TestServer

from custom_components.hombee.backend import (
    ASSIST,
    DOORBELLS,
    ENERGY,
    HOUSEHOLD,
    Reply,
    websocket_url,
)


@asynccontextmanager
async def _gateway(handler):
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    async with TestServer(app, host="127.0.0.1") as server:
        yield str(server.make_url("/"))


@pytest.mark.parametrize(
    ("endpoint", "action", "route"),
    [
        (ASSIST, "speech", "/api/assist/instances/site/ws"),
        (HOUSEHOLD, "plan", "/api/energy/household-executor/home-assistant/site/ws"),
        (ENERGY, "observations", "/api/energy/local/instances/site/ws"),
        (ENERGY, "air-history", "/api/energy/local/instances/site/ws"),
        (DOORBELLS, "events", "/api/doorbells/instances/site/ws"),
    ],
)
@pytest.mark.usefixtures("socket_enabled")
async def test_scoped_upgrade_and_correlated_reply(hass, endpoint, action, route):
    received = []
    turn = str(uuid4()) if endpoint == ASSIST else None
    request_id = str(uuid4()) if turn else None

    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        msg = await ws.receive()
        assert msg.type == WSMsgType.TEXT
        frame = msg.json()
        received.append((request.path, request.headers["Authorization"], frame))
        await ws.send_json(
            {
                "id": frame["id"],
                "status": 429,
                "body": {"code": "busy"},
                "retryAfter": "45",
            }
        )
        await ws.close()
        return ws

    async with _gateway(handler) as url:
        response = await endpoint.request(
            hass,
            url,
            "site",
            "scoped",
            action=action,
            payload={},
            request_id=request_id,
            turn=turn,
        )
    assert response == Reply(429, {"code": "busy"}, "45")
    ((path, header, frame),) = received
    assert path == route and header == "Bearer scoped"
    assert UUID(frame["id"]).version == 4
    expected = {"id": request_id or frame["id"], "action": action, "payload": {}}
    if turn:
        expected["turn"] = turn
    assert frame == expected


@pytest.mark.usefixtures("socket_enabled")
async def test_upgrade_cannot_redirect_even_to_same_host(hass):
    paths = []

    async def redirect(request):
        paths.append(request.path)
        if request.path == "/elsewhere":
            raise web.HTTPForbidden
        raise web.HTTPFound("/elsewhere")

    async with _gateway(redirect) as url:
        with pytest.raises(ClientError, match="redirect"):
            await ENERGY.request(
                hass, url, "site", "scoped", action="air-history", payload={}
            )
    assert paths == ["/api/energy/local/instances/site/ws"]


@pytest.mark.parametrize("status", [401, 403, 429])
@pytest.mark.usefixtures("socket_enabled")
async def test_upgrade_rejection_preserves_authorization_and_backoff(hass, status):
    async def reject(_request):
        return web.Response(status=status, headers={"Retry-After": "20"})

    async with _gateway(reject) as url:
        assert await ENERGY.request(
            hass, url, "site", "scoped", action="observations", payload={}
        ) == Reply(status, None, "20")


@pytest.mark.parametrize(
    "failure", ["wrong_id", "binary", "close", "oversize", "bad_status", "not_json"]
)
@pytest.mark.usefixtures("socket_enabled")
async def test_invalid_or_oversized_reply_fails_closed(hass, failure):
    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        frame = await ws.receive_json()
        if failure == "binary":
            await ws.send_bytes(b"binary")
        elif failure == "not_json":
            await ws.send_str("not JSON")
        elif failure != "close":
            await ws.send_json(
                {
                    "id": str(uuid4()) if failure == "wrong_id" else frame["id"],
                    "status": True if failure == "bad_status" else 200,
                    "body": "x" * 262145 if failure == "oversize" else {"plan": None},
                }
            )
        await ws.close()
        return ws

    async with _gateway(handler) as url:
        with pytest.raises(ClientError):
            await HOUSEHOLD.request(
                hass, url, "site", "scoped", action="plan", payload={}
            )


@pytest.mark.usefixtures("socket_enabled")
async def test_hanging_socket_times_out_without_retry(hass):
    attempts = []

    async def handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        attempts.append(await ws.receive_json())
        await ws.receive()
        return ws

    async with _gateway(handler) as url:
        with pytest.raises(TimeoutError):
            await ASSIST.request(
                hass,
                url,
                "site",
                "scoped",
                action="turn",
                payload={},
                deadline_seconds=0.2,
            )
    assert len(attempts) == 1


async def test_request_limit_counts_utf8_bytes_before_upgrading(hass):
    with pytest.raises(ClientError, match="exceeds"):
        await ENERGY.request(
            hass,
            "https://hombee.app",
            "site",
            "scoped",
            action="air-history",
            payload={"text": "ą" * 265000},
        )


def test_origins_require_tls_and_never_accept_credentials_or_paths():
    assert websocket_url("https://hombee.app/", "/ws") == "wss://hombee.app/ws"
    for origin in (
        "http://hombee.app",
        "https://user:pass@hombee.app",
        "https://hombee.app/redirect",
        "https://hombee.app?q=secret",
        "https://hombee.app#unexpected",
    ):
        with pytest.raises(ClientError):
            websocket_url(origin, "/ws")
