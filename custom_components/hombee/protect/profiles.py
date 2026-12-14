"""Reconcile native Protect tiers without opening any media connections."""

import logging

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .cameras import CHANNEL_QUALITY, PROTECT, UnavailableError, protect_errors

_LOGGER = logging.getLogger(__name__)


async def _activate(data, public):
    tiers = public.hardware_stream_qualities()
    streams = data.get_rtsps_streams(public.id)
    if streams and set(tiers) <= set(streams.get_active_stream_qualities()):
        return streams
    # A missing bootstrap value can also mean the NVR was unreachable.
    current = await data.api.get_camera_rtsps_streams(public.id)
    if current is None:
        raise UnavailableError
    active = current.get_active_stream_qualities()
    missing = [tier for tier in tiers if tier not in active]
    # POST writes through a potentially partial set of URLs. Never drop
    # a working channel if the subsequent full read fails.
    try:
        if missing:
            await data.api.create_camera_rtsps_streams(public.id, missing)
            refreshed = await data.api.get_camera_rtsps_streams(public.id)
            if refreshed is not None:
                current = refreshed
    finally:
        public.rtsps_streams = current
    return current


async def _enable_camera(hass, entry, public, private):
    data = entry.runtime_data
    if public is None or (private is None and not data.api.is_public_only):
        return
    if private is None and public.state != "CONNECTED":
        return
    if private and (
        private.is_third_party_camera
        or not private.is_connected
        or private.is_privacy_on
    ):
        return
    try:
        with protect_errors():
            streams = await _activate(data, public)
    except UnavailableError:
        # A read-only API key may still expose usable tiers.
        streams = data.get_rtsps_streams(public.id)
        if not streams:
            raise
    if entry.state is not ConfigEntryState.LOADED or entry.runtime_data is not data:
        return
    registry = er.async_get(hass)
    active = streams.get_active_stream_qualities()
    discover = False
    for channel, quality in CHANNEL_QUALITY.items():
        if quality not in active:
            continue
        uid = f"{(private or public).mac}_{channel}"
        entity_id = registry.async_get_entity_id("camera", PROTECT, uid)
        if not entity_id:
            discover = True
            continue
        item = registry.async_get(entity_id)
        if (
            item.config_entry_id == entry.entry_id
            and item.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        ):
            registry.async_update_entity(entity_id, disabled_by=None)
    if discover:
        # Same discovery signal as a native RTSPS update. HA registers the
        # extra channels disabled, then the registry listener enables them.
        async_dispatcher_send(hass, data.channels_signal, public)
    if not set(public.hardware_stream_qualities()) <= set(active):
        raise UnavailableError


async def enable_profiles(hass):
    """One failed camera must not prevent provisioning its siblings."""
    for entry in hass.config_entries.async_entries(PROTECT):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        data = entry.runtime_data
        if not hasattr(data, "get_public_cameras") or data.disable_stream:
            continue
        for public, private in list(data.get_public_cameras()):
            try:
                with protect_errors():
                    await _enable_camera(hass, entry, public, private)
            except UnavailableError:
                _LOGGER.warning("Could not enable all Protect stream tiers, will retry")
