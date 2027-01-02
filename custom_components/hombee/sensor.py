"""Sensors for Hombee features and installation diagnostics."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .air_panel import FREE_INPUTS, PANEL_OUTPUTS, PANEL_SENSORS, PROBE_ENABLE
from .autopilot import sensor as autopilot_sensor
from .catalog_translations import OPTION_STATE_KEYS
from .const import (
    CONF_ENTRY_KIND,
    DOMAIN,
    ENTRY_KIND_AUTOPILOT,
    ENTRY_KIND_ENERGY_GROUP,
)
from .coordinator import HombeeAirConfigEntry, HombeeAirRuntime
from .energy.group_sensor import ENERGY, POWER, GroupSensor
from .entity import AirPanelEntity, HombeeAirRegisterEntity, device_info, is_writable
from .observations import observation_sensors
from .probes import PROBE_KEYS, probe_value
from .registers import REGISTERS, HombeeAirRegister
from .unifi_matter import SIGNAL_SYNC

_MINIMUM_RESULTS = [
    "idle",
    "starting",
    "supply",
    "return",
    "complete",
    "cancelled",
    "pressure_loss",
    "inactive",
    "automatic_required",
    "plant_busy",
    "inhibited",
    "no_switch",
    "limited",
    "weather",
]

_HAI_STATUS_OPTIONS = ["off", "active", "waiting", "hold", "error"]
_HAI_BMS_PHASE_OPTIONS = [
    "disabled",
    "manual",
    "taking_over",
    "idle",
    "stopping",
    "waiting_for_stop",
    "changeover",
    "waiting_for_season",
    "minimum_off",
    "starting",
    "running",
    "minimum_run",
    "inhibited",
    "feedback_mismatch",
    "restoring",
    "external",
]


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    """Expose the single installation worker once both integrations are loaded."""
    if discovery_info is not None:
        sync = hass.data[DOMAIN]["unifi_matter"]
        async_add_entities(
            UnifiMatterSensor(sync, key)
            for key in ("paired", "pending", "errors", "last_sync")
        )


class UnifiMatterSensor(SensorEntity):
    """A local snapshot updated by the sharing worker."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, sync, key):
        self.sync = sync
        self.key = key
        self._attr_unique_id = f"{DOMAIN}_unifi_matter_{key}"
        self._attr_translation_key = f"unifi_matter_{key}"
        if key == "last_sync":
            self._attr_device_class = SensorDeviceClass.TIMESTAMP

    async def async_added_to_hass(self):
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_SYNC, self.async_write_ha_state)
        )

    @property
    def available(self):
        return self.sync.binding is not None

    @property
    def native_value(self):
        if self.key == "last_sync":
            return self.sync.last_completed
        return self.sync.totals()[self.key]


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
    async_add_entities(
        [
            AirIntelligenceStatusSensor(runtime, entry.title),
            AirMinimumResult(runtime, entry.title),
            AirIntelligenceBmsPhaseSensor(runtime, entry.title),
            *observation_sensors(runtime, entry.title),
        ]
    )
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


class AirMinimumResult(SensorEntity):
    """Progress and lowest continuously verified commands for each path."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = _MINIMUM_RESULTS
    _attr_icon = "mdi:fan"
    _attr_translation_key = "intelligence_minimum_result"

    def __init__(self, runtime, title):
        self.control = runtime.intelligence
        self._attr_device_info = device_info(runtime.slug, title)
        self._attr_unique_id = f"{DOMAIN}_{runtime.slug}_intelligence_minimum_result"

    async def async_added_to_hass(self):
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.control.signal, self.async_write_ha_state
            )
        )

    @property
    def native_value(self):
        return self.control.fan_minimum.result

    @property
    def extra_state_attributes(self):
        test = self.control.fan_minimum
        return {
            "target_pct": test.target,
            "supply_pct": test.confirmed.get("supply"),
            "return_pct": test.confirmed.get("return"),
        }


class AirIntelligenceStatusSensor(SensorEntity):
    """Diagnostic sensor exposing current HAI control status."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = _HAI_STATUS_OPTIONS
    _attr_icon = "mdi:brain"
    _attr_translation_key = "intelligence_status"

    def __init__(self, runtime: HombeeAirRuntime, title: str) -> None:
        self.control = runtime.intelligence
        self._attr_device_info = device_info(runtime.slug, title)
        self._attr_unique_id = f"{DOMAIN}_{runtime.slug}_intelligence_status"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.control.signal, self.async_write_ha_state
            )
        )

    @property
    def native_value(self) -> str:
        status = self.control.control_status
        return status if status in _HAI_STATUS_OPTIONS else "off"


class AirIntelligenceBmsPhaseSensor(SensorEntity):
    """Diagnostic sensor exposing current HAI reversible pump phase."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = _HAI_BMS_PHASE_OPTIONS
    _attr_icon = "mdi:heat-pump"
    _attr_translation_key = "intelligence_bms_phase"

    def __init__(self, runtime: HombeeAirRuntime, title: str) -> None:
        self.control = runtime.intelligence
        self._attr_device_info = device_info(runtime.slug, title)
        self._attr_unique_id = f"{DOMAIN}_{runtime.slug}_intelligence_bms_phase"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.control.signal, self.async_write_ha_state
            )
        )

    @property
    def native_value(self) -> str:
        phase = self.control.bms.phase
        return phase if phase in _HAI_BMS_PHASE_OPTIONS else "disabled"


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

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        panel = self._runtime.panel
        if panel is not None and self._register.key in PROBE_ENABLE:
            self.async_on_remove(panel.async_add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return super().available and (
            self._register.key not in PROBE_KEYS or self.native_value is not None
        )

    @property
    def native_value(self) -> float | str | None:
        raw = self.raw_value
        if self._register.key in PROBE_KEYS:
            panel = self._runtime.panel
            return probe_value(
                self._register.key,
                raw,
                panel.data if panel else {},
                panel.known if panel else (),
            )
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
