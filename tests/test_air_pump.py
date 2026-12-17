"""Physical constraints shared between HR425 dispatch and the planner."""

from dataclasses import replace

import pytest
from test_air_ventilation import PLAN, zone

from custom_components.hombee.intelligence.optimizer import decide
from custom_components.hombee.intelligence.pump import configured_pump, live_demand
from custom_components.hombee.intelligence.ventilation import flow_diagnostics, live_mix


def commissioned(**changes):
    return zone(
        **{
            "air_model": "LV2200-water",
            "nominal_air_flow_m3h": 2200,
            "temperature": 21,
            "humidity": 40,
            "outdoor_temperature": -10,
            "outdoor_humidity": 80,
            "recovery_percent": 100,
            "wet_speed_2": 75,
            "wet_speed": 75,
            "duct_min": 15,
            "duct_max": 36,
            "coil_type": "air_to_water",
            "coil_percent": 50,
            **changes,
        }
    )


def test_exhaust_constrains_recovery_and_outdoor_balance():
    sample = commissioned()
    full = live_mix(sample, PLAN)
    assert full.opening in (13, 14)
    diag = flow_diagnostics(sample, 2, full.opening)
    assert diag["wet_flow_m3h"] == 225 and not diag["wet_flow_measured"]
    assert abs(diag["air_balance_m3h"]) <= 16.5
    limited = live_mix(commissioned(wet_flow_m3h=30), PLAN)
    empty = live_mix(commissioned(wet_flow_m3h=0), PLAN)
    assert empty.delta_t < limited.delta_t < full.delta_t < 0
    assert empty.opening == 4
    assert empty.delta_t == pytest.approx(-1.24, abs=0.03)
    assert flow_diagnostics(commissioned(wet_flow_m3h=0), 2, 4)["wet_flow_measured"]
    unbalanced = live_mix(commissioned(wet_flow_m3h=400), PLAN)
    assert unbalanced.opening == 16
    assert unbalanced.leak_t < 0 and unbalanced.leak_w < 0


def test_response_lag_slew_and_heat_balance():
    water = configured_pump(commissioned(), 1650)
    dx = replace(water, kind="air_to_air")
    for p, max_command in [(water, 0.3), (dx, 1)]:
        mean, terminal, draw, command = p.advance(0, 0, 1, 300)
        assert 0 < mean < terminal < command
        assert command == pytest.approx(max_command)
        assert 300 * (draw - mean) == pytest.approx(p.lag * terminal)
        assert p.advance(0.7, 0.7, 0.7, 3600) == pytest.approx([0.7] * 4)
    assert water.advance(1, 1, 0, 300)[1] > dx.advance(1, 1, 0, 300)[1]


@pytest.mark.parametrize("kind", ["air_to_air", "air_to_water"])
def test_weather_cycling_and_duct_limits(kind):
    pump = configured_pump(commissioned(coil_type=kind), 1650)
    assert pump.cop(-15, 0.5) < pump.cop(7, 0.5)
    assert pump.cop(7, 0.05) < pump.cop(7, 0.5)
    cooling = replace(pump, heating=False)
    assert cooling.cop(25, 0.5) > cooling.cop(35, 0.5)
    assert pump.demand(3, -0.5, 0.05, 35) == 0
    assert cooling.demand(-3, 0.5, 0.05, 16) == 0
    assert pump.demand(0, 0, 0.05, 21) == 0
    assert (
        live_demand(
            commissioned(coil_type=kind, supply_temperature=35), PLAN, 1650, None
        )
        <= 45
    )


def test_plan_uses_rated_fans_and_configured_pump_only():
    sample = commissioned()
    plan, _ = decide(sample, {})
    diag = plan["diagnostics"]
    assert diag["coil_type"] == "air_to_water"
    assert diag["estimated_fan_kw"] == pytest.approx(0.522)
    assert diag["coil_lag_s"] == 180
    dx, _ = decide(commissioned(coil_type="air_to_air"), {})
    assert dx["diagnostics"]["estimated_kwh"] != diag["estimated_kwh"]
    assert configured_pump(commissioned(coil_type=None), 1650) is None
    assert configured_pump(sample, None) is None
    assert configured_pump(commissioned(duct_min=36), 1650) is None


def test_measured_airflows_set_both_sides_of_the_balance():
    calibrated = commissioned(fresh_air_m3h=90, damper_position=9, wet_flow_m3h=120)
    decision = live_mix(calibrated, PLAN)
    assert decision.opening == 12
    assert decision.fresh == 120
    calibrated.update(fresh_air_m3h=0)
    assert live_mix(calibrated, PLAN).fresh == 0


@pytest.mark.parametrize("kind", ["air_to_air", "air_to_water"])
def test_dispatch_price_and_headroom_shift_first_hour_without_co2(kind):
    def projection(price, limit):
        inputs = commissioned(
            coil_type=kind,
            autopilot={"site_id": 3},
            now=18000,
            co2=None,
            forecast=[
                {
                    "start": 18000 + 900 * i,
                    "price": 1.6,
                    "marginal_price": price if i < 4 else 0.6,
                    "storage_kw": 5,
                    "headroom_kw": limit if i < 4 else 6,
                    "outdoor_temperature": -6 + i / 10,
                }
                for i in range(96)
            ],
        )
        decision, _ = decide(inputs, {})
        rows = decision["flexibility"]
        assert all(1.15 <= row["cop"] <= 6 for row in rows)
        assert any(row["maxKw"] > row["minKw"] for row in rows)
        return sum(row["plannedKw"] for row in rows[:4]) / 4

    cheap = projection(0, 6)
    assert projection(1.6, 6) < cheap
    assert projection(0, 0.2) < cheap
