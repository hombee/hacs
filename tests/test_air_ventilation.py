"""Single-zone outdoor air, occupancy and energy trade-offs."""

import pytest
from test_air_components import INPUTS
from test_air_optimizer import sample

from custom_components.hombee.intelligence import components
from custom_components.hombee.intelligence.inputs import DEFAULT_TARGETS, make_sample
from custom_components.hombee.intelligence.optimizer import decide
from custom_components.hombee.intelligence.pump import configured_pump
from custom_components.hombee.intelligence.ventilation import (
    MIXER,
    airflow_limits,
    continuous_fan_speeds,
    exchange,
    fan_bounds,
    fan_commands,
    flow_diagnostics,
    live_mix,
    mixing,
    profile_inputs,
    steam_fraction,
    supply_flow,
    ventilation_gear,
)


def zone(**changes):
    nominal = changes.get("nominal_air_flow_m3h", 1500)
    options = {
        **({"nominal_air_flow_m3h": nominal} if nominal is not None else {}),
        **(
            {"maximum_air_flow_m3h": changes["maximum_air_flow_m3h"]}
            if "maximum_air_flow_m3h" in changes
            else {}
        ),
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
    result = components.targets(None, {}, raw, data, PLAN)
    assert result[MIXER] <= 16


def test_outdoor_heat_reduces_coil_command_and_recovery():
    data = zone(
        temperature=20.4,
        humidity=40,
        outdoor_temperature=30,
        outdoor_humidity=30,
        recovery_percent=0,
    )
    raw = {**INPUTS, "ao_heat_cool_aout_val": 0, "heat_exchg_req_final": 0}
    options = {}
    warm = components.targets(None, options, raw, data, PLAN)
    cold = components.targets(
        None, options, raw, {**data, "outdoor_temperature": 0}, PLAN
    )
    assert warm[MIXER] > cold[MIXER] == 6
    assert warm["heating_cooling_manual_override"] == 0
    assert cold["heating_cooling_manual_override"] == 100
    assert warm["heat_exchanger_manual_override"] == 0
    assert cold["heat_exchanger_manual_override"] == 5


def test_continuous_auto_fan_scales_with_presets_co2_and_pump_cop():
    base = zone(
        rated_wet_flow_m3h=300,
        supply_fan_w=1145,
        exhaust_fan_w=93,
        coil_heat_kw=8.1,
        coil_cool_kw=7.7,
        recovery_efficiency_pct=92.4,
        nominal_air_flow_m3h=2200,
        coil_type="air_to_water",
        duct_min=15,
        duct_max=36,
        supply_fan_min=30,
        supply_fan_max=100,
        return_fan_min=30,
        return_fan_max=100,
        outdoor_temperature=0,
        temperature=21,
        target_temperature=22,
        co2=500,
    )
    pump = configured_pump(base, 1650)
    # 1. Idle (pump OFF) uses minimum IAQ speed; presets increase airflow smoothly.
    eco_s, eco_r = continuous_fan_speeds(
        {**base, "people": 0, "required_fresh_air_m3h": 30}, pump_on=False, pump=pump
    )
    guests_s, guests_r = continuous_fan_speeds(
        {**base, "people": 10, "required_fresh_air_m3h": 200}, pump_on=False, pump=pump
    )
    assert eco_s == 30 and eco_r == 30
    assert 50 <= guests_s <= 65 and guests_s > eco_s
    assert 60 <= guests_r <= 75 and guests_r > eco_r

    # 2. Continuous proportional CO2 DCV increases fan smoothly without discrete jumps.
    co2_mid_s, _ = continuous_fan_speeds(
        {**base, "required_fresh_air_m3h": 60, "co2": 1050}, pump_on=False, pump=pump
    )
    co2_high_s, _ = continuous_fan_speeds(
        {**base, "required_fresh_air_m3h": 60, "co2": 1300}, pump_on=False, pump=pump
    )
    assert eco_s < co2_mid_s < co2_high_s == 100

    # 3. Binary pump ON co-optimizes fan speed, COP, and duct safety.
    on_s, _ = continuous_fan_speeds(
        {**base, "required_fresh_air_m3h": 60}, pump_on=True, pump=pump
    )
    assert eco_s < on_s < 100

    # 4. Free cooling economizer smoothly boosts fan when outdoor air is cool & dry.
    free_s, _ = continuous_fan_speeds(
        {
            **base,
            "heating_season": False,
            "temperature": 25,
            "target_temperature": 22,
            "outdoor_temperature": 14,
            "required_fresh_air_m3h": 60,
        },
        pump_on=False,
        pump=configured_pump({**base, "heating_season": False}, 1650),
    )
    assert free_s > eco_s


@pytest.mark.parametrize("value", [None, 0, 299, -32768, 32767, 65535])
def test_bad_native_co2_is_absent_even_without_rated_flow(value):
    raw = {**INPUTS, "ret_air_co2_lev_mdb": value}
    options = {}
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


def test_zero_humidity_and_fan_only_in_optimizer_and_ventilation():
    assert steam_fraction(25.0, 22.0, 0.0, None) == 0.0
    sample = zone(
        fan_mode="auto",
        hvac_mode="fan_only",
        target_humidity=0,
        previous_humidity=0,
        humidity=28.0,
        temperature=25.0,
        target_temperature=21.0,
        outdoor_temperature=14.0,
        coil_type="air_to_water",
        coil_percent=0,
        coil_on=False,
        heating_season=False,
        duct_min=10.0,
        duct_max=40.0,
        supply_temperature=23.0,
        supply_fan_min=30,
        supply_fan_max=100,
        return_fan_min=30,
        return_fan_max=100,
        people=0,
        required_fresh_air_m3h=30,
    )
    plan, _ = decide(sample, {})
    assert plan["humidity"] == 0.0
    assert plan["pump_on"] is False
    # In fan_only, fans stay at minimum IAQ floor (no free-cooling economizer boost).
    s, r = continuous_fan_speeds(sample, pump_on=False)
    assert s == 30 and r == 30
    sample["filter_test_floor"] = 45
    plan, _ = decide(sample, {})
    assert plan["supply_speed"] == 45
    assert plan["pump_on"] is False
    sample["supply_fan_max"] = 40
    assert continuous_fan_speeds(sample)[0] == 40


def test_nominal_and_maximum_airflow_govern_speeds_and_capacity():
    options = {"nominal_air_flow_m3h": 3300, "maximum_air_flow_m3h": 3000}
    nominal, maximum, ratio = airflow_limits(options)
    assert nominal == 3300.0 and maximum == 3000.0
    assert ratio == pytest.approx(3000.0 / 3300.0)

    # PLC allows 30..100%, but 6 ACH cap (3000/3300) restricts max speed to 90%.
    assert fan_bounds(INPUTS, "supply_fan", options) == (30, 90)
    assert fan_bounds(INPUTS, "return_fan", options) == (30, 90)
    assert fan_commands(INPUTS, 1, options) == {"supply_fan": 36, "return_fan": 36}
    assert fan_commands(INPUTS, 2, options) == {"supply_fan": 68, "return_fan": 68}
    assert fan_commands(INPUTS, 3, options) == {"supply_fan": 90, "return_fan": 90}

    # Mixing outdoor capacity uses maximum building flow (3000/6 = 500 m3/h = 1 ACH),
    # while supply flow maps fan % against nominal (3300 * 90% = 2970 m³/h).
    data = {
        **zone(),
        **profile_inputs(options, INPUTS, "comfort_plus", True),
        "supply_fan_min": 30,
        "supply_fan_max": 90,
        "return_fan_min": 30,
        "return_fan_max": 90,
        "air_flow_m3h": None,
        "co2": 1400,
    }
    mix = mixing(data, 3)
    assert mix is not None
    assert mix.capacity == pytest.approx(500.0)
    assert mix.flow == pytest.approx(3300.0 * 0.90)
    # Even under severe CO2 (1400 ppm), continuous auto fan never exceeds 90%.
    s, r = continuous_fan_speeds(data, pump_on=False)
    assert s == 90 and r <= 90


def test_no_co2_or_rated_flow_keeps_local_auto_fan_baseline():
    raw = {**INPUTS, "panel_AIN_RetAir_CO2_Lev.Enabled": False}
    data = make_sample(
        None, {}, 10000, raw, DEFAULT_TARGETS, meters={}, hint={}, forecast=[]
    )
    assert data["co2"] is None
    speed, _ = continuous_fan_speeds(data, pump_on=False)
    assert speed >= data["speed_2"]
    assert not decide(data, {})[0].get("hold")


async def test_verified_native_co2_backup(hass):
    raw = {
        **INPUTS,
        "panel_AIN_RetAir_CO2_Lev.Enabled": True,
        "ret_air_co2_lev_mdb": 1200,
    }
    data = make_sample(
        hass,
        {"co2_entity": "sensor.not_available"},
        10000,
        raw,
        DEFAULT_TARGETS,
        meters={},
        hint={},
        forecast=[],
    )
    assert data["co2"] == 1200


def wet_unit(**changes):
    return zone(
        **{
            "fan_mode": "auto",
            "fan_topology": "wet_exhaust",
            "mix_control": True,
            "supply_speed": 30,
            "wet_speed": 30,
            "supply_fan_min": 20,
            "supply_fan_max": 100,
            "return_fan_min": 20,
            "return_fan_max": 100,
            "nominal_air_flow_m3h": 2700,
            "rated_wet_flow_m3h": 450,
            "required_fresh_air_m3h": 30,
            "people": 0,
            "co2": None,
            "temperature": 20,
            "target_temperature": 20.5,
            "outdoor_temperature": 12,
            "humidity": 45,
            "hvac_mode": "auto",
            **changes,
        }
    )


def _air_pair(data, supply, exhaust):
    plan = {
        **PLAN,
        "temperature": data["target_temperature"],
        "supply_speed": supply,
        "return_speed": exhaust,
    }
    outside = live_mix(data, plan)
    return flow_diagnostics(
        data, 2, outside.opening, supply_speed=supply, wet_speed=exhaust
    )


def test_economy_relaxes_both_banks_only_to_compliant_minima():
    data = wet_unit()
    low = continuous_fan_speeds(data)
    assert low == (20, 20)
    diag = _air_pair(data, *low)
    assert diag["fresh_air_shortfall_m3h"] == 0
    assert diag["estimated_fresh_air_m3h"] == 86.4
    assert not diag["fresh_air_measured"]
    # A higher wet minimum cannot be offset by closing the intake. That
    # would just replace controlled outdoor air with infiltration.
    data.update(supply_fan_min=30, return_fan_min=30)
    held = continuous_fan_speeds(data)
    assert held == (30, 30)
    assert _air_pair(data, *held)["estimated_fresh_air_m3h"] == 129.6
    data.update(people=4, required_fresh_air_m3h=115)
    assert _air_pair(data, *continuous_fan_speeds(data))["fresh_air_shortfall_m3h"] == 0


def test_free_cooling_pairs_outdoor_boost_with_reachable_exhaust():
    data = wet_unit(
        temperature=26,
        target_temperature=22,
        outdoor_temperature=13,
        heating_season=False,
        humidity=45,
        wet_speed=20,
    )
    supply, wet = continuous_fan_speeds(data)
    assert wet > 20
    assert abs(_air_pair(data, supply, wet)["air_balance_m3h"]) <= 3
    raw = {
        **INPUTS,
        "min_supply_fan_set_value": 20,
        "min_return_fan_set_value": 20,
        "supply_fan_request": 300,
        "return_fan_request": 200,
    }
    commands = fan_commands(
        raw,
        2,
        {},
        sample=data,
        plan={
            **PLAN,
            "supply_speed": 90,
            "return_speed": 90,
        },
    )
    assert commands["supply_fan"] == 45
    assert 20 <= commands["return_fan"] <= 35
    diag = _air_pair(data, commands["supply_fan"], commands["return_fan"])
    assert abs(diag["air_balance_m3h"]) <= 0.005 * diag["supply_flow_m3h"]
    assert diag["fresh_air_shortfall_m3h"] == 0


@pytest.mark.parametrize(
    "boost",
    [
        {"co2": 1300},
        {"co2_boost_until": 11000},
        {"required_fresh_air_m3h": 250},
        {"fresh_air_m3h": 40, "damper_position": 16, "required_fresh_air_m3h": 80},
    ],
)
def test_air_quality_wins_over_exact_exhaust_match(boost):
    data = wet_unit(**boost)
    mix = mixing(data, 2, supply_speed=30, wet_speed=20)
    assert mix.minimum == mix.maximum == 16
    if "fresh_air_m3h" in boost:
        result = _air_pair(data, 30, 20)
        assert result["fresh_air_measured"] and result["fresh_air_shortfall_m3h"] == 40


def test_fixed_or_unrated_wet_bank_keeps_original_damper_range():
    for changes in ({"fan_mode": "low"}, {"rated_wet_flow_m3h": None}):
        mix = mixing(wet_unit(**changes), 2, supply_speed=45, wet_speed=30)
        assert mix.minimum < mix.maximum


def test_economy_steam_uses_comfort_margin_without_changing_the_setpoint():
    assert steam_fraction(39, 20.5, 41, None, occupied=False) == 0
    assert steam_fraction(39, 20.5, 41, None, occupied=True) == pytest.approx(0.15)
    assert steam_fraction(39, 20.5, 41, None, occupied=None) == pytest.approx(0.15)
    assert steam_fraction(38, 20.5, 41, None, occupied=False) == pytest.approx(0.2)
    assert steam_fraction(37.5, 20.5, 41, None, occupied=False) == pytest.approx(0.3)
    assert steam_fraction(36, 20.5, 41, None, occupied=False) == pytest.approx(0.45)
    assert steam_fraction(30, 20.5, 0, None, occupied=False) == 0
    assert steam_fraction(60, 22.5, 50, None, occupied=False) == 0


def test_live_steam_respects_occupancy_and_duct_limit():
    raw = dict(
        INPUTS, en_humidification=True, en_hum_reg_msk=True, humidifier_request=0
    )
    data = zone(humidity=43, occupied=False)
    key = "humidifier_manual_override"
    assert components.targets(None, {}, raw, data, PLAN)[key] == 0
    data["occupied"] = True
    assert components.targets(None, {}, raw, data, PLAN)[key] == 5
    raw["supply_humidity"] = raw["winter_max_duct_humidity"]
    assert key not in components.targets(None, {}, raw, data, PLAN)
