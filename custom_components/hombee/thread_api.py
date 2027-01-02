"""Admin-only, single-router diagnostics through the loaded OTBR integration."""

import asyncio
from contextlib import suppress
from uuid import UUID

import aiohttp
import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .thread_topology import border_router, router_diagnostics

_JSON_API = "application/vnd.api+json"
_TIMEOUT = 5
_PROBES = "hombee_thread_probes"
_TYPES = (
    "rloc16",
    "leaderData",
    "route",
    "childTable",
    "children",
    "routerNeighbors",
    "macCounters",
    "mleCounters",
)


async def _read(session, url, *, task=None):
    """Only submit a fixed diagnostic task. Never follow OTBR redirects."""
    headers = {"Accept": "application/json" if url.endswith("/node") else _JSON_API}
    if task is not None:
        headers["Content-Type"] = _JSON_API
    async with session.request(
        "GET" if task is None else "POST",
        url,
        headers=headers,
        json=task,
        allow_redirects=False,
    ) as response:
        if response.status in (404, 405, 501):
            raise NotImplementedError
        if response.status != 200:
            raise ValueError
        return await response.json()


async def _probe(session, base, target):
    task = {
        "type": "getNetworkDiagnosticTask",
        "attributes": {
            "destination": target,
            "types": list(_TYPES),
            "timeout": _TIMEOUT,
        },
    }
    actions = f"{base}/api/actions"
    submitted = await _read(session, actions, task={"data": [task]})
    action_id = UUID(submitted["data"][0]["id"])
    # The router finalizes partial responses at its deadline. Read once after it.
    await asyncio.sleep(_TIMEOUT + 0.5)
    action = (await _read(session, f"{actions}/{action_id}"))["data"]
    if action["attributes"]["status"] != "completed":
        raise ValueError
    result_id = UUID(action["relationships"]["result"]["data"]["id"])
    response = await _read(session, f"{base}/api/diagnostics/{result_id}")
    return router_diagnostics(target, response["data"]["attributes"])


async def _snapshot(hass, entry, router_id, result):
    runtime = entry.runtime_data
    session = async_get_clientsession(hass)
    base = runtime.url.rstrip("/")
    node = await _read(session, f"{base}/node")
    border = border_router(entry.entry_id, node)
    result["borderRouter"] = border
    with suppress(HomeAssistantError, TimeoutError):
        async with asyncio.timeout(1.5):
            dataset = await runtime.get_active_dataset()
            if dataset and type(dataset.channel) is int:
                border["channel"] = dataset.channel
    if border["role"] in ("disabled", "detached"):
        return "detached"
    target = border["rloc16"] if router_id is None else f"0x{router_id << 10:04x}"
    router = await _probe(session, base, target)
    result["router"] = router
    if (
        not {"routes", "neighbors", "children"} <= router.keys()
        or not {"ifInErrors", "partIdChangesCount"} <= router["counters"].keys()
        or "channel" not in border
    ):
        return "partial"
    return "available"


async def _query(hass, msg):
    entries = {e.entry_id: e for e in hass.config_entries.async_loaded_entries("otbr")}
    if not entries:
        raise NotImplementedError
    result = {"borderRouterEntryIds": list(entries)}
    entry_id = msg.get("borderRouterEntryId")
    if entry_id is None and len(entries) != 1:
        return {**result, "status": "select_border_router"}
    entry_id = entry_id or next(iter(entries))
    if entry_id not in entries:
        return {**result, "status": "unavailable"}
    active = hass.data.setdefault(_PROBES, set())
    if entry_id in active:
        return {**result, "status": "busy"}
    active.add(entry_id)
    try:
        async with asyncio.timeout(10):
            result["status"] = await _snapshot(
                hass, entries[entry_id], msg.get("routerId"), result
            )
    except NotImplementedError:
        result["status"] = "unsupported"
    except (
        aiohttp.ClientError,
        OSError,
        ValueError,
        TypeError,
        LookupError,
        AttributeError,
    ):
        result["status"] = "unavailable"
    finally:
        active.remove(entry_id)
    return result


def _router_id(value):
    if type(value) is not int or not 0 <= value <= 62:
        raise vol.Invalid("Invalid Thread router ID")
    return value


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/thread/topology",
        vol.Optional("borderRouterEntryId"): vol.All(
            str, vol.Match(r"^[A-Za-z0-9_-]{1,64}\Z")
        ),
        vol.Optional("routerId"): _router_id,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _topology(hass, connection, msg):
    try:
        result = await _query(hass, msg)
    except NotImplementedError:
        connection.send_error(
            msg["id"], "unknown_command", "No loaded OTBR integration"
        )
    else:
        connection.send_result(msg["id"], result)


def register_thread_topology(hass: HomeAssistant) -> None:
    """Expose diagnostics without starting a background collector."""
    websocket_api.async_register_command(hass, _topology)
