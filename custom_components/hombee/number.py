"""Number entities for writable numeric Hombee Air registers and HAI options."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import HombeeAirConfigEntry, HombeeAirRuntime
from .entity import HombeeAirRegisterEntity, device_info, is_writable
from .intelligence.options import CHANGEOVER_SECONDS, RETIRED_OPTIONS
from .intelligence.ratings import FIELDS
from .registers import REGISTERS, HombeeAirRegister


@dataclass(frozen=True, slots=True)
class _HaiNumberSpec:
    option_key: str
    min_value: float
    max_value: float
    step: float
    unit: str
    icon: str
    default: float | None = None
    integer: bool = False


_HAI_OPTION_NUMBERS: tuple[_HaiNumberSpec, ...] = (
    _HaiNumberSpec("comfort_band", 0.1, 2.0, 0.1, "°C", "mdi:thermometer-lines", 0.5),
    _HaiNumberSpec("co2_target", 400, 2000, 50, "ppm", "mdi:molecule-co2", 900, True),
    _HaiNumberSpec(
        "nominal_air_flow_m3h", 1, 100000, 10, "m³/h", "mdi:weather-windy", None
    ),
    _HaiNumberSpec(
        "maximum_air_flow_m3h", 1, 100000, 10, "m³/h", "mdi:fan-chevron-up", None
    ),
    _HaiNumberSpec(
        "minimum_fresh_air_m3h", 1, 100000, 5, "m³/h", "mdi:weather-windy", 30
    ),
    *(_HaiNumberSpec(key, *field) for key, field in FIELDS.items()),
    _HaiNumberSpec(
        "bms_changeover_s",
        30,
        3600,
        10,
        "s",
        "mdi:swap-vertical",
        CHANGEOVER_SECONDS,
        True,
    ),
    _HaiNumberSpec(
        "bms_cooling_min_outdoor_c",
        -25,
        35,
        0.5,
        "°C",
        "mdi:snowflake-thermometer",
        5.0,
    ),
    *(
        _HaiNumberSpec(f"heater_{n}_kw", 0, 100, 0.5, "kW", "mdi:radiator", 0.0)
        for n in range(1, 5)
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HombeeAirConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Sets up numbers for HAI options and writable registers without enumerations."""
    runtime = entry.runtime_data
    registry = er.async_get(hass)
    for key in RETIRED_OPTIONS:
        old = registry.async_get_entity_id(
            "number", DOMAIN, f"{DOMAIN}_{runtime.slug}_intelligence_{key}"
        )
        if old:
            registry.async_remove(old)
    async_add_entities(
        AirOptionNumber(runtime, entry.title, spec) for spec in _HAI_OPTION_NUMBERS
    )
    async_add_entities(
        HombeeAirNumber(runtime, register, entry.title)
        for register in REGISTERS
        if is_writable(register) and not register.is_binary and not register.options
    )


class AirOptionNumber(NumberEntity):
    """Numeric HAI configuration option editable whether HAI is on or off."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        runtime: HombeeAirRuntime,
        title: str,
        spec: _HaiNumberSpec,
    ) -> None:
        self.control = runtime.intelligence
        self._spec = spec
        self._attr_icon = spec.icon
        self._attr_native_min_value = spec.min_value
        self._attr_native_max_value = spec.max_value
        self._attr_native_step = spec.step
        self._attr_native_unit_of_measurement = spec.unit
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
    def native_value(self) -> float | None:
        value = self.control.entry.options.get(self._spec.option_key)
        if value is None:
            return self._spec.default
        return float(value)

    async def async_set_native_value(self, value: float) -> None:
        coerced: int | float = round(value) if self._spec.integer else float(value)
        await self.control.async_set_option(self._spec.option_key, coerced)


class HombeeAirNumber(HombeeAirRegisterEntity, NumberEntity):
    """Writable scaled value of one register."""

    def __init__(
        self,
        runtime: HombeeAirRuntime,
        register: HombeeAirRegister,
        title: str,
    ) -> None:
        super().__init__(runtime, register, title)
        self._attr_native_unit_of_measurement = register.unit
        self._attr_native_step = register.scale if register.scale != 1 else 1
        if register.min_value is not None:
            self._attr_native_min_value = register.min_value
        if register.max_value is not None:
            self._attr_native_max_value = register.max_value

    @property
    def native_value(self) -> float | None:
        raw = self.raw_value
        if not isinstance(raw, int):
            return None
        return self._register.decode_numeric(raw)

    async def async_set_native_value(self, value: float) -> None:
        await self.async_write_raw(self._register.encode_numeric(value))
