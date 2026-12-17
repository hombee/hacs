"""Single-zone outdoor air balance and mixed-air conditioning demand."""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil, floor

from ..const import PRESET_COMFORT, PRESET_COMFORT_PLUS, PRESET_ECONOMY
from .model import clamp, valid
from .plant import MAX_OPENING, RATINGS, Air, Flow, capacity_flow, mix_streams
from .psychrometrics import humidity_ratio

PLAN_SECONDS = 300
MIXER = "mix_damper_manual_override"
PEOPLE = {PRESET_ECONOMY: 0, PRESET_COMFORT: 3, PRESET_COMFORT_PLUS: 10}
# Local planning defaults, independent of programmed controller targets.
BASE_FLOW = 30
PER_PERSON = 20
RECOVERY_EFFECTIVENESS = 0.75


def ventilation_changed(sample, previous):
    """Refresh the plan when occupancy, sensor availability or boost hold changes."""
    diag = previous.get("diagnostics", {})
    available = sample["co2"] is not None
    return (
        diag.get("people", sample["people"]) != sample["people"]
        or diag.get("co2_available", available) != available
        or (diag.get("mode") == "co2_boost_hold" and not sample["co2_boost_until"])
    )


def profile_for(status):
    return {12: PRESET_ECONOMY, 14: PRESET_COMFORT_PLUS}.get(status, PRESET_COMFORT)


def fan_curve(value):
    """Three commissioned percentages, independent of PLC program speeds."""
    try:
        curve = tuple(int(v) for v in value.split(","))
    except ValueError, AttributeError:
        return None
    if len(curve) == 3 and 0 < curve[0] <= curve[1] <= curve[2] <= 100:
        return curve
    return None


def fan_commands(raw, gear, options):
    result = {}
    if raw.get("air_quality_fan_regulation_active"):
        return result
    for name in ("supply_fan", "return_fan"):
        curve = fan_curve(options.get(name + "_curve"))
        if curve is None:
            return {}
        speed = curve[int(gear) - 1]
        if not (
            raw.get(f"en_{name}")
            and raw.get(f"do_{name}_do1_val")
            and raw.get(f"{name}_speed_regulation_active")
            and not raw.get(f"{name}_pressure_regulation_active")
            and not raw.get(f"{name}_airflow_regulation_active")
            and 0
            < raw.get(f"min_{name}_set_value", 0)
            <= speed
            <= raw.get(f"max_{name}_set_value", 0)
            <= 100
        ):
            return {}
        result[name] = speed
    return result


def profile_inputs(options, raw, profile, presence):
    profile = profile or profile_for(raw.get("unit_status"))
    people = PEOPLE[profile]
    if presence or (presence is None and "occupied_entity" in options):
        people = max(people, PEOPLE[PRESET_COMFORT])
    selected = options.get("direct_outputs", ())
    rating = RATINGS.get(options.get("air_model"))
    speeds = (
        {gear: fan_commands(raw, gear, options) for gear in (1, 2, 3)}
        if "fans" in selected
        else {}
    )

    return {
        "people": people,
        "occupied": bool(people),
        "air_model": options.get("air_model"),
        "nominal_air_flow_m3h": options.get(
            "nominal_air_flow_m3h", rating.supply if rating else None
        ),
        "required_fresh_air_m3h": max(
            options.get("minimum_fresh_air_m3h", BASE_FLOW), PER_PERSON * people
        ),
        "steam_control": "humidifier" in selected
        and bool(raw.get("en_humidification"))
        and bool(raw.get("en_hum_reg_msk"))
        and not raw.get("msk_dehum_img"),
        "mix_control": "mix_damper" in selected and bool(raw.get("en_mix_damp")),
        "recovery_control": "heat_exchanger" in selected
        and bool(raw.get("en_heat_exchg"))
        and bool(raw.get("do_heat_exchg_do1_val")),
        "damper_position": raw.get("mix_damper_request"),
        **{f"speed_{gear}": v["supply_fan"] for gear, v in speeds.items() if v},
        **{f"wet_speed_{gear}": v["return_fan"] for gear, v in speeds.items() if v},
    }


def wet_flow(sample, gear):
    current = sample.get("wet_speed")
    planned = sample.get(f"wet_speed_{int(gear)}")
    measured = sample.get("wet_flow_m3h")
    if valid(measured, 0, 100000):
        if valid(current, 1, 100) and valid(planned, 1, 100):
            return measured * planned / current
        return measured
    rating = RATINGS.get(sample.get("air_model"))
    speed = planned or current
    if rating and valid(speed, 1, 100):
        return rating.exhaust * speed / 100
    return None


def supply_flow(sample, gear):
    """Measured total flow takes priority. Project changes using fan speed."""
    measured = sample.get("air_flow_m3h")
    nominal = sample.get("nominal_air_flow_m3h")
    current = sample.get("supply_speed")
    planned = sample.get(f"speed_{int(gear)}")
    if valid(measured, 1, 100000):
        if valid(current, 1, 100) and valid(planned, 1, 100):
            return measured * planned / current
        return measured
    speed = planned or current
    if valid(nominal, 1, 100000) and valid(speed, 1, 100):
        return nominal * speed / 100
    return None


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


def mixing(sample, gear):
    nominal = sample.get("nominal_air_flow_m3h")
    if not sample.get("mix_control") or not valid(nominal, 1, 100000):
        return None
    flow = supply_flow(sample, gear)
    if not flow:
        return None
    required = sample["required_fresh_air_m3h"]
    capacity = nominal / 6
    minimum = ceil(required * 100 / flow) if required <= capacity else MAX_OPENING
    maximum = min(MAX_OPENING, floor(100 * capacity / flow))
    measured = sample.get("fresh_air_m3h")
    position = sample.get("damper_position")
    per_percent = None
    # Correct under-delivery only. Never count an estimate as measured airflow.
    if valid(measured, 0, 100000) and valid(position, 1, MAX_OPENING):
        per_percent = measured / position if measured >= 1 else 0
        current = sample.get("supply_speed")
        planned = sample.get(f"speed_{int(gear)}")
        if valid(current, 1, 100) and valid(planned, 1, 100):
            per_percent *= planned / current
        if per_percent > 0:
            maximum = min(maximum, floor(capacity / per_percent))
        minimum = max(
            minimum,
            ceil(required / per_percent) if per_percent > 0 else MAX_OPENING,
        )
    co2 = sample.get("co2")
    target = sample.get("co2_target", 900)
    hint = (sample.get("autopilot") or {}).get("co2")
    if valid(hint, 400, target):
        target = hint
    if sample.get("co2_boost_until") or (valid(co2, 300, 20000) and co2 > target + 50):
        minimum = MAX_OPENING
    recovery = sample.get("recovery_percent")
    rating = RATINGS.get(sample.get("air_model"))
    return Mixing(
        flow,
        capacity,
        required,
        min(maximum, minimum),
        maximum,
        recovery if valid(recovery, 0, 100) else 0,
        sample.get("recovery_control", False),
        wet_flow(sample, gear),
        rating.effectiveness if rating else RECOVERY_EFFECTIVENESS,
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
        if not sample.get(f"speed_{gear+1}"):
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
    mix = mixing(sample, plan["fan_gear"])
    if mix is None:
        return None
    outside = sample["outdoor_temperature"]
    rh = sample.get("outdoor_humidity")
    air = sample["temperature"]
    return exchange(
        mix,
        air,
        humidity_ratio(air, sample["humidity"]),
        outside,
        humidity_ratio(outside, rh) if valid(rh, 1, 100) else None,
        target=plan["temperature"],
        humidity=plan["humidity"],
        live=True,
    )


def steam_fraction(rh, goal, target_rh, outdoor):
    deficit = target_rh - rh
    if outdoor and outdoor.delta_w > 0:
        deficit -= outdoor.delta_w * 100 / humidity_ratio(goal, 100)
    # Allow small sensor fluctuations before adding steam.
    return clamp((deficit - 0.5) / 10, 0, 1)


def flow_diagnostics(sample, gear, opening):
    mix = mixing(sample, gear)
    if opening is None or mix is None:
        return {}
    measured = sample.get("fresh_air_m3h")
    estimated = mix.fresh(opening)
    delivered = measured if valid(measured, 0, 100000) else estimated
    return {
        "people": sample["people"],
        "nominal_air_flow_m3h": sample["nominal_air_flow_m3h"],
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
