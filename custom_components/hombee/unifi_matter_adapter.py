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

from .unifi_matter import PAIRED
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
            if node.node_id not in unavailable:
                unavailable.add(node.node_id)
                sync.schedule()
        elif event == EventType.NODE_ADDED or node.node_id in unavailable:
            unavailable.discard(node.node_id)
            sync.schedule()

    @callback
    def removed(event, node_id):
        unavailable.discard(node_id)
        sync.schedule()

    @callback
    def registered(event):
        if event.data["action"] != "create" and "disabled_by" not in event.data.get(
            "changes", {}
        ):
            return
        device = dr.async_get(sync.hass).async_get(event.data["device_id"])
        if device and entry_id in device.config_entries:
            sync.schedule()

    return (
        client.subscribe_events(callback=updated, event_filter=EventType.NODE_ADDED),
        client.subscribe_events(callback=updated, event_filter=EventType.NODE_UPDATED),
        client.subscribe_events(callback=removed, event_filter=EventType.NODE_REMOVED),
        sync.hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, registered),
        async_dispatcher_connect(sync.hass, hub.signal_reachable, sync.schedule),
    )


def _enabled(hass, entry_id, identifier):
    device = dr.async_get(hass).async_get_device_by_identifier(identifier, entry_id)
    return device is not None and not device.disabled_by


def _eligible(sync, binding, node, identifier):
    entry_id, client, _, hub = binding
    if sync.binding is not binding or binding != sync.current() or not hub.available:
        return False
    return (
        _enabled(sync.hass, entry_id, identifier)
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
                sync.clear_node_retry(node_id)
            elif previous:
                # The v3.9.0 store mixes accepted and ambiguous submissions.
                # A missing fabric alone never authorizes replaying either.
                if sync.outcomes.get(node_id) in ("waiting", "offline", "unavailable"):
                    sync.outcomes[node_id] = "previous_unconfirmed"
                sync.retry_node(node_id)
            elif not fabrics:
                sync.outcomes[node_id] = "no_fabric"
                sync.retry_node(node_id)
            else:
                stage = "open_window"
                window = await client.open_commissioning_window(node_id=node_id)
                return window.setup_manual_code
    except _MATTER_ERRORS as error:
        if sync.binding is binding:
            sync.outcomes[node_id] = "unavailable"
            sync.problem(stage, type(error).__name__, node_id)
            sync.retry_node(node_id)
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
    if node_id is not None and (
        result.status == "uncertain" or (result.retry and not result.stop)
    ):
        sync.retry_node(node_id)
    elif result.retry:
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
            sync.clear_node_retry(node.node_id)
            sync.outcomes[node.node_id] = "invalid_code"
            sync.problem("open_window", "invalid_manual_code", node.node_id)
            return True
        result = await _dispatch(sync, binding, node, identifier, ledger, code=code)
    except _MATTER_ERRORS as error:
        if sync.binding is binding:
            sync.outcomes[node.node_id] = "unavailable"
            sync.problem("lookup", type(error).__name__, node.node_id)
            sync.retry_node(node.node_id)
        return True
    if result and sync.binding is binding:
        sync.clear_node_retry(node.node_id)
        stage = "store" if result.status == "storage_error" else "submit"
        _record(sync, stage, result, node.node_id)
        return not result.stop
    return True


def _candidates(sync, binding, *, full_scan):
    entry_id, client, _, _ = binding
    live = set()
    for node in client.get_nodes():
        node_id = node.node_id
        identifier = get_node_device_identifier(client.server_info, node_id)
        if not _enabled(sync.hass, entry_id, identifier):
            continue
        live.add(node_id)
        if not node.available:
            sync.outcomes[node_id] = "offline"
            sync.clear_node_retry(node_id)
        elif (
            node_id not in sync.node_timers and sync.outcomes.get(node_id) not in PAIRED
        ):
            # A node timer must not replay an unrelated rejection. Finish
            # untouched work if an ambiguous response interrupted the pass.
            state = sync.outcomes.setdefault(node_id, "waiting")
            if full_scan or node_id in sync.node_attempts or state == "waiting":
                yield node, identifier
    for stale in sync.outcomes.keys() - live:
        del sync.outcomes[stale]
        sync.clear_node_retry(stale)


def _ready(sync, hub):
    if not hub.available:
        return False
    if not hub.is_admin:
        sync.problem("preflight", "admin_required")
        return False
    if traffic_logging():
        sync.problem("preflight", "traffic_logging")
        return False
    return True


async def reconcile(sync, binding, *, full_scan):
    """Check controller support before opening any new windows."""
    _, client, site, hub = binding
    if not client.server_info:
        return False
    candidates = list(_candidates(sync, binding, full_scan=full_scan))
    sync.publish()
    if not _ready(sync, hub):
        return False
    ledger = await sync.store.async_load() or {}
    if sync.binding is not binding or not client.server_info:
        return False
    attempts = set(ledger.get(site, ()))
    ready = True
    if any(identifier[1] not in attempts for _, identifier in candidates):
        reply = await inventory(hub)
        if isinstance(reply, Result):
            if sync.binding is not binding:
                return False
            _record(sync, "inventory", reply)
            # Previously submitted nodes only need a Matter fabric read.
            ready = False
    for node, identifier in candidates:
        if not ready and identifier[1] not in attempts:
            continue
        if sync.binding is not binding or not await _process(
            sync, binding, node, identifier, ledger
        ):
            return False
        sync.publish()
    return ready and bool(candidates)
