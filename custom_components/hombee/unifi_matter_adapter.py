"""Commission HA Matter nodes through the loaded UniFi Network site."""

from __future__ import annotations

import asyncio
import logging
import re

from aiounifi.errors import AiounifiException
from aiounifi.models.api import ApiRequestV2
from homeassistant.components.matter.helpers import get_node_device_identifier
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from matter_server.client.exceptions import MatterClientException
from matter_server.common.errors import MatterError
from matter_server.common.models import EventType

_LOGGER = logging.getLogger(__name__)
_TRAFFIC = logging.getLogger("aiounifi.interfaces.connectivity")
# Ubiquiti's CSA vendor ID also works when the vendor directory is offline.
_UBIQUITI = 0x15D3
_NODES = "/matter/nodes"
_ACCEPTED = {"QUEUED", "COMMISSIONING", "PROVISIONING", "COMMISSIONED"}
_MATTER_ERRORS = (MatterError, MatterClientException, OSError, KeyError, ValueError)


def subscribe(sync, binding):
    """Follow device arrivals, availability and controller reconnections."""
    entry_id, client, _, hub = binding
    unavailable = {n.node_id for n in client.get_nodes() if not n.available}

    @callback
    def updated(event, node):
        if not node.available:
            unavailable.add(node.node_id)
        elif event == EventType.NODE_ADDED or node.node_id in unavailable:
            unavailable.discard(node.node_id)
            sync.schedule()

    @callback
    def registered(event):
        if event.data["action"] != "create" and "disabled_by" not in event.data.get(
            "changes", {}
        ):
            return
        device = dr.async_get(sync.hass).async_get(event.data["device_id"])
        if device and entry_id in device.config_entries and not device.disabled_by:
            sync.schedule()

    return (
        client.subscribe_events(callback=updated, event_filter=EventType.NODE_ADDED),
        client.subscribe_events(callback=updated, event_filter=EventType.NODE_UPDATED),
        sync.hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, registered),
        async_dispatcher_connect(sync.hass, hub.signal_reachable, sync.schedule),
    )


def _eligible(sync, binding, node, identifier):
    entry_id, client, _, hub = binding
    if sync.binding is not binding or binding != sync.current() or not hub.available:
        return False
    registry = dr.async_get(sync.hass)
    device = registry.async_get_device_by_identifier(identifier, entry_id)
    return (
        device is not None
        and not device.disabled_by
        and hub.is_admin
        and not _TRAFFIC.isEnabledFor(logging.DEBUG)
        and node.available
        and client.get_node(node.node_id) is node
        and identifier == get_node_device_identifier(client.server_info, node.node_id)
    )


def _has_unifi(fabrics):
    return any(
        fabric.vendor_id == _UBIQUITI
        or re.search(
            r"\b(?:unifi|ubiquiti)\b",
            f"{fabric.vendor_name or ''} {fabric.fabric_label or ''}",
            re.IGNORECASE,
        )
        for fabric in fabrics
    )


async def _supported(hub):
    """Require a recognizable inventory before opening any windows."""
    async with asyncio.timeout(15):
        result = await hub.api.request(ApiRequestV2(method="get", path=_NODES))
    nodes = result.get("data")
    return isinstance(nodes, list) and all(
        isinstance(row, dict) and isinstance(row.get("status"), str) for row in nodes
    )


async def _submit(hub, code):
    async with asyncio.timeout(30):
        result = await hub.api.request(
            ApiRequestV2(method="post", path=_NODES, data={"setup_code": code})
        )
    rows = result.get("data")
    return (
        isinstance(rows, list)
        and len(rows) == 1
        and isinstance(rows[0], dict)
        and isinstance(rows[0].get("status"), str)
        and rows[0]["status"] in _ACCEPTED
    )


async def _share(sync, binding, node, identifier, ledger):
    _, client, _, _ = binding
    try:
        async with asyncio.timeout(30):
            fabrics = await client.get_matter_fabrics(node.node_id)
            if not fabrics or _has_unifi(fabrics):
                return True
            if not _eligible(sync, binding, node, identifier):
                return True
            window = await client.open_commissioning_window(node_id=node.node_id)
    except _MATTER_ERRORS:
        _LOGGER.warning("Matter node %s is unavailable for sharing", node.node_id)
        return True

    code = window.setup_manual_code
    if not isinstance(code, str) or not re.fullmatch(r"[0-9]{11}(?:[0-9]{10})?", code):
        _LOGGER.warning("Matter returned an invalid sharing code")
        return True

    return await _dispatch(sync, binding, node, identifier, ledger, code=code)


async def _dispatch(sync, binding, node, identifier, ledger, *, code):
    _, _, site, hub = binding
    if not _eligible(sync, binding, node, identifier):
        return False
    # A timeout can mean the console queued the request. Record the attempt
    # before dispatch so a restart never replays an ambiguous write.
    ledger.setdefault(site, []).append(identifier[1])
    await sync.store.async_save(ledger)
    if await sync.store.async_load() != ledger:
        _LOGGER.warning("Could not save UniFi Matter sync state")
        return False
    if not _eligible(sync, binding, node, identifier):
        ledger[site].remove(identifier[1])
        await sync.store.async_save(ledger)
        return False
    if not await _submit(hub, code):
        _LOGGER.warning("Check the commissioning result in UniFi Network")
        return False
    _LOGGER.info("UniFi accepted the pairing request for Matter node %s", node.node_id)
    return True


async def reconcile(sync, binding):
    """Consider only registered root nodes, once per site and Matter fabric."""
    _, client, site, hub = binding
    if not hub.available or not hub.is_admin or not client.server_info:
        return
    # aiounifi's debug payload redaction does not cover setup_code.
    if _TRAFFIC.isEnabledFor(logging.DEBUG):
        _LOGGER.warning("UniFi Matter sync paused while UniFi traffic logging is on")
        return
    ledger = await sync.store.async_load() or {}
    seen = set(ledger.get(site, []))
    checked = False
    for node in client.get_nodes():
        if sync.binding is not binding or not client.server_info:
            return
        identifier = get_node_device_identifier(client.server_info, node.node_id)
        if identifier[1] in seen:
            continue
        try:
            if not _eligible(sync, binding, node, identifier):
                continue
            if not checked:
                if not await _supported(hub):
                    _LOGGER.warning("Unsupported UniFi Matter inventory")
                    return
                checked = True
                if not _eligible(sync, binding, node, identifier):
                    continue
            if not await _share(sync, binding, node, identifier, ledger):
                return
        except AiounifiException, TimeoutError:
            # Never log client exceptions: a console can echo its pairing code.
            _LOGGER.warning("UniFi Matter sync interrupted. Check controller access")
            return
        except _MATTER_ERRORS:
            _LOGGER.warning("Matter node %s is unavailable for sharing", node.node_id)
