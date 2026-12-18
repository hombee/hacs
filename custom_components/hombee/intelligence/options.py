"""Air configuration shared by the HA options flow, config entities, and admin API."""

import voluptuous as vol
from homeassistant.helpers import selector

from ..const import CONF_PANEL_DIAGNOSTICS
from .components import GROUPS, MAPPED
from .plant import RATINGS
from .ventilation import BASE_FLOW

BMS_TIMERS = {"bms_min_run_s": 60, "bms_min_off_s": 180, "bms_changeover_s": 30}
BMS_MODES = ["auto", "heat_only", "cool_only", "off"]
SENSORS = (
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
BACKUP = {
    "defrost_supply_target": (10, 35),
    "defrost_max_kw": (0, 100),
    **{f"heater_{n}_kw": (0, 100) for n in range(1, 5)},
}
ALL_GROUPS = tuple(GROUPS)


def sensor_domain(key):
    if key in ("window_entity", "occupied_entity", "defrost_entity"):
        return "binary_sensor"
    return "sensor"


def selected_outputs(_options=None):
    """HAI always takes full control over all installed component groups."""
    return ALL_GROUPS


def bms_policy(options):
    mode = options.get("bms_coil_mode")
    return mode if mode in BMS_MODES else "auto"


def bms_enabled(options):
    return bms_policy(options) in BMS_MODES


def airflow_errors(options):
    nominal = options.get("nominal_air_flow_m3h")
    if nominal is None and (rating := RATINGS.get(options.get("air_model"))):
        nominal = float(rating.supply)
    maximum = options.get("maximum_air_flow_m3h")
    if (
        isinstance(nominal, (int, float))
        and not isinstance(nominal, bool)
        and isinstance(maximum, (int, float))
        and not isinstance(maximum, bool)
        and maximum > nominal
    ):
        return {"maximum_air_flow_m3h": "invalid_max_air_flow"}
    return {}


def option_schema(options):
    fields = {
        vol.Required(
            CONF_PANEL_DIAGNOSTICS,
            default=options.get(CONF_PANEL_DIAGNOSTICS, False),
        ): bool,
        vol.Optional("comfort_band", default=options.get("comfort_band", 0.5)): vol.All(
            vol.Coerce(float), vol.Range(min=0.1, max=2)
        ),
        vol.Optional("co2_target", default=options.get("co2_target", 900)): vol.All(
            vol.Coerce(int), vol.Range(min=400, max=2000)
        ),
        vol.Optional("air_model"): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=list(RATINGS), mode=selector.SelectSelectorMode.DROPDOWN
            )
        ),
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
    "bms_min_run_s": 300,
    "bms_min_off_s": 300,
    "bms_changeover_s": 300,
    "bms_cooling_min_outdoor_c": 5.0,
    "defrost_max_kw": 0.0,
    **{f"heater_{n}_kw": 0.0 for n in range(1, 5)},
}
