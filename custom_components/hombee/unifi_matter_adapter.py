"""Commission HA Matter nodes through the loaded UniFi Network site."""

from __future__ import annotations

import asyncio
import logging
import re

from homeassistant.components.matter.helpers import get_node_device_identifier
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from matter_server.client.exceptions import MatterClientException
from matter_server.common.errors import MatterError
from matter_server.common.models import EventType

from .unifi_matter_api import Result, inventory, submit, traffic_logging

_LOGGER = logging.getLogger(__name__)
# Ubiquiti's CSA vendor ID also works when the vendor directory is offline.
_UBIQUITI = 0x15D3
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
        and not traffic_logging()
        and node.available
        and client.server_info is not None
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


async def _window(sync, binding, node, identifier, ledger):
    _, client, site, _ = binding
    node_id = node.node_id
    previous = identifier[1] in ledger.get(site, ())
    stage = "read_fabrics"
    try:
        async with asyncio.timeout(30):
            fabrics = await client.get_matter_fabrics(node_id)
            if not _eligible(sync, binding, node, identifier):
                return None
            if _has_unifi(fabrics):
                sync.outcomes[node_id] = "confirmed"
            elif previous:
                # The v3.9.0 store mixes accepted and ambiguous submissions.
                # A missing fabric alone never authorizes replaying either.
                if sync.outcomes.get(node_id) in (None, "offline", "unavailable"):
                    sync.outcomes[node_id] = "previous_unconfirmed"
            elif not fabrics:
                sync.outcomes[node_id] = "no_fabric"
            else:
                stage = "open_window"
                window = await client.open_commissioning_window(node_id=node_id)
                return window.setup_manual_code
    except _MATTER_ERRORS as error:
        if sync.binding is binding:
            sync.outcomes[node_id] = "unavailable"
            sync.problem(stage, type(error).__name__, node_id)
            sync.needs_retry = True
    return None


async def _dispatch(sync, binding, node, identifier, ledger, *, code):
    _, _, site, hub = binding
    if not _eligible(sync, binding, node, identifier):
        return None
    # Persist the intent before the write, including across cancellation.
    attempts = ledger.setdefault(site, [])
    attempts.append(identifier[1])
    await sync.store.async_save(ledger)
    if await sync.store.async_load() != ledger:
        return Result("storage_error", "attempt_not_saved", stop=True)
    if not _eligible(sync, binding, node, identifier):
        attempts.remove(identifier[1])
        await sync.store.async_save(ledger)
        return None
    result = await submit(hub, code)
    if result.status == "rejected":
        attempts.remove(identifier[1])
        await sync.store.async_save(ledger)
    return result


def _record(sync, stage, result, node_id=None):
    if node_id is not None:
        sync.outcomes[node_id] = result.status
    if result.reason and result.status != "already_submitted":
        sync.problem(stage, result.reason, node_id)
    else:
        _LOGGER.info("UniFi Matter node=%s status=%s", node_id, result.status)
    if result.retry:
        sync.needs_retry = True
        sync.blocked = result.stop and result.status == "rejected"


async def _process(sync, binding, node, identifier, ledger):
    try:
        if not _eligible(sync, binding, node, identifier):
            return True
        code = await _window(sync, binding, node, identifier, ledger)
        if code is None or sync.binding is not binding:
            return True
        if not isinstance(code, str) or not re.fullmatch(
            r"[0-9]{11}(?:[0-9]{10})?", code
        ):
            sync.outcomes[node.node_id] = "invalid_code"
            sync.problem("open_window", "invalid_manual_code", node.node_id)
            return True
        result = await _dispatch(sync, binding, node, identifier, ledger, code=code)
    except _MATTER_ERRORS as error:
        sync.problem("lookup", type(error).__name__, node.node_id)
        return True
    if result and sync.binding is binding:
        stage = "store" if result.status == "storage_error" else "submit"
        _record(sync, stage, result, node.node_id)
        return not result.stop
    return True


def _candidates(sync, binding):
    _, client, _, _ = binding
    nodes = client.get_nodes()
    live = {node.node_id for node in nodes}
    for stale in sync.outcomes.keys() - live:
        del sync.outcomes[stale]
    for node in nodes:
        if not node.available:
            sync.outcomes[node.node_id] = "offline"
            continue
        if sync.outcomes.get(node.node_id) in {"confirmed", "commissioned"}:
            continue
        identifier = get_node_device_identifier(client.server_info, node.node_id)
        if _eligible(sync, binding, node, identifier):
            yield node, identifier


async def reconcile(sync, binding):
    """Check controller support before opening any new windows."""
    _, client, site, hub = binding
    if not hub.available or not client.server_info:
        return
    if not hub.is_admin:
        sync.problem("preflight", "admin_required")
        return
    if traffic_logging():
        sync.problem("preflight", "traffic_logging")
        return
    ledger = await sync.store.async_load() or {}
    if sync.binding is not binding or not client.server_info:
        return
    candidates = list(_candidates(sync, binding))
    attempts = set(ledger.get(site, ()))
    if any(identifier[1] not in attempts for _, identifier in candidates):
        reply = await inventory(hub)
        if isinstance(reply, Result):
            if sync.binding is binding:
                _record(sync, "inventory", reply)
            return
    for node, identifier in candidates:
        if sync.binding is not binding or not await _process(
            sync, binding, node, identifier, ledger
        ):
            break
