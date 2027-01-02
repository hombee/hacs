"""Admin-only, on-demand access to the Home Assistant journal."""

import asyncio
from importlib import import_module

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.const import KEY_DATA_LOGGING
from homeassistant.core import HomeAssistant

from .log_records import LEVELS, bounds, page, read_core

_FILTER = vol.All(str, vol.Length(min=1, max=200))
_BOOT = vol.All(str, vol.Match(r"^[0-9a-f]{32}\Z"))


async def _query(hass, msg: dict) -> dict:
    supervisor = None
    if "hassio" in hass.config.components:
        supervisor = await hass.async_add_executor_job(
            import_module, f"{__package__}.log_supervisor"
        )
    elif KEY_DATA_LOGGING not in hass.data:
        raise NotImplementedError

    if msg["type"] == "hombee/logs/boots" or "bootId" in msg:
        if not supervisor:
            raise NotImplementedError
        boots = await supervisor.boots(hass)
        if msg["type"] == "hombee/logs/boots":
            return {"boots": [{"id": _BOOT(v), "offset": k} for k, v in boots.items()]}
        if msg["bootId"] not in boots.values():
            raise ValueError

    sources = (
        await supervisor.sources(hass) if supervisor else {"core": "Home Assistant"}
    )
    if msg["type"] == "hombee/logs/sources":
        return {
            "sources": [{"id": k, "name": v} for k, v in sources.items()],
            "supportsBoots": supervisor is not None,
        }

    start, end = bounds(msg)
    requested = msg["sources"]
    if not set(requested).issubset(sources):
        raise ValueError
    if supervisor:
        batches = await asyncio.gather(
            *(
                supervisor.read(hass, s, start, end, msg.get("bootId"))
                for s in requested
            )
        )
    else:
        batches = [
            await hass.async_add_executor_job(read_core, hass.data[KEY_DATA_LOGGING])
        ]
    return await hass.async_add_executor_job(
        page, msg, dict(zip(requested, batches, strict=True))
    )


async def _handle(hass, connection, msg):
    try:
        async with asyncio.timeout(10):
            data = await _query(hass, msg)
    except NotImplementedError:
        connection.send_error(msg["id"], "unknown_command", "Logs unsupported here")
    except ValueError, OverflowError, vol.Invalid:
        connection.send_error(
            msg["id"], "invalid_format", "Invalid log query or stale cursor"
        )
    except OSError, ImportError, KeyError:
        connection.send_error(msg["id"], "logs_unavailable", "Log service unavailable")
    else:
        connection.send_result(msg["id"], data)


@websocket_api.websocket_command({vol.Required("type"): "hombee/logs/sources"})
@websocket_api.require_admin
@websocket_api.async_response
async def _sources(hass, connection, msg):
    await _handle(hass, connection, msg)


@websocket_api.websocket_command({vol.Required("type"): "hombee/logs/boots"})
@websocket_api.require_admin
@websocket_api.async_response
async def _boots(hass, connection, msg):
    await _handle(hass, connection, msg)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/logs/read",
        vol.Required("sources"): vol.All(
            [vol.All(str, vol.Length(min=1, max=128))],
            vol.Length(min=1, max=4),
            vol.Unique(),
        ),
        vol.Required("startTime"): vol.All(str, vol.Length(max=64)),
        vol.Required("endTime"): vol.All(str, vol.Length(max=64)),
        vol.Optional("bootId"): _BOOT,
        vol.Optional("levels"): vol.All([vol.In(LEVELS)], vol.Length(min=1, max=5)),
        vol.Optional("query"): _FILTER,
        vol.Optional("logger"): _FILTER,
        vol.Optional("limit", default=50): vol.All(int, vol.Range(min=1, max=100)),
        vol.Optional("cursor"): vol.All(str, vol.Length(min=1, max=96)),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _read(hass, connection, msg):
    await _handle(hass, connection, msg)


def register_logs(hass: HomeAssistant) -> None:
    """Register commands without subscribing to any streams."""
    for command in (_sources, _boots, _read):
        websocket_api.async_register_command(hass, command)
