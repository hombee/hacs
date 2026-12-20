"""Shared fixtures for Hombee Air integration tests."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import pytest
from aiohttp import ClientConnectionError, WSMsgType
from homeassistant.setup import async_setup_component


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir):
    """Provide writable, isolated storage for each Home Assistant instance."""
    return hass_tmp_config_dir


@pytest.fixture
async def hass(hass, request):
    """Set up core HA services only for tests that need a Home Assistant instance."""
    assert await async_setup_component(hass, "homeassistant", {})
    if "aioclient_mock" in request.fixturenames:
        yield hass
        return

    @asynccontextmanager
    async def modbus_only(url, **kwargs):
        assert url.path == "/getvar.csv"
        yield SimpleNamespace(status=404)

    # Scope the default test PLC to Smart Controls. Keep other HA clients real.
    with patch(
        "custom_components.hombee.air_panel.async_get_clientsession",
        return_value=SimpleNamespace(get=modbus_only),
    ):
        yield hass


class WebSocketGateway:
    """Exercise serialized messages and isolated connections without external I/O."""

    def __init__(self):
        self.replies = {}
        self.calls = []
        self.headers = []

    def reply(self, url, action, *, body=None, status=200, retry_after=None):
        data = {"status": status, "body": body}
        if retry_after is not None:
            data["retryAfter"] = retry_after
        self.replies[url, action] = data

    @asynccontextmanager
    async def ws_connect(self, url, *, headers, **options):
        assert headers["Authorization"].startswith("Bearer ")
        assert options["max_msg_size"] > 0
        frame = None

        async def send_str(text):
            nonlocal frame
            assert frame is None
            frame = json.loads(text)
            assert UUID(frame["id"]).version == 4
            assert isinstance(frame["payload"], dict)
            self.calls.append(frame)
            self.headers.append(headers)

        async def receive():
            if (reply := self.replies.get((url, frame["action"]))) is None:
                raise ClientConnectionError("Unregistered WebSocket action")
            return SimpleNamespace(
                type=WSMsgType.TEXT, data=json.dumps({"id": frame["id"], **reply})
            )

        yield SimpleNamespace(send_str=send_str, receive=receive)

    def detach(self):
        """HA owns the connector."""


@pytest.fixture
def ws_gateway():
    gateway = WebSocketGateway()
    with patch(
        "custom_components.hombee.backend.gateway_session", return_value=gateway
    ):
        yield gateway
