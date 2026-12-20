"""Translate live observations to the optimizer's physical units."""

from __future__ import annotations

import math
from datetime import datetime

from homeassistant.components.climate import HVACMode

from ..air_panel import PANEL_ALARMS
from ..const import FAN_AUTO, FAN_MODE_TO_GEAR, HAI_FAN_MODES, HAI_HVAC_MODES
from ..registers import REGISTERS, REGISTERS_BY_KEY
from .model import valid
from .ventilation import PLAN_SECONDS, fan_bounds, profile_inputs

OVERRIDES = tuple(r.key for r in REGISTERS if r.key.endswith("_manual_override"))
ALARMS = tuple(r.key for r in REGISTERS if r.alarm_code)
DEFAULT_TARGETS = {
    "hvac_mode": HVACMode.AUTO.value,
    "target_temperature": 22.0,
    "target_temperature_low": 20.0,
    "target_temperature_high": 24.0,
    "target_humidity": 40,
    "fan_gear": 2,
    "fan_mode": FAN_AUTO,
}
TARGET_LIMITS = {
    "target_temperature": (5, 35),
    "target_temperature_low": (5, 35),
    "target_temperature_high": (5, 35),
    "target_humidity": (0, 80),
    "fan_gear": (1, 3),
}
_TEMP_TARGETS = (
    "target_temperature",
    "target_temperature_low",
    "target_temperature_high",
)


def valid_target(key, value):
    if key == "fan_mode":
        return isinstance(value, str) and value in HAI_FAN_MODES
    if key == "hvac_mode":
        return isinstance(value, str) and value in HAI_HVAC_MODES
    if key not in TARGET_LIMITS or type(value) not in (int, float):
        return False
    low, high = TARGET_LIMITS[key]
    return low <= value <= high and (key in _TEMP_TARGETS or value == int(value))


def interlock(raw):
    if any(raw.get(key) != 101 for key in OVERRIDES):
        return "service_override"
    if any(raw.get(key) != 0 for key in ALARMS):
        return "native_alarm"
    return panel_interlock(raw)


def panel_interlock(raw):
    if any(raw.get("panel_" + point.variable) for point in PANEL_ALARMS):
        return "panel_alarm"
    if raw.get("panel_UnitWorkPermit") == 0:
        return "panel_inhibit"
    if raw.get("panel_AIN_AFreezeRetWatSens.Enabled") == 1:
        low = raw.get("a_freeze_return_water_min_temperature", 0)
        if (
            not 30 <= low <= 250
            or raw.get("ain_afreeze_ret_wat_sens_val", -32768) <= low
        ):
            return "water_frost"
    for channel in (
        "FireAlarm",
        "AFreeze_signal",
        "HeaterOvld",
        "SupplyAirFlwSw",
        "ReturnAirFlwSw",
        "Cooler1Alrm",
    ):
        prefix = "panel_DIN_" + channel
        if raw.get(prefix + ".Enabled") == 1 and raw.get(prefix + ".Val") != 0:
            return "panel_inhibit"
    return None


def guard(raw):
    if reason := interlock(raw):
        return reason
    if (
        raw.get("unit_status") not in (12, 13, 14, 15)
        or raw.get("fans_running") != 1
        or raw.get("unit_cool_heat_mode") not in (0, 1)
    ):
        return "unit_not_running"
    return None


def external_value(hass, options, now, name, unit, *, default=None, max_age=900):
    if not (entity := options.get(name + "_entity")):
        return default
    state = hass.states.get(entity)
    if (
        not state
        or state.attributes.get("restored")
        or not 0 <= now - state.last_reported.timestamp() <= max_age
    ):
        return None
    if unit is None:
        return state.state == "on" if state.state in ("on", "off") else None
    actual = state.attributes.get("unit_of_measurement")
    if actual != unit and not (unit == "/kWh" and str(actual).endswith(unit)):
        return None
    try:
        value = float(state.state)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def quarter_forecast(rows, plan, now):
    """Match UTC slots, including the partial first quarter."""
    first = int(now // 900) * 900
    slots = {}
    for row in (*rows, *(plan.rows if plan else ())):
        start = int(
            datetime.fromisoformat(row["start"].replace("Z", "+00:00")).timestamp()
        )
        if start % 900 or not first <= start < first + 86400:
            continue
        slot = slots.setdefault(start, {"start": start})
        for key, source in (
            ("price", "buyPrice"),
            ("export_price", "sellPrice"),
            ("outdoor_temperature", "outdoorTemperatureC"),
            ("outdoor_humidity", "outdoorHumidity"),
            ("marginal_price", "marginalPrice"),
            ("storage_kw", "storageKw"),
            ("headroom_kw", "headroomKw"),
            ("curtailed_kw", "curtailedKw"),
        ):
            value = row.get(source)
            if type(value) in (float, int) and math.isfinite(value):
                slot[key] = value
        if "pvKw" in row:
            slot["solar_kw"] = row.get(
                "surplusKw",
                max(
                    0,
                    row["pvKw"]
                    - row.get("baseLoadKw", 0)
                    - row.get("solarChargeKw", 0),
                ),
            )
    return [slots[start] for start in sorted(slots)]


def make_sample(
    hass,
    options,
    now,
    raw,
    targets,
    *,
    previous=None,
    coil_type=None,
    profile=None,
    meters,
    hint,
    forecast,
):
    def read(key):
        value = raw.get(key)
        register = REGISTERS_BY_KEY[key]
        if value in (None, -32768, register.unavailable_raw_value):
            return None
        return register.decode_numeric(value)

    def external(name, unit, default=None):
        return external_value(hass, options, now, name, unit, default=default)

    # The supply duct is an actuator observation, not the occupied zone.
    temp = {0: "return_temperature", 2: "room_temperature"}.get(
        raw.get("temperature_lead_sensor"), "temp_to_regulation"
    )
    humidity = (
        "room_humidity" if raw.get("humidity_lead_sensor") == 1 else "hum_to_regulation"
    )
    native = raw.get("ret_air_co2_lev_mdb")
    enabled = raw.get("panel_AIN_RetAir_CO2_Lev.Enabled")
    co2 = external("co2", "ppm", native if enabled != 0 else None)
    if not valid(co2, 300, 20000) and enabled == 1:
        co2 = native
    if not valid(co2, 300, 20000):
        co2 = None
    previous = previous or {}
    # Hold a real boost for one cycle after loss. Missing samples never renew it.
    diag = previous.get("diagnostics", {})
    until = (
        now + PLAN_SECONDS if diag.get("co2_high") else diag.get("co2_boost_until", 0)
    )
    season = "winter" if raw.get("unit_cool_heat_mode") else "summer"
    fan_mode = targets.get("fan_mode", FAN_AUTO)
    baseline = FAN_MODE_TO_GEAR.get(fan_mode, targets["fan_gear"])
    min_gear = options.get("min_gear", 1 if fan_mode == FAN_AUTO else baseline)
    gear = previous.get("fan_gear") or max(baseline, min_gear)
    s_bounds = fan_bounds(raw, "supply_fan", options)
    r_bounds = fan_bounds(raw, "return_fan", options)
    hvac_mode = targets.get("hvac_mode", HVACMode.AUTO.value)
    return {
        **targets,
        "hvac_mode": hvac_mode,
        "target_temperature_low": targets.get("target_temperature_low", 20.0),
        "target_temperature_high": targets.get("target_temperature_high", 24.0),
        "fan_mode": fan_mode,
        "fan_gear": baseline,
        "previous_gear": gear,
        "previous_supply_speed": previous.get("supply_speed"),
        "previous_return_speed": previous.get("return_speed"),
        "previous_temperature": (
            previous["temperature"]
            if previous.get("temperature") is not None
            else targets["target_temperature"]
        ),
        "previous_humidity": (
            previous["humidity"]
            if previous.get("humidity") is not None
            else targets["target_humidity"]
        ),
        "min_gear": min_gear,
        "min_gear_configured": "min_gear" in options,
        "boosted": gear > baseline,
        "supply_fan_min": s_bounds[0] if s_bounds else None,
        "supply_fan_max": s_bounds[1] if s_bounds else None,
        "return_fan_min": r_bounds[0] if r_bounds else None,
        "return_fan_max": r_bounds[1] if r_bounds else None,
        "now": now,
        "temperature": external("temperature", "°C", read(temp)),
        "humidity": external("humidity", "%", read(humidity)),
        "outdoor_temperature": read("outdoor_temperature"),
        "outdoor_humidity": external(
            "outdoor_humidity", "%", read("ain_ext_hum_val") or None
        ),
        "co2": co2,
        "co2_boost_until": until if co2 is None and now < until else 0,
        "power_kw": meters.get("power_kw"),
        "energy_kwh": meters.get("energy_kwh"),
        **profile_inputs(options, raw, profile, external("occupied", None)),
        "wet_speed": read("return_fan_request"),
        "wet_flow_m3h": (
            read("return_air_flow_val_mdb") if options.get("use_wet_flow") else None
        ),
        "coil_type": coil_type,
        "coil_percent": read("ao_heat_cool_aout_val"),
        "coil_on": (
            raw["heating_cooling_manual_override"] > 0
            if raw.get("heating_cooling_manual_override") in range(101)
            else (
                bool(raw.get("do_heat_cool_com_dout_val"))
                and (read("ao_heat_cool_aout_val") or 0) > 0
            )
        ),
        "duct_min": read(f"{season}_min_duct_temperature"),
        "duct_max": read(f"{season}_max_duct_temperature"),
        "supply_speed": read("supply_fan_request"),
        "recovery_percent": read("heat_exchg_req_final"),
        "window_open": external("window", None),
        "heating_season": bool(raw.get("unit_cool_heat_mode")),
        "heating": bool(raw.get("msk_heat_img")),
        "cooling": bool(raw.get("msk_cool_img")),
        "comfort_band": options.get("comfort_band", 0.5),
        "max_gear": 3,
        "co2_target": options.get("co2_target", 900),
        "air_flow_m3h": read("supply_air_flow_val_mdb") or None,
        "fresh_air_m3h": external("fresh_air", "m³/h"),
        "ventilation_calibrated": "min_gear" in options,
        "price": external("price", "/kWh"),
        "forecast": forecast,
        "autopilot": hint,
        **{
            key: read(key)
            for key in (
                "supply_temperature",
                "supply_humidity",
                "return_temperature",
                "return_humidity",
            )
        },
    }
