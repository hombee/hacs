"""Single-zone outdoor air balance, continuous fan control, and mixed-air demand."""

from __future__ import annotations

from dataclasses import dataclass, replace
from math import ceil, floor

from ..const import FAN_AUTO, PRESET_COMFORT, PRESET_COMFORT_PLUS, PRESET_ECONOMY
from .airflow import EXHAUST, SUPPLY, fan, flow_evidence
from .fan_pressure import thermal_floor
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
FAN_KEYS = ("supply_fan_manual_override", "return_fan_manual_override")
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
    options = options or {}
    curve = options.get("supply_fan_curve")
    nominal_opt = curve[-1][1] if curve else options.get("nominal_air_flow_m3h")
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
    options = options or {}
    _, maximum, ratio = airflow_limits(options)
    stream = SUPPLY if name == "supply_fan" else EXHAUST
    bank = fan(options, stream)
    total_return = stream == EXHAUST and options.get("fan_topology") == "balanced"
    if maximum and (
        options.get(f"{stream}_fan_curve") or (total_return and bank.points)
    ):
        target = maximum if stream == SUPPLY or total_return else bank.flow(100) * ratio
        cap = floor(bank.speed(target) + 1e-9)
    else:
        cap = floor(100.0 * ratio + 1e-9)
    high = max(low, min(high, cap))
    low = bank.floor(options.get(f"minimum_{stream}_flow_m3h"), low, high)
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
    """Map a continuous supply speed percentage to the closest fan gear (1..3)."""
    speeds = [
        (gear, sample.get(f"speed_{gear}"))
        for gear in (1, 2, 3)
        if valid(sample.get(f"speed_{gear}"), 1, 100)
    ]
    if not speeds or not valid(speed, 1, 100):
        return int(sample.get("fan_gear", 2))
    return min(speeds, key=lambda pair: abs(pair[1] - speed))[0]


def _reachable(speed, bounds, up_step):
    if not valid(speed, *bounds):
        return bounds
    return (
        max(bounds[0], round(speed - AUTO_FAN_SLEW_STEP)),
        min(bounds[1], round(speed + up_step)),
    )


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
        bank = fan(sample, SUPPLY)
        single_pass = sample.get("fan_topology") == "balanced" and not sample.get(
            "mix_control"
        )
        target_supply = required if single_pass else target_oa * 100 / MAX_OPENING
        measured_oa = sample.get("fresh_air_m3h")
        damper = sample.get("damper_position")
        current = bank.flow(sample.get("supply_speed"))
        if (
            not single_pass
            and valid(measured_oa, 0, 100000)
            and valid(damper, 1, MAX_OPENING)
            and current
        ):
            if measured_oa:
                target_supply = max(
                    target_supply,
                    target_oa * current * damper / (measured_oa * MAX_OPENING),
                )
            else:
                s_iaq = s_max
        s_iaq = bank.floor(min(target_supply, 100000), s_iaq, s_max)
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
    """Balance the return bank against supply or outdoor intake per topology."""
    bank = fan(sample, EXHAUST)
    flow = supply_flow(sample, 2, s_floor)
    if sample.get("fan_topology") == "balanced":
        target = flow
    else:
        target = sample.get("required_fresh_air_m3h", BASE_FLOW)
        nominal = sample.get("nominal_air_flow_m3h")
        if co2_active and flow and valid(nominal, 1, 100000):
            target = min(
                _effective_max_flow(sample, nominal) / 6, flow * MAX_OPENING / 100
            )
    speed = bank.speed(target) if target else None
    return int(clamp(round(speed) if speed is not None else s_floor, r_min, r_max))


def _pump_on_supply_speed(
    sample, *, s_min, s_floor, s_max, return_speed, pump, outdoor_rh
):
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
    inlet = sample.get("coil_inlet_temperature")
    if valid(inlet, -40, 70):
        mixed = Air(inlet, min(mixed.w, humidity_ratio(inlet, 100)))
    safe_margin = eff_pump.duct_margin
    load = sample.get("fan_load", 1.0)
    current = sample.get("supply_speed")
    best_safe = best_fallback = None
    for s in range(s_floor, s_max + 1):
        flow = supply_flow(sample, 2, s)
        if not flow:
            continue
        p_s = replace(eff_pump, flow=flow)
        leaving = p_s.leaving(mixed, load)
        headroom = (
            (p_s.high - safe_margin) - leaving.t
            if p_s.heating
            else leaving.t - (p_s.low + safe_margin)
        )
        # Weight the potential COP gain by forecast delivery. A binary
        # start alone cannot justify paying for full-speed ventilation.
        total_kw = fan_power_kw(sample, s, return_speed(s)) + load * p_s.electric_kw(
            outside, 1.0, outdoor_rh=outdoor_rh
        )
        # Soft acoustic preference among thermally safe choices. Avoid
        # chasing small COP gains at high speed or hunting between setpoints.
        motion = abs(s - current) if valid(current, 1, 100) else 0
        score = total_kw + 0.12 * (s / 100) ** 4 + 0.001 * motion
        if headroom >= 0:
            cand = (score, s)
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
    sample, *, s_min, s_floor, s_max, return_speed, pump, outdoor_rh, target_temp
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
            ) + fan_power_kw(sample, 80, return_speed(80))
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
            cand = (fan_power_kw(sample, s, return_speed(s)) - q_free_kw / cop_ref, s)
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


def _operating_bounds(data, supply, exhaust):
    """Intersect the actual delivery curves with both banks' speed windows.

    A total-return installation must be able to return the full supply, including
    recirculation. Apply the same constraint during ramps and at steady state.
    """
    s_min, s_max = supply
    r_min, r_max = exhaust
    supply_bank = fan(data, SUPPLY)
    return_bank = fan(data, EXHAUST)
    s_min = supply_bank.floor(data.get("minimum_supply_flow_m3h"), s_min, s_max)
    r_min = return_bank.floor(data.get("minimum_exhaust_flow_m3h"), r_min, r_max)
    _, cap, _ = airflow_limits(data)
    # A nominal design point alone does not impose a building flow limit.
    capped = data.get("maximum_flow_configured", "maximum_air_flow_m3h" in data)
    balanced = data.get("fan_topology") == "balanced"
    if capped and cap:
        s_max = supply_bank.ceiling(cap, s_max)
        if balanced:
            r_max = return_bank.ceiling(cap, r_max)
    if balanced:
        lower, upper = return_bank.flow(r_min), return_bank.flow(r_max)
        if lower is not None and upper is not None and supply_bank.measured is not None:
            if not lower <= supply_bank.measured <= upper:
                return None
        elif lower is not None and upper is not None and supply_bank.points:
            speed = supply_bank.speed(upper)
            if speed is None or supply_bank.flow(s_max) < lower - 1e-9:
                return None
            s_max = min(s_max, floor(speed + 1e-9))
            s_min = supply_bank.floor(lower, s_min, supply[1])
    if s_min > s_max or r_min > r_max:
        return None
    return (s_min, s_max), (r_min, r_max)


def _sample_bounds(sample):
    supply = sample.get("supply_fan_min"), sample.get("supply_fan_max")
    exhaust = sample.get("return_fan_min"), sample.get("return_fan_max")
    if all(
        valid(low, 1, 100) and valid(high, low, 100) for low, high in (supply, exhaust)
    ):
        return supply, exhaust
    return None


def _ramp_bounds(sample, limits, supply_speed, return_speed, up_step):
    supply = _reachable(supply_speed, limits[0], up_step)
    exhaust = _reachable(return_speed, limits[1], AUTO_FAN_SLEW_STEP)
    return _operating_bounds(sample, supply, exhaust)


def airflow_conflict(sample):
    """Distinguish unavailable fan control from incompatible active limits."""
    bounds = _sample_bounds(sample)
    if not bounds:
        return False
    limits = _operating_bounds(sample, *bounds)
    if not limits:
        return True
    return (
        sample.get("fan_mode") == FAN_AUTO
        and sample.get("fan_topology") == "balanced"
        and _ramp_bounds(
            sample,
            limits,
            sample.get("supply_speed"),
            sample.get("wet_speed"),
            AUTO_FAN_SAFETY_STEP,
        )
        is None
    )


def _verify_balanced_pair(sample, targets, limits):
    """Match both commands under the same evidence, including mixer travel."""
    supply, exhaust = targets
    if not all(valid(v, *bounds) for v, bounds in zip(targets, limits, strict=True)):
        raise ValueError("fan_limits_changed")
    # Allow one whole-percent command step for feedback quantization.
    matched = _balanced_return_speed(sample, supply, False, *limits[1])
    if abs(exhaust - matched) > 1:
        raise ValueError("fan_balance_changed")
    total = supply_flow(sample, 2, supply)
    returned = wet_flow(sample, 2, exhaust)
    if total is None or returned is None:
        return
    if sample.get("mix_control") and not valid(
        sample.get("nominal_air_flow_m3h"), 1, 100000
    ):
        # Even with no rated capacity, HR414 cannot admit more than 16%.
        feasible = total * (1 - MAX_OPENING / 100) <= returned
    else:
        feasible = mixing(sample, 2, supply_speed=supply, wet_speed=exhaust) is not None
    if not feasible:
        raise ValueError("fan_balance_changed")


def verify_fan_speed(sample, key, value, *, fan_targets=None):
    """Veto a journaled fan command if the latest projected bounds exclude it."""
    if key not in FAN_KEYS:
        return
    bounds = _sample_bounds(sample)
    limits = _operating_bounds(sample, *bounds) if bounds else None
    if limits and sample.get("fan_mode") == FAN_AUTO:
        limits = _ramp_bounds(
            sample,
            limits,
            sample.get("supply_speed"),
            sample.get("wet_speed"),
            AUTO_FAN_SAFETY_STEP,
        )
    if not limits or not valid(value, *limits[FAN_KEYS.index(key)]):
        raise ValueError("fan_limits_changed")
    if sample.get("fan_topology") == "balanced":
        targets = {**(fan_targets or {}), key: value}
        pair = (
            targets.get(FAN_KEYS[0], sample.get("supply_speed")),
            targets.get(FAN_KEYS[1], sample.get("wet_speed")),
        )
        _verify_balanced_pair(sample, pair, limits)


def continuous_fan_speeds(
    sample, *, pump_on=False, pump=None, outdoor_rh=None, target_temp=None
):
    """Compute energy-optimal continuous (supply_pct, return_pct) for HAI auto mode."""
    bounds = _sample_bounds(sample)
    if not bounds or not (limits := _operating_bounds(sample, *bounds)):
        return None, None
    (s_min, s_max), (r_min, r_max) = limits
    s_floor, co2_active = _iaq_co2_floor(sample, s_min, s_max)

    def return_speed(speed):
        return _balanced_return_speed(sample, speed, co2_active, r_min, r_max)

    if pump_on:
        s_opt = _pump_on_supply_speed(
            sample,
            s_min=s_min,
            s_floor=s_floor,
            s_max=s_max,
            return_speed=return_speed,
            pump=pump,
            outdoor_rh=outdoor_rh,
        )
    else:
        s_opt = _pump_off_supply_speed(
            sample,
            s_min=s_min,
            s_floor=s_floor,
            s_max=s_max,
            return_speed=return_speed,
            pump=pump,
            outdoor_rh=outdoor_rh,
            target_temp=target_temp,
        )
    if not pump_on and sample.get("hvac_mode") == "fan_only":
        s_opt = max(s_opt, sample.get("filter_test_floor", 0))
    s_opt = _duct_overrun_floor(sample, s_opt, s_min, s_max)
    supply = int(clamp(s_opt, s_min, s_max))
    exhaust = _paired_exhaust(
        sample, supply, return_speed(supply), limits[1], target_temp
    )
    return supply, exhaust


def _auto_fan_commands(raw, sample, plan, pump_on, limits):
    s_bounds, _ = limits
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

    def feedback(key):
        value = raw.get(key)
        return value / 10 if valid(value, 0, 1000) else None

    feasible = _ramp_bounds(
        sample,
        limits,
        feedback("supply_fan_request"),
        feedback("return_fan_request"),
        up_step,
    )
    if not feasible and up_step < AUTO_FAN_SAFETY_STEP:
        feasible = _ramp_bounds(
            sample,
            limits,
            feedback("supply_fan_request"),
            feedback("return_fan_request"),
            AUTO_FAN_SAFETY_STEP,
        )
    if not feasible:
        return {}
    s_range, r_range = feasible
    supply = int(clamp(target_s, *s_range))
    if sample.get("fan_topology") == "balanced":
        target_r = _balanced_return_speed(sample, supply, False, *r_range)
    else:
        target_r = _paired_exhaust(
            sample, supply, target_r, r_range, plan.get("temperature") if plan else None
        )
    return {"supply_fan": supply, "return_fan": int(clamp(target_r, *r_range))}


def _fixed_speeds(data, gear, s_bounds, r_bounds):
    """Use the same flow floors for fixed-gear forecasts and live commands."""
    supply = gear_speeds(*s_bounds)[gear - 1]
    if data.get("fan_topology") == "balanced":
        exhaust = _balanced_return_speed(data, supply, False, *r_bounds)
    else:
        exhaust = gear_speeds(*r_bounds)[gear - 1]
    return supply, exhaust


def projected_gears(sample):
    """Refresh commissioned fixed speeds after applying local flow corrections."""
    bounds = _sample_bounds(sample)
    if not bounds or not (limits := _operating_bounds(sample, *bounds)):
        return {}
    supply, exhaust = limits
    result = {}
    for gear in (1, 2, 3):
        result[f"speed_{gear}"], result[f"wet_speed_{gear}"] = _fixed_speeds(
            sample, gear, supply, exhaust
        )
    return result


def fan_commands(raw, gear, options, *, sample=None, plan=None, pump_on=False):
    """Return supply and return fan percentage targets for auto or fixed gear mode."""
    s_bounds = fan_bounds(raw, "supply_fan", options)
    r_bounds = fan_bounds(raw, "return_fan", options)
    if s_bounds is None or r_bounds is None:
        return {}
    data = sample if sample is not None else options or {}
    if sample is not None and sample.get("fan_mode") == FAN_AUTO:
        s_bounds = thermal_floor(raw, sample, "supply", s_bounds, pump_on)
        r_bounds = thermal_floor(raw, sample, "return", r_bounds, pump_on)
    limits = _operating_bounds(data, s_bounds, r_bounds)
    if not limits:
        return {}
    if sample is not None and sample.get("fan_mode") == FAN_AUTO:
        return _auto_fan_commands(raw, sample, plan, pump_on, limits)
    supply, exhaust = _fixed_speeds(data, int(gear), *limits)
    return {"supply_fan": supply, "return_fan": exhaust}


def profile_inputs(options, raw, profile, presence):
    profile = profile or profile_for(raw.get("unit_status"))
    equipment = ratings(options)
    comfort = int(equipment.get("occupants", PEOPLE[PRESET_COMFORT]))
    people = comfort if profile == PRESET_COMFORT else PEOPLE[profile]
    if profile == PRESET_COMFORT_PLUS:
        people = max(people, comfort)
    if presence or (presence is None and "occupied_entity" in options):
        people = max(people, comfort, 1)
    nominal, maximum, _ = airflow_limits(options)
    speeds = {gear: fan_commands(raw, gear, options) for gear in (1, 2, 3)}

    return {
        "people": people,
        "occupied": bool(people),
        **equipment,
        "fan_topology": options.get("fan_topology", "wet_exhaust"),
        **{
            key: options[key]
            for key in ("supply_fan_curve", "exhaust_fan_curve")
            if options.get(key)
        },
        "nominal_air_flow_m3h": nominal,
        "maximum_air_flow_m3h": maximum,
        "maximum_flow_configured": "maximum_air_flow_m3h" in options,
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
    """Projected HR417 bank flow. In balanced systems this includes dry return."""
    planned = speed if valid(speed, 1, 100) else sample.get(f"wet_speed_{int(gear)}")
    return fan(sample, EXHAUST).flow(planned or sample.get("wet_speed"))


def supply_flow(sample, gear, speed=None):
    """Measured total flow takes priority. Project changes using fan speed."""
    planned = speed if valid(speed, 1, 100) else sample.get(f"speed_{int(gear)}")
    return fan(sample, SUPPLY).flow(planned or sample.get("supply_speed"))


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
    balanced: bool = False
    fixed_intake: float | None = None
    wet_temperature: float | None = None

    def exhaust(self, fresh):
        """Only air rejected outdoors is available to the recovery core."""
        if self.wet is None or not self.balanced:
            return self.wet
        return max(0, self.wet - (self.flow - fresh))

    def fresh(self, opening):
        if self.fixed_intake is not None:
            return self.fixed_intake
        if self.per_percent is None:
            return min(self.capacity, self.flow * opening / 100)
        return min(self.capacity, self.flow, self.per_percent * opening)


def _paired_exhaust(sample, supply, fallback, bounds, target):
    """Match the wet bank to outdoor intake at the reachable supply speed.

    Start with the lowest reachable exhaust. Extra outdoor air is worthwhile
    only for IAQ, humidity or useful free conditioning. Recompute the outdoor
    path on each step of the ramp.
    """
    if (
        sample.get("fan_mode") != FAN_AUTO
        or sample.get("fan_topology") != "wet_exhaust"
    ):
        return fallback
    low, high = bounds
    mix = mixing(sample, 2, supply_speed=supply, wet_speed=low, paired=False)
    if not mix or mix.fixed_intake is not None or not mix.wet:
        return fallback
    goal = target if target is not None else sample.get("target_temperature")
    if not valid(goal, 5, 35) or not valid(sample.get("humidity"), 1, 100):
        return fallback
    # Minimize heat and humidity load first. Account for the unavoidable
    # exhaust even in Economy, then match the quantized damper command.
    plan = {"temperature": goal, "humidity": sample.get("target_humidity", 0)}
    desired = _live_exchange(sample, plan, mix)
    # Do not extract an unmet intake shortfall through the building envelope.
    speed = fan(sample, EXHAUST).speed(desired.fresh)
    return int(clamp(round(speed), low, high)) if speed is not None else fallback


def mixing(sample, gear, *, supply_speed=None, wet_speed=None, paired=True):
    nominal = sample.get("nominal_air_flow_m3h")
    balanced = sample.get("fan_topology") == "balanced"
    measured = sample.get("fresh_air_m3h")
    if (
        not balanced
        and not sample.get("mix_control")
        and not valid(measured, 0, 100000)
    ):
        return None
    flow = supply_flow(sample, gear, supply_speed)
    if not flow or (sample.get("mix_control") and not valid(nominal, 1, 100000)):
        return None
    required = sample.get("required_fresh_air_m3h", BASE_FLOW)
    recovery = sample.get("recovery_percent")
    mix = Mixing(
        flow,
        flow,
        required,
        0,
        0,
        recovery if valid(recovery, 0, 100) else 0,
        sample.get("recovery_control", False),
        wet_flow(sample, gear, wet_speed),
        sample.get("recovery_efficiency_pct", RECOVERY_EFFECTIVENESS * 100) / 100,
        balanced=balanced,
        wet_temperature=sample.get("wet_inlet_temperature"),
    )
    if not sample.get("mix_control"):
        # Balanced single-pass assumption for thermal prediction only.
        intake = min(flow, measured) if valid(measured, 0, 100000) else flow
        if balanced and mix.wet is not None and flow - intake > mix.wet:
            return None
        return replace(mix, fixed_intake=intake)
    capacity = _effective_max_flow(sample, nominal) / 6
    minimum = ceil(required * 100 / flow) if required <= capacity else MAX_OPENING
    maximum = min(MAX_OPENING, floor(100 * capacity / flow))
    position = sample.get("damper_position")
    per_percent = None
    # Correct under-delivery only. Never count an estimate as measured airflow.
    if valid(measured, 0, 100000) and valid(position, 1, MAX_OPENING):
        per_percent = measured / position if measured >= 1 else 0
        current = fan(sample, SUPPLY).flow(sample.get("supply_speed"))
        if current:
            per_percent *= flow / current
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
    if balanced and mix.wet is not None and mix.wet < flow:
        # Even with HR414 open, the dry recirculation cannot exceed total return.
        slope = flow / 100 if per_percent is None else per_percent
        deficit = flow - mix.wet
        if not slope or deficit > min(capacity, slope * maximum) + 1e-9:
            return None
        minimum = max(minimum, ceil(deficit / slope - 1e-9))
    if (
        paired
        and sample.get("fan_mode") == FAN_AUTO
        and sample.get("fan_topology") == "wet_exhaust"
        and wet_speed is not None
        and mix.wet
    ):
        # Match outdoor intake to the exhaust that can actually be commanded,
        # including a pressure floor or a slew-limited ramp. A ventilation
        # minimum or CO2 purge always wins over a closer balance.
        slope = flow / 100 if per_percent is None else per_percent
        if slope > 0:
            maximum = min(maximum, max(minimum, round(mix.wet / slope)))
            minimum = maximum
    return replace(
        mix,
        capacity=capacity,
        minimum=min(maximum, minimum),
        maximum=maximum,
        per_percent=per_percent,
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
    # Do not project a current wet inlet measurement across the entire day.
    wet_t = mix.wet_temperature if live and valid(mix.wet_temperature, -40, 70) else air
    core_delta = (wet_t - outside) * mix.efficiency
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
    outside_w = min(ratio, humidity_ratio(outside, 100)) if ambient is None else ambient

    def streams(opening):
        fresh = mix.fresh(opening)
        wet = mix.exhaust(fresh)
        limit = (
            capacity_flow(mix.capacity, wet, outside_w, ratio)
            if wet is not None
            else mix.capacity
        )
        return fresh, wet, limit

    def evaluate(opening):
        fresh, wet, limit = streams(opening)
        incoming = max(fresh, wet) if wet is not None else fresh
        desired = (error * mix.flow - incoming * dt) / core_delta if core_delta else 0
        best = 100 * desired / fresh if fresh else 0
        recovery = clamp(round(best), lower, upper)
        transferred = min(limit, fresh * recovery / 100)
        change = (incoming * dt + transferred * core_delta) / mix.flow
        moisture = incoming * dw / mix.flow
        latent = max(0, low - moisture, moisture - high)
        imbalance = abs(fresh - wet) / mix.flow if wet is not None else 0
        cost = 1.006 * abs(error - change) + 2.501 * latent + imbalance
        return round(cost, 4), opening, recovery

    _, opening, recovery = min(evaluate(o) for o in range(mix.minimum, mix.maximum + 1))
    fresh, wet, limit = streams(opening)
    core = min(fresh, fresh * recovery / 100)
    if wet is None or ambient is None:
        # Without outdoor humidity use sensible exchange only.
        leak = 0 if wet is None else max(0, wet - fresh) / mix.flow
        return Exchange(
            opening,
            recovery,
            (fresh * dt + min(limit, core) * core_delta) / mix.flow,
            dw * fresh / mix.flow,
            fresh,
            leak * dt,
        )
    flow = Flow(mix.flow, wet, core, fresh - core)
    room = Air(air, ratio)
    _, mixed, _, _ = mix_streams(
        flow, mix.efficiency, Air(outside, outside_w), room, Air(wet_t, ratio)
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
    return _live_exchange(sample, plan, mix) if mix else None


def _live_exchange(sample, plan, mix):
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


def steam_fraction(rh, goal, target_rh, outdoor, *, occupied=True):
    if target_rh <= 0:
        return 0.0
    deficit = target_rh - rh
    if outdoor and outdoor.delta_w > 0:
        deficit -= outdoor.delta_w * 100 / humidity_ratio(goal, 100)
    # At zero modeled occupancy, start at a two-point deficit and ramp
    # twice as fast until the normal response takes over at 3.5 points.
    demand = deficit - 0.5
    if occupied is False:
        demand = min(demand, 2 * (deficit - 2))
    return clamp(demand / 10, 0, 1)


def flow_diagnostics(sample, gear, opening, *, supply_speed=None, wet_speed=None):
    mix = mixing(sample, gear, supply_speed=supply_speed, wet_speed=wet_speed)
    if opening is None or mix is None or mix.fixed_intake is not None:
        return {}
    measured = sample.get("fresh_air_m3h")
    estimated = mix.fresh(opening)
    delivered = measured if valid(measured, 0, 100000) else estimated
    wet = mix.exhaust(delivered)
    supply_meter, supply_source = flow_evidence(sample, SUPPLY, gear, supply_speed)
    return_meter, return_source = flow_evidence(sample, EXHAUST, gear, wet_speed)
    volume = sample.get("ventilated_volume_m3")
    return {
        "fan_topology": sample.get("fan_topology", "wet_exhaust"),
        "supply_ach": round(mix.flow / volume, 3) if volume else None,
        "outdoor_ach": round(delivered / volume, 3) if volume else None,
        "return_flow_m3h": round(mix.wet, 1) if mix.wet is not None else None,
        "return_flow_measured": return_source == "measured",
        "measured_return_flow_m3h": return_meter,
        "measured_supply_flow_m3h": supply_meter,
        "measured_fresh_air_m3h": measured if valid(measured, 0, 100000) else None,
        "supply_flow_source": supply_source,
        "return_flow_source": return_source,
        "people": sample["people"],
        "nominal_air_flow_m3h": sample["nominal_air_flow_m3h"],
        "maximum_air_flow_m3h": sample.get("maximum_air_flow_m3h"),
        "supply_flow_m3h": round(mix.flow, 1),
        "wet_flow_m3h": round(wet, 1) if wet is not None else None,
        "wet_flow_measured": not mix.balanced and return_source == "measured",
        "air_balance_m3h": (round(delivered - wet, 1) if wet is not None else None),
        "recirculation_m3h": round(max(0, mix.flow - delivered), 1),
        "outdoor_capacity_m3h": round(mix.capacity, 1),
        "damper_limit_percent": mix.maximum,
        "measured_over_capacity": valid(measured, 0, 100000)
        and measured > mix.capacity,
        "required_fresh_air_m3h": mix.required,
        "estimated_fresh_air_m3h": round(estimated, 1),
        "fresh_air_measured": valid(measured, 0, 100000),
        "supply_flow_measured": supply_source == "measured",
        "fresh_air_limit_m3h": round(mix.fresh(mix.maximum), 1),
        "fresh_air_shortfall_m3h": round(max(0, mix.required - delivered), 1),
        "outdoor_humidity_available": valid(sample.get("outdoor_humidity"), 1, 100),
    }
