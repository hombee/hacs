"""Authenticated, single-request WebSockets for Hombee backend services."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from aiohttp import (
    ClientError,
    ClientSession,
    ClientWSTimeout,
    DummyCookieJar,
    WSMsgType,
    WSServerHandshakeError,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.util.json import JsonValueType, json_loads_object
from yarl import URL


@dataclass(frozen=True, slots=True)
class Reply:
    """The gateway preserves service status and retry information."""

    status: int
    body: JsonValueType = None
    retry_after: str | None = None


async def _reject_redirect(request, handler):
    # ws_connect does not accept allow_redirects. Stop the upgrade response
    # before aiohttp can issue a follow-up request, even on the same origin.
    response = await handler(request)
    if 300 <= response.status < 400:
        response.close()
        raise ClientError("Unexpected gateway redirect")
    return response


def websocket_url(origin: str, path: str) -> str:
    """Keep configured HTTPS origins. Allow plaintext only for loopback tests."""
    url = URL(origin)
    if (
        not url.host
        or url.user is not None
        or url.password is not None
        or url.path != "/"
        or url.query_string
        or url.fragment
    ):
        raise ClientError("Invalid gateway origin")
    if url.scheme == "https":
        scheme = "wss"
    elif url.scheme == "http" and url.host in ("127.0.0.1", "::1"):
        scheme = "ws"
    else:
        raise ClientError("A secure gateway is required")
    return str(url.with_scheme(scheme)).rstrip("/") + path


def gateway_session(hass: HomeAssistant) -> ClientSession:
    """Borrow HA's verified connector for one isolated WebSocket upgrade."""
    return async_create_clientsession(
        hass,
        verify_ssl=True,
        auto_cleanup=False,
        middlewares=(_reject_redirect,),
        cookie_jar=DummyCookieJar(),
    )


def _decode(text: str, request_id: str) -> Reply:
    try:
        value = json_loads_object(text)
    except ValueError, RecursionError:
        raise ClientError("Malformed gateway response") from None
    if (
        value.get("id") != request_id
        or type(value.get("status")) is not int
        or not 200 <= value["status"] <= 599
        or "body" not in value
        or ("retryAfter" in value and not isinstance(value["retryAfter"], str))
    ):
        raise ClientError("Invalid gateway response")
    return Reply(value["status"], value["body"], value.get("retryAfter"))


@dataclass(frozen=True, slots=True)
class Endpoint:
    """Per-service route and byte limits, including the JSON envelope."""

    path: str
    request_limit: int
    reply_limit: int = 262_144

    async def request(
        self,
        hass: HomeAssistant,
        origin: str,
        instance: str,
        token: str,
        *,
        action: str,
        payload: dict[str, Any],
        deadline_seconds: float = 8,
        request_id: str | None = None,
        turn: str | None = None,
    ) -> Reply:
        """One upgrade, one message, one correlated reply. Callers own retries."""
        if not token or not instance or instance in (".", ".."):
            raise ClientError("Missing gateway identity")
        url = websocket_url(origin, f"{self.path}/{quote(instance, safe='')}/ws")
        request_id = request_id or str(uuid4())
        message = {"id": request_id, "action": action, "payload": payload}
        if turn is not None:
            message["turn"] = turn
        try:
            text = json.dumps(
                message, separators=(",", ":"), ensure_ascii=False, allow_nan=False
            )
            size = len(text.encode())
        except TypeError, ValueError, RecursionError:
            raise ClientError("Invalid gateway request") from None
        if size > self.request_limit:
            raise ClientError("Gateway request exceeds size limit")
        session = gateway_session(hass)
        try:
            async with (
                asyncio.timeout(deadline_seconds),
                session.ws_connect(
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=ClientWSTimeout(ws_close=1),
                    max_msg_size=self.reply_limit,
                ) as socket,
            ):
                await socket.send_str(text)
                response = await socket.receive()
                if response.type != WSMsgType.TEXT:
                    raise ClientError("Gateway closed without a text reply")
                return _decode(response.data, request_id)
        except WSServerHandshakeError as error:
            if error.status in (401, 403, 408, 429):
                return Reply(
                    error.status, retry_after=(error.headers or {}).get("Retry-After")
                )
            raise ClientError("Gateway WebSocket upgrade failed") from None
        finally:
            session.detach()


ENERGY = Endpoint("/api/energy/local/instances", 530_000)
HOUSEHOLD = Endpoint("/api/energy/household-executor/home-assistant", 1_000_000)
DOORBELLS = Endpoint("/api/doorbells/instances", 1_010_000)
ASSIST = Endpoint("/api/assist/instances", 1_310_000, 12 * 1024 * 1024)
