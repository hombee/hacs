"""Optional local UniFi Protect extension for Hombee clients."""

from __future__ import annotations

import asyncio

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.helpers import config_validation as cv

from .cameras import AccessDeniedError, UnavailableError, catalog, protect_errors
from .controls import apply_control, detail
from .gateway import gateway, live, watch_media
from .history import FILTERS, MAX_RANGE_MS, history
from .media import SnapshotView, TalkView, ThumbnailView, VideoView
from .ptz import DIRECTIONS


def _integer(value):
    if type(value) is not int:
        raise vol.Invalid("expected an integer")
    return value


_ENTITY = vol.Required("entityId")
_TIME = vol.All(_integer, vol.Range(min=1, max=4_102_444_800_000))


def async_setup_protect(hass):
    watch_media(hass)
    for command in (cameras, camera, events, control, gateway, live):
        websocket_api.async_register_command(hass, command)
    for view in (ThumbnailView, SnapshotView, VideoView, TalkView):
        hass.http.register_view(view(hass))


async def _reply(connection, msg, operation):
    try:
        with protect_errors():
            async with asyncio.timeout(15):
                result = await operation
    except AccessDeniedError:
        connection.send_error(msg["id"], "not_found", "Camera or control unavailable")
    except UnavailableError:
        connection.send_error(msg["id"], "unavailable", "Protect unavailable")
    else:
        connection.send_result(msg["id"], result)


@websocket_api.websocket_command({vol.Required("type"): "hombee/protect/cameras"})
@websocket_api.async_response
async def cameras(hass, connection, msg):
    try:
        with protect_errors():
            result = catalog(hass, connection.user)
    except UnavailableError:
        connection.send_error(msg["id"], "unavailable", "Protect unavailable")
    else:
        connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {vol.Required("type"): "hombee/protect/camera", _ENTITY: cv.entity_id}
)
@websocket_api.async_response
async def camera(hass, connection, msg):
    await _reply(connection, msg, detail(hass, connection.user, msg["entityId"]))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/protect/events",
        vol.Required("entityIds"): vol.All([cv.entity_id], vol.Length(min=1, max=64)),
        vol.Required("startMs"): _TIME,
        vol.Required("endMs"): _TIME,
        vol.Optional("filter", default="all"): vol.In(FILTERS),
        vol.Optional("offset", default=0): vol.All(
            _integer, vol.Range(min=0, max=1_000_000)
        ),
        vol.Optional("limit", default=50): vol.All(_integer, vol.Range(min=1, max=100)),
    }
)
@websocket_api.async_response
async def events(hass, connection, msg):
    if not 0 < msg["endMs"] - msg["startMs"] <= MAX_RANGE_MS:
        connection.send_error(msg["id"], "invalid_format", "Invalid date range")
        return
    await _reply(connection, msg, history(hass, connection.user, msg))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/protect/control",
        _ENTITY: cv.entity_id,
        vol.Inclusive("centerX", "center"): vol.All(
            _integer, vol.Range(min=0, max=1000)
        ),
        vol.Inclusive("centerY", "center"): vol.All(
            _integer, vol.Range(min=0, max=1000)
        ),
        vol.Optional("direction"): vol.All(str, vol.In(DIRECTIONS)),
        vol.Optional("slot"): vol.All(_integer, vol.Range(min=-1, max=65535)),
        vol.Inclusive("controlId", "control"): cv.entity_id,
        vol.Inclusive("value", "control"): vol.All(str, vol.Length(min=1, max=256)),
    }
)
@websocket_api.async_response
async def control(hass, connection, msg):
    if len({"direction", "centerX", "slot", "controlId"}.intersection(msg)) != 1:
        connection.send_error(msg["id"], "invalid_format", "Choose one control")
        return
    await _reply(connection, msg, apply_control(hass, connection.user, msg))
