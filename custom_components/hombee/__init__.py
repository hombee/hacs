"""Hombee Home Assistant integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from voluptuous import Coerce, Required, Schema

from . import autopilot, television
from .air_panel import async_remove_panel
from .assist import ASSIST_ENTRY_KIND, HombeeAssistClient, async_setup_assist_pipeline
from .assist_api import async_register_assist_api
from .autopilot import linked
from .const import (
    CONF_ENTRY_KIND,
    CONF_INSTALLATION_ID,
    DEFAULT_PORT,
    DOMAIN,
    ENTRY_KIND_AIR,
    ENTRY_KIND_AUTOPILOT,
    ENTRY_KIND_BASE,
    ENTRY_KIND_ENERGY_GROUP,
    ENTRY_KIND_MANAGED_LIGHTING,
    installation_slug,
)
from .controller_time import (
    async_start_controller_time_sync,
    async_stop_controller_time_sync,
)
from .coordinator import (
    HombeeAirConfigEntry,
    HombeeAirRuntime,
    create_runtime,
)
from .doorbell_api import async_setup_doorbells
from .energy.api import async_setup_energy
from .energy.group_api import register_groups
from .entity import device_info, is_writable
from .intelligence import api as air_api
from .intelligence import telemetry
from .intelligence.controller import AirIntelligence, async_remove_state
from .intelligence.maintenance import AirMaintenance, async_remove_maintenance
from .invitation_api import async_setup_invitations
from .lighting_api import async_register_lighting_api
from .log_api import register_logs
from .managed_lighting import ManagedLightingManager
from .modbus_client import HombeeAirModbusClient, HombeeAirModbusError
from .protect import async_setup_protect
from .registers import KIND_COIL, KIND_HOLDING_REGISTER, REGISTERS_BY_KEY
from .repairs import async_start_alarm_issues, async_stop_alarm_issues
from .shelly_api import async_setup_shelly_api
from .thread_api import register_thread_topology
from .unifi_matter import async_setup_unifi_matter
from .voice_exposure import async_setup_voice_exposure
from .widget_api import async_setup_widgets

AIR_PLATFORMS = [
    Platform.BUTTON,
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]
MANAGED_LIGHTING_PLATFORMS = [Platform.LIGHT, Platform.SWITCH, Platform.SELECT]
ASSIST_PLATFORMS = [Platform.CONVERSATION, Platform.STT, Platform.TTS]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_WRITE_REGISTER = "write_register"
SERVICE_WRITE_COIL = "write_coil"

_WRITE_REGISTER_SCHEMA = Schema(
    {
        Required(CONF_INSTALLATION_ID): cv.string,
        Required("key"): cv.string,
        Required("value"): Coerce(int),
    }
)
_WRITE_COIL_SCHEMA = Schema(
    {
        Required(CONF_INSTALLATION_ID): cv.string,
        Required("key"): cv.string,
        Required("state"): cv.boolean,
    }
)


async def async_setup(hass: HomeAssistant, config) -> bool:
    """Register installation-level APIs independently of feature entries."""
    async_setup_voice_exposure(hass)
    async_register_assist_api(hass)
    await async_setup_invitations(hass)
    await async_setup_doorbells(hass)
    await async_setup_widgets(hass, hass.data[DOMAIN]["doorbells"])
    async_setup_protect(hass)
    async_setup_unifi_matter(hass, config)
    television.register(hass)
    await async_setup_energy(hass)
    register_groups(hass)
    await linked.async_setup(hass)
    await telemetry.async_setup(hass)
    register_logs(hass)
    register_thread_topology(hass)
    air_api.register(hass)
    await async_setup_shelly_api(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Sets up a Hombee feature from a config entry."""
    entry_kind = entry.data.get(CONF_ENTRY_KIND, ENTRY_KIND_AIR)
    if entry_kind == ENTRY_KIND_ENERGY_GROUP:
        await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR])
        return True
    if entry_kind == ENTRY_KIND_BASE:
        # Installation-level APIs are registered once by async_setup.
        return True
    if entry_kind == ENTRY_KIND_AUTOPILOT:
        return await autopilot.async_setup_entry(hass, entry)
    if entry_kind == ASSIST_ENTRY_KIND:
        entry.runtime_data = HombeeAssistClient(hass, entry)
        await hass.config_entries.async_forward_entry_setups(entry, ASSIST_PLATFORMS)
        await async_setup_assist_pipeline(hass, entry)
        entry.runtime_data.notices.async_start()
        return True
    if entry_kind == ENTRY_KIND_MANAGED_LIGHTING:
        async_register_lighting_api(hass)
        manager = ManagedLightingManager(hass, entry)
        await manager.async_load()
        entry.runtime_data = manager
        try:
            await hass.config_entries.async_forward_entry_setups(
                entry, MANAGED_LIGHTING_PLATFORMS
            )
        except Exception:
            await manager.async_unload()
            raise
        return True
    if entry_kind != ENTRY_KIND_AIR:
        raise ServiceValidationError(f"Unknown Hombee entry kind: {entry_kind}")
    return await _async_setup_air_entry(hass, entry)


async def _async_setup_air_entry(
    hass: HomeAssistant, entry: HombeeAirConfigEntry
) -> bool:
    """Sets up one Hombee Air unit from a config entry."""
    slug = installation_slug(entry.data[CONF_INSTALLATION_ID])
    client = HombeeAirModbusClient(
        entry.data[CONF_HOST], entry.data.get(CONF_PORT, DEFAULT_PORT)
    )
    runtime = create_runtime(hass, entry, slug, client)
    try:
        # The first paced read connects. Let HA retry setup on network errors.
        await runtime.fast.async_config_entry_first_refresh()
        await runtime.slow.async_config_entry_first_refresh()
        if runtime.panel is not None:
            await runtime.panel.async_start()
    except BaseException:
        await client.async_close()
        raise
    entry.runtime_data = runtime
    async_start_controller_time_sync(hass, runtime)
    async_start_alarm_issues(hass, runtime, entry.title)

    device_registry = dr.async_get(hass)
    device_registry.async_get_or_create_from_info(
        config_entry_id=entry.entry_id, device_info=device_info(slug, entry.title)
    )

    runtime.intelligence = AirIntelligence(hass, entry, runtime)
    runtime.maintenance = AirMaintenance(hass, entry, runtime)
    try:
        await runtime.intelligence.async_start()
        await runtime.maintenance.async_start()
        await hass.config_entries.async_forward_entry_setups(entry, AIR_PLATFORMS)
    except BaseException:
        await _close_air(hass, runtime)
        raise
    _async_register_services(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unloads one Hombee config entry."""
    if entry.data.get(CONF_ENTRY_KIND) == ENTRY_KIND_ENERGY_GROUP:
        return await hass.config_entries.async_unload_platforms(
            entry, [Platform.SENSOR]
        )
    if entry.data.get(CONF_ENTRY_KIND) == ENTRY_KIND_BASE:
        return True
    if entry.data.get(CONF_ENTRY_KIND) == ENTRY_KIND_AUTOPILOT:
        return await autopilot.async_unload_entry(hass, entry)
    if entry.data.get(CONF_ENTRY_KIND) == ASSIST_ENTRY_KIND:
        unloaded = await hass.config_entries.async_unload_platforms(
            entry, ASSIST_PLATFORMS
        )
        if unloaded:
            for voice in list(entry.runtime_data.active_voice):
                await voice.close()
            for chat in entry.runtime_data.voice_chats.values():
                if chat.resumed:
                    await entry.runtime_data.end_voice_chat(chat.key)
        return unloaded
    runtime = entry.runtime_data
    if isinstance(runtime, ManagedLightingManager):
        unloaded = await hass.config_entries.async_unload_platforms(
            entry, MANAGED_LIGHTING_PLATFORMS
        )
        if unloaded:
            await runtime.async_unload()
        return unloaded

    unloaded = await hass.config_entries.async_unload_platforms(entry, AIR_PLATFORMS)
    if unloaded:
        await _close_air(hass, runtime)
    return unloaded


async def _close_air(hass, runtime):
    async_stop_alarm_issues(hass, runtime)
    await async_stop_controller_time_sync(runtime)
    try:
        await runtime.intelligence.async_close()
    finally:
        try:
            if runtime.maintenance is not None:
                await runtime.maintenance.async_close()
        finally:
            await runtime.client.async_close()


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Restore original physical lights when managed lighting is removed."""
    if entry.data.get(CONF_ENTRY_KIND) == ENTRY_KIND_MANAGED_LIGHTING:
        manager = ManagedLightingManager(hass, entry)
        await manager.async_load()
        await manager.async_remove()
    elif entry.data.get(CONF_ENTRY_KIND, ENTRY_KIND_AIR) == ENTRY_KIND_AIR:
        await telemetry.async_remove_telemetry(hass, entry)
        await async_remove_state(hass, entry)
        await async_remove_panel(hass, entry)
        await async_remove_maintenance(hass, entry)


def _async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_WRITE_REGISTER):
        return

    async def write_register(call: ServiceCall) -> None:
        runtime = _runtime_for_call(hass, call)
        register = _register_for_call(call, KIND_HOLDING_REGISTER)
        try:
            await runtime.async_write(register, call.data["value"])
        except HombeeAirModbusError as error:
            raise HomeAssistantError(str(error)) from error

    async def write_coil(call: ServiceCall) -> None:
        runtime = _runtime_for_call(hass, call)
        register = _register_for_call(call, KIND_COIL)
        try:
            await runtime.async_write(register, int(call.data["state"]))
        except HombeeAirModbusError as error:
            raise HomeAssistantError(str(error)) from error

    hass.services.async_register(
        DOMAIN,
        SERVICE_WRITE_REGISTER,
        write_register,
        schema=_WRITE_REGISTER_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_WRITE_COIL, write_coil, schema=_WRITE_COIL_SCHEMA
    )


def _runtime_for_call(hass: HomeAssistant, call: ServiceCall) -> HombeeAirRuntime:
    slug = installation_slug(call.data[CONF_INSTALLATION_ID])
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.unique_id == slug and isinstance(entry.runtime_data, HombeeAirRuntime):
            return entry.runtime_data
    raise ServiceValidationError(f"No Hombee Air unit with installation id {slug}")


def _register_for_call(call: ServiceCall, kind: str):
    key = call.data["key"]
    register = REGISTERS_BY_KEY.get(key)
    if register is None:
        raise ServiceValidationError(f"Unknown Hombee Air point: {key}")
    if register.kind != kind:
        raise ServiceValidationError(f"Point {key} is a {register.kind}, not a {kind}")
    if not is_writable(register):
        raise ServiceValidationError(f"Point {key} is read-only")
    return register
