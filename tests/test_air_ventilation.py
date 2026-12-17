"""Single-zone outdoor air, occupancy and energy trade-offs."""

import pytest
from test_air_components import CURVES, INPUTS
from test_air_optimizer import sample

from custom_components.hombee.intelligence import components
from custom_components.hombee.intelligence.inputs import DEFAULT_TARGETS, make_sample
from custom_components.hombee.intelligence.optimizer import decide
from custom_components.hombee.intelligence.ventilation import (
    MIXER,
    exchange,
    flow_diagnostics,
    live_mix,
    mixing,
    profile_inputs,
    supply_flow,
    ventilation_gear,
)


def zone(**changes):
    options = {
        **CURVES,
        "direct_outputs": ["fans", "heat_exchanger", "mix_damper"],
        "nominal_air_flow_m3h": 1500,
    }
    return {
        **sample(),
        **profile_inputs(options, INPUTS, None, None),
        "co2_target": 900,
        "heating_season": True,
        **changes,
    }


PLAN = {"temperature": 22, "humidity": 45, "fan_gear": 2}


@pytest.mark.parametrize(
    ("temp", "rh", "outside", "outside_rh", "expected"),
    [
        (20, 40, 30, 30, 16),
        (20, 40, 4, 50, 6),
        (25, 45, 17, 50, 16),
        (25, 45, 31, 50, 6),
        (25, 45, 21, 99, 6),
        (25, 45, 17, None, 16),
        (22, 45, 22, 45, 6),
        (22, 70, 20, 20, 16),
        (22, 30, 21, 70, 16),
    ],
)
def test_mixed_air_cost(temp, rh, outside, outside_rh, expected):
    data = zone(
        temperature=temp,
        humidity=rh,
        outdoor_temperature=outside,
        outdoor_humidity=outside_rh,
    )
    result = live_mix(data, PLAN)
    assert result.opening == expected
    assert 60 <= result.fresh <= 250


def test_recovery_modulates_when_required_outdoor_air_would_overheat():
    mix = mixing(zone(required_fresh_air_m3h=170), 2)
    result = exchange(mix, 21.2, 7, 31.2, None, target=22, humidity=45)
    assert result.opening == 16
    assert 60 < result.recovery < 70
    assert result.delta_t == pytest.approx(0.8, abs=0.01)


def test_flow_priority_saturation_and_feedback():
    data = zone()
    assert supply_flow(data, 1) == 600
    assert supply_flow(data, 2) == 1125
    assert supply_flow(data, 3) == 1500
    data.update(air_flow_m3h=900, supply_speed=75)
    assert supply_flow(data, 2) == 900
    assert supply_flow(data, 3) == 1200
    data.update(air_flow_m3h=3000, co2=1900)
    assert live_mix(data, PLAN).fresh == 240
    assert live_mix(data, PLAN).opening == 8
    data.update(air_flow_m3h=900)
    data.update(fresh_air_m3h=40, damper_position=16, co2=500)
    assert mixing(data, 2).minimum == 16
    assert ventilation_gear(data, 2) == 3
    assert flow_diagnostics(data, 2, 16)["fresh_air_shortfall_m3h"] == 20
    assert mixing(zone(nominal_air_flow_m3h=None), 2) is None
    assert mixing(zone(mix_control=False), 2) is None


def test_profile_occupancy_and_fan_floor():
    for status, count, required in (
        (12, 0, 30),
        (13, 3, 60),
        (14, 10, 200),
        (15, 3, 60),
    ):
        item = profile_inputs({}, {"unit_status": status}, None, None)
        assert item["people"] == count
        assert item["required_fresh_air_m3h"] == required
    assert profile_inputs({}, INPUTS, "economy", True)["people"] == 3
    assert (
        profile_inputs({"minimum_fresh_air_m3h": 95}, INPUTS, "economy", False)[
            "required_fresh_air_m3h"
        ]
        == 95
    )
    data = zone(required_fresh_air_m3h=200, people=10)
    decision, _ = decide(data, {})
    assert decision["fan_gear"] == 3
    assert decision["diagnostics"]["supply_flow_m3h"] == 1500
    assert decision["diagnostics"]["mode"] == "fresh_air_floor"
    limited = zone(required_fresh_air_m3h=200, nominal_air_flow_m3h=900)
    assert flow_diagnostics(limited, 3, 16)["fresh_air_shortfall_m3h"] == 56


def test_energy_projection_includes_outdoor_air_and_nominal_flow():
    base = zone(
        temperature=21, humidity=45, outdoor_temperature=-8, heating_season=True
    )

    def energy(**updates):
        decision, _ = decide({**base, **updates}, {})
        return decision["diagnostics"]["estimated_kwh"]

    assert energy(required_fresh_air_m3h=170) > energy(required_fresh_air_m3h=40)
    assert energy(recovery_control=False, recovery_percent=0) > energy()
    assert energy(nominal_air_flow_m3h=900) != energy()


def test_outdoor_measurement_can_tighten_the_cap():
    data = zone(co2=1500, fresh_air_m3h=300, damper_position=15)
    result = live_mix(data, PLAN)
    assert result.opening == 12
    assert flow_diagnostics(data, 2, result.opening)["measured_over_capacity"]


@pytest.mark.parametrize("opening", [0, 9, 15, 16, 75, 100])
def test_unrated_unit_still_respects_limit(opening):
    data = zone(nominal_air_flow_m3h=None, co2=1600, temperature=22, humidity=45)
    raw = {**INPUTS, "mix_damper_request": opening}
    result = components.targets(
        None, {"direct_outputs": ["mix_damper"]}, raw, data, PLAN
    )
    assert result[MIXER] <= 16


def test_outdoor_heat_reduces_coil_command_and_recovery():
    data = zone(
        temperature=20,
        humidity=40,
        outdoor_temperature=30,
        outdoor_humidity=30,
        recovery_percent=0,
    )
    raw = {**INPUTS, "ao_heat_cool_aout_val": 400, "heat_exchg_req_final": 0}
    options = {"direct_outputs": ["mix_damper", "heating_cooling", "heat_exchanger"]}
    warm = components.targets(None, options, raw, data, PLAN)
    cold = components.targets(
        None, options, raw, {**data, "outdoor_temperature": 0}, PLAN
    )
    assert warm[MIXER] == 16 and cold[MIXER] == 6
    assert warm["heating_cooling_manual_override"] == 35
    assert cold["heating_cooling_manual_override"] == 45
    assert warm["heat_exchanger_manual_override"] == 0
    assert cold["heat_exchanger_manual_override"] == 5


@pytest.mark.parametrize("value", [None, 0, 299, -32768, 32767, 65535])
def test_bad_native_co2_is_absent_even_without_rated_flow(value):
    raw = {**INPUTS, "ret_air_co2_lev_mdb": value}
    options = {"direct_outputs": ["mix_damper", "heating_cooling"]}
    data = make_sample(
        None, options, 10000, raw, DEFAULT_TARGETS, meters={}, hint={}, forecast=[]
    )
    assert data["co2"] is None
    outputs = components.targets(None, options, raw, data, PLAN)
    assert MIXER not in outputs
    assert "heating_cooling_manual_override" in outputs


def test_sensorless_boost_return_respects_floor_and_autopilot():
    base = zone(previous_gear=3, boosted=True, co2=None)
    for extra, expected in [
        ({}, 2),
        ({"required_fresh_air_m3h": 200}, 3),
        ({"autopilot": {"fan_gear": 3}}, 3),
        ({"autopilot": {"fan_gear": 1}, "min_gear": 1}, 2),
    ]:
        plan, _ = decide({**base, **extra}, {})
        assert plan["fan_gear"] == expected
