"""Pure local supervisory control. Only the first local demand is actionable.

Approximate robust hybrid MPC via bounded beam search, with a five-minute
near horizon and quarter-hour tariffs. Offline, the tail can use hourly steps. Comfort
penalties use the worst of three simultaneous weather/load scenarios.
Power and cost are estimates, never a dispatch guarantee or proof of savings.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil, exp, floor

from .model import (
    AIR_TO_MASS,
    MASS_TO_AIR,
    clamp,
    correction,
    estimate,
    learned_parameters,
    valid,
)
from .plant import DENSITY, RATINGS, Air, Rating, fan_power
from .psychrometrics import dew_point, enthalpy, humidity_ratio, relative_humidity
from .pump import Pump, configured_pump
from .ventilation import (
    PLAN_SECONDS,
    Mixing,
    exchange,
    mixing,
    steam_fraction,
    supply_flow,
    ventilation_gear,
)

# Minutes, with all hourly tariff boundaries represented.
_STEPS = (5,) * 6 + (15,) * 6 + (60,) * 22
_REQUIRED = {
    "now": (0, 1e11),
    "temperature": (2, 45),
    "humidity": (1, 100),
    "outdoor_temperature": (-60, 65),
    "target_temperature": (5, 35),
    "target_humidity": (20, 80),
    "previous_temperature": (5, 35),
    "previous_humidity": (20, 80),
    "comfort_band": (0.1, 2),
}


def _get(data: dict, key: str, low: float, high: float, default=None):
    value = data.get(key)
    return value if valid(value, low, high) else default


def sample_fault(sample: dict) -> str | None:
    for key, (low, high) in _REQUIRED.items():
        if not valid(sample.get(key), low, high):
            return f"invalid_{key}"
    for key in ("fan_gear", "previous_gear", "min_gear", "max_gear"):
        value = sample.get(key)
        if not valid(value, 1, 3) or value != int(value):
            return f"invalid_{key}"
    if (
        max(sample["min_gear"], sample["previous_gear"], sample["fan_gear"])
        > sample["max_gear"]
        or sample["min_gear"] > sample["previous_gear"] + 1
    ):
        return "invalid_ventilation_range"
    if sample.get("heating") and sample.get("cooling"):
        return "conflicting_demands"
    if sample.get("window_open") is True:
        return "window_open"
    return None


def _profile_gear(sample, current, demand):
    baseline = int(sample["fan_gear"])
    minimum = max(baseline, int(sample["min_gear"]))
    if sample.get("co2_boost_until"):
        return max(current, minimum), "co2_boost_hold"
    if not mixing(sample, current):
        return min(current + 1, max(minimum, current)), "ventilation_floor"
    # ventilation_gear checks the outdoor-air floor at the proposed speed
    # and can veto a downshift. Never presume clean air without a reading.
    requested = int(demand) if demand in (1, 2, 3) else baseline
    step = current - 1 if sample.get("boosted") else current
    return min(current + 1, max(minimum, requested, step)), "profile_ventilation"


def _ventilation(sample: dict, request: dict) -> tuple[int, str]:
    """DCV with hysteresis. Total AHU flow cannot establish fresh-air delivery."""
    baseline = int(sample["fan_gear"])
    current = int(sample["previous_gear"])
    maximum = int(sample["max_gear"])
    minimum = int(sample["min_gear"])
    co2 = _get(sample, "co2", 300, 20000)
    target = _get(sample, "co2_target", 400, 2000, 900)
    target = _get(request, "co2", 400, target, target)
    demand = _get(request, "fan_gear", 1, 3)
    if co2 is not None and co2 > target + 50:
        return max(current, min(maximum, max(minimum, current + 1))), "co2_boost"
    if demand in (1, 2, 3) and demand > current:
        return (
            min(current + 1, maximum, max(minimum, baseline, int(demand))),
            "requested_ventilation",
        )
    if co2 is None:
        return _profile_gear(sample, current, demand)
    # Only a measured low reading allows operation below the baseline.
    cleared = co2 < target - 50
    calibrated = (
        sample.get("ventilation_calibrated") is True
        and _get(sample, "fresh_air_m3h", 1, 10000) is not None
        and sample.get("occupied") is False
        and cleared
    )
    if calibrated:
        floor = max(minimum, int(demand) if demand in (1, 2, 3) else minimum)
        return max(floor, current - 1), "verified_ventilation"
    if cleared and sample.get("boosted") is True:
        return max(minimum, baseline, current - 1), "boost_complete"
    return min(current + 1, max(minimum, baseline, current)), "ventilation_floor"


@dataclass(frozen=True, slots=True)
class _Plant:
    model: dict
    temperature: float
    humidity: float
    band: float
    gear: int
    occupied: bool
    flow: float
    fan_kw: float
    mix: Mixing | None
    ratio: float
    power_scale: float
    cap: float | None
    requested: bool
    transient: float
    heating_season: bool | None
    pump: Pump | None
    steam: Rating | None


def _fan_power(sample, gear):
    """Use the commissioned speed curve with the model's full-speed prior."""
    speed = sample.get(f"speed_{int(gear)}")
    wet = sample.get(f"wet_speed_{int(gear)}")
    rating = RATINGS.get(sample.get("air_model"))
    if rating and valid(speed, 1, 100) and valid(wet, 1, 100):
        return fan_power(rating, speed, wet)
    if valid(speed, 1, 100):
        return 0.315 * (speed / 100) ** 3
    return 0.035 * gear**2


def _plant(sample: dict, model: dict, request: dict, gear: int) -> _Plant:
    band = sample["comfort_band"]
    target = sample["target_temperature"]
    humidity = sample["target_humidity"]
    current = sample["previous_gear"]
    flow = supply_flow(sample, current) or 150 * current
    planned_flow = supply_flow(sample, gear) or flow * gear / current
    supply = _get(sample, "supply_temperature", -20, 70)
    power = _get(sample, "power_kw", 0.01, 100)
    scale = 1.0
    if power is not None and supply is not None and abs(supply - model["air"]) > 3:
        pump = configured_pump(sample, flow)
        if pump and pump.initial > 0:
            observed_load = (
                pump.initial
                * pump.capacity
                / pump.cop(sample["outdoor_temperature"], pump.initial)
            )
        else:
            observed_load = abs(supply - model["air"]) * flow / 7500
        reference = _fan_power(sample, current) + observed_load
        scale = clamp(power / reference, 0.5, 3.0)
    hint = _get(request, "temperature", max(5, target - band), min(35, target + band))
    return _Plant(
        model,
        hint if hint is not None else target,
        _get(
            request, "humidity", max(20, humidity - 3), min(80, humidity + 3), humidity
        ),
        band,
        gear,
        sample.get("occupied") is not False,
        planned_flow,
        _fan_power(sample, gear),
        mixing(sample, gear),
        humidity_ratio(sample["temperature"], sample["humidity"]),
        scale,
        _get(request, "power_limit_kw", 0, 100),
        hint is not None,
        0.65 * model["trend"] / (1 + exp(-model["trend_odds"])),
        sample.get("heating_season"),
        configured_pump(sample, supply_flow(sample, gear)),
        RATINGS.get(sample.get("air_model")) if sample.get("steam_control") else None,
    )


@dataclass(frozen=True, slots=True)
class _Weather:
    now: float
    hours: float
    outdoor: float
    outside_ratio: float | None
    price: float
    export_price: float
    solar: float
    spread: float
    marginal: float | None = None
    storage: float = 0
    headroom: float | None = None
    curtailed: float = 0


def _intervals(now, forecast):
    if (
        not isinstance(forecast, list)
        or not forecast
        or not isinstance(forecast[0], dict)
        or "start" not in forecast[0]
    ):
        minutes = 0
        for step in _STEPS:
            hour = minutes // 60
            row = (
                forecast[hour]
                if isinstance(forecast, list) and hour < len(forecast)
                else {}
            )
            yield now + minutes * 60, step / 60, row if isinstance(row, dict) else {}
            minutes += step
        return
    rows = {r["start"]: r for r in forecast if isinstance(r, dict) and "start" in r}
    at = now
    while at < now + 86400:
        slot = int(at // 900) * 900
        end = min(slot + 900, now + 86400)
        if at < now + 1800:
            end = min(at + 300, end)
        yield at, (end - at) / 3600, rows.get(slot, {})
        at = end


def _weather(sample: dict, request: dict):
    forecast = sample.get("forecast")
    price = _get(request, "price", -100, 100, _get(sample, "price", -100, 100, 1.0))
    outdoor = sample["outdoor_temperature"]
    humidity = _get(sample, "outdoor_humidity", 1, 100)
    for at, hours, row in _intervals(sample["now"], forecast):
        hour = int((at - sample["now"]) // 3600)
        external = _get(row, "outdoor_temperature", -60, 65, outdoor)
        rh = _get(row, "outdoor_humidity", 1, 100, humidity)
        yield _Weather(
            at,
            hours,
            external,
            humidity_ratio(external, rh) if rh is not None else None,
            _get(row, "price", -100, 100, price),
            _get(row, "export_price", -100, 100, 0),
            _get(row, "solar_kw", 0, 1000, 0),
            0.5 + hour * 0.1,
            _get(row, "marginal_price", -100, 100),
            _get(row, "storage_kw", 0, 1e6, 0),
            _get(row, "headroom_kw", 0, 1e6),
            _get(row, "curtailed_kw", 0, 1e6, 0),
        )


@dataclass(frozen=True, slots=True)
class _Action:
    temperature: float
    humidity: float


@dataclass(frozen=True, slots=True)
class _Path:
    states: tuple[tuple[float, float, float, float, float], ...]
    action: _Action
    first: _Action | None = None
    score: float = 0
    kwh: float = 0
    cost: float = 0
    actions: tuple = ()


def _passive(plant, air, mass, outside):
    loss, _, gain = plant.model["physics"]
    return (
        loss * (outside - air)
        + AIR_TO_MASS * (mass - air)
        + gain
        + (0 if plant.occupied else -0.08)
    )


def _transition(
    plant: _Plant, interval: _Weather, state: tuple, action: _Action, scenario: int
) -> tuple:
    air, mass, ratio, previous, command = state
    coupling = plant.model["physics"][1]
    outside = interval.outdoor + scenario * interval.spread
    passive = _passive(plant, air, mass, outside)
    outdoor_air = (
        exchange(
            plant.mix,
            air,
            ratio,
            outside,
            interval.outside_ratio,
            target=action.temperature,
            humidity=action.humidity,
        )
        if plant.mix
        else None
    )
    delta_t = outdoor_air.delta_t if outdoor_air else 0
    ventilation_lift = coupling * delta_t
    passive += ventilation_lift + coupling * (outdoor_air.leak_t if outdoor_air else 0)
    error = action.temperature - air
    condensate = 0
    terminal = end = 0
    if pump := plant.pump:
        mixed = Air(air + delta_t, ratio + (outdoor_air.delta_w if outdoor_air else 0))
        load = pump.demand(error, passive, coupling, mixed.t)
        mean, terminal, mean_command, end = pump.advance(
            previous, command, load, interval.hours * 3600
        )
        leaving = pump.leaving(mixed, mean)
        lift = coupling * (leaving.t - mixed.t)
        condensate = leaving.w - mixed.w
        compressor = mean_command * pump.capacity / pump.cop(outside, mean_command)
    else:
        lift = clamp(
            0.85 * error - passive,
            0 if plant.heating_season is True else -10 * coupling,
            0 if plant.heating_season is False else 16 * coupling,
        )
        if abs(lift) < 0.04:
            lift = 0
        compressor = plant.flow * abs(lift / coupling) / 7500
    bias = correction(
        plant.model, interval.now, outside - air, (lift + ventilation_lift) / coupling
    )
    elapsed = interval.now - plant.model["now"]
    transient = plant.transient * exp(-elapsed / 600)
    next_air = air + interval.hours * (
        passive + lift + bias + transient + scenario * 0.08
    )
    next_mass = mass + interval.hours * MASS_TO_AIR * (air - mass)
    # Use humidity ratio to preserve water when the temperature changes.
    ambient = interval.outside_ratio
    moisture_gain = (
        outdoor_air.delta_w + outdoor_air.leak_w
        if outdoor_air
        else 0 if ambient is None else 0.025 * plant.gear * (ambient - ratio)
    )
    moisture_gain += condensate
    if plant.steam:
        fraction = steam_fraction(
            relative_humidity(air, ratio),
            action.temperature,
            action.humidity,
            outdoor_air,
        )
        # Bound the averaged steam rate on long steps at the target water deficit.
        deficit = max(
            0,
            humidity_ratio(next_air, action.humidity)
            - ratio
            - interval.hours * moisture_gain,
        )
        full = plant.steam.steam_kg_h * 1000 / (DENSITY * plant.flow)
        latent = min(full * fraction, deficit / interval.hours)
        latent_kw = plant.steam.steam_kw * latent / full
    elif plant.pump:
        latent = latent_kw = 0
    else:
        latent = clamp(
            (humidity_ratio(air, action.humidity) - ratio) * 0.45
            - (moisture_gain if outdoor_air else 0),
            -1,
            1,
        )
        latent_kw = plant.flow * 2.5 * abs(latent) / 7500
    moisture = clamp(
        ratio + interval.hours * (moisture_gain + latent),
        0,
        humidity_ratio(next_air, 100),
    )
    rh = relative_humidity(next_air, moisture)
    difference = abs(next_air - plant.temperature)
    discomfort = (
        0.8 * difference**2
        + (3.0 if plant.requested else 0.05)
        * (action.temperature - plant.temperature) ** 2
        + 20 * max(0, difference - plant.band) ** 2
        + 0.015 * max(0, abs(rh - plant.humidity) - 3) ** 2
        + 0.2 * max(0, rh - 65) ** 2
    )
    kw = plant.power_scale * (plant.fan_kw + compressor + latent_kw)
    return (next_air, next_mass, moisture, terminal, end), discomfort, kw


def _cost(interval, kw):
    # The first tranche would be curtailed. The next forgoes an export,
    # then comes available storage, then uncompensated grid import.
    demand = max(0, kw - interval.curtailed)
    solar = min(demand, interval.solar)
    stored = (
        min(demand - solar, interval.storage) if interval.marginal is not None else 0
    )
    return interval.hours * (
        solar * interval.export_price
        + stored * (interval.marginal or 0)
        + (demand - solar - stored) * interval.price
    )


def _advance(plant: _Plant, interval: _Weather, path: _Path, action: _Action) -> _Path:
    states = []
    worst = nominal = maximum = 0.0
    for scenario, state in zip((-1, 0, 1), path.states, strict=True):
        updated, discomfort, kw = _transition(plant, interval, state, action, scenario)
        states.append(updated)
        worst = max(worst, discomfort)
        maximum = max(maximum, kw)
        if scenario == 0:
            nominal = kw
    cap = min(
        (v for v in (plant.cap, interval.headroom) if v is not None), default=maximum
    )
    excess = max(0, maximum - cap)
    cost = _cost(interval, nominal)
    move = abs(action.temperature - path.action.temperature)
    switch = abs(action.humidity - path.action.humidity)
    score = (
        path.score
        + cost
        + 0.03 * move
        + 0.01 * switch
        + interval.hours
        * ((1 if plant.occupied else 0.4) * worst + 6 * excess**2 + 0.1 * nominal)
    )
    return _Path(
        tuple(states),
        action,
        path.first or action,
        score,
        path.kwh + nominal * interval.hours,
        path.cost + cost,
        (*path.actions, action),
    )


def _actions(sample: dict, plant: _Plant, path: _Path, step: _Weather):
    target = sample["target_temperature"]
    lower = max(5, ceil((target - plant.band) * 10 - 1e-8) / 10)
    upper = min(35, floor((target + plant.band) * 10 + 1e-8) / 10)
    if path.first is None:
        if sample["temperature"] > upper:
            upper = min(upper, round(target, 1))
        if sample["temperature"] < lower:
            lower = max(lower, round(target, 1))
    delta = max(0.2, step.hours * 2)
    candidates = (plant.temperature, lower, upper, path.action.temperature)
    temperatures = dict.fromkeys(
        round(
            clamp(
                clamp(
                    x, path.action.temperature - delta, path.action.temperature + delta
                ),
                lower,
                upper,
            ),
            1,
        )
        for x in candidates
        if lower <= x <= upper
    )
    humidity = round(plant.humidity, 1)
    # Humidity changes only to track user intent or reduce excess moisture.
    options = [humidity]
    if sample["humidity"] > humidity + 5 and humidity > 22:
        options.append(round(max(sample["target_humidity"] - 3, humidity - 2), 1))
    for temperature in temperatures:
        for option in options:
            yield _Action(temperature, option)


def _plan(sample: dict, plant: _Plant, request: dict) -> _Path:
    state = (
        plant.model["air"],
        plant.model["mass"],
        plant.ratio,
        plant.pump.initial if plant.pump else 0,
        plant.pump.initial if plant.pump else 0,
    )
    current = _Action(
        sample["previous_temperature"],
        sample["previous_humidity"],
    )
    paths = [_Path((state,) * 3, current)]
    for interval in _weather(sample, request):
        candidates = [
            _advance(plant, interval, path, action)
            for path in paths
            for action in _actions(sample, plant, path, interval)
        ]
        # Keep a diversity of control modes even if one dominates locally.
        paths = []
        seen = set()
        for candidate in sorted(candidates, key=lambda path: path.score):
            key = (candidate.action, candidate.first)
            if key not in seen:
                paths.append(candidate)
                seen.add(key)
            if len(paths) == 6:
                break
    return paths[0]


def _flexibility(sample, plant, request, path):
    """Replay the plan and fixed comfort reference through the same plant."""
    state = (
        plant.model["air"],
        plant.model["mass"],
        plant.ratio,
        plant.pump.initial if plant.pump else 0,
        plant.pump.initial if plant.pump else 0,
    )
    baseline = state
    reference = _Action(sample["target_temperature"], sample["target_humidity"])
    previous = _Path(
        (state,) * 3,
        _Action(sample["previous_temperature"], sample["previous_humidity"]),
    )
    slots = {}
    starts = {row["start"] for row in sample["forecast"]}
    for step, action in zip(_weather(sample, request), path.actions, strict=True):
        start = int(step.now // 900) * 900
        if start not in starts:
            break
        baseline, _, base_kw = _transition(plant, step, baseline, reference, 0)
        updated, _, planned = _transition(plant, step, state, action, 0)
        powers = [planned]
        # If the room is already too dry or humid, allow alternatives that
        # improve humidity at least as much as the chosen trajectory.
        rh_limit = max(
            5, abs(relative_humidity(updated[0], updated[2]) - plant.humidity)
        )
        for alternative in _actions(sample, plant, previous, step):
            candidate, _, power = _transition(plant, step, state, alternative, 0)
            if (
                abs(candidate[0] - sample["target_temperature"]) <= plant.band
                and abs(relative_humidity(candidate[0], candidate[2]) - plant.humidity)
                <= rh_limit
            ):
                powers.append(power)
        row = slots.setdefault(
            start,
            {
                "hours": 0,
                "baselineKw": 0,
                "plannedKw": 0,
                "minKw": 0,
                "maxKw": 0,
                "cop": 0,
            },
        )
        row["hours"] += step.hours
        for key, value in (
            ("baselineKw", base_kw),
            ("plannedKw", planned),
            ("minKw", min(powers)),
            ("maxKw", max(powers)),
            ("cop", plant.pump.cop(step.outdoor, updated[4]) if plant.pump else 0),
        ):
            row[key] += value * step.hours
        state = updated
        previous = _Path((state,) * 3, action, path.first)
    result = []
    for start, row in slots.items():
        hours = row.pop("hours")
        result.append(
            {
                "startMs": start * 1000,
                "comfortBandC": plant.band,
                **{key: round(value / hours, 4) for key, value in row.items()},
            }
        )
    return result


def decide(sample: dict, model: dict) -> tuple[dict, dict]:
    """Return a proposal and new bounded JSON model without mutating inputs."""
    fault = sample_fault(sample)
    model = model if isinstance(model, dict) else {}
    updated = learned_parameters(model)
    if not fault:
        updated, fault = estimate(sample, model)
    if fault:
        return {
            "temperature": None,
            "humidity": None,
            "fan_gear": None,
            "reason": fault,
            "hold": True,
            "diagnostics": {},
        }, updated
    request = sample.get("autopilot")
    if not isinstance(request, dict):
        request = {}
    gear, ventilation = _ventilation(sample, request)
    adjusted = ventilation_gear(sample, gear)
    if adjusted > gear:
        gear, ventilation = adjusted, "fresh_air_floor"
    plant = _plant(sample, updated, request, gear)
    path = _plan(sample, plant, request)
    action = path.first
    forecast = sample.get("forecast")
    quarters = (
        isinstance(forecast, list)
        and bool(forecast)
        and isinstance(forecast[0], dict)
        and "start" in forecast[0]
    )
    diagnostics = {
        "dew_point": round(dew_point(sample["temperature"], sample["humidity"]), 2),
        "humidity_ratio": round(plant.ratio, 3),
        "enthalpy": round(enthalpy(sample["temperature"], plant.ratio), 2),
        "air_temperature": round(updated["air"], 3),
        "mass_temperature": round(updated["mass"], 3),
        "model_updates": updated["updates"],
        "innovation": updated["innovation"],
        "residual_weight": round(1 / (1 + exp(-updated["log_odds"])), 4),
        "trend_weight": round(1 / (1 + exp(-updated["trend_odds"])), 4),
        "estimated_kwh": round(path.kwh, 3),
        "estimated_cost": round(path.cost, 3),
        "horizon_hours": 24,
        "forecast_hours": (
            min(24, len(forecast) / (4 if quarters else 1))
            if isinstance(forecast, list)
            else 0
        ),
        "forecast_slots": len(forecast) if quarters else 0,
        "applied_plan_id": request.get("plan_id"),
        "marginal_price": forecast[0].get("marginal_price") if quarters else None,
        "headroom_kw": forecast[0].get("headroom_kw") if quarters else None,
        "ventilation_floor": sample["min_gear"],
        "supply_flow_m3h": round(plant.flow, 1),
        "supply_coupling": updated["physics"][1],
        "passive_rate": _passive(
            plant, updated["air"], updated["mass"], sample["outdoor_temperature"]
        ),
        "air_model": sample.get("air_model"),
        "coil_type": plant.pump.kind if plant.pump else None,
        "coil_lag_s": plant.pump.lag if plant.pump else None,
        "estimated_full_load_cop": (
            round(plant.pump.cop(sample["outdoor_temperature"], 1), 2)
            if plant.pump
            else None
        ),
        "estimated_fan_kw": round(plant.fan_kw * plant.power_scale, 3),
        "people": sample.get("people"),
        "co2_available": valid(sample.get("co2"), 300, 20000),
        "co2_boost_until": (
            sample["now"] + PLAN_SECONDS
            if ventilation == "co2_boost"
            else sample.get("co2_boost_until", 0)
        ),
        "power_limit_kw": plant.cap,
        "mode": ventilation,
        "source": "autopilot" if request else "local",
    }
    return {
        **(
            {"flexibility": _flexibility(sample, plant, request, path)}
            if quarters and request.get("site_id")
            else {}
        ),
        "temperature": action.temperature,
        "humidity": action.humidity,
        "fan_gear": gear,
        "reason": (
            ventilation if gear != sample["previous_gear"] else "predictive_control"
        ),
        "diagnostics": diagnostics,
    }, updated
