"""Translate live observations to the optimizer's physical units."""

from __future__ import annotations

import math
from datetime import datetime

from ..air_panel import PANEL_ALARMS
from ..const import PRESET_SETPOINTS, PROGRAM_TO_PRESET
from ..registers import REGISTERS, REGISTERS_BY_KEY

OVERRIDES = tuple(r.key for r in REGISTERS if r.key.endswith("_manual_override"))
ALARMS = tuple(r.key for r in REGISTERS if r.alarm_code)
CURRENT = (
    "current_temperature_setpoint",
    "current_humidity_setpoint",
    "current_fan_gear",
)
FIELDS = ("temperature", "humidity", "fan_gear")
CONTROL_KEYS = frozenset(
    key
    for preset in PRESET_SETPOINTS.values()
    if preset.temperature_keys
    for key in (*preset.temperature_keys, *preset.humidity_keys, preset.fan_gear_key)
)


def active_keys(raw):
    """Only steer the effective season of an explicitly selected user program."""
    program = raw.get("program_mode")
    if program not in (2, 3, 4, 6) or raw.get("current_program") != program:
        return None
    if raw.get("unit_status") != (15 if program == 6 else program + 10):
        return None
    if not raw.get("fans_running") or raw.get("unit_cool_heat_mode") is None:
        return None
    preset = PRESET_SETPOINTS[PROGRAM_TO_PRESET[program]]
    index = 0 if raw["unit_cool_heat_mode"] or program == 6 else 1
    return (
        preset.temperature_keys[index],
        preset.humidity_keys[index],
        preset.fan_gear_key,
    )


def interlock(raw):
    if any(raw.get(key) != 101 for key in OVERRIDES):
        return "service_override"
    if any(raw.get(key) != 0 for key in ALARMS):
        return "native_alarm"
    if any(raw.get("panel_" + point.variable) for point in PANEL_ALARMS):
        return "panel_alarm"
    if raw.get("panel_UnitWorkPermit") == 0:
        return "panel_inhibit"
    return None


def guard(raw):
    if reason := interlock(raw):
        return reason
    if not (keys := active_keys(raw)):
        return "native_program"
    if any(
        raw.get(key) != raw.get(current)
        for key, current in zip(keys, CURRENT, strict=True)
    ):
        return "native_regulation"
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


def hourly_forecast(rows, now):
    """Align the Autopilot quarter-hour data with local planning hours."""
    buckets = [{} for _ in range(24)]
    for row in rows:
        start = datetime.fromisoformat(row["start"].replace("Z", "+00:00")).timestamp()
        if start + 900 <= now:
            continue
        index = int(max(0, start - now) // 3600)
        if not 0 <= index < 24:
            continue
        for key, source in (
            ("price", "buyPrice"),
            ("export_price", "sellPrice"),
            ("solar_kw", "pvKw"),
            ("outdoor_temperature", "outdoorTemperatureC"),
        ):
            value = row.get(source)
            if key == "solar_kw" and value is not None:
                value = max(
                    0, value - row.get("baseLoadKw", 0) - row.get("solarChargeKw", 0)
                )
            if type(value) in (float, int) and math.isfinite(value):
                buckets[index].setdefault(key, []).append(value)
    while buckets and not buckets[-1]:
        buckets.pop()
    return [{k: sum(v) / len(v) for k, v in bucket.items()} for bucket in buckets]


def make_sample(hass, options, now, raw, owned, *, meters, hint, forecast):
    def read(key):
        value = raw.get(key)
        register = REGISTERS_BY_KEY[key]
        if value in (None, -32768, register.unavailable_raw_value):
            return None
        return register.decode_numeric(value)

    def external(name, unit, default=None):
        return external_value(hass, options, now, name, unit, default=default)

    temp = (
        "room_temperature"
        if raw.get("temperature_lead_sensor") == 2
        else "temp_to_regulation"
    )
    humidity = (
        "room_humidity" if raw.get("humidity_lead_sensor") == 1 else "hum_to_regulation"
    )
    co2 = read("ret_air_co2_lev_mdb")
    if raw.get("panel_AIN_RetAir_CO2_Lev.Enabled") == 0:
        co2 = None
    gear = raw.get("current_fan_gear")
    sample = {
        "now": now,
        "temperature": external("temperature", "°C", read(temp)),
        "humidity": external("humidity", "%", read(humidity)),
        "outdoor_temperature": read("outdoor_temperature"),
        "outdoor_humidity": external(
            "outdoor_humidity", "%", read("ain_ext_hum_val") or None
        ),
        "co2": external("co2", "ppm", co2 if co2 and co2 >= 300 else None),
        "power_kw": meters.get("power_kw"),
        "energy_kwh": meters.get("energy_kwh"),
        "occupied": external("occupied", None),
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
                *CURRENT,
                "supply_temperature",
                "supply_humidity",
                "return_temperature",
                "return_humidity",
            )
        },
    }
    if keys := active_keys(raw):
        for label, key in zip(
            ("target_temperature", "target_humidity", "fan_gear"), keys, strict=True
        ):
            base = owned[key][0] if key in owned else raw[key]
            sample[label] = REGISTERS_BY_KEY[key].decode_numeric(base)
        sample["min_gear"] = options.get("min_gear", sample["fan_gear"])
        sample["boosted"] = gear > sample["fan_gear"]
    return sample
