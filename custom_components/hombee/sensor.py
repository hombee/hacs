"""Sensor entities for every read-only numeric Hombee Air register."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .air_panel import FREE_INPUTS, PANEL_OUTPUTS, PANEL_SENSORS, PROBE_ENABLE
from .autopilot import sensor as autopilot_sensor
from .catalog_translations import OPTION_STATE_KEYS
from .const import CONF_ENTRY_KIND, ENTRY_KIND_AUTOPILOT, ENTRY_KIND_ENERGY_GROUP
from .coordinator import HombeeAirConfigEntry, HombeeAirRuntime
from .energy.group_sensor import ENERGY, POWER, GroupSensor
from .entity import AirPanelEntity, HombeeAirRegisterEntity, is_writable
from .registers import REGISTERS, HombeeAirRegister


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HombeeAirConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Sets up sensors for read-only numeric registers."""
    if entry.data.get(CONF_ENTRY_KIND) == ENTRY_KIND_ENERGY_GROUP:
        async_add_entities(GroupSensor(entry, kind) for kind in (POWER, ENERGY))
        return
    if entry.data.get(CONF_ENTRY_KIND) == ENTRY_KIND_AUTOPILOT:
        await autopilot_sensor.async_setup_entry(hass, entry, async_add_entities)
        return
    runtime = entry.runtime_data
    if runtime.panel is not None:
        async_add_entities(
            PanelSensor(runtime.panel, point, runtime.slug, entry.title)
            for point in PANEL_SENSORS
        )
    async_add_entities(
        HombeeAirSensor(runtime, register, entry.title)
        for register in REGISTERS
        if not is_writable(register) and not register.is_binary
    )


class HombeeAirSensor(HombeeAirRegisterEntity, SensorEntity):
    """Scaled or enumerated readout of one register."""

    def __init__(
        self,
        runtime: HombeeAirRuntime,
        register: HombeeAirRegister,
        title: str,
    ) -> None:
        super().__init__(runtime, register, title)
        if register.options:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = [
                OPTION_STATE_KEYS[label] for _, label in register.options
            ]
        else:
            self._attr_native_unit_of_measurement = register.unit
            self._attr_device_class = _device_class(register)
            self._attr_state_class = _state_class(register)
            self._attr_suggested_display_precision = register.precision

    @property
    def available(self) -> bool:
        panel = self._runtime.panel
        flag = PROBE_ENABLE.get(self._register.key)
        if panel is not None and flag and panel.data.get(flag) == 0:
            return False
        return super().available

    @property
    def native_value(self) -> float | str | None:
        raw = self.raw_value
        if not isinstance(raw, int):
            return None
        if self._register.options:
            return next(
                (
                    OPTION_STATE_KEYS[label]
                    for value, label in self._register.options
                    if value == raw
                ),
                None,
            )
        return self._register.decode_numeric(raw)


def _device_class(register: HombeeAirRegister) -> SensorDeviceClass | None:
    if register.device_class is None:
        return None
    try:
        return SensorDeviceClass(register.device_class)
    except ValueError:
        return None


def _state_class(register: HombeeAirRegister) -> SensorStateClass | None:
    if register.state_class is None:
        return None
    try:
        return SensorStateClass(register.state_class)
    except ValueError:
        return None


class PanelSensor(AirPanelEntity, SensorEntity):
    """Analog output or a user-assigned analog input."""

    @property
    def native_unit_of_measurement(self) -> str | None:
        if self._point in PANEL_OUTPUTS:
            return "%"
        number = FREE_INPUTS.index(self._point) + 1
        code = self.coordinator.data.get(f"FreeSensorUnit[{number}]")
        return {1: "°C", 2: "%", 3: "Pa", 4: "m³/h", 5: "ppm"}.get(code)

    @property
    def native_value(self) -> float | None:
        return self.coordinator.value(self._point)
