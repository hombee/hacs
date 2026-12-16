"""Binary sensors for every read-only boolean Hombee Air register."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .air_panel import PANEL_ALARMS, PANEL_FLAGS
from .coordinator import HombeeAirConfigEntry, HombeeAirRuntime
from .entity import AirPanelEntity, HombeeAirRegisterEntity, is_writable
from .registers import REGISTERS, HombeeAirRegister


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HombeeAirConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Sets up binary sensors for read-only boolean registers."""
    runtime = entry.runtime_data
    if runtime.panel is not None:
        async_add_entities(
            PanelBinarySensor(runtime.panel, point, runtime.slug, entry.title)
            for point in PANEL_FLAGS
        )
    async_add_entities(
        HombeeAirBinarySensor(runtime, register, entry.title)
        for register in REGISTERS
        if not is_writable(register) and register.is_binary
    )


class HombeeAirBinarySensor(HombeeAirRegisterEntity, BinarySensorEntity):
    """Boolean readout of one register; alarms surface as problems."""

    def __init__(
        self,
        runtime: HombeeAirRuntime,
        register: HombeeAirRegister,
        title: str,
    ) -> None:
        super().__init__(runtime, register, title)
        if register.section == "alarms":
            self._attr_device_class = BinarySensorDeviceClass.PROBLEM

    @property
    def is_on(self) -> bool | None:
        raw = self.raw_value
        return None if raw is None else bool(raw)


class PanelBinarySensor(AirPanelEntity, BinarySensorEntity):
    """Controller enable flags and raw digital inputs."""

    @property
    def device_class(self) -> BinarySensorDeviceClass | None:
        if self._point in PANEL_ALARMS:
            return BinarySensorDeviceClass.PROBLEM
        return None

    @property
    def is_on(self) -> bool | None:
        value = self.coordinator.value(self._point)
        return bool(value) if value in (0, 1) else None
