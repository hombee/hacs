"""Switch entities for writable boolean Hombee Air registers."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, LIGHTING_UPDATED
from .coordinator import HombeeAirConfigEntry
from .entity import HombeeAirRegisterEntity, device_info, is_writable
from .intelligence.components import HEATERS
from .managed_lighting import ManagedLightingManager
from .registers import REGISTERS

_HAI_OPTION_SWITCHES: tuple[tuple[str, str], ...] = (
    ("filter_test_enabled", "mdi:air-filter"),
    ("use_wet_flow", "mdi:weather-windy"),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HombeeAirConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Sets up switches for writable boolean registers."""
    runtime = entry.runtime_data
    if isinstance(runtime, ManagedLightingManager):
        async_add_entities(
            [HombeeCircadianSwitch(runtime), HombeeBrightnessSwitch(runtime)]
        )
        return
    registry = er.async_get(hass)
    retired = registry.async_get_entity_id(
        "switch", DOMAIN, f"{DOMAIN}_{runtime.slug}_intelligence_panel_diagnostics"
    )
    if retired and registry.async_get(retired).config_entry_id == entry.entry_id:
        registry.async_remove(retired)
    async_add_entities(
        [
            AirIntelligenceSwitch(runtime, entry.title),
            *(AirHeaterPermission(runtime, entry.title, n) for n in HEATERS.values()),
            *(
                AirOptionSwitch(runtime, entry.title, key, icon)
                for key, icon in _HAI_OPTION_SWITCHES
            ),
        ]
    )
    async_add_entities(
        HombeeAirSwitch(runtime, register, entry.title)
        for register in REGISTERS
        if is_writable(register) and register.is_binary
    )


class AirIntelligenceSwitch(SwitchEntity):
    """Local supervision and its associated Air reporting consent."""

    _attr_has_entity_name = True
    _attr_translation_key = "intelligence"
    _attr_should_poll = False
    _attr_icon = "mdi:brain"

    def __init__(self, runtime, title):
        self.control = runtime.intelligence
        self._attr_device_info = device_info(runtime.slug, title)
        self._attr_unique_id = f"{DOMAIN}_{runtime.slug}_intelligence"

    @property
    def suggested_object_id(self) -> str:
        return "intelligence"

    async def async_added_to_hass(self):
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.control.signal, self.async_write_ha_state
            )
        )

    @property
    def is_on(self):
        return self.control.enabled

    @property
    def extra_state_attributes(self):
        return self.control.attributes

    async def async_turn_on(self, **kwargs):
        await self.control.async_set_enabled(
            True, user_id=self._context.user_id if self._context else None
        )

    async def async_turn_off(self, **kwargs):
        await self.control.async_set_enabled(False)


class AirHeaterPermission(SwitchEntity):
    """Allow Intelligence to use one classified heater under its local policy."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_icon = "mdi:radiator"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, runtime, title, channel):
        self.control = runtime.intelligence
        self.channel = channel
        self._attr_device_info = device_info(runtime.slug, title)
        self._attr_translation_key = f"intelligence_heater_{channel}"
        self._attr_unique_id = f"{DOMAIN}_{runtime.slug}_{self._attr_translation_key}"

    async def async_added_to_hass(self):
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.control.signal, self.async_write_ha_state
            )
        )

    @property
    def is_on(self):
        return self.channel in self.control.heaters

    async def async_turn_on(self, **kwargs):
        await self.control.async_set_heater_permission(self.channel, True)

    async def async_turn_off(self, **kwargs):
        await self.control.async_set_heater_permission(self.channel, False)


class AirOptionSwitch(SwitchEntity):
    """Boolean HAI configuration option editable whether HAI is on or off."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, runtime, title: str, option_key: str, icon: str) -> None:
        self.control = runtime.intelligence
        self._option_key = option_key
        self._attr_icon = icon
        self._attr_device_info = device_info(runtime.slug, title)
        self._attr_translation_key = f"intelligence_{option_key}"
        self._attr_unique_id = f"{DOMAIN}_{runtime.slug}_intelligence_{option_key}"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.control.signal, self.async_write_ha_state
            )
        )

    @property
    def is_on(self) -> bool:
        return bool(self.control.entry.options.get(self._option_key, False))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.control.async_set_option(self._option_key, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.control.async_set_option(self._option_key, False)


class HombeeAirSwitch(HombeeAirRegisterEntity, SwitchEntity):
    """Writable boolean value of one register."""

    @property
    def is_on(self) -> bool | None:
        raw = self.raw_value
        return None if raw is None else bool(raw)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.async_write_raw(1)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.async_write_raw(0)


class HombeeCircadianSwitch(SwitchEntity):
    """Global circadian policy exposed through the standard HA service API."""

    _attr_unique_id = "hombee_circadian_lighting"
    _attr_translation_key = "circadian_lighting"
    _attr_name = "Circadian lighting"
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_icon = "mdi:theme-light-dark"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_info = DeviceInfo(
        identifiers={(DOMAIN, "circadian_lighting")},
        name="Hombee",
        manufacturer="Hombee",
        model="Circadian lighting",
    )

    def __init__(self, manager: ManagedLightingManager) -> None:
        self.manager = manager

    @property
    def is_on(self) -> bool:
        return self.manager.enabled

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, LIGHTING_UPDATED, self.async_write_ha_state
            )
        )

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.manager.async_set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.manager.async_set_enabled(False)


class HombeeBrightnessSwitch(HombeeCircadianSwitch):
    """Global brightness policy, independent of the circadian color switch."""

    _attr_unique_id = "hombee_adaptive_brightness"
    _attr_translation_key = "adaptive_brightness"
    _attr_name = "Adaptive brightness"
    _attr_icon = "mdi:brightness-6"

    @property
    def is_on(self) -> bool:
        return self.manager.brightness_enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.manager.async_set_brightness_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.manager.async_set_brightness_enabled(False)
