"""Commissioned fan-bank, zone moisture and heat pump planning regressions."""

import json
from dataclasses import replace
from math import exp
from time import time
from unittest.mock import patch

import pytest
from test_air_components import INPUTS, direct
from test_air_components import RETURN as RETURN_COMMAND
from test_air_components import SUPPLY as SUPPLY_COMMAND
from test_air_pump import commissioned
from test_air_ventilation import PLAN

from custom_components.hombee.intelligence.airflow import (
    EXHAUST,
    SUPPLY,
    calibration_inputs,
    fan,
    update_calibration,
)
from custom_components.hombee.intelligence.inputs import DEFAULT_TARGETS, make_sample
from custom_components.hombee.intelligence.model import estimate
from custom_components.hombee.intelligence.optimizer import (
    _moisture_load,
    _plant,
    _weather,
    decide,
)
from custom_components.hombee.intelligence.pump import configured_pump, live_demand
from custom_components.hombee.intelligence.ventilation import (
    continuous_fan_speeds,
    fan_bounds,
    fan_commands,
    flow_diagnostics,
    live_mix,
    mixing,
    profile_inputs,
    supply_flow,
    verify_fan_speed,
    wet_flow,
)

__all__ = ["direct"]

CURVES = {
    "supply_fan_curve": [[0, 0], [50, 400], [100, 1600]],
    "exhaust_fan_curve": [[0, 0], [50, 120], [100, 320]],
}


def test_nonlinear_speed_projection_and_independent_limits():
    options = {
        **CURVES,
        "maximum_air_flow_m3h": 1000,
        "minimum_supply_flow_m3h": 640,
        "minimum_exhaust_flow_m3h": 121,
    }
    data = profile_inputs(options, INPUTS, "comfort", False)
    assert data["nominal_air_flow_m3h"] == 1600
    assert fan_bounds(INPUTS, "supply_fan", options) == (60, 75)
    assert fan_bounds(INPUTS, "return_fan", options) == (51, 70)
    assert fan_commands(INPUTS, 1, options) == {"supply_fan": 60, "return_fan": 51}
    assert supply_flow(data, 1) == 640
    assert wet_flow(data, 1) == 124
    data.update(supply_speed=50, air_flow_m3h=320, wet_speed=50, wet_flow_m3h=60)
    assert supply_flow(data, 3) == 800
    assert wet_flow(data, 3) == 100
    assert fan_commands(INPUTS, 1, options, sample=data) == {
        "supply_fan": 67,
        "return_fan": 70,
    }
    data.update(air_flow_m3h=0, wet_flow_m3h=0)
    assert supply_flow(data, 3) == wet_flow(data, 3) == 0


def test_filter_derating_needs_pressure_and_calibration_and_defers_to_meters():
    data = {**CURVES, "now": 1, "supply_filter_loss_pct": 20}
    filters = {
        "supply_filter_1": {"loading_pct": 50},
        "supply_filter_2": {"loading_pct": 30},
        "return_filter_1": {"loading_pct": 100},
    }
    assert fan(data, SUPPLY).flow(50) == 400
    data.update(calibration_inputs(data, {}, filters))
    assert fan(data, SUPPLY).flow(50) == 360
    assert fan(data, EXHAUST).flow(50) == 120
    data.update(supply_speed=50, air_flow_m3h=300)
    assert fan(data, SUPPLY).flow(50) == 300
    assert fan(data, SUPPLY).source == "measured"


def test_calibration_persists_only_recent_stable_real_measurements():
    data = {
        **CURVES,
        "supply_filter_loss_pct": 20,
        "supply_filter_loading_pct": 50,
        "supply_speed": 50,
        "air_flow_m3h": 288,
        "wet_speed": 50,
    }
    model = {}
    for minute in range(3):
        data["now"] = 60 * minute
        model["fan_calibration"] = update_calibration(data, model)
    model = json.loads(json.dumps(model, allow_nan=False))
    data.update(air_flow_m3h=None, now=180)
    assert calibration_inputs(data, model) == {"supply_calibration": pytest.approx(0.8)}
    assert fan({**data, **calibration_inputs(data, model)}, SUPPLY).flow(
        50
    ) == pytest.approx(288)
    assert update_calibration(data, model) == model["fan_calibration"]
    for change in (
        {"now": 1100},
        {"fan_topology": "balanced"},
        {"supply_fan_curve": []},
    ):
        assert not calibration_inputs({**data, **change}, model)
    for change in (
        {"air_flow_m3h": 0},
        {"air_flow_m3h": 3000},
        {"air_flow_m3h": 310, "supply_speed": 53},
    ):
        result = update_calibration({**data, **change}, model)
        assert not calibration_inputs(data, {"fan_calibration": result})


def test_balanced_return_bank_excludes_recirculation_from_heat_recovery():
    data = commissioned(
        **CURVES,
        fan_topology="balanced",
        coil_percent=0,
        required_fresh_air_m3h=60,
        supply_fan_min=30,
        supply_fan_max=100,
        return_fan_min=30,
        return_fan_max=100,
        ventilated_volume_m3=200,
        hvac_mode="fan_only",
    )
    data["exhaust_fan_curve"] = [[0, 0], [100, 1000]]
    speeds = continuous_fan_speeds(data)
    assert speeds == (47, 38)
    mix = mixing(data, 2, supply_speed=50, wet_speed=40)
    assert mix.flow == mix.wet == 400
    assert mix.exhaust(mix.fresh(15)) == 60
    diag = flow_diagnostics(data, 2, 15, supply_speed=50, wet_speed=40)
    assert diag["wet_flow_m3h"] == 60
    assert diag["return_flow_m3h"] == 400
    assert diag["recirculation_m3h"] == 340
    assert diag["air_balance_m3h"] == 0
    assert diag["supply_ach"] == 2 and diag["outdoor_ach"] == 0.3
    assert not diag["fresh_air_measured"] and not diag["wet_flow_measured"]
    data.update(mix_control=False)
    assert not flow_diagnostics(data, 2, 0)


def test_configured_occupancy_and_volume_drive_zone_moisture():
    options = {"occupants": 6, "ventilated_volume_m3": 300}
    normal = profile_inputs(options, INPUTS, "comfort", False)
    assert normal["people"] == 6 and normal["required_fresh_air_m3h"] == 120
    assert profile_inputs(options, INPUTS, "economy", False)["people"] == 0
    assert profile_inputs(options, INPUTS, "economy", True)["people"] == 6
    data = commissioned(people=6, ventilated_volume_m3=300)
    model, _ = estimate(data, {})
    plant = _plant(data, model, {}, 2)
    interval = replace(next(_weather(data, {})), hours=1.0)
    exchange = live_mix(data, PLAN)
    gain, volume = _moisture_load(
        plant, interval, plant.mix, exchange, ratio=plant.ratio, condensate=0
    )
    outside = max(plant.mix.wet, exchange.fresh)
    assert volume == pytest.approx(outside / (1 - exp(-outside / 300)))
    assert gain * volume == pytest.approx(
        plant.mix.flow * (exchange.delta_w + exchange.leak_w) + 6 * 50 / 1.2
    )


def test_calibration_in_planner_never_creates_a_meter_reading():
    data = commissioned(
        supply_speed=75,
        air_flow_m3h=1320,
        hvac_mode="fan_only",
        minimum_supply_flow_m3h=2000,
    )
    model = {}
    for minute in range(3):
        data["now"] = minute * 60
        _, model = decide(data, model)
    data.update(now=180, air_flow_m3h=None)
    plan, _ = decide(data, model)
    diag = plan["diagnostics"]
    assert diag["supply_flow_source"] == "calibrated"
    assert diag["supply_flow_shortfall_m3h"] > 0
    assert data["air_flow_m3h"] is None
    assert not flow_diagnostics(data, 2, 10)["supply_flow_measured"]


def test_heat_pump_ratings_wet_probe_and_duct_inlet():
    data = commissioned(rated_cop=5.1, rated_eer=3.7)
    heat = configured_pump(data, 2200)
    cool = configured_pump({**data, "heating_season": False}, 2200)
    assert heat.cop(7) == 5.1
    assert cool.cop(35) == 3.7
    assert replace(heat, flow=1500).cop(7) < 5.1
    assert live_demand({**data, "coil_inlet_temperature": 35}, PLAN, 2200, None) == 0
    warm = live_mix({**data, "wet_inlet_temperature": 26}, PLAN)
    assert warm.delta_t > live_mix(data, PLAN).delta_t
    no_recovery = live_mix({**data, "recovery_efficiency_pct": 0}, PLAN)
    assert no_recovery.delta_t < warm.delta_t


def test_fixed_planner_and_live_flow_floors_agree_after_delivery_loss():
    options = {
        **CURVES,
        "minimum_supply_flow_m3h": 640,
        "minimum_exhaust_flow_m3h": 120,
    }
    data = commissioned(
        **profile_inputs(options, INPUTS, "comfort", False),
        supply_speed=50,
        air_flow_m3h=320,
        wet_flow_m3h=60,
        supply_fan_min=60,
        supply_fan_max=100,
        return_fan_min=50,
        return_fan_max=100,
        min_gear=1,
        fan_gear=1,
        previous_gear=1,
        hvac_mode="fan_only",
    )
    data["wet_speed"] = 50
    plan, _ = decide(data, {})
    commands = fan_commands(INPUTS, plan["fan_gear"], options, sample=data)
    diag = plan["diagnostics"]
    assert commands == {"supply_fan": 67, "return_fan": 80}
    assert diag["supply_flow_m3h"] == pytest.approx(646.4)
    assert diag["measured_supply_flow_m3h"] == 320
    assert diag["supply_flow_source"] == "measurement_projection"
    assert diag["exhaust_flow_m3h"] == pytest.approx(120)
    assert diag["supply_flow_shortfall_m3h"] == diag["exhaust_flow_shortfall_m3h"] == 0


def test_balance_uses_the_return_floor_and_does_not_invent_outdoor_readings():
    data = commissioned(
        **CURVES,
        fan_topology="balanced",
        mix_control=False,
        minimum_exhaust_flow_m3h=280,
        coil_percent=0,
        hvac_mode="fan_only",
        supply_fan_min=20,
        supply_fan_max=100,
        return_fan_min=20,
        return_fan_max=100,
    )
    assert continuous_fan_speeds(data) == (35, 90)
    assert "fresh_air_m3h" not in data
    assert flow_diagnostics(data, 2, None) == {}


def test_measured_delivery_tightens_caps_in_gear_auto_and_live_commands():
    options = {**CURVES, "maximum_air_flow_m3h": 1000}
    data = commissioned(
        **profile_inputs(options, INPUTS, "comfort", False),
        supply_speed=50,
        air_flow_m3h=500,
        supply_fan_min=30,
        supply_fan_max=75,
        return_fan_min=30,
        return_fan_max=70,
        fan_gear=3,
        previous_gear=3,
        co2=1600,
        hvac_mode="fan_only",
    )
    plan, _ = decide(data, {})
    assert plan["diagnostics"]["supply_flow_m3h"] == 980
    assert fan_commands(INPUTS, 3, options, sample=data)["supply_fan"] == 66
    data["fan_mode"] = "auto"
    assert continuous_fan_speeds(data)[0] == 66
    raw = {**INPUTS, "supply_fan_request": 750}
    stale = {"supply_speed": 75, "return_speed": 70}
    assert fan_commands(raw, 3, options, sample=data, plan=stale)["supply_fan"] == 66


def test_total_return_constrains_delivery_and_slew_at_both_ends():
    options = {**CURVES, "fan_topology": "balanced"}
    data = commissioned(
        **profile_inputs(options, INPUTS, "comfort", False),
        supply_fan_min=30,
        supply_fan_max=100,
        return_fan_min=30,
        return_fan_max=100,
        hvac_mode="fan_only",
        co2=1600,
    )
    assert fan_commands(INPUTS, 3, options) == {"supply_fan": 40, "return_fan": 100}
    assert continuous_fan_speeds(data) == (40, 100)
    assert mixing(data, 3, supply_speed=100, wet_speed=100) is None
    data.update(fan_mode="auto", supply_speed=30, wet_speed=80)
    raw = {**INPUTS, "supply_fan_request": 300, "return_fan_request": 800}
    commands = fan_commands(raw, 3, options, sample=data)
    assert commands == {"supply_fan": 32, "return_fan": 84}
    data.update(supply_speed=40, wet_speed=100)
    raw.update(supply_fan_request=400, return_fan_request=1000)
    low = {"supply_speed": 30, "return_speed": 80}
    assert fan_commands(raw, 1, options, sample=data, plan=low) == {
        "supply_fan": 38,
        "return_fan": 96,
    }
    # Neither a permanently disjoint range nor an impossible one-step pairing
    # can authorize a thermal plan.
    for changes in ({"supply_fan_min": 50}, {"supply_speed": 30, "wet_speed": 30}):
        plan, _ = decide({**data, **changes}, {})
        assert plan["hold"] and plan["reason"] == "infeasible_airflow_limits"


@pytest.mark.parametrize("rated", [True, False])
def test_metered_outdoor_air_dilutes_moisture_even_without_mixer(rated):
    data = commissioned(
        people=4,
        ventilated_volume_m3=300,
        mix_control=False,
        fresh_air_m3h=150,
        rated_wet_flow_m3h=None,
        nominal_air_flow_m3h=2200 if rated else None,
    )
    model, _ = estimate(data, {})
    plant = _plant(data, model, {}, 2)
    interval = replace(next(_weather(data, {})), hours=1.0)
    exchange = live_mix(data, PLAN)
    gain, volume = _moisture_load(
        plant,
        interval,
        plant.mix,
        exchange,
        ratio=plant.ratio,
        condensate=0,
    )
    assert volume == pytest.approx(150 / (1 - exp(-0.5)))
    assert gain * volume == pytest.approx(
        150 * (interval.outside_ratio - plant.ratio) + 4 * 50 / 1.2
    )


def test_flow_readings_are_distinct_from_projections_at_changed_speeds():
    data = commissioned(
        **CURVES,
        supply_speed=50,
        air_flow_m3h=500,
        wet_speed=50,
        wet_flow_m3h=110,
        fresh_air_m3h=50,
    )
    current = flow_diagnostics(data, 2, 10, supply_speed=50, wet_speed=50)
    assert current["supply_flow_measured"] and current["wet_flow_measured"]
    projected = flow_diagnostics(data, 2, 10, supply_speed=60, wet_speed=55)
    assert not projected["supply_flow_measured"]
    assert not projected["wet_flow_measured"] and not projected["return_flow_measured"]
    assert projected["measured_supply_flow_m3h"] == 500
    assert projected["measured_return_flow_m3h"] == 110
    assert projected["supply_flow_m3h"] == 800
    assert projected["fresh_air_measured"] and projected["measured_fresh_air_m3h"] == 50


@pytest.mark.parametrize("loss", [None, 0])
def test_uncommissioned_filter_loss_does_not_disrupt_calibration(loss):
    sample = {
        "nominal_air_flow_m3h": 1000,
        "supply_speed": 50,
        "air_flow_m3h": 400,
        "supply_filter_loss_pct": loss,
    }
    model = {}
    for minute in range(10):
        sample.update(
            now=minute * 60, supply_filter_loading_pct=50 + 0.1 * (minute % 2)
        )
        model["fan_calibration"] = update_calibration(sample, model)
    sample.update(air_flow_m3h=None, supply_filter_loading_pct=None)
    assert calibration_inputs(sample, model) == {"supply_calibration": 0.8}


def test_filter_evidence_invalidates_prior_before_applying_a_new_loss():
    data = {
        "nominal_air_flow_m3h": 1000,
        "supply_speed": 50,
        "air_flow_m3h": 400,
        "supply_filter_loss_pct": 20,
        "supply_meter_source": "plc",
    }
    model = {}
    for minute in range(3):
        data["now"] = minute * 60
        model["fan_calibration"] = update_calibration(data, model)
    data.update(now=180, air_flow_m3h=None)
    assert calibration_inputs(data, model) == {"supply_calibration": 0.8}
    assert not calibration_inputs({**data, "supply_meter_source": "aux1"}, model)
    filters = {"supply_filter_1": {"loading_pct": 100}}
    data.update(calibration_inputs(data, model, filters))
    assert "supply_calibration" not in data
    assert fan(data, SUPPLY).flow(50) == 400
    assert not update_calibration(data, model)


async def test_external_meter_replacement_invalidates_calibration(hass):
    def sample(entity):
        return make_sample(
            hass,
            {"supply_flow_entity": entity, "nominal_air_flow_m3h": 1000},
            time(),
            {**INPUTS, "supply_fan_request": 500},
            DEFAULT_TARGETS,
            meters={},
            hint={},
            forecast=[],
        )

    hass.states.async_set(
        "sensor.old_air_meter", "400", {"unit_of_measurement": "m³/h"}
    )
    first = sample("sensor.old_air_meter")
    model = {}
    for offset in (-120, -60, 0):
        model["fan_calibration"] = update_calibration(
            {**first, "now": first["now"] + offset}, model
        )
    assert calibration_inputs(first, model) == {"supply_calibration": 0.8}
    assert not calibration_inputs(sample("sensor.new_air_meter"), model)
    assert "sensor.old_air_meter" not in json.dumps(model)


async def test_pending_fan_command_rechecked_after_meter_change(hass, direct):
    client, control = direct
    options = {**CURVES, "maximum_air_flow_m3h": 1000}
    hass.config_entries.async_update_entry(control.entry, options=options)
    client.raw.update(supply_fan_request=500, supply_air_flow_val_mdb=400)
    await control.runtime.fast.async_refresh()
    await hass.async_block_till_done()
    control.targets.update(fan_mode="high", fan_gear=3)
    raw = control.raw()
    control.trim.remember_meter(raw)
    await control.save()
    assert fan_commands(raw, 3, options)["supply_fan"] == 75
    await control.verify(raw, SUPPLY_COMMAND, 75)
    save = control.save

    async def meter_changed(**kwargs):
        await save(**kwargs)
        if kwargs.get("pending"):
            client.raw["supply_air_flow_val_mdb"] = 500

    with (
        patch.object(control, "save", meter_changed),
        pytest.raises(ValueError, match="fan_limits_changed"),
    ):
        await control.apply(raw, {SUPPLY_COMMAND: 75})
    assert not client.writes and not control.owned
    await control.verify(raw, SUPPLY_COMMAND, 66)


def test_measured_total_return_also_respects_building_cap_at_write():
    data = {
        "supply_fan_curve": CURVES["supply_fan_curve"],
        "exhaust_fan_curve": CURVES["supply_fan_curve"],
        "fan_topology": "balanced",
        "maximum_air_flow_m3h": 1000,
        "supply_fan_min": 30,
        "supply_fan_max": 75,
        "return_fan_min": 30,
        "return_fan_max": 75,
        "wet_speed": 50,
        "wet_flow_m3h": 500,
    }
    data["supply_speed"] = 74
    verify_fan_speed(data, "return_fan_manual_override", 66)
    with pytest.raises(ValueError, match="fan_limits_changed"):
        verify_fan_speed(data, "return_fan_manual_override", 75)


def _balanced_inputs():
    return {
        "fan_topology": "balanced",
        "supply_fan_curve": [[0, 0], [100, 1000]],
        "exhaust_fan_curve": [[0, 0], [100, 1000]],
        "use_wet_flow": True,
    }


@pytest.mark.parametrize("flow", [400, 450])
def test_balanced_pair_rechecked_even_if_each_command_still_fits(flow):
    options = _balanced_inputs()
    raw = {
        **INPUTS,
        "supply_fan_request": 500,
        "return_fan_request": 500,
        "supply_air_flow_val_mdb": 500,
        "return_air_flow_val_mdb": flow,
    }
    sample = make_sample(
        None,
        options,
        time(),
        raw,
        {
            **DEFAULT_TARGETS,
            "fan_mode": "medium",
        },
        meters={},
        hint={},
        forecast=[],
    )
    commands = {SUPPLY_COMMAND: 75, RETURN_COMMAND: 75}
    # At 450 the mixer can admit enough outdoor air but the pair is still unbalanced.
    assert (mixing(sample, 2, supply_speed=75, wet_speed=75) is None) == (flow == 400)
    for key in commands:
        with pytest.raises(ValueError, match="fan_balance_changed"):
            verify_fan_speed(sample, key, 75, fan_targets=commands)
    fresh = fan_commands(raw, 2, options, sample=sample)
    if flow == 400:
        assert fresh == {"supply_fan": 60, "return_fan": 75}
    pair = {SUPPLY_COMMAND: fresh["supply_fan"], RETURN_COMMAND: fresh["return_fan"]}
    for key, target in pair.items():
        verify_fan_speed(sample, key, target, fan_targets=pair)


@pytest.mark.parametrize(
    ("unchanged", "omit", "changed_before"),
    [
        (None, False, SUPPLY_COMMAND),
        (None, False, RETURN_COMMAND),
        (RETURN_COMMAND, False, SUPPLY_COMMAND),
        (SUPPLY_COMMAND, False, RETURN_COMMAND),
        (RETURN_COMMAND, True, SUPPLY_COMMAND),
        (SUPPLY_COMMAND, True, RETURN_COMMAND),
    ],
)
async def test_balanced_pair_rechecked_at_each_journal_boundary(
    hass, direct, unchanged, omit, changed_before
):
    client, control = direct
    hass.config_entries.async_update_entry(control.entry, options=_balanced_inputs())
    client.raw.update(
        supply_fan_request=500,
        return_fan_request=500,
        supply_air_flow_val_mdb=500,
        return_air_flow_val_mdb=500,
    )
    commands = {SUPPLY_COMMAND: 75, RETURN_COMMAND: 75}
    await control.runtime.fast.async_refresh()
    await control.runtime.slow.async_refresh()
    await hass.async_block_till_done()
    control.targets.update(fan_mode="medium", fan_gear=2)
    raw = control.raw()
    if unchanged:
        raw[unchanged] = client.raw[unchanged] = 75
        control.owned[unchanged] = [101, 75]
        if omit:
            del commands[unchanged]
    control.trim.remember_meter(raw)
    await control.save()
    await control.verify(raw, changed_before, 75, commands=commands)
    if unchanged and not omit:
        # A partner skipped by write_changes must still match its snapshot.
        client.raw[unchanged] = 40
        with pytest.raises(ValueError, match="actuator_or_direction_changed"):
            await control.verify(raw, changed_before, 75, commands=commands)
        client.raw[unchanged] = 75
    save = control.save

    async def meter_changed(**kwargs):
        await save(**kwargs)
        if changed_before in kwargs.get("pending", {}):
            client.raw["return_air_flow_val_mdb"] = 400

    with (
        patch.object(control, "save", meter_changed),
        pytest.raises(ValueError, match="fan_balance_changed"),
    ):
        await control.apply(raw, commands)
    assert (changed_before, 75) not in client.writes
    if unchanged is None and changed_before == RETURN_COMMAND:
        assert client.writes == [(SUPPLY_COMMAND, 75)]
    else:
        assert not client.writes


@pytest.mark.parametrize(
    ("fresh_air", "return_flow", "command", "change"),
    [
        (500, 495, 75, {"ain_aux1_prb_val": 0}),
        (500, 497, 74, {"ain_aux1_prb_val": 0}),
        (20, 497, 74, {"mix_damper_request": 16}),
    ],
)
async def test_balanced_fan_write_refreshes_outdoor_delivery(
    direct, fresh_air, return_flow, command, change
):
    client, control = direct
    hass = control.hass
    options = {**_balanced_inputs(), "probe_roles": {"aux1": "fresh_air"}}
    hass.config_entries.async_update_entry(control.entry, options=options)
    client.raw.update(
        supply_fan_request=500,
        return_fan_request=500,
        supply_air_flow_val_mdb=500,
        return_air_flow_val_mdb=return_flow,
        mix_damper_request=9,
        ain_aux1_prb_val=fresh_air,
    )
    await control.runtime.fast.async_refresh()
    await hass.async_block_till_done()
    control.targets.update(fan_mode="medium", fan_gear=2)
    raw = {**control.raw(), "panel_AIN_Aux1_Prb.Enabled": 1}
    control.trim.remember_meter(raw)
    await control.save()
    commands = {SUPPLY_COMMAND: command, RETURN_COMMAND: command}
    if return_flow == 497:
        sample = make_sample(
            hass, options, time(), raw, control.targets, meters={}, hint={}, forecast=[]
        )
        assert fan_commands(raw, 2, options, sample=sample) == {
            "supply_fan": command,
            "return_fan": command,
        }
    save = control.save

    async def changed_during_save(**kwargs):
        await save(**kwargs)
        if kwargs.get("pending"):
            client.raw.update(change)

    # Keep the coordinator cache unchanged while the live PLC diverges.
    with patch.object(control, "raw", return_value=raw):
        await control.verify(raw, SUPPLY_COMMAND, command, commands=commands)
        with (
            patch.object(control, "save", changed_during_save),
            pytest.raises(ValueError, match="fan_balance_changed"),
        ):
            await control.apply(raw, commands)
    assert not client.writes and not control.owned
