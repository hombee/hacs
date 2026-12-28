"""Translate live observations to the optimizer's physical units."""

from __future__ import annotations

import hashlib
import math
from datetime import datetime

from homeassistant.components.climate import HVACMode

from ..air_panel import ALARM_VARIABLES
from ..const import FAN_AUTO, FAN_MODE_TO_GEAR, HAI_FAN_MODES, HAI_HVAC_MODES
from ..probes import lead_value, panel_values, probe_value
from ..registers import REGISTERS
from .auxiliary import read_roles
from .fan_pressure import FILTER_NOTICES, filter_operation_permitted
from .model import valid
from .rooms import room_adjustment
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


def blocking_alarm(raw):
    """Unknown bits and all shutdown alarms retain priority over service advice."""
    return any(
        raw.get(key) != 0
        and not (
            key in FILTER_NOTICES
            and raw.get(key) == 1
            and filter_operation_permitted(raw)
        )
        for key in ALARMS
    )


def interlock(raw):
    if any(raw.get(key) != 101 for key in OVERRIDES):
        return "service_override"
    if blocking_alarm(raw):
        return "native_alarm"
    return panel_interlock(raw)


def water_status(raw, options):
    """Report PLC frost protection separately from the specified fluid limit."""
    panel = panel_values(raw)
    flag = "AIN_AFreezeRetWatSens.Enabled"
    required = (
        panel.get(flag) == 1 or raw.get("a_freeze_low_water_temperature_enable") == 1
    )
    temperature = (
        probe_value(
            "ain_afreeze_ret_wat_sens_val",
            raw.get("ain_afreeze_ret_wat_sens_val"),
            panel,
        )
        if required
        else None
    )
    low = raw.get("a_freeze_return_water_min_temperature")
    limit = low / 10 if required and valid(low, 30, 250) else None
    # A mapped probe may inform the displayed margin. It can never satisfy
    # the PLC's dedicated return-water interlock.
    risk = (
        (temperature is None or limit is None or temperature <= limit)
        if required
        else None
    )
    if temperature is None and options.get("probe_roles"):
        temperature = read_roles(raw, options).get("water_return_temperature")
    freezing = options.get("fluid_freezing_point_c")
    concentration = options.get("glycol_pct")
    if options.get("glycol_type") == "water":
        freezing = 0 if concentration in (None, 0) else None
    elif concentration == 0:
        freezing = 0
    # A nonzero glycol percentage alone cannot establish a freezing point.
    margin = (
        round(temperature - freezing, 1)
        if temperature is not None and valid(freezing, -60, 0)
        else None
    )
    if risk is None and margin is not None:
        risk = margin <= 0
    return {
        "water_return_temperature_c": temperature,
        "water_frost_limit_c": limit,
        "water_freeze_margin_c": margin,
        "water_frost_risk": risk,
    }


def panel_interlock(raw):
    """Reject active or incomplete protections, including value-only contacts."""
    if any(raw.get("panel_" + name, 0) != 0 for name in ALARM_VARIABLES):
        return "panel_alarm"
    if raw.get("panel_UnitWorkPermit", 1) != 1:
        return "panel_inhibit"
    if (
        raw.get("panel_AIN_AFreezeRetWatSens.Enabled", 0) not in (0, 1)
        or water_status(raw, {})["water_frost_risk"]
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
        flag, value = prefix + ".Enabled", prefix + ".Val"
        if flag not in raw and value not in raw:
            continue
        if raw.get(flag, 1) not in (0, 1) or (
            raw.get(flag, 1) == 1 and raw.get(value) != 0
        ):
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


def coil_inlet_temperature(hass, options, now):
    """A commissioned inlet is a live pump protection input."""
    inlet = external_value(
        hass, options, now, "coil_inlet_temperature", "°C", max_age=60
    )
    return inlet if valid(inlet, -40, 70) else None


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
            ("wind_m_s", "windSpeedMps"),
            ("solar_estimate_w_m2", "solarEstimateWm2"),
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


def zone_value(hass, options, now, raw, quantity, *, local, roles, slug=None):
    """Use one selection policy for climate and the optimizer."""
    value = lead_value(raw, panel_values(raw), quantity, local=local)
    if value is None:
        value = roles.get("room_" + quantity)
    if local and quantity == "temperature" and not options.get("temperature_entity"):
        adjustment = room_adjustment(hass, slug, now, value)
        if adjustment:
            return round(value + adjustment, 3)
    unit = "°C" if quantity == "temperature" else "%"
    return external_value(hass, options, now, quantity, unit, default=value)


def make_sample(
    hass,
    options,
    now,
    raw,
    targets,
    *,
    slug=None,
    previous=None,
    coil_type=None,
    profile=None,
    meters,
    hint,
    forecast,
    flow_seen=False,
):
    panel = panel_values(raw)
    roles = read_roles(raw, options)

    def read(key):
        return probe_value(key, raw.get(key), panel)

    def external(name, unit, default=None):
        return external_value(hass, options, now, name, unit, default=default)

    def zone(quantity):
        return zone_value(
            hass, options, now, raw, quantity, local=True, roles=roles, slug=slug
        )

    native = read("ret_air_co2_lev_mdb")
    co2 = external("co2", "ppm", native if native is not None else roles.get("co2"))
    if not valid(co2, 300, 20000) and panel.get("AIN_RetAir_CO2_Lev.Enabled") == 1:
        co2 = native
    if not valid(co2, 300, 20000):
        co2 = None
    supply = read("supply_air_flow_val_mdb")
    supply_source = "plc"
    if supply in (None, 0) and not flow_seen:
        supply = roles.get("supply_flow")
        supply_source = next(
            (
                slot
                for slot, role in options.get("probe_roles", {}).items()
                if role == "supply_flow"
            ),
            "plc",
        )
    if entity := options.get("supply_flow_entity"):
        # Invalidate learned delivery on sensor changes without storing entity IDs.
        supply_source = hashlib.sha256(entity.encode()).hexdigest()
        supply = external_value(hass, options, now, "supply_flow", "m³/h", max_age=60)
    if not valid(supply, 0, 100000):
        supply = None
    outdoor = read("outdoor_temperature")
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
        "temperature": zone("temperature"),
        "humidity": zone("humidity"),
        "outdoor_temperature": (
            outdoor if outdoor is not None else roles.get("outdoor_temperature")
        ),
        "outdoor_humidity": external(
            "outdoor_humidity",
            "%",
            read("ain_ext_hum_val") or roles.get("outdoor_humidity"),
        ),
        "wet_inlet_temperature": external("wet_inlet_temperature", "°C"),
        "coil_inlet_temperature": coil_inlet_temperature(hass, options, now),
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
        "air_flow_m3h": supply,
        "supply_meter_source": supply_source,
        "exhaust_meter_source": "plc" if options.get("use_wet_flow") else None,
        "fresh_air_m3h": external("fresh_air", "m³/h", roles.get("fresh_air")),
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
