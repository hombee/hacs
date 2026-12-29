"""Pure local supervisory control. Only the first local demand is actionable.

Approximate robust hybrid MPC via bounded beam search, with a five-minute
near horizon and quarter-hour tariffs. Offline, the tail can use hourly steps. Comfort
penalties use the worst of three simultaneous weather/load scenarios.
Power and cost are estimates, never a dispatch guarantee or proof of savings.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil, exp, expm1, floor
from typing import NamedTuple

from ..const import FAN_AUTO
from .airflow import (
    EXHAUST,
    SUPPLY,
    calibration_inputs,
    flow_evidence,
    update_calibration,
)
from .forecast_quality import HORIZONS, metrics, update_quality
from .model import (
    clamp,
    correction,
    estimate,
    learned_parameters,
    valid,
    weather_rate,
)
from .plant import DENSITY, Air
from .psychrometrics import dew_point, enthalpy, humidity_ratio, relative_humidity
from .pump import Pump, configured_pump
from .ratings import ratings
from .ventilation import (
    PLAN_SECONDS,
    Mixing,
    airflow_conflict,
    continuous_fan_speeds,
    exchange,
    fan_power_kw,
    mixing,
    nearest_gear,
    projected_gears,
    steam_fraction,
    supply_flow,
    ventilation_gear,
    wet_flow,
)

# Minutes, with all hourly tariff boundaries represented.
_STEPS = (5,) * 6 + (15,) * 6 + (60,) * 22
_REQUIRED = {
    "now": (0, 1e11),
    "temperature": (2, 45),
    "humidity": (1, 100),
    "outdoor_temperature": (-60, 65),
    "target_temperature": (5, 35),
    "target_humidity": (0, 80),
    "previous_temperature": (5, 35),
    "previous_humidity": (0, 80),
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
    if airflow_conflict(sample):
        return "infeasible_airflow_limits"
    return "window_open" if sample.get("window_open") is True else None


def _profile_gear(sample, current, demand):
    baseline = int(sample["fan_gear"])
    minimum = max(baseline, int(sample["min_gear"]))
    if sample.get("co2_boost_until"):
        return max(current, minimum), "co2_boost_hold"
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


class _Steam(NamedTuple):
    rate: float
    power: float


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
    steam: _Steam | None
    auto_fan: bool = False
    off_fan_kw: float = 0.0
    on_fan_kw: float = 0.0
    off_mix: Mixing | None = None
    on_mix: Mixing | None = None
    on_pump: Pump | None = None
    off_speeds: tuple[int, int] | None = None
    on_speeds: tuple[int, int] | None = None
    hvac_mode: str = "auto"
    temp_low: float | None = None
    temp_high: float | None = None
    pump_allowed: bool = True
    volume: float | None = None
    people: float = 0
    measured_fresh: float | None = None


def _fan_power(sample, gear, supply_speed=None, wet_speed=None):
    """Use continuous auto speeds or commissioned curves with cubic affinity prior."""
    speed = (
        supply_speed
        if valid(supply_speed, 1, 100)
        else sample.get(f"speed_{int(gear)}")
    )
    wet = (
        wet_speed if valid(wet_speed, 1, 100) else sample.get(f"wet_speed_{int(gear)}")
    )
    return fan_power_kw(sample, speed, wet, gear)


def _target_window(sample: dict, hvac_mode: str, band: float):
    target = sample["target_temperature"]
    if hvac_mode == "heat_cool":
        low = _get(sample, "target_temperature_low", 5, 35)
        high = _get(sample, "target_temperature_high", 5, 35)
        if low is not None and high is not None and low <= high:
            goal = low if sample.get("heating_season", True) else high
            return goal, low, high, max(5, low - band), min(35, high + band)
    return target, None, None, max(5, target - band), min(35, target + band)


def _steam_rating(sample):
    rate = sample.get("steam_kg_h")
    power = sample.get("steam_kw")
    if (
        sample.get("steam_control")
        and valid(rate, 0.01, 1000)
        and valid(power, 0.01, 1000)
    ):
        return _Steam(rate, power)
    return None


def _plant(sample: dict, model: dict, request: dict, gear: int) -> _Plant:
    band = sample["comfort_band"]
    hvac_mode = sample.get("hvac_mode", "auto")
    effective_target, temp_low, temp_high, hint_low, hint_high = _target_window(
        sample, hvac_mode, band
    )
    humidity = sample["target_humidity"]
    current = sample["previous_gear"]
    flow = supply_flow(sample, current) or 150 * current
    planned_flow = supply_flow(sample, gear) or flow * gear / current
    supply = _get(sample, "supply_temperature", -20, 70)
    power = _get(sample, "power_kw", 0.01, 100)
    outdoor_rh = _get(sample, "outdoor_humidity", 1, 100)
    scale = 1.0
    if power is not None and supply is not None and abs(supply - model["air"]) > 3:
        pump = configured_pump(sample, flow)
        if pump and pump.running:
            observed_load = pump.electric_kw(
                sample["outdoor_temperature"],
                1.0,
                outdoor_rh=outdoor_rh,
            )
        else:
            observed_load = abs(supply - model["air"]) * flow / 7500
        reference = _fan_power(sample, current) + observed_load
        scale = clamp(power / reference, 0.5, 3.0)
    hint = (
        None
        if hvac_mode in ("off", "fan_only")
        else _get(request, "temperature", hint_low, hint_high)
    )
    base_pump = configured_pump(sample, supply_flow(sample, gear))
    pump_allowed = not (
        hvac_mode in ("off", "fan_only")
        or (hvac_mode == "heat" and base_pump is not None and not base_pump.heating)
        or (hvac_mode == "cool" and base_pump is not None and base_pump.heating)
    )
    auto_fan = False
    off_speeds = on_speeds = None
    off_fan_kw = on_fan_kw = _fan_power(sample, gear)
    off_mix = on_mix = mixing(sample, gear)
    on_pump = base_pump
    if sample.get("fan_mode") == FAN_AUTO:
        off_s, off_r = continuous_fan_speeds(
            sample, pump_on=False, pump=base_pump, outdoor_rh=outdoor_rh
        )
        on_s, on_r = (
            continuous_fan_speeds(
                sample, pump_on=True, pump=base_pump, outdoor_rh=outdoor_rh
            )
            if pump_allowed
            else (off_s, off_r)
        )
        if off_s is not None and on_s is not None:
            auto_fan = True
            off_speeds = (off_s, off_r)
            on_speeds = (on_s, on_r)
            off_fan_kw = _fan_power(sample, gear, off_s, off_r)
            on_fan_kw = _fan_power(sample, gear, on_s, on_r)
            off_mix = mixing(sample, gear, supply_speed=off_s, wet_speed=off_r)
            on_mix = mixing(sample, gear, supply_speed=on_s, wet_speed=on_r)
            on_flow = supply_flow(sample, gear, on_s)
            on_pump = configured_pump(sample, on_flow) or base_pump
            planned_flow = supply_flow(sample, gear, off_s) or planned_flow
    plant_humidity = (
        0.0
        if humidity <= 0
        else _get(
            request, "humidity", max(0, humidity - 3), min(80, humidity + 3), humidity
        )
    )
    return _Plant(
        model,
        hint if hint is not None else effective_target,
        plant_humidity,
        band,
        gear,
        sample.get("occupied") is not False,
        planned_flow,
        off_fan_kw if auto_fan else _fan_power(sample, gear),
        off_mix if auto_fan else mixing(sample, gear),
        humidity_ratio(sample["temperature"], sample["humidity"]),
        scale,
        _get(request, "power_limit_kw", 0, 100),
        hint is not None,
        0.65 * model["trend"] / (1 + exp(-model["trend_odds"])),
        sample.get("heating_season"),
        base_pump,
        _steam_rating(sample),
        auto_fan=auto_fan,
        off_fan_kw=off_fan_kw,
        on_fan_kw=on_fan_kw,
        off_mix=off_mix,
        on_mix=on_mix,
        on_pump=on_pump,
        off_speeds=off_speeds,
        on_speeds=on_speeds,
        hvac_mode=hvac_mode,
        temp_low=temp_low,
        temp_high=temp_high,
        pump_allowed=pump_allowed,
        volume=_get(sample, "ventilated_volume_m3", 1, 1000000),
        people=_get(sample, "people", 0, 1000, 0),
        measured_fresh=_get(sample, "fresh_air_m3h", 0, 100000),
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
    irradiance: float = 0
    wind: float = 0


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
        # Hourly feeds often start at the next UTC hour. Use a current
        # observation only for the near gap, never persist sunshine overnight.
        current = sample if at < sample["now"] + 900 else {}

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
            _get(
                row,
                "solar_estimate_w_m2",
                0,
                1400,
                _get(current, "solar_estimate_w_m2", 0, 1400, 0),
            ),
            _get(row, "wind_m_s", 0, 75, _get(current, "wind_m_s", 0, 75, 0)),
        )


@dataclass(frozen=True, slots=True)
class _Action:
    temperature: float
    humidity: float
    pump_on: bool | None = None


@dataclass(frozen=True, slots=True)
class _Path:
    states: tuple[tuple[float, float, float, float, float], ...]
    action: _Action
    first: _Action | None = None
    score: float = 0
    kwh: float = 0
    cost: float = 0
    actions: tuple = ()


def _passive(plant, air, mass, outside, *, solar, wind):
    loss, _, gain = plant.model["physics"]
    return (
        loss * (outside - air)
        + plant.model["response"][0] * (mass - air)
        + weather_rate(plant.model["response"], outside - air, solar, wind)
        + gain
        + (0 if plant.occupied else -0.08)
    )


def _pump_step(
    plant: _Plant,
    pump: Pump,
    interval: _Weather,
    action: _Action,
    *,
    mixed: Air,
    outside: float,
    previous: float,
    command: float,
    error: float,
    passive: float,
    coupling: float,
    active_fan_kw: float,
):
    outdoor_rh = (
        relative_humidity(outside, interval.outside_ratio)
        if interval.outside_ratio is not None
        else None
    )
    cycle_penalty = duct_penalty = 0.0
    if action.pump_on is not None:
        u = 1.0 if action.pump_on else 0.0
        mean, terminal, _, end = pump.advance(previous, u, interval.hours * 3600)
        leaving = pump.leaving(mixed, mean)
        compressor = (
            pump.electric_kw(outside, 1.0, outdoor_rh=outdoor_rh) if u >= 0.5 else 0.0
        )
        if u >= 0.5:
            margin = pump.duct_margin
            leaving_viol = (
                max(0.0, leaving.t - (pump.high - margin))
                if pump.heating
                else max(0.0, (pump.low + margin) - leaving.t)
            )
            mixed_viol = (
                max(0.0, mixed.t - (pump.high - margin))
                if pump.heating
                else max(0.0, (pump.low + margin) - mixed.t)
            )
            duct_penalty = 30.0 * (leaving_viol + mixed_viol) ** 2
            if command < 0.5:
                compressor += (
                    pump.startup_kwh(outside, outdoor_rh=outdoor_rh) / interval.hours
                )
                cycle_penalty = pump.start_wear
    else:
        duty = pump.duty_cycle(error, passive, coupling, mixed.t)
        mean, terminal, _, end = pump.advance(previous, duty, interval.hours * 3600)
        leaving = pump.leaving(mixed, mean)
        compressor = pump.electric_kw(outside, duty, outdoor_rh=outdoor_rh)
        if plant.auto_fan and duty > 0:
            active_fan_kw = plant.off_fan_kw + duty * (
                plant.on_fan_kw - plant.off_fan_kw
            )
        if 0.0 < duty < 1.0:
            expected_starts = 4.0 * duty * (1.0 - duty)
            compressor += (
                expected_starts
                * pump.startup_kwh(outside, outdoor_rh=outdoor_rh)
                / interval.hours
            )
            cycle_penalty = expected_starts * pump.start_wear * interval.hours
    return (
        coupling * (leaving.t - mixed.t),
        leaving.w - mixed.w,
        compressor,
        terminal,
        end,
        active_fan_kw,
        cycle_penalty,
        duct_penalty,
    )


def _discomfort(
    plant: _Plant, next_air: float, rh: float, action: _Action, duct_penalty: float
) -> float:
    if plant.hvac_mode in ("off", "fan_only"):
        temp_discomfort = 0.0
    elif plant.temp_low is not None and plant.temp_high is not None:
        difference = max(0.0, plant.temp_low - next_air, next_air - plant.temp_high)
        action_diff = max(
            0.0,
            plant.temp_low - action.temperature,
            action.temperature - plant.temp_high,
        )
        temp_discomfort = (
            0.8 * difference**2
            + (3.0 if plant.requested else 0.05) * action_diff**2
            + 20 * max(0, difference - plant.band) ** 2
        )
    else:
        difference = abs(next_air - plant.temperature)
        temp_discomfort = (
            0.8 * difference**2
            + (3.0 if plant.requested else 0.05)
            * (action.temperature - plant.temperature) ** 2
            + 20 * max(0, difference - plant.band) ** 2
        )
    hum_discomfort = (
        0.015 * max(0, abs(rh - plant.humidity) - 3) ** 2 if plant.humidity > 0 else 0.0
    )
    return temp_discomfort + hum_discomfort + 0.2 * max(0, rh - 65) ** 2 + duct_penalty


def _moisture_load(plant, interval, mix, outdoor_air, *, ratio, condensate):
    """Average change in g/kg per hour and effective dilution volume for steam."""
    ambient = interval.outside_ratio
    if not plant.volume:
        exchange_rate = (
            outdoor_air.delta_w + outdoor_air.leak_w
            if outdoor_air
            else 0 if ambient is None else 0.025 * plant.gear * (ambient - ratio)
        )
        return exchange_rate + condensate, plant.flow

    # Integrate a well-mixed zone over the step. Only intake and infiltration
    # exchange air with outdoors. Recirculation carries condensate out at the coil.
    flow = mix.flow if mix else plant.flow
    gain = condensate * flow + 50 * plant.people / DENSITY
    turnover = 0
    if outdoor_air and ambient is not None:
        fresh = outdoor_air.fresh
        inflow = max(fresh, mix.exhaust(fresh) or 0)
        turnover = inflow * interval.hours / plant.volume
        gain += (outdoor_air.delta_w + outdoor_air.leak_w) * flow
    elif ambient is not None and plant.measured_fresh is not None:
        # A dedicated outdoor meter still establishes dilution with no supply rating.
        turnover = plant.measured_fresh * interval.hours / plant.volume
        gain += plant.measured_fresh * (ambient - ratio)
    dilution = -expm1(-turnover) / turnover if turnover else 1
    effective = plant.volume / dilution
    return gain / effective, effective


def _transition(
    plant: _Plant, interval: _Weather, state: tuple, action: _Action, scenario: int
) -> tuple:
    air, mass, ratio, previous, command = state
    coupling = plant.model["physics"][1]
    outside = interval.outdoor + scenario * interval.spread
    passive = _passive(
        plant, air, mass, outside, solar=interval.irradiance, wind=interval.wind
    )
    active_mix = (
        plant.on_mix
        if plant.auto_fan and action.pump_on is True
        else (plant.off_mix if plant.auto_fan else plant.mix)
    )
    active_fan_kw = (
        plant.on_fan_kw
        if plant.auto_fan and action.pump_on is True
        else (plant.off_fan_kw if plant.auto_fan else plant.fan_kw)
    )
    outdoor_air = (
        exchange(
            active_mix,
            air,
            ratio,
            outside,
            interval.outside_ratio,
            target=(
                air if plant.hvac_mode in ("off", "fan_only") else action.temperature
            ),
            humidity=action.humidity,
        )
        if active_mix
        else None
    )
    delta_t = outdoor_air.delta_t if outdoor_air else 0
    ventilation_lift = coupling * delta_t
    passive += ventilation_lift + coupling * (outdoor_air.leak_t if outdoor_air else 0)
    error = action.temperature - air
    condensate = terminal = end = cycle_penalty = duct_penalty = 0.0
    if pump := (
        plant.on_pump if plant.auto_fan and action.pump_on is True else plant.pump
    ):
        mixed = Air(air + delta_t, ratio + (outdoor_air.delta_w if outdoor_air else 0))
        eff_action = (
            _Action(action.temperature, action.humidity, False)
            if not plant.pump_allowed
            else action
        )
        (
            lift,
            condensate,
            compressor,
            terminal,
            end,
            active_fan_kw,
            cycle_penalty,
            duct_penalty,
        ) = _pump_step(
            plant,
            pump,
            interval,
            eff_action,
            mixed=mixed,
            outside=outside,
            previous=previous,
            command=command,
            error=error,
            passive=passive,
            coupling=coupling,
            active_fan_kw=active_fan_kw,
        )
    elif plant.hvac_mode in ("off", "fan_only"):
        lift = compressor = 0.0
    else:
        allow_heat = plant.heating_season is not False and plant.hvac_mode != "cool"
        allow_cool = plant.heating_season is not True and plant.hvac_mode != "heat"
        lift = clamp(
            0.85 * error - passive,
            -10 * coupling if allow_cool else 0,
            16 * coupling if allow_heat else 0,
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
    next_mass = mass + interval.hours * plant.model["response"][1] * (air - mass)
    moisture_gain, steam_volume = _moisture_load(
        plant, interval, active_mix, outdoor_air, ratio=ratio, condensate=condensate
    )
    if action.humidity <= 0:
        latent = latent_kw = 0.0
    elif plant.steam:
        fraction = steam_fraction(
            relative_humidity(air, ratio),
            action.temperature,
            action.humidity,
            outdoor_air,
            occupied=plant.occupied,
        )
        # Bound the averaged steam rate on long steps at the target water deficit.
        deficit = max(
            0,
            humidity_ratio(next_air, action.humidity)
            - ratio
            - interval.hours * moisture_gain,
        )
        full = plant.steam.rate * 1000 / (DENSITY * steam_volume)
        latent = min(full * fraction, deficit / interval.hours)
        latent_kw = plant.steam.power * latent / full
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
    discomfort = _discomfort(plant, next_air, rh, action, duct_penalty)
    kw = plant.power_scale * (active_fan_kw + compressor + latent_kw)
    return (next_air, next_mass, moisture, terminal, end), discomfort, kw, cycle_penalty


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
    worst = nominal = maximum = cycle = 0.0
    for scenario, state in zip((-1, 0, 1), path.states, strict=True):
        updated, discomfort, kw, pen = _transition(
            plant, interval, state, action, scenario
        )
        states.append(updated)
        worst = max(worst, discomfort)
        maximum = max(maximum, kw)
        if scenario == 0:
            nominal = kw
            cycle = pen
    cap = min(
        (v for v in (plant.cap, interval.headroom) if v is not None), default=maximum
    )
    excess = max(0, maximum - cap)
    cost = _cost(interval, nominal)
    move = abs(action.temperature - path.action.temperature)
    switch = abs(action.humidity - path.action.humidity)
    # Penalize large fan transitions in either direction, in addition to
    # compressor starts. This favors longer runs when comfort allows them.
    fan_change = 0.0
    if (
        plant.auto_fan
        and action.pump_on is not None
        and path.action.pump_on is not None
        and action.pump_on != path.action.pump_on
    ):
        fan_change = 0.08 * sum(
            ((high - low) / 100) ** 2
            for high, low in zip(plant.on_speeds, plant.off_speeds, strict=True)
        )
    score = (
        path.score
        + fan_change
        + cost
        + cycle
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


def _binary_actions(sample: dict, plant: _Plant, path: _Path, *, lower, upper, options):
    pump = plant.pump
    if not plant.pump_allowed:
        pump_choices: tuple[bool, ...] = (False,)
    else:
        pump_choices = (False, True)
        if path.first is None:
            if sample.get("pump_min_run_remaining_s", 0) > 0 and pump.running:
                pump_choices = (True,)
            elif sample.get("pump_min_off_remaining_s", 0) > 0 and not pump.running:
                pump_choices = (False,)
    edge = upper if pump.heating else lower
    other = lower if pump.heating else upper
    on_temps = dict.fromkeys(
        (
            round(plant.temperature, 1),
            round(plant.temperature if plant.requested else edge, 1),
        )
    )
    off_temps = dict.fromkeys((round(plant.temperature, 1), round(other, 1)))
    for option in options:
        for pump_on in pump_choices:
            for temperature in on_temps if pump_on else off_temps:
                yield _Action(temperature, option, pump_on)


def _actions(sample: dict, plant: _Plant, path: _Path, step: _Weather):
    humidity = round(plant.humidity, 1)
    # Humidity changes only to track user intent or reduce excess moisture.
    options = [humidity]
    if humidity > 22 and sample["humidity"] > humidity + 5:
        options.append(round(max(sample["target_humidity"] - 3, humidity - 2), 1))
    if plant.hvac_mode in ("off", "fan_only"):
        neutral = round(sample["target_temperature"], 1)
        pump_flag = False if plant.pump is not None and step.hours <= 0.25 else None
        for option in options:
            yield _Action(neutral, option, pump_flag)
        return
    if plant.temp_low is not None and plant.temp_high is not None:
        target = (
            plant.temp_low if plant.heating_season is not False else plant.temp_high
        )
    else:
        target = sample["target_temperature"]
    lower = max(5, ceil((target - plant.band) * 10 - 1e-8) / 10)
    upper = min(35, floor((target + plant.band) * 10 + 1e-8) / 10)
    if path.first is None:
        if sample["temperature"] > upper:
            upper = min(upper, round(target, 1))
        if sample["temperature"] < lower:
            lower = max(lower, round(target, 1))
    if plant.pump is not None and step.hours <= 0.25:
        yield from _binary_actions(
            sample, plant, path, lower=lower, upper=upper, options=options
        )
        return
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
    for temperature in temperatures:
        for option in options:
            yield _Action(temperature, option, None)


def _initial_state(plant):
    return (
        plant.model["air"],
        plant.model["mass"],
        plant.ratio,
        plant.pump.initial if plant.pump else 0,
        (1.0 if plant.pump.running else 0.0) if plant.pump else 0,
    )


def _room_forecast(sample, plant, request, path):
    """Replay the winning trajectory at exact lead times, including partial slots."""
    state = _initial_state(plant)
    result = {}
    for step, action in zip(_weather(sample, request), path.actions, strict=True):
        updated, *_ = _transition(plant, step, state, action, 0)
        hours = HORIZONS[len(result)]
        if hours == HORIZONS[-1]:
            # The full 24 h horizon ends exactly at the nominal terminal state.
            result[hours] = round(path.states[1][0], 4)
            break
        offset = sample["now"] + 3600 * hours - step.now
        if offset <= step.hours * 3600:
            fraction = clamp(offset / (step.hours * 3600), 0, 1)
            result[hours] = round(state[0] + fraction * (updated[0] - state[0]), 4)
        state = updated
    return result


def _plan(sample: dict, plant: _Plant, request: dict) -> _Path:
    state = _initial_state(plant)
    current = _Action(
        sample["previous_temperature"],
        sample["previous_humidity"],
        plant.pump.running if plant.pump else None,
    )
    paths = [_Path((state,) * 3, current)]
    width = 10 if plant.pump else 6
    for interval in _weather(sample, request):
        candidates = [
            _advance(plant, interval, path, action)
            for path in paths
            for action in _actions(sample, plant, path, interval)
        ]
        # Keep a diversity of control modes and thermal states across tariff shifts.
        ranked = sorted(candidates, key=lambda path: path.score)
        paths = []
        seen = set()
        if plant.pump:
            # Keep best path per (first_on, current_on, thermal_bucket).
            for candidate in ranked:
                bucket = round(candidate.states[1][0] * 3)
                key = (
                    candidate.first.pump_on if candidate.first else None,
                    candidate.action.pump_on,
                    bucket,
                )
                if key not in seen:
                    paths.append(candidate)
                    seen.add(key)
                if len(paths) >= width:
                    break
        else:
            for candidate in ranked:
                key = (candidate.action, candidate.first)
                if key not in seen:
                    paths.append(candidate)
                    seen.add(key)
                if len(paths) >= width:
                    break
        paths.sort(key=lambda path: path.score)
    return paths[0]


def _flexibility(sample, plant, request, path):
    """Replay the plan and fixed comfort reference through the same plant."""
    if plant.hvac_mode in ("off", "fan_only"):
        return []
    state = _initial_state(plant)
    baseline = state
    reference = _Action(sample["target_temperature"], sample["target_humidity"])
    previous = _Path(
        (state,) * 3,
        _Action(
            sample["previous_temperature"],
            sample["previous_humidity"],
            plant.pump.running if plant.pump else None,
        ),
    )
    slots = {}
    starts = {row["start"] for row in sample["forecast"]}
    for step, action in zip(_weather(sample, request), path.actions, strict=True):
        start = int(step.now // 900) * 900
        if start not in starts:
            break
        baseline, _, base_kw, _ = _transition(plant, step, baseline, reference, 0)
        updated, _, planned, _ = _transition(plant, step, state, action, 0)
        powers = [planned]
        # If the room is already too dry or humid, allow alternatives that
        # improve humidity at least as much as the chosen trajectory.
        rh_limit = max(
            5, abs(relative_humidity(updated[0], updated[2]) - plant.humidity)
        )
        for alternative in _actions(sample, plant, previous, step):
            candidate, _, power, _ = _transition(plant, step, state, alternative, 0)
            temp_ok = (
                plant.temp_low - plant.band
                <= candidate[0]
                <= plant.temp_high + plant.band
                if plant.temp_low is not None and plant.temp_high is not None
                else abs(candidate[0] - sample["target_temperature"]) <= plant.band
            )
            rh_ok = (
                plant.humidity <= 0
                or abs(relative_humidity(candidate[0], candidate[2]) - plant.humidity)
                <= rh_limit
            )
            if temp_ok and rh_ok:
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
        outdoor_rh = (
            relative_humidity(step.outdoor, step.outside_ratio)
            if step.outside_ratio is not None
            else None
        )
        for key, value in (
            ("baselineKw", base_kw),
            ("plannedKw", planned),
            ("minKw", min(powers)),
            ("maxKw", max(powers)),
            (
                "cop",
                (
                    (plant.on_pump or plant.pump).cop(
                        step.outdoor, 1.0, outdoor_rh=outdoor_rh
                    )
                    if plant.pump
                    else 0
                ),
            ),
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


def _flow_summary(sample, gear, speeds):
    """Expose projections, confidence and unmet minimums without synthetic readings."""
    supply, exhaust = speeds or (None, None)
    projected = {
        SUPPLY: supply_flow(sample, gear, supply),
        EXHAUST: wet_flow(sample, gear, exhaust),
    }
    result = {"fan_topology": sample.get("fan_topology", "wet_exhaust")}
    for stream, flow in projected.items():
        meter, source = flow_evidence(
            sample, stream, gear, supply if stream == SUPPLY else exhaust
        )
        result[f"{stream}_flow_m3h"] = round(flow, 1) if flow is not None else None
        result[f"measured_{stream}_flow_m3h"] = meter
        result[f"{stream}_flow_source"] = source
        result[f"{stream}_flow_measured"] = source == "measured"
        minimum = sample.get(f"minimum_{stream}_flow_m3h")
        if valid(minimum, 1, 100000):
            result[f"{stream}_flow_shortfall_m3h"] = (
                round(max(0, minimum - flow), 1) if flow is not None else None
            )
        for field in ("calibration", "filter_loading_pct"):
            key = f"{stream}_{field}"
            if key in sample:
                result[key] = sample[key]
    volume = sample.get("ventilated_volume_m3")
    if valid(volume, 1, 1000000):
        if projected[SUPPLY] is not None:
            result["supply_ach"] = round(projected[SUPPLY] / volume, 3)
        if valid(sample.get("fresh_air_m3h"), 0, 100000):
            result["measured_outdoor_ach"] = round(sample["fresh_air_m3h"] / volume, 3)
    return result


def decide(sample: dict, model: dict) -> tuple[dict, dict]:
    """Return a proposal and new bounded JSON model without mutating inputs."""
    fault = sample_fault(sample)
    model = model if isinstance(model, dict) else {}
    updated = learned_parameters(model)
    if not fault:
        updated, fault = estimate(sample, model)
    if fault:
        updated["forecast_quality"] = update_quality(model)
        return {
            "temperature": None,
            "humidity": None,
            "fan_gear": None,
            "reason": fault,
            "hold": True,
            "diagnostics": {},
        }, updated
    if calibration := update_calibration(sample, model):
        updated["fan_calibration"] = calibration
        sample = {**sample, **calibration_inputs(sample, updated)}
    if speeds := projected_gears(sample):
        sample = {**sample, **speeds}
    request = sample.get("autopilot")
    if not isinstance(request, dict):
        request = {}
    gear, ventilation = _ventilation(sample, request)
    high_co2 = ventilation == "co2_boost"
    adjusted = ventilation_gear(sample, gear)
    if adjusted > gear:
        gear, ventilation = adjusted, "fresh_air_floor"
    plant = _plant(sample, updated, request, gear)
    path = _plan(sample, plant, request)
    predictions = _room_forecast(sample, plant, request, path)
    updated["forecast_quality"] = update_quality(
        model, sample["now"], sample["temperature"], predictions
    )
    action = path.first
    chosen_speeds = None
    active_fan_kw = plant.fan_kw
    if plant.auto_fan:
        # In auto fan mode, pick optimal ON or OFF continuous speeds.
        use_on = (
            action.pump_on
            if action.pump_on is not None
            else (
                (action.temperature - sample["temperature"])
                * (1 if sample.get("heating_season", True) else -1)
                > 0.2
            )
        )
        chosen_speeds = plant.on_speeds if use_on else plant.off_speeds
        active_fan_kw = plant.on_fan_kw if use_on else plant.off_fan_kw
        if chosen_speeds is not None:
            gear = nearest_gear(chosen_speeds[0], sample)
            if ventilation not in ("co2_boost", "co2_boost_hold"):
                ventilation = "auto_fan"
    forecast = sample.get("forecast")
    quarters = (
        isinstance(forecast, list)
        and bool(forecast)
        and isinstance(forecast[0], dict)
        and "start" in forecast[0]
    )
    running_pump = plant.on_pump or plant.pump
    efficiency = (
        round(
            running_pump.cop(
                sample["outdoor_temperature"],
                outdoor_rh=_get(sample, "outdoor_humidity", 1, 100),
            ),
            2,
        )
        if running_pump
        else None
    )
    diagnostics = {
        "dew_point": round(dew_point(sample["temperature"], sample["humidity"]), 2),
        "humidity_ratio": round(plant.ratio, 3),
        "enthalpy": round(enthalpy(sample["temperature"], plant.ratio), 2),
        "air_temperature": round(updated["air"], 3),
        "mass_temperature": round(updated["mass"], 3),
        "model_updates": updated["updates"],
        "air_mass_exchange_per_h": updated["response"][0],
        "mass_time_constant_h": round(1 / updated["response"][1], 2),
        "solar_gain_per_kw_m2": updated["response"][2],
        "wind_loss_per_m_s": updated["response"][3],
        "solar_estimate_w_m2": updated["solar_estimate_w_m2"],
        "wind_m_s": updated["wind_m_s"],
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
        "hvac_mode": sample.get("hvac_mode", "auto"),
        "fan_mode": sample.get("fan_mode"),
        "supply_speed_target": chosen_speeds[0] if chosen_speeds else None,
        "return_speed_target": chosen_speeds[1] if chosen_speeds else None,
        **_flow_summary(sample, gear, chosen_speeds),
        "required_fresh_air_m3h": sample.get("required_fresh_air_m3h"),
        "nominal_air_flow_m3h": sample.get("nominal_air_flow_m3h"),
        "maximum_air_flow_m3h": sample.get("maximum_air_flow_m3h"),
        "supply_coupling": updated["physics"][1],
        "passive_rate": _passive(
            plant,
            updated["air"],
            updated["mass"],
            sample["outdoor_temperature"],
            solar=updated["solar_estimate_w_m2"] or 0,
            wind=updated["wind_m_s"] or 0,
        ),
        **ratings(sample),
        "coil_type": plant.pump.kind if plant.pump else None,
        "coil_lag_s": plant.pump.lag if plant.pump else None,
        "pump_control_mode": "binary" if plant.pump else None,
        "pump_on": action.pump_on,
        "estimated_full_load_cop": efficiency,
        "estimated_full_load_eer": (
            efficiency if running_pump and not running_pump.heating else None
        ),
        "estimated_fan_kw": round(active_fan_kw * plant.power_scale, 3),
        "people": sample.get("people"),
        "co2_available": valid(sample.get("co2"), 300, 20000),
        "co2_high": high_co2,
        "co2_boost_until": (
            sample["now"] + PLAN_SECONDS
            if high_co2
            else sample.get("co2_boost_until", 0)
        ),
        "power_limit_kw": plant.cap,
        "mode": ventilation,
        "source": "autopilot" if request else "local",
    }
    for hours, prediction in predictions.items():
        diagnostics[f"forecast_temperature_{hours}h_c"] = prediction
        for key, value in metrics(updated, hours).items():
            diagnostics[f"forecast_{hours}h_{key}"] = value
    return {
        **(
            {"flexibility": _flexibility(sample, plant, request, path)}
            if quarters and request.get("site_id")
            else {}
        ),
        **({"pump_on": action.pump_on} if action.pump_on is not None else {}),
        **(
            {
                "supply_speed": chosen_speeds[0],
                "return_speed": chosen_speeds[1],
            }
            if chosen_speeds is not None
            else {}
        ),
        "temperature": action.temperature,
        "humidity": action.humidity,
        "fan_gear": gear,
        "reason": (
            ventilation
            if not plant.auto_fan and gear != sample["previous_gear"]
            else "predictive_control"
        ),
        "diagnostics": diagnostics,
    }, updated
