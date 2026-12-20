"""Offline tests of the Air proposal engine. No controller or network access."""

import json
from copy import deepcopy
from math import nan, sin

import pytest

from custom_components.hombee.intelligence.model import correction, estimate
from custom_components.hombee.intelligence.optimizer import _cost, _weather, decide
from custom_components.hombee.intelligence.psychrometrics import (
    dew_point,
    enthalpy,
    humidity_ratio,
    relative_humidity,
)


def sample(**values):
    return {
        "now": 10_000,
        "temperature": 21,
        "humidity": 47,
        "outdoor_temperature": 4,
        "target_temperature": 21,
        "target_humidity": 45,
        "fan_gear": 2,
        "previous_temperature": 21,
        "previous_humidity": 45,
        "previous_gear": 2,
        "comfort_band": 0.5,
        "min_gear": 2,
        "max_gear": 3,
        "supply_temperature": 27,
        **values,
    }


def test_psychrometrics():
    ratio = humidity_ratio(20, 50)
    assert ratio == pytest.approx(7.25, abs=0.02)
    assert relative_humidity(20, ratio) == pytest.approx(50)
    assert relative_humidity(25, ratio) < 50
    assert enthalpy(20, ratio) == pytest.approx(38.5, abs=0.1)
    assert dew_point(20, 50) == pytest.approx(9.26, abs=0.02)
    assert dew_point(5, 100) == pytest.approx(5)


def test_horizon_tariff_and_capacity():
    data = sample(
        forecast=[{"price": i, "outdoor_temperature": 5 + i} for i in range(24)]
    )
    steps = list(_weather(data, {}))
    assert {round(step.hours * 60) for step in steps} == {5, 15, 60}
    assert sum(step.hours for step in steps) == pytest.approx(24)
    assert steps[-1].price == 23
    assert steps[-1].outdoor == 28
    assert steps[-1].now == data["now"] + 23 * 3600
    cheap, _ = decide(sample(forecast=[{"solar_kw": 5}] * 24), {})
    normal, _ = decide(sample(), {})
    constrained, _ = decide(sample(autopilot={"power_limit_kw": 0.1}), {})
    assert cheap["diagnostics"]["estimated_cost"] == 0
    assert normal["diagnostics"]["estimated_cost"] > 0
    export, _ = decide(sample(forecast=[{"solar_kw": 5, "export_price": 0.4}] * 24), {})
    assert export["diagnostics"]["estimated_cost"] == pytest.approx(
        0.4 * export["diagnostics"]["estimated_kwh"], abs=0.001
    )
    assert constrained["temperature"] < normal["temperature"]
    assert (
        constrained["diagnostics"]["estimated_kwh"]
        < normal["diagnostics"]["estimated_kwh"]
    )


def test_autopilot_inside_local_limits():
    for hint, expected in [(21.5, 21.2), (20.5, 20.8), (40, 21), (nan, 21)]:
        decision, _ = decide(sample(autopilot={"temperature": hint}), {})
        assert decision["temperature"] == expected
    for temp in (19, 24):
        decision, _ = decide(sample(temperature=temp, autopilot={"price": 100}), {})
        assert (decision["temperature"] - 21) * (temp - 21) <= 0


@pytest.mark.parametrize(
    "changes",
    [
        {"temperature": True},
        {"humidity": 0},
        {"outdoor_temperature": nan},
        {"fan_gear": 0},
        {"min_gear": 3, "max_gear": 2},
        {"target_temperature": None},
        {"heating": True, "cooling": True},
        {"window_open": True},
    ],
)
def test_bad_input_holds(changes):
    decision, model = decide(sample(**changes), {})
    assert decision["hold"]
    assert all(decision[k] is None for k in ("temperature", "humidity", "fan_gear"))
    json.dumps([decision, model], allow_nan=False)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"co2": 1000}, 3),
        ({"co2": 880}, 2),
        ({"co2": 0}, 2),
        ({"co2": None}, 2),
        ({"occupied": None}, 2),
        ({"occupied": True}, 2),
        ({"ventilation_calibrated": False}, 2),
        ({"fresh_air_m3h": None, "air_flow_m3h": 500}, 2),
        ({"fresh_air_m3h": 0}, 2),
        ({"min_gear": 2}, 2),
        ({}, 1),
        ({"autopilot": {"fan_gear": 3}}, 3),
        ({"previous_gear": 3, "boosted": True, "occupied": True}, 2),
        ({"previous_gear": 3, "boosted": False, "occupied": True}, 3),
        ({"previous_gear": 3, "boosted": True, "co2": None}, 2),
    ],
)
def test_ventilation_evidence(changes, expected):
    data = sample(
        min_gear=1,
        co2=600,
        fresh_air_m3h=100,
        ventilation_calibrated=True,
        occupied=False,
        autopilot={"fan_gear": 1},
    )
    decision, _ = decide({**data, **changes}, {})
    assert decision["fan_gear"] == expected


def test_fault_detection_and_reset():
    model = {}
    for i in range(5):
        decision, model = decide(
            sample(now=300 * i, heating=True, supply_temperature=15), model
        )
    assert decision["reason"] == "opposing_supply_temperature"
    assert decision["hold"]
    assert model["updates"] == 0
    decision, model = decide(sample(now=1500, temperature=28), model)
    assert decision["reason"] == "unexpected_temperature_change"
    assert decision["hold"]
    decision, model = decide(sample(now=3600), model)
    assert not decision.get("hold")
    assert model["mass"] == 21
    assert model["innovation"] is None
    assert model["updates"] == 0


def test_bounded_training_recovery_and_serialization():
    model = {
        "physics": [nan] * 3,
        "residual": None,
        "log_odds": 100,
        "physics_cov": [[]],
    }
    for i in range(800):
        data = sample(
            now=i * 300,
            temperature=21 + sin(i / 20),
            supply_temperature=24 + 5 * sin(i / 17),
        )
        model, fault = estimate(data, model)
        assert not fault
        a, b, c = model["cov"]
        assert a > 0 and a * c >= b * b
        assert abs(correction(model, i * 300, 10, -10)) <= 0.2
        loss, coupling, gain = model["physics"]
        assert 0.002 <= loss <= 0.10
        assert 0.003 <= coupling <= 0.15
        assert -0.5 <= gain <= 1
    assert model["updates"] == 799
    assert model["physics"] != [0.025, 0.055, 0.15]
    assert model["log_odds"] != -3
    assert model["trend_odds"] != 0
    assert len(json.dumps(model, allow_nan=False)) < 3000
    snapshot = deepcopy(model)
    decision, updated = decide(sample(now=800 * 300), model)
    assert model == snapshot
    assert (decision, updated) == decide(
        sample(now=800 * 300), json.loads(json.dumps(model))
    )
    _, reset = decide(sample(now=801 * 300, window_open=True), updated)
    _, resumed = decide(sample(now=802 * 300), reset)
    assert resumed["physics"] == updated["physics"]
    assert resumed["innovation"] is None


def test_season_limits_thermal_delivery():
    def usage(heating_season, outdoor):
        data = sample(
            heating_season=heating_season, outdoor_temperature=outdoor, humidity=45
        )
        decision, _ = decide(data, {})
        return decision["diagnostics"]["estimated_kwh"]

    assert usage(True, -2) > usage(False, -2)
    assert usage(False, 31) > usage(True, 31)
    assert usage(None, 31) == usage(False, 31)
    assert usage(None, -2) == usage(True, -2)


def test_native_precision_and_fan_slew():
    data = sample(
        target_humidity=45.4,
        previous_humidity=45.4,
        previous_gear=1,
        fan_gear=1,
        min_gear=1,
        autopilot={"fan_gear": 3},
    )
    decision, _ = decide(data, {})
    assert decision["humidity"] == 45.4
    assert decision["fan_gear"] == 2
    decision, _ = decide({**data, "min_gear": 3}, {})
    assert decision["hold"]


def test_quarter_dispatch_accounts_for_storage_export_and_partial_slot():

    forecast = [
        {
            "start": 9900 + 900 * i,
            "price": (2 if i % 2 else -0.5),
            "outdoor_temperature": i / 2,
            "export_price": 0.3,
            "marginal_price": 0.8,
            "storage_kw": 1.5,
            "solar_kw": 0.5,
            "curtailed_kw": 0.2,
            "headroom_kw": 4,
        }
        for i in range(96)
    ]
    data = sample(forecast=forecast, autopilot={"site_id": 7})
    steps = list(_weather(data, {}))
    assert sum(step.hours for step in steps) == pytest.approx(24)
    assert sum(step.hours for step in steps if step.now < 10800) == pytest.approx(
        800 / 3600
    )
    assert steps[3].now == 10800 and steps[3].price == 2
    assert steps[3].outdoor == 0.5
    assert _cost(steps[3], 3.2) == pytest.approx(
        (0.5 * 0.3 + 1.5 * 0.8 + 2) * steps[3].hours
    )
    assert _cost(steps[3], 0.2) == 0
    assert steps[-1].now == 96300 and steps[-1].marginal is None
    decision, _ = decide(data, {})
    offers = decision["flexibility"]
    assert len(offers) == 96
    assert offers[0]["startMs"] == 9900000
    assert all(0 <= row["minKw"] <= row["plannedKw"] <= row["maxKw"] for row in offers)
    assert any(row["baselineKw"] != row["plannedKw"] for row in offers)
    assert decision["diagnostics"]["co2_available"] is False


def test_minute_plans_still_learn_without_training_across_gaps():
    model = {}
    for minute in range(10):
        model, fault = estimate(
            sample(now=minute * 60, temperature=21 + minute * 0.02), model
        )
        assert not fault
        assert model["updates"] == minute // 3
        assert len(json.dumps(model, allow_nan=False)) < 3000
    assert model["trend"] > 0
    model, _ = estimate(sample(now=600), model)
    assert "training" in model
    model, _ = estimate(sample(now=2000), model)
    assert "training" not in model and model["updates"] == 3
