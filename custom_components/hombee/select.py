"""Select entities for writable enumerated Hombee Air registers."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .brightness import ACTIVITIES, DEFAULT_PROFILE
from .catalog_translations import OPTION_STATE_KEYS
from .const import DOMAIN, LIGHTING_UPDATED
from .coordinator import HombeeAirConfigEntry, HombeeAirRuntime
from .entity import HombeeAirRegisterEntity, device_info, is_writable
from .intelligence.defrost import COIL, TYPE_OPTIONS
from .intelligence.installation import FAN_TOPOLOGIES, FLUIDS
from .intelligence.options import BMS_MODES, bms_policy
from .intelligence.pc import CHANNELS
from .managed_lighting import ManagedLightingManager
from .registers import REGISTERS, HombeeAirRegister


@dataclass(frozen=True, slots=True)
class _HaiSelectSpec:
    option_key: str
    options: tuple[str, ...]
    default: str
    icon: str


_HAI_OPTION_SELECTS: tuple[_HaiSelectSpec, ...] = (
    _HaiSelectSpec(
        "bms_coil_mode", tuple(BMS_MODES), "auto", "mdi:sun-snowflake-variant"
    ),
    _HaiSelectSpec("fan_topology", FAN_TOPOLOGIES, "wet_exhaust", "mdi:fan"),
    _HaiSelectSpec(
        "glycol_type", ("unconfigured", *FLUIDS), "unconfigured", "mdi:water"
    ),
    _HaiSelectSpec("pump_channel", CHANNELS, "coil", "mdi:heat-pump"),
    _HaiSelectSpec("min_gear", ("auto", "1", "2", "3"), "auto", "mdi:fan-speed-1"),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HombeeAirConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Sets up selects for writable registers with enumerations."""
    runtime = entry.runtime_data
    if isinstance(runtime, ManagedLightingManager):
        known: set[str] = set()

        @callback
        def add_rooms() -> None:
            rooms = (
                {DEFAULT_PROFILE}
                | {
                    runtime.room_key(mapping)
                    for mapping in runtime.mappings.values()
                    if not runtime.room_key(mapping).startswith("light:")
                }
                | set(runtime.profiles)
            )
            for key in rooms - known:
                known.add(key)
                async_add_entities([HombeeLightingActivity(runtime, key)])

        entry.async_on_unload(
            async_dispatcher_connect(hass, LIGHTING_UPDATED, add_rooms)
        )
        add_rooms()
        return
    async_add_entities(AirHeaterType(runtime, entry.title, key) for key in TYPE_OPTIONS)
    async_add_entities(
        AirOptionSelect(runtime, entry.title, spec) for spec in _HAI_OPTION_SELECTS
    )
    async_add_entities(
        HombeeAirSelect(runtime, register, entry.title)
        for register in REGISTERS
        if is_writable(register) and not register.is_binary and register.options
    )


class AirHeaterType(SelectEntity):
    """Classify a heat source without changing PLC hardware settings."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, runtime, title, key):
        self.control = runtime.intelligence
        self.key = key
        self._attr_icon = "mdi:heat-pump" if key == COIL else "mdi:radiator"
        self._attr_device_info = device_info(runtime.slug, title)
        self._attr_translation_key = key
        self._attr_unique_id = f"{DOMAIN}_{runtime.slug}_{key}"
        self._attr_options = list(TYPE_OPTIONS[key])

    async def async_added_to_hass(self):
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.control.signal, self.async_write_ha_state
            )
        )

    @property
    def current_option(self):
        return self.control.heater_types.get(self.key, "unconfigured")

    async def async_select_option(self, option):
        await self.control.async_set_heater_type(self.key, option)


class AirOptionSelect(SelectEntity):
    """Enumerated HAI configuration option editable whether HAI is on or off."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, runtime, title: str, spec: _HaiSelectSpec) -> None:
        self.control = runtime.intelligence
        self._option_key = spec.option_key
        self._default = spec.default
        self._attr_options = list(spec.options)
        self._attr_icon = spec.icon
        self._attr_device_info = device_info(runtime.slug, title)
        self._attr_translation_key = f"intelligence_{spec.option_key}"
        self._attr_unique_id = f"{DOMAIN}_{runtime.slug}_intelligence_{spec.option_key}"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.control.signal, self.async_write_ha_state
            )
        )

    @property
    def current_option(self) -> str:
        if self._option_key == "pump_channel":
            return self.control.bms.channel
        opts = self.control.entry.options
        if self._option_key == "bms_coil_mode":
            return bms_policy(opts)
        value = opts.get(self._option_key)
        if value is None:
            return self._default
        text = str(value)
        return text if text in self._attr_options else self._default

    async def async_select_option(self, option: str) -> None:
        if option not in self._attr_options:
            raise HomeAssistantError(f"Unknown option for {self._option_key}: {option}")
        if self._option_key == "pump_channel":
            await self.control.async_set_pump_channel(option)
            return
        if self._option_key == "glycol_type" and option == "unconfigured":
            value = None
        elif self._option_key == "min_gear":
            value = None if option == "auto" else int(option)
        else:
            value = option
        await self.control.async_set_option(self._option_key, value)


class HombeeAirSelect(HombeeAirRegisterEntity, SelectEntity):
    """Writable enumerated value of one register."""

    def __init__(
        self,
        runtime: HombeeAirRuntime,
        register: HombeeAirRegister,
        title: str,
    ) -> None:
        super().__init__(runtime, register, title)
        self._attr_options = [OPTION_STATE_KEYS[label] for _, label in register.options]

    @property
    def current_option(self) -> str | None:
        raw = self.raw_value
        if not isinstance(raw, int):
            return None
        return next(
            (
                OPTION_STATE_KEYS[label]
                for value, label in self._register.options
                if value == raw
            ),
            None,
        )

    async def async_select_option(self, option: str) -> None:
        raw = _raw_value_for_option(self._register, option)
        if raw is None:
            raise HomeAssistantError(
                f"Unknown option for {self._register.key}: {option}"
            )
        await self.async_write_raw(raw)


class HombeeLightingActivity(SelectEntity):
    """Choose room activities from the dashboard or ordinary select actions."""

    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_icon = "mdi:lightbulb-auto"
    _attr_device_info = DeviceInfo(identifiers={(DOMAIN, "circadian_lighting")})
    _attr_translation_key = "lighting_activity"

    def __init__(self, manager: ManagedLightingManager, key: str) -> None:
        self.manager = manager
        self._attr_options = list(ACTIVITIES)
        if key != DEFAULT_PROFILE:
            self._attr_options.insert(0, "inherit")
        self.key = key
        self._attr_unique_id = f"hombee_lighting_activity_{key}"
        area = ar.async_get(manager.hass).async_get_area(key)
        self._attr_translation_placeholders = {"room": area.name if area else "Hombee"}

    @property
    def current_option(self) -> str:
        return self.manager.activities.get(
            self.key, "auto" if self.key == DEFAULT_PROFILE else "inherit"
        )

    async def async_added_to_hass(self) -> None:
        registry = er.async_get(self.hass)
        if (
            self.key != DEFAULT_PROFILE
            and ar.async_get(self.hass).async_get_area(self.key) is not None
            and (entry := registry.async_get(self.entity_id)) is not None
            and entry.area_id is None
        ):
            registry.async_update_entity(self.entity_id, area_id=self.key)
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, LIGHTING_UPDATED, self.async_write_ha_state
            )
        )

    async def async_select_option(self, option: str) -> None:
        await self.manager.async_set_activity(self.key, option)


def _raw_value_for_option(register: HombeeAirRegister, option: str) -> int | None:
    return next(
        (
            value
            for value, label in register.options
            if OPTION_STATE_KEYS[label] == option
        ),
        None,
    )
