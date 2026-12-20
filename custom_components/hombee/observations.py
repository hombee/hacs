"""Read-only Air observations shared by the device page and automations."""

from collections.abc import Callable, Iterator, Mapping
from functools import partial
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .air_panel import AirPanelCoordinator
from .const import DOMAIN
from .coordinator import HombeeAirRuntime
from .entity import device_info
from .intelligence.air_performance import OUTPUT_KEYS
from .intelligence.filters import FILTER_KEYS
from .intelligence.forecast_quality import HORIZONS, metrics

type _Row = Mapping[str, Any]
type _Listener = Callable[[], None]
type _Subscribe = Callable[[_Listener], _Listener]

_FILTER_STATES = ["insufficient_data", "disabled", "monitoring", "service_due", "alarm"]
_PANEL_STATES = ["pending", "unsupported", "critical_data_missing", "partial", "ok"]
_SOURCES = ["external", "plc", "pressure", "pressure_switch", "unconfirmed"]
_RECOMMENDATIONS = [
    "none",
    "inspect_filters",
    "configure_filter_service",
    "calibrate_filter_pressure",
    "check_output_tracking",
    "check_recovery_probes",
    "calibrate_airflow",
    "measure_coil_inlet",
    "meter_pump",
    "inspect_pump",
]


def _panel(panel: AirPanelCoordinator) -> _Row:
    # "unavailable" is reserved by HA. Keep the health sensor readable on failure.
    health = panel.health
    return {
        "health": "critical_data_missing" if health == "unavailable" else health,
        "groups": {
            name: {
                "status": group.status,
                "updated_at": (
                    group.updated_at.isoformat() if group.updated_at else None
                ),
                "attempted_at": (
                    group.attempted_at.isoformat() if group.attempted_at else None
                ),
                "missing": len(group.missing),
                "invalid": len(group.invalid),
                "invalid_contacts": sorted(
                    name for name in group.invalid if "Filtr" in name
                ),
                "error": group.error,
            }
            for name, group in panel.groups.items()
            if group.names
        },
    }


def _safety(runtime: HombeeAirRuntime) -> _Row | None:
    if not (runtime.fast.last_update_success and runtime.slow.last_update_success):
        return None
    return runtime.intelligence.safety_snapshot()


def _maintenance(
    runtime: HombeeAirRuntime, section: str, key: str | None = None
) -> _Row | None:
    snapshot = runtime.maintenance.snapshot()
    if not snapshot:
        return None
    if section == "recommendations":
        actions = snapshot[section]
        return {"first": actions[0] if actions else "none", "recommendations": actions}
    row = snapshot.get(section, {})
    if key is not None:
        row = row.get(key, {})
    if row.get("status") == "unknown":
        return {**row, "status": "insufficient_data"}
    return row


class ObservationSensor(SensorEntity):
    """Publish a bounded selection of fields only when that selection changes."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False
    _unrecorded_attributes = frozenset({"groups"})

    def __init__(
        self,
        runtime: HombeeAirRuntime,
        title: str,
        key: str,
        read: Callable[[], _Row | None],
        field: str,
        *,
        icon: str,
        attributes: tuple[str, ...] = (),
        options: list[str] | None = None,
        unit: str | None = None,
        device_class: SensorDeviceClass | None = None,
        precision: int = 1,
        sources: tuple[_Subscribe, ...] = (),
        stage: str | None = None,
    ) -> None:
        self._read = read
        self._field = field
        self._attributes = attributes
        self._sources = sources or (runtime.maintenance.async_add_listener,)
        self._attr_device_info = device_info(runtime.slug, title)
        self._attr_unique_id = f"{DOMAIN}_{runtime.slug}_intelligence_{key}"
        if stage:
            stem, number = stage.rsplit("_", 1)
            key = stem + key.removeprefix(stage)
            self._attr_translation_placeholders = {"number": number}
        self._attr_translation_key = f"intelligence_{key}"
        self._attr_icon = icon
        if options:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = options
        else:
            self._attr_device_class = device_class
            self._attr_native_unit_of_measurement = unit
            self._attr_suggested_display_precision = precision
            self._attr_state_class = SensorStateClass.MEASUREMENT

    async def async_added_to_hass(self) -> None:
        for subscribe in self._sources:
            self.async_on_remove(subscribe(self._refresh))
        self._update()

    @callback
    def _refresh(self) -> None:
        if self._update():
            self.async_write_ha_state()

    def _update(self) -> bool:
        row = self._read()
        available = row is not None
        row = row or {}
        value = row.get(self._field)
        attrs = {
            name: row[name] for name in self._attributes if row.get(name) is not None
        }
        # Don't republish a shared airflow reading for every unmetered stage.
        if self._field == "volume_m3" and value is not None:
            value = round(value)
        if self._field == "pressure_pa" and value is None:
            attrs.clear()
        # Runtime counters are stored with finer resolution than the UI needs.
        if "runtime_h" in attrs:
            attrs["runtime_h"] = round(attrs["runtime_h"], 1)
        if (
            available == self.available
            and value == self.native_value
            and attrs == self.extra_state_attributes
        ):
            return False
        self._attr_available = available
        self._attr_native_value = value
        self._attr_extra_state_attributes = attrs
        return True


def observation_sensors(
    runtime: HombeeAirRuntime, title: str
) -> Iterator[ObservationSensor]:
    """Build the same stable diagnostic entities with HAI on and off."""
    sensor = partial(ObservationSensor, runtime, title)
    maintenance = partial(_maintenance, runtime)
    for stage in FILTER_KEYS:
        read = partial(maintenance, "filters", stage)
        yield sensor(
            f"{stage}_status",
            read,
            "status",
            stage=stage,
            icon="mdi:air-filter",
            options=_FILTER_STATES,
            attributes=(
                "enabled",
                "switch",
                "alarm",
                "last_alarm",
                "running",
                "runtime_h",
                "switch_changes",
            ),
        )
        yield sensor(
            f"{stage}_method",
            read,
            "method",
            stage=stage,
            icon="mdi:air-filter",
            options=[
                "inactive",
                "exposure",
                "missing_contact",
                "suspect",
                "below_threshold",
                "tripped",
                "bracket",
                "differential",
            ],
            attributes=(
                "level",
                "stream",
                "flow_source",
                "clear_flow_m3h",
                "trip_shift_pct",
                "trip_low_m3h",
                "trip_high_m3h",
                "release_low_m3h",
                "release_high_m3h",
                "resistance_low_pa",
                "resistance_high_pa",
                "estimated_pressure_pa",
                "switch_trend_pa_day",
                "switch_forecast_days",
            ),
        )
        yield sensor(
            f"{stage}_volume",
            read,
            "volume_m3",
            stage=stage,
            icon="mdi:fan",
            unit="m³",
            precision=0,
            attributes=("coverage_pct", "volume_used_pct"),
        )
        yield sensor(
            f"{stage}_loading",
            read,
            "loading_pct",
            stage=stage,
            icon="mdi:air-filter",
            unit="%",
            attributes=("loading_low_pct", "loading_high_pct"),
        )
        yield sensor(
            f"{stage}_remaining_days",
            read,
            "remaining_days",
            stage=stage,
            icon="mdi:calendar-clock",
            device_class=SensorDeviceClass.DURATION,
            unit=UnitOfTime.DAYS,
            precision=0,
            attributes=("service_on", "scheduled_days", "forecast_days"),
        )
        yield sensor(
            f"{stage}_pressure",
            read,
            "pressure_pa",
            stage=stage,
            icon="mdi:gauge",
            device_class=SensorDeviceClass.PRESSURE,
            unit=UnitOfPressure.PA,
            attributes=(
                "flow_m3h",
                "at_reference_flow",
                "loading_pct",
                "observed_days",
                "pressure_trend_pa_day",
            ),
        )
    for output in OUTPUT_KEYS:
        yield sensor(
            f"{output}_delta",
            partial(maintenance, "outputs", output),
            "delta_pct",
            icon="mdi:delta",
            unit="pp",
            attributes=(
                "request_pct",
                "output_pct",
                "tracking_fault",
                "skew_s",
                "runtime_h",
                "changes",
                "starts",
            ),
        )
    yield sensor(
        "recovery_efficiency",
        partial(maintenance, "recovery"),
        "efficiency_pct",
        icon="mdi:heat-wave",
        unit="%",
        attributes=("return_proxy_pct", "rated_pct", "reason"),
    )
    pump = partial(maintenance, "pump")
    yield sensor(
        "pump_cop",
        pump,
        "sensible_cop",
        icon="mdi:heat-pump",
        precision=2,
        attributes=(
            "direction",
            "runtime_h",
            "starts",
            "measured_power_kw",
            "sensible_kw",
            "rated_cop",
            "reason",
        ),
    )
    yield sensor(
        "pump_degradation",
        pump,
        "degradation_pct",
        icon="mdi:chart-line",
        unit="%",
        attributes=("baseline_cop", "matched_days"),
    )
    yield sensor(
        "recommendation",
        partial(maintenance, "recommendations"),
        "first",
        icon="mdi:clipboard-check-outline",
        options=_RECOMMENDATIONS,
        attributes=("recommendations",),
    )
    panel = runtime.panel
    yield sensor(
        "panel_health",
        partial(_panel, panel),
        "health",
        icon="mdi:lan-connect",
        sources=(panel.async_add_listener,),
        options=_PANEL_STATES,
        attributes=("groups",),
    )
    control = runtime.intelligence
    for hours in HORIZONS:
        yield sensor(
            f"temperature_forecast_error_{hours}h",
            lambda hours=hours: metrics(control.model, hours),
            "mae_c",
            icon="mdi:chart-line",
            unit=UnitOfTemperature.CELSIUS,
            device_class=SensorDeviceClass.TEMPERATURE_DELTA,
            precision=2,
            attributes=("samples", "rmse_c", "bias_c"),
            sources=(partial(async_dispatcher_connect, control.hass, control.signal),),
        )
    safety = partial(
        sensor,
        sources=(
            runtime.fast.async_add_listener,
            runtime.slow.async_add_listener,
            panel.async_add_listener,
            partial(async_dispatcher_connect, control.hass, control.signal),
        ),
    )
    read = partial(_safety, runtime)
    yield safety(
        "airflow_source",
        read,
        "supply_flow_source",
        icon="mdi:fan",
        options=_SOURCES,
        attributes=(
            "supply_flow_m3h",
            "supply_flow_measured",
            "exhaust_flow_m3h",
            "exhaust_flow_measured",
            "supply_pressure_pa",
            "exhaust_pressure_pa",
            "airflow_limits_met",
            "heater_airflow_permitted",
        ),
    )
    yield safety(
        "water_freeze_margin",
        read,
        "water_freeze_margin_c",
        icon="mdi:snowflake-thermometer",
        unit=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE_DELTA,
        attributes=(
            "water_return_temperature_c",
            "water_frost_limit_c",
            "water_frost_risk",
        ),
    )
