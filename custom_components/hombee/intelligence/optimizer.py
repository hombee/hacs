"""Pure local supervisory control. Only the first setpoint move is actionable.

Approximate robust hybrid MPC via bounded beam search, with a five-minute
near horizon, quarter-hour intermediate horizon and hourly tail. Comfort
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
from .psychrometrics import dew_point, enthalpy, humidity_ratio, relative_humidity

# Minutes, with all hourly tariff boundaries represented.
_STEPS = (5,) * 6 + (15,) * 6 + (60,) * 22
_REQUIRED = {
    "now": (0, 1e11),
    "temperature": (2, 45),
    "humidity": (1, 100),
    "outdoor_temperature": (-60, 65),
    "target_temperature": (5, 35),
    "target_humidity": (20, 80),
    "current_temperature_setpoint": (5, 35),
    "current_humidity_setpoint": (20, 80),
    "comfort_band": (0.1, 2),
}


def _get(data: dict, key: str, low: float, high: float, default=None):
    value = data.get(key)
    return value if valid(value, low, high) else default


def sample_fault(sample: dict) -> str | None:
    for key, (low, high) in _REQUIRED.items():
        if not valid(sample.get(key), low, high):
            return f"invalid_{key}"
    for key in ("fan_gear", "current_fan_gear", "min_gear", "max_gear"):
        value = sample.get(key)
        if not valid(value, 1, 3) or value != int(value):
            return f"invalid_{key}"
    if (
        max(sample["min_gear"], sample["current_fan_gear"], sample["fan_gear"])
        > sample["max_gear"]
        or sample["min_gear"] > sample["current_fan_gear"] + 1
    ):
        return "invalid_ventilation_range"
    if sample.get("heating") and sample.get("cooling"):
        return "conflicting_demands"
    if sample.get("window_open") is True:
        return "window_open"
    return None


def _ventilation(sample: dict, request: dict) -> tuple[int, str]:
    """DCV with hysteresis. Total AHU flow cannot establish fresh-air delivery."""
    baseline = int(sample["fan_gear"])
    current = int(sample["current_fan_gear"])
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
    # Unknown air quality, marginal CO2 or an unverified minimum preclude
    # reducing ventilation. A known temporary boost may return to baseline.
    cleared = co2 is not None and co2 < target - 50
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
    ratio: float
    power_scale: float
    cap: float | None
    requested: bool
    transient: float
    heating_season: bool | None


def _plant(sample: dict, model: dict, request: dict, gear: int) -> _Plant:
    band = sample["comfort_band"]
    target = sample["target_temperature"]
    humidity = sample["target_humidity"]
    current = sample["current_fan_gear"]
    flow = _get(sample, "air_flow_m3h", 10, 10000, 150 * current)
    supply = _get(sample, "supply_temperature", -20, 70)
    power = _get(sample, "power_kw", 0.01, 100)
    scale = 1.0
    if power is not None and supply is not None and abs(supply - model["air"]) > 3:
        reference = 0.035 * current**2 + abs(supply - model["air"]) * flow / 7500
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
        flow * gear / current,
        humidity_ratio(sample["temperature"], sample["humidity"]),
        scale,
        _get(request, "power_limit_kw", 0, 100),
        hint is not None,
        0.65 * model["trend"] / (1 + exp(-model["trend_odds"])),
        sample.get("heating_season"),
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


def _weather(sample: dict, request: dict):
    forecast = sample.get("forecast")
    price = _get(request, "price", -100, 100, _get(sample, "price", -100, 100, 1.0))
    outdoor = sample["outdoor_temperature"]
    humidity = _get(sample, "outdoor_humidity", 1, 100)
    ratio = humidity_ratio(outdoor, humidity) if humidity is not None else None
    minutes = 0
    for step in _STEPS:
        hour = minutes // 60
        row = {}
        if (
            isinstance(forecast, list)
            and hour < len(forecast)
            and isinstance(forecast[hour], dict)
        ):
            row = forecast[hour]
        yield _Weather(
            sample["now"] + minutes * 60,
            step / 60,
            _get(row, "outdoor_temperature", -60, 65, outdoor),
            ratio,
            _get(row, "price", -100, 100, price),
            _get(row, "export_price", -100, 100, 0),
            _get(row, "solar_kw", 0, 1000, 0),
            0.5 + hour * 0.1,
        )
        minutes += step


@dataclass(frozen=True, slots=True)
class _Action:
    temperature: float
    humidity: float


@dataclass(frozen=True, slots=True)
class _Path:
    states: tuple[tuple[float, float, float], ...]
    action: _Action
    first: _Action | None = None
    score: float = 0
    kwh: float = 0
    cost: float = 0


def _transition(
    plant: _Plant, interval: _Weather, state: tuple, action: _Action, scenario: int
) -> tuple:
    air, mass, ratio = state
    loss, coupling, gain = plant.model["physics"]
    outside = interval.outdoor + scenario * interval.spread
    occupied_gain = 0 if plant.occupied else -0.08
    passive = loss * (outside - air) + AIR_TO_MASS * (mass - air) + gain + occupied_gain
    # Approximate the native thermostat in discrete heat / idle / cool modes.
    # Limit closed-loop gain for the coarse grid and saturate delivered heat.
    lift = clamp(
        0.85 * (action.temperature - air) - passive,
        0 if plant.heating_season is True else -10 * coupling,
        0 if plant.heating_season is False else 16 * coupling,
    )
    if abs(lift) < 0.04:
        lift = 0.0
    bias = correction(plant.model, interval.now, outside - air, lift / coupling)
    elapsed = interval.now - plant.model["now"]
    transient = plant.transient * exp(-elapsed / 600)
    next_air = air + interval.hours * (
        passive + lift + bias + transient + scenario * 0.08
    )
    next_mass = mass + interval.hours * MASS_TO_AIR * (air - mass)
    # Use humidity ratio to preserve water when the temperature changes.
    ambient = interval.outside_ratio
    exchange = 0 if ambient is None else 0.025 * plant.gear * (ambient - ratio)
    latent = clamp((humidity_ratio(air, action.humidity) - ratio) * 0.45, -1, 1)
    moisture = ratio + interval.hours * (exchange + latent)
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
    # 1.2 kg/m³, 1 kJ/(kg K), nominal COP 2.5. Solar offsets import only.
    kw = plant.power_scale * (
        0.035 * plant.gear**2
        + plant.flow * (abs(lift / coupling) + 2.5 * abs(latent)) / 7500
    )
    return (next_air, next_mass, moisture), discomfort, kw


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
    excess = 0 if plant.cap is None else max(0, maximum - plant.cap)
    # Self-consumption forgoes the sale of the unreserved solar energy.
    solar = min(nominal, interval.solar)
    cost = (
        interval.price * (nominal - solar) + interval.export_price * solar
    ) * interval.hours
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
    state = (plant.model["air"], plant.model["mass"], plant.ratio)
    current = _Action(
        sample["current_temperature_setpoint"],
        sample["current_humidity_setpoint"],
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
    plant = _plant(sample, updated, request, gear)
    path = _plan(sample, plant, request)
    action = path.first
    forecast = sample.get("forecast")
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
        "forecast_hours": min(24, len(forecast)) if isinstance(forecast, list) else 0,
        "ventilation_floor": sample["min_gear"],
        "co2_available": valid(sample.get("co2"), 300, 20000),
        "power_limit_kw": plant.cap,
        "mode": ventilation,
        "source": "autopilot" if request else "local",
    }
    return {
        "temperature": action.temperature,
        "humidity": action.humidity,
        "fan_gear": gear,
        "reason": (
            ventilation if gear != sample["current_fan_gear"] else "predictive_control"
        ),
        "diagnostics": diagnostics,
    }, updated
