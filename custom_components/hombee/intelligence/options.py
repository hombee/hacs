"""Air configuration shared by the HA options flow, config entities, and admin API."""

import voluptuous as vol
from homeassistant.helpers import selector

from .components import MAPPED
from .installation import AirSensorSelector, OccupantsSelector, installation_schema
from .ratings import FIELDS
from .ventilation import BASE_FLOW

CHANGEOVER_SECONDS = 60
BMS_TIMERS = {"bms_changeover_s": 30}
BMS_MODES = ["auto", "heat_only", "cool_only", "off"]
INLET_SENSORS = ("coil_inlet_temperature_entity", "wet_inlet_temperature_entity")
SENSORS = (
    *INLET_SENSORS,
    "power_entity",
    "energy_entity",
    "pump_power_entity",
    "pump_energy_entity",
    "temperature_entity",
    "humidity_entity",
    "co2_entity",
    "outdoor_humidity_entity",
    "fresh_air_entity",
    "defrost_entity",
    "supply_flow_entity",
    "price_entity",
    "occupied_entity",
    "window_entity",
    *(name + "_entity" for name in MAPPED),
)
BACKUP = {f"heater_{n}_kw": (0, 100) for n in range(1, 5)}


def sensor_domain(key):
    if key in ("window_entity", "occupied_entity", "defrost_entity"):
        return "binary_sensor"
    return "sensor"


def bms_policy(options):
    mode = options.get("bms_coil_mode")
    return mode if mode in BMS_MODES else "auto"


def airflow_errors(options):
    nominal = options.get("nominal_air_flow_m3h")
    maximum = options.get("maximum_air_flow_m3h")
    if (
        isinstance(nominal, (int, float))
        and not isinstance(nominal, bool)
        and isinstance(maximum, (int, float))
        and not isinstance(maximum, bool)
        and maximum > nominal
    ):
        return {"maximum_air_flow_m3h": "invalid_max_air_flow"}
    for stream, capacity in (
        ("supply", maximum or nominal),
        ("exhaust", options.get("rated_wet_flow_m3h")),
    ):
        key = f"minimum_{stream}_flow_m3h"
        if key not in options:
            continue
        curve = options.get(f"{stream}_fan_curve")
        limits = [capacity] if capacity else []
        if curve:
            limits.append(curve[-1][1])
        if limits and options[key] > min(limits):
            return {key: "minimum_above_capacity"}
    if "minimum_exhaust_flow_m3h" in options and not options.get("use_wet_flow"):
        return {"minimum_exhaust_flow_m3h": "exhaust_meter_required"}
    return {}


def option_error_message(errors):
    """Use the same commissioning constraints across all write paths."""
    return {
        "invalid_max_air_flow": "Maximum airflow cannot exceed nominal airflow",
        "minimum_above_capacity": "Minimum airflow exceeds the configured capacity",
        "exhaust_meter_required": "Enable the verified return meter first",
    }[next(iter(errors.values()))]


def option_schema(options):
    fields = {
        **installation_schema(),
        vol.Optional("comfort_band", default=options.get("comfort_band", 0.5)): vol.All(
            vol.Coerce(float), vol.Range(min=0.1, max=2)
        ),
        vol.Optional("co2_target", default=options.get("co2_target", 900)): vol.All(
            vol.Coerce(int), vol.Range(min=400, max=2000)
        ),
        **{
            vol.Optional(key): (
                OccupantsSelector(field)
                if key == "occupants"
                else vol.All(
                    vol.Coerce(float),
                    vol.Range(min=field.minimum, max=field.maximum),
                )
            )
            for key, field in FIELDS.items()
        },
        vol.Optional("filter_test_enabled"): bool,
        vol.Optional("use_wet_flow"): bool,
        vol.Optional("nominal_air_flow_m3h"): vol.All(
            vol.Coerce(float), vol.Range(min=1, max=100000)
        ),
        vol.Optional("maximum_air_flow_m3h"): vol.All(
            vol.Coerce(float), vol.Range(min=1, max=100000)
        ),
        vol.Optional("minimum_fresh_air_m3h"): vol.All(
            vol.Coerce(float), vol.Range(min=1, max=100000)
        ),
        vol.Optional(
            "bms_coil_mode", default=bms_policy(options)
        ): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=BMS_MODES,
                translation_key="bms_mode",
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        ),
        **{
            vol.Optional(key): vol.All(vol.Coerce(int), vol.Range(min=low, max=3600))
            for key, low in BMS_TIMERS.items()
        },
        vol.Optional("bms_cooling_min_outdoor_c"): vol.All(
            vol.Coerce(float), vol.Range(min=-25, max=35)
        ),
        vol.Optional("min_gear"): vol.All(vol.Coerce(int), vol.Range(min=1, max=3)),
    }
    for key, (low, high) in BACKUP.items():
        fields[vol.Optional(key)] = vol.All(
            vol.Coerce(float), vol.Range(min=low, max=high)
        )
    for key in SENSORS:
        if key in INLET_SENSORS:
            fields[vol.Optional(key)] = AirSensorSelector()
            continue
        fields[vol.Optional(key)] = selector.EntitySelector(
            selector.EntitySelectorConfig(domain=sensor_domain(key))
        )
    return vol.Schema(fields)


OPTION_KEYS = frozenset(str(key) for key in option_schema({}).schema)
DEFAULT_OPTIONS = {
    "comfort_band": 0.5,
    "co2_target": 900,
    "minimum_fresh_air_m3h": BASE_FLOW,
    "bms_coil_mode": "auto",
    "bms_changeover_s": CHANGEOVER_SECONDS,
    "bms_cooling_min_outdoor_c": 5.0,
    **{f"heater_{n}_kw": 0.0 for n in range(1, 5)},
}
