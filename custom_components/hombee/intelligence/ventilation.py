"""Single-zone outdoor air balance, continuous fan control, and mixed-air demand."""

from __future__ import annotations

from dataclasses import dataclass, replace
from math import ceil, floor

from ..const import FAN_AUTO, PRESET_COMFORT, PRESET_COMFORT_PLUS, PRESET_ECONOMY
from .model import clamp, valid
from .plant import (
    CP,
    DENSITY,
    MAX_OPENING,
    Air,
    Flow,
    capacity_flow,
    fan_power,
    mix_streams,
)
from .psychrometrics import humidity_ratio
from .pump import configured_pump
from .ratings import ratings

PLAN_SECONDS = 60
MIXER = "mix_damper_manual_override"
PEOPLE = {PRESET_ECONOMY: 0, PRESET_COMFORT: 3, PRESET_COMFORT_PLUS: 10}
# Local planning defaults, independent of programmed controller targets.
BASE_FLOW = 30
PER_PERSON = 20
RECOVERY_EFFECTIVENESS = 0.75
AUTO_FAN_SLEW_STEP = 5
AUTO_FAN_SAFETY_STEP = 15
# Fixed low/medium/high fan fractions of maximum building airflow (2.4 / 4.5 / 6.0 ACH).
GEAR_FRACTIONS = (0.40, 0.75, 1.00)


def ventilation_changed(sample, previous):
    """Refresh when occupancy, sensor availability, mode, or boost hold changes."""
    diag = previous.get("diagnostics", {})
    available = valid(sample.get("co2"), 300, 20000)
    high = available and sample["co2"] > co2_limit(sample) + 50
    return (
        diag.get("people", sample["people"]) != sample["people"]
        or diag.get("co2_available", available) != available
        or diag.get("co2_high", high) != high
        or diag.get("fan_mode", sample.get("fan_mode")) != sample.get("fan_mode")
        or diag.get("hvac_mode", sample.get("hvac_mode")) != sample.get("hvac_mode")
        or (
            not available
            and bool(diag.get("co2_boost_until"))
            and not sample.get("co2_boost_until")
        )
    )


def profile_for(status):
    return {12: PRESET_ECONOMY, 14: PRESET_COMFORT_PLUS}.get(status, PRESET_COMFORT)


def airflow_limits(options):
    """Return (nominal_m3h, maximum_m3h, speed_ratio) from unit & building flow."""
    nominal_opt = (options or {}).get("nominal_air_flow_m3h")
    nominal = float(nominal_opt) if valid(nominal_opt, 1, 100000) else None
    maximum_opt = (options or {}).get("maximum_air_flow_m3h")
    if valid(maximum_opt, 1, 100000):
        maximum = float(maximum_opt)
        if nominal is None:
            nominal = maximum
        else:
            maximum = min(maximum, nominal)
    else:
        maximum = nominal
    ratio = (
        clamp(maximum / nominal, 0.01, 1.0)
        if nominal is not None and maximum is not None
        else 1.0
    )
    return nominal, maximum, ratio


def gear_speeds(low, high):
    """Derive low/medium/high (%) from PLC floor and maximum building airflow cap."""
    return tuple(
        int(clamp(round(high * fraction), low, high)) for fraction in GEAR_FRACTIONS
    )


def _effective_max_flow(sample, nominal):
    maximum = sample.get("maximum_air_flow_m3h")
    if valid(maximum, 1, 100000):
        return min(float(maximum), float(nominal))
    return float(nominal)


def _fan_permitted(raw, name):
    return (
        not raw.get("air_quality_fan_regulation_active")
        and bool(raw.get(f"en_{name}"))
        and bool(raw.get(f"do_{name}_do1_val"))
        and bool(raw.get(f"{name}_speed_regulation_active"))
        and not raw.get(f"{name}_pressure_regulation_active")
        and not raw.get(f"{name}_airflow_regulation_active")
    )


def fan_bounds(raw, name, options=None):
    """Return (min_pct, max_pct) from PLC limits and nominal/maximum airflow."""
    if not _fan_permitted(raw, name):
        return None
    low = raw.get(f"min_{name}_set_value", 0)
    high = raw.get(f"max_{name}_set_value", 0)
    if not (isinstance(low, int) and isinstance(high, int) and 0 < low <= high <= 100):
        return None
    _, _, ratio = airflow_limits(options)
    high = max(low, min(high, round(100.0 * ratio)))
    if options and "min_gear" in options:
        min_gear = options["min_gear"]
        if isinstance(min_gear, int) and 1 <= min_gear <= 3:
            low = gear_speeds(low, high)[min_gear - 1]
    return low, high


def fan_power_kw(sample, supply_speed, wet_speed=None, gear=2):
    """Cubic fan affinity power estimate (kW) for continuous or fixed speeds."""
    wet = supply_speed if wet_speed is None else wet_speed
    if valid(supply_speed, 1, 100):
        return fan_power(
            sample.get("supply_fan_w", 315),
            sample.get("exhaust_fan_w", 0),
            supply_speed,
            wet if valid(wet, 1, 100) else supply_speed,
        )
    return 0.035 * int(gear) ** 2


def nearest_gear(speed, sample):
    """Map a continuous supply speed percentage to the closest legacy gear (1..3)."""
    speeds = [
        (gear, sample.get(f"speed_{gear}"))
        for gear in (1, 2, 3)
        if valid(sample.get(f"speed_{gear}"), 1, 100)
    ]
    if not speeds or not valid(speed, 1, 100):
        return int(sample.get("fan_gear", 2))
    return min(speeds, key=lambda pair: abs(pair[1] - speed))[0]


def _slew_fan(
    raw,
    feedback_key,
    target,
    low,
    high,
    *,
    up_step=AUTO_FAN_SLEW_STEP,
    down_step=AUTO_FAN_SLEW_STEP,
):
    current_raw = raw.get(feedback_key)
    if isinstance(current_raw, int) and 0 <= current_raw <= 1000:
        current = current_raw / 10.0
        if low <= current <= high:
            target = round(max(current - down_step, min(current + up_step, target)))
    return int(clamp(round(target), low, high))


def co2_limit(sample):
    target = sample.get("co2_target", 900)
    hint = (sample.get("autopilot") or {}).get("co2")
    return hint if valid(hint, 400, target) else target


def _iaq_co2_floor(sample, s_min, s_max):
    """Compute IAQ preset floor and continuous proportional CO2 DCV speed."""
    required = sample.get("required_fresh_air_m3h", BASE_FLOW)
    nominal = sample.get("nominal_air_flow_m3h")
    s_iaq = s_min
    if valid(nominal, 1, 100000):
        target_oa = min(required, _effective_max_flow(sample, nominal) / 6.0)
        s_iaq = ceil(target_oa * 10000.0 / (nominal * MAX_OPENING))
        measured_oa = sample.get("fresh_air_m3h")
        damper = sample.get("damper_position")
        curr_spd = sample.get("supply_speed")
        if (
            valid(measured_oa, 1, 100000)
            and valid(damper, 1, MAX_OPENING)
            and valid(curr_spd, 1, 100)
        ):
            max_oa_per_speed = (measured_oa / damper) * MAX_OPENING / curr_spd
            if max_oa_per_speed > 0:
                s_iaq = max(s_iaq, ceil(target_oa / max_oa_per_speed))
    elif not valid(sample.get("co2"), 300, 20000):
        # Without a supply rating or CO2, retain the commissioned baseline.
        baseline = sample.get(f"speed_{sample.get('fan_gear', 2)}")
        if valid(baseline, 1, 100):
            s_iaq = max(s_iaq, baseline)
    s_floor = int(clamp(s_iaq, s_min, s_max))

    co2 = sample.get("co2")
    co2_target = co2_limit(sample)
    co2_active = False
    if valid(co2, 300, 20000):
        if co2 > co2_target - 50:
            alpha = clamp((co2 - (co2_target - 50.0)) / 400.0, 0.0, 1.0)
            s_floor = max(s_floor, round(s_floor + alpha * (s_max - s_floor)))
            co2_active = co2 > co2_target + 50
    elif sample.get("co2_boost_until"):
        prev_s = sample.get("previous_supply_speed")
        s_floor = max(s_floor, int(prev_s) if valid(prev_s, s_min, s_max) else s_max)
        co2_active = True
    return s_floor, co2_active


def _balanced_return_speed(sample, s_floor, co2_active, r_min, r_max):
    """Match wet-extract flow to outdoor intake to cut infiltration & cubic power."""
    required = sample.get("required_fresh_air_m3h", BASE_FLOW)
    nominal = sample.get("nominal_air_flow_m3h")
    if co2_active and valid(nominal, 1, 100000):
        target_intake = min(
            _effective_max_flow(sample, nominal) / 6.0,
            nominal * (s_floor / 100.0) * (MAX_OPENING / 100.0),
        )
    else:
        target_intake = required
    measured_wet = sample.get("wet_flow_m3h")
    curr_wet_spd = sample.get("wet_speed")
    if valid(measured_wet, 1, 100000) and valid(curr_wet_spd, 1, 100):
        wet_full = measured_wet * 100.0 / curr_wet_spd
    else:
        wet_full = sample.get("rated_wet_flow_m3h")
    if wet_full and wet_full > 0:
        return int(clamp(round(target_intake * 100.0 / wet_full), r_min, r_max))
    return int(clamp(s_floor, r_min, r_max))


def _pump_on_supply_speed(sample, *, s_min, s_floor, s_max, r_target, pump, outdoor_rh):
    """Minimize P_fan(s) + P_comp(s) subject to psychrometric duct safety limits."""
    eff_pump = pump or configured_pump(sample, supply_flow(sample, 2, s_max))
    if eff_pump is None:
        s_opt = max(s_floor, round(s_min + 0.5 * (s_max - s_min)))
        supply_t = sample.get("supply_temperature")
        duct_max, duct_min = sample.get("duct_max"), sample.get("duct_min")
        heating = sample.get("heating_season")
        if (
            heating is True
            and valid(supply_t, -20, 70)
            and valid(duct_max, 10, 80)
            and supply_t >= duct_max - 3.0
        ) or (
            heating is False
            and valid(supply_t, -20, 70)
            and valid(duct_min, 0, 50)
            and supply_t <= duct_min + 3.0
        ):
            return s_max
        return s_opt
    outside = sample["outdoor_temperature"]
    mixed = Air.from_rh(sample["temperature"], sample.get("humidity", 45))
    safe_margin = eff_pump.duct_margin
    best_safe = best_fallback = None
    for s in range(s_floor, s_max + 1):
        flow = supply_flow(sample, 2, s)
        if not flow:
            continue
        p_s = replace(eff_pump, flow=flow)
        leaving = p_s.leaving(mixed, 1.0)
        headroom = (
            (p_s.high - safe_margin) - leaving.t
            if p_s.heating
            else leaving.t - (p_s.low + safe_margin)
        )
        total_kw = fan_power_kw(sample, s, r_target) + p_s.electric_kw(
            outside, 1.0, outdoor_rh=outdoor_rh
        )
        if headroom >= 0:
            cand = (total_kw, s)
            if best_safe is None or cand < best_safe:
                best_safe = cand
        else:
            cand_fb = (-headroom, total_kw, s)
            if best_fallback is None or cand_fb < best_fallback:
                best_fallback = cand_fb
    if best_safe is not None:
        return best_safe[1]
    return best_fallback[2] if best_fallback is not None else s_floor


def _pump_off_supply_speed(
    sample, *, s_min, s_floor, s_max, r_target, pump, outdoor_rh, target_temp
):
    """Use minimum IAQ floor, economizer free-air boost, or hydronic coast harvest."""
    s_opt = s_floor
    hvac_mode = sample.get("hvac_mode", "auto")
    nominal = sample.get("nominal_air_flow_m3h")
    air_t = sample.get("temperature")
    outside = sample.get("outdoor_temperature")
    goal = (
        target_temp if valid(target_temp, 5, 35) else sample.get("target_temperature")
    )
    allow_economizer = hvac_mode not in ("off", "fan_only")
    if hvac_mode == "heat_cool" and valid(air_t, 2, 45):
        low_t = sample.get("target_temperature_low")
        high_t = sample.get("target_temperature_high")
        if valid(low_t, 5, 35) and valid(high_t, low_t, 35):
            if low_t <= air_t <= high_t:
                allow_economizer = False
            else:
                goal = low_t if air_t < low_t else high_t
    if (
        allow_economizer
        and sample.get("mix_control")
        and valid(nominal, 1, 100000)
        and valid(air_t, 2, 45)
        and valid(outside, -60, 65)
        and valid(goal, 5, 35)
        and abs(goal - air_t) >= 0.3
        and (outside - air_t) * (goal - air_t) > 0
        and not (hvac_mode == "heat" and goal < air_t)
        and not (hvac_mode == "cool" and goal > air_t)
    ):
        eff_pump = pump or configured_pump(sample, supply_flow(sample, 2, s_max))
        if eff_pump is not None:
            on_el = eff_pump.electric_kw(
                outside, 1.0, outdoor_rh=outdoor_rh
            ) + fan_power_kw(sample, 80, r_target)
            cop_ref = max(1.2, eff_pump.capacity / on_el)
        else:
            cop_ref = 2.5
        dt_free = abs(outside - air_t)
        best_econ = None
        for s in range(s_floor, s_max + 1):
            flow = supply_flow(sample, 2, s)
            if not flow:
                continue
            oa_free = min(
                _effective_max_flow(sample, nominal) / 6.0,
                flow * (MAX_OPENING / 100.0),
            )
            q_free_kw = oa_free * (DENSITY * CP / 3600.0) * dt_free
            cand = (fan_power_kw(sample, s, r_target) - q_free_kw / cop_ref, s)
            if best_econ is None or cand < best_econ:
                best_econ = cand
        if best_econ is not None:
            s_opt = best_econ[1]
    coil_pct = sample.get("coil_percent")
    if sample.get("coil_type") == "air_to_water" and valid(coil_pct, 20, 100):
        harvest = round(s_floor + 0.35 * (s_max - s_floor) * (coil_pct / 100.0))
        s_opt = max(s_opt, int(clamp(harvest, s_min, s_max)))
    return s_opt


def _duct_overrun_floor(sample, target_s, low, high):
    """Protect supply duct limits during hydronic coast-down after 100 -> 0 stop."""
    supply_t = sample.get("supply_temperature")
    if not valid(supply_t, -20, 70):
        return target_s
    duct_min, duct_max = sample.get("duct_min"), sample.get("duct_max")
    near_high = valid(duct_max, 10, 80) and supply_t >= duct_max - 2.2
    near_low = valid(duct_min, 0, 50) and supply_t <= duct_min + 2.2
    if not (near_high or near_low):
        return target_s
    curr_spd = sample.get("supply_speed")
    hold = int(curr_spd) if valid(curr_spd, low, high) else target_s
    urgent = (near_high and supply_t >= duct_max - 1.4) or (
        near_low and supply_t <= duct_min + 1.4
    )
    return min(high, max(target_s, hold + (10 if urgent else 0)))


def continuous_fan_speeds(
    sample, *, pump_on=False, pump=None, outdoor_rh=None, target_temp=None
):
    """Compute energy-optimal continuous (supply_pct, return_pct) for HAI auto mode."""
    s_min, s_max = sample.get("supply_fan_min"), sample.get("supply_fan_max")
    r_min, r_max = sample.get("return_fan_min"), sample.get("return_fan_max")
    if not (
        valid(s_min, 1, 100)
        and valid(s_max, s_min, 100)
        and valid(r_min, 1, 100)
        and valid(r_max, r_min, 100)
    ):
        return None, None
    s_min, s_max, r_min, r_max = int(s_min), int(s_max), int(r_min), int(r_max)
    s_floor, co2_active = _iaq_co2_floor(sample, s_min, s_max)
    r_target = _balanced_return_speed(sample, s_floor, co2_active, r_min, r_max)
    if pump_on:
        s_opt = _pump_on_supply_speed(
            sample,
            s_min=s_min,
            s_floor=s_floor,
            s_max=s_max,
            r_target=r_target,
            pump=pump,
            outdoor_rh=outdoor_rh,
        )
    else:
        s_opt = _pump_off_supply_speed(
            sample,
            s_min=s_min,
            s_floor=s_floor,
            s_max=s_max,
            r_target=r_target,
            pump=pump,
            outdoor_rh=outdoor_rh,
            target_temp=target_temp,
        )
    s_opt = _duct_overrun_floor(sample, s_opt, s_min, s_max)
    return int(clamp(s_opt, s_min, s_max)), int(clamp(r_target, r_min, r_max))


def _auto_fan_commands(raw, options, sample, plan, pump_on):
    s_bounds = fan_bounds(raw, "supply_fan", options)
    r_bounds = fan_bounds(raw, "return_fan", options)
    if s_bounds is None or r_bounds is None:
        return {}
    target_s = plan.get("supply_speed") if plan else None
    target_r = plan.get("return_speed") if plan else None
    if not valid(target_s, 1, 100) or not valid(target_r, 1, 100):
        target_s, target_r = continuous_fan_speeds(
            sample,
            pump_on=pump_on,
            outdoor_rh=sample.get("outdoor_humidity"),
            target_temp=plan.get("temperature") if plan else None,
        )
    if target_s is None or target_r is None:
        return {}
    target_s = _duct_overrun_floor(sample, target_s, s_bounds[0], s_bounds[1])
    curr_spd = sample.get("supply_speed")
    up_step = (
        AUTO_FAN_SAFETY_STEP
        if (pump_on or target_s > (curr_spd or 0) + 5)
        else AUTO_FAN_SLEW_STEP
    )
    return {
        "supply_fan": _slew_fan(
            raw,
            "supply_fan_request",
            target_s,
            s_bounds[0],
            s_bounds[1],
            up_step=up_step,
            down_step=AUTO_FAN_SLEW_STEP,
        ),
        "return_fan": _slew_fan(
            raw, "return_fan_request", target_r, r_bounds[0], r_bounds[1]
        ),
    }


def fan_commands(raw, gear, options, *, sample=None, plan=None, pump_on=False):
    """Return supply and return fan percentage targets for auto or fixed gear mode."""
    if raw.get("air_quality_fan_regulation_active"):
        return {}
    if sample is not None and sample.get("fan_mode") == FAN_AUTO:
        return _auto_fan_commands(raw, options, sample, plan, pump_on)
    result = {}
    for name in ("supply_fan", "return_fan"):
        bounds = fan_bounds(raw, name, options)
        if bounds is None:
            return {}
        low, high = bounds
        raw_low = raw.get(f"min_{name}_set_value", low)
        result[name] = max(low, gear_speeds(raw_low, high)[int(gear) - 1])
    return result


def profile_inputs(options, raw, profile, presence):
    profile = profile or profile_for(raw.get("unit_status"))
    people = PEOPLE[profile]
    if presence or (presence is None and "occupied_entity" in options):
        people = max(people, PEOPLE[PRESET_COMFORT])
    nominal, maximum, _ = airflow_limits(options)
    speeds = {gear: fan_commands(raw, gear, options) for gear in (1, 2, 3)}

    return {
        "people": people,
        "occupied": bool(people),
        **ratings(options),
        "nominal_air_flow_m3h": nominal,
        "maximum_air_flow_m3h": maximum,
        "required_fresh_air_m3h": max(
            options.get("minimum_fresh_air_m3h", BASE_FLOW), PER_PERSON * people
        ),
        "steam_control": bool(raw.get("en_humidification"))
        and bool(raw.get("en_hum_reg_msk"))
        and not raw.get("msk_dehum_img"),
        "mix_control": bool(raw.get("en_mix_damp")),
        "recovery_control": bool(raw.get("en_heat_exchg"))
        and bool(raw.get("do_heat_exchg_do1_val")),
        "damper_position": raw.get("mix_damper_request"),
        **{f"speed_{gear}": v["supply_fan"] for gear, v in speeds.items() if v},
        **{f"wet_speed_{gear}": v["return_fan"] for gear, v in speeds.items() if v},
    }


def wet_flow(sample, gear, speed=None):
    current = sample.get("wet_speed")
    planned = speed if valid(speed, 1, 100) else sample.get(f"wet_speed_{int(gear)}")
    measured = sample.get("wet_flow_m3h")
    if valid(measured, 0, 100000):
        if valid(current, 1, 100) and valid(planned, 1, 100):
            return measured * planned / current
        return measured
    eff_speed = planned or current
    exhaust = sample.get("rated_wet_flow_m3h")
    if valid(exhaust, 1, 100000) and valid(eff_speed, 1, 100):
        return exhaust * eff_speed / 100
    return None


def rated_supply_flow(nominal, speed):
    """Estimate m³/h at a percentage of the nominal supply fan speed."""
    if valid(nominal, 1, 100000) and valid(speed, 1, 100):
        return nominal * speed / 100
    return None


def supply_flow(sample, gear, speed=None):
    """Measured total flow takes priority. Project changes using fan speed."""
    measured = sample.get("air_flow_m3h")
    nominal = sample.get("nominal_air_flow_m3h")
    current = sample.get("supply_speed")
    planned = speed if valid(speed, 1, 100) else sample.get(f"speed_{int(gear)}")
    if valid(measured, 1, 100000):
        if valid(current, 1, 100) and valid(planned, 1, 100):
            return measured * planned / current
        return measured
    return rated_supply_flow(nominal, planned or current)


@dataclass(frozen=True, slots=True)
class Mixing:
    flow: float
    capacity: float
    required: float
    minimum: int
    maximum: int
    recovery: float
    adjustable: bool
    wet: float | None = None
    efficiency: float = RECOVERY_EFFECTIVENESS
    per_percent: float | None = None

    def fresh(self, opening):
        if self.per_percent is None:
            return min(self.capacity, self.flow * opening / 100)
        return min(self.capacity, self.flow, self.per_percent * opening)


def mixing(sample, gear, *, supply_speed=None, wet_speed=None):
    nominal = sample.get("nominal_air_flow_m3h")
    if not sample.get("mix_control") or not valid(nominal, 1, 100000):
        return None
    flow = supply_flow(sample, gear, supply_speed)
    if not flow:
        return None
    required = sample["required_fresh_air_m3h"]
    capacity = _effective_max_flow(sample, nominal) / 6
    minimum = ceil(required * 100 / flow) if required <= capacity else MAX_OPENING
    maximum = min(MAX_OPENING, floor(100 * capacity / flow))
    measured = sample.get("fresh_air_m3h")
    position = sample.get("damper_position")
    per_percent = None
    # Correct under-delivery only. Never count an estimate as measured airflow.
    if valid(measured, 0, 100000) and valid(position, 1, MAX_OPENING):
        per_percent = measured / position if measured >= 1 else 0
        current = sample.get("supply_speed")
        planned = (
            supply_speed
            if valid(supply_speed, 1, 100)
            else sample.get(f"speed_{int(gear)}")
        )
        if valid(current, 1, 100) and valid(planned, 1, 100):
            per_percent *= planned / current
        if per_percent > 0:
            maximum = min(maximum, floor(capacity / per_percent))
        minimum = max(
            minimum,
            ceil(required / per_percent) if per_percent > 0 else MAX_OPENING,
        )
    co2 = sample.get("co2")
    target = co2_limit(sample)
    if sample.get("co2_boost_until") or (valid(co2, 300, 20000) and co2 > target + 50):
        minimum = MAX_OPENING
    recovery = sample.get("recovery_percent")
    return Mixing(
        flow,
        capacity,
        required,
        min(maximum, minimum),
        maximum,
        recovery if valid(recovery, 0, 100) else 0,
        sample.get("recovery_control", False),
        wet_flow(sample, gear, wet_speed),
        sample.get("recovery_efficiency_pct", RECOVERY_EFFECTIVENESS * 100) / 100,
        per_percent,
    )


def ventilation_gear(sample, gear):
    """Raise paired fan speed only when the mixer cannot deliver the floor."""
    if not sample.get(f"speed_{int(gear)}"):
        return gear
    limit = min(sample["max_gear"], sample["previous_gear"] + 1)
    while gear < limit and (mix := mixing(sample, gear)):
        low_delivery = (
            valid(sample.get("fresh_air_m3h"), 0, mix.required - 0.01)
            and sample.get("damper_position") == mix.maximum
        )
        if not low_delivery and mix.fresh(mix.maximum) >= min(
            mix.capacity, mix.required
        ):
            break
        if not sample.get(f"speed_{gear + 1}"):
            break
        gear += 1
    return gear


@dataclass(frozen=True, slots=True)
class Exchange:
    opening: int
    recovery: float
    delta_t: float
    delta_w: float
    fresh: float
    leak_t: float = 0
    leak_w: float = 0


def exchange(mix, air, ratio, outside, ambient, *, target, humidity, live=False):
    """Minimize residual sensible and latent load per kg of mixed air.

    Enumerate whole-percent outdoor openings. For each, the optimum recovery
    fraction is the one closest to the temperature goal within travel limits.
    """
    dt = outside - air
    error = target - air
    dw = 0 if ambient is None else ambient - ratio
    if humidity <= 0:
        low = -1e9
        high = humidity_ratio(target, 65) - ratio
    else:
        low = humidity_ratio(target, max(1, humidity - 3)) - ratio
        high = humidity_ratio(target, min(100, humidity + 3)) - ratio
    travel = (5 if live else 100) if mix.adjustable else 0
    lower = max(0, mix.recovery - travel)
    upper = min(100, mix.recovery + travel)

    # Unbalanced exhaust draws outdoor air directly through the envelope.
    # Only the intake passing through the core can exchange heat.
    wet = mix.wet
    outside_w = min(ratio, humidity_ratio(outside, 100)) if ambient is None else ambient
    limit = (
        capacity_flow(mix.capacity, wet, outside_w, ratio)
        if wet is not None
        else mix.capacity
    )

    def evaluate(opening):
        fresh = mix.fresh(opening)
        incoming = max(fresh, wet) if wet is not None else fresh
        desired = (incoming - error * mix.flow / dt) / mix.efficiency if dt else 0
        best = 100 * desired / fresh if fresh else 0
        recovery = clamp(round(best), lower, upper)
        transferred = mix.efficiency * min(limit, fresh * recovery / 100)
        change = (incoming - transferred) * dt / mix.flow
        moisture = incoming * dw / mix.flow
        latent = max(0, low - moisture, moisture - high)
        imbalance = abs(fresh - wet) / mix.flow if wet is not None else 0
        cost = 1.006 * abs(error - change) + 2.501 * latent + imbalance
        return round(cost, 4), opening, recovery

    _, opening, recovery = min(evaluate(o) for o in range(mix.minimum, mix.maximum + 1))
    fresh = mix.fresh(opening)
    core = min(fresh, fresh * recovery / 100)
    if wet is None or ambient is None:
        # Without outdoor humidity use sensible exchange only.
        leak = 0 if wet is None else max(0, wet - fresh) / mix.flow
        return Exchange(
            opening,
            recovery,
            (fresh - min(limit, core) * mix.efficiency) * dt / mix.flow,
            dw * fresh / mix.flow,
            fresh,
            leak * dt,
        )
    flow = Flow(mix.flow, wet, core, fresh - core)
    room = Air(air, ratio)
    _, mixed, _, _ = mix_streams(
        flow, mix.efficiency, Air(outside, outside_w), room, room
    )
    leak = max(0, -flow.imbalance) / mix.flow
    return Exchange(
        opening,
        recovery,
        mixed.t - air,
        mixed.w - ratio,
        fresh,
        leak * dt,
        leak * dw,
    )


def live_mix(sample, plan):
    mix = mixing(
        sample,
        plan["fan_gear"],
        supply_speed=plan.get("supply_speed"),
        wet_speed=plan.get("return_speed"),
    )
    if mix is None:
        return None
    outside = sample["outdoor_temperature"]
    rh = sample.get("outdoor_humidity")
    air = sample["temperature"]
    target = (
        air if sample.get("hvac_mode") in ("off", "fan_only") else plan["temperature"]
    )
    return exchange(
        mix,
        air,
        humidity_ratio(air, sample["humidity"]),
        outside,
        humidity_ratio(outside, rh) if valid(rh, 1, 100) else None,
        target=target,
        humidity=plan["humidity"],
        live=True,
    )


def steam_fraction(rh, goal, target_rh, outdoor):
    if target_rh <= 0:
        return 0.0
    deficit = target_rh - rh
    if outdoor and outdoor.delta_w > 0:
        deficit -= outdoor.delta_w * 100 / humidity_ratio(goal, 100)
    # Allow small sensor fluctuations before adding steam.
    return clamp((deficit - 0.5) / 10, 0, 1)


def flow_diagnostics(sample, gear, opening, *, supply_speed=None, wet_speed=None):
    mix = mixing(sample, gear, supply_speed=supply_speed, wet_speed=wet_speed)
    if opening is None or mix is None:
        return {}
    measured = sample.get("fresh_air_m3h")
    estimated = mix.fresh(opening)
    delivered = measured if valid(measured, 0, 100000) else estimated
    return {
        "people": sample["people"],
        "nominal_air_flow_m3h": sample["nominal_air_flow_m3h"],
        "maximum_air_flow_m3h": sample.get("maximum_air_flow_m3h"),
        "supply_flow_m3h": round(mix.flow, 1),
        "wet_flow_m3h": round(mix.wet, 1) if mix.wet is not None else None,
        "wet_flow_measured": valid(sample.get("wet_flow_m3h"), 0, 100000),
        "air_balance_m3h": (
            round(delivered - mix.wet, 1) if mix.wet is not None else None
        ),
        "recirculation_m3h": round(max(0, mix.flow - delivered), 1),
        "outdoor_capacity_m3h": round(mix.capacity, 1),
        "damper_limit_percent": mix.maximum,
        "measured_over_capacity": valid(measured, 0, 100000)
        and measured > mix.capacity,
        "required_fresh_air_m3h": mix.required,
        "estimated_fresh_air_m3h": round(estimated, 1),
        "fresh_air_measured": valid(measured, 0, 100000),
        "supply_flow_measured": valid(sample.get("air_flow_m3h"), 1, 100000),
        "fresh_air_limit_m3h": round(mix.fresh(mix.maximum), 1),
        "fresh_air_shortfall_m3h": round(max(0, mix.required - delivered), 1),
        "outdoor_humidity_available": valid(sample.get("outdoor_humidity"), 1, 100),
    }
