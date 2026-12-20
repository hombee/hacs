"""Replays of automatic fan commands through the live BMS and writer boundary."""

from types import SimpleNamespace

import pytest
from test_air_components import INPUTS, RETURN, SUPPLY
from test_air_ventilation import zone

from custom_components.hombee.const import FAN_AUTO
from custom_components.hombee.intelligence import bms, defrost
from custom_components.hombee.intelligence.controller import AirIntelligence
from custom_components.hombee.intelligence.fan_response import FanResponse
from custom_components.hombee.intelligence.pc import PumpChangeover
from custom_components.hombee.intelligence.plant import Air
from custom_components.hombee.intelligence.pump import configured_pump
from custom_components.hombee.intelligence.ventilation import (
    continuous_fan_speeds,
    fan_power_kw,
)

KINDS = ("air_to_air", "air_to_water")


def setup_run(kind="air_to_air", *, heat=True, channel="pc1"):
    sample = zone(
        nominal_air_flow_m3h=3600,
        rated_wet_flow_m3h=600,
        required_fresh_air_m3h=80,
        supply_fan_w=1882,
        exhaust_fan_w=194,
        fan_mode=FAN_AUTO,
        temperature=22.4,
        target_temperature=22.8 if heat else 22,
        humidity=47,
        outdoor_temperature=14.2 if heat else 28,
        heating_season=heat,
        supply_speed=30,
        wet_speed=15,
        supply_fan_min=30,
        supply_fan_max=100,
        return_fan_min=15,
        return_fan_max=100,
        duct_min=10,
        duct_max=36,
        coil_type=kind,
        coil_heat_kw=13.5,
        coil_cool_kw=13.0,
        supply_temperature=22.5,
        supply_humidity=None,
        coil_on=False,
        mix_control=True,
        damper_position=8,
        hvac_mode="auto",
    )
    control = SimpleNamespace(
        entry=SimpleNamespace(options={}),
        hass=None,
        heater_types={defrost.COIL: kind},
        heaters=frozenset(),
        resistive=frozenset(),
        targets={},
        fan_response=FanResponse(),
    )
    pump = control.bms = (
        bms.Changeover(control)
        if channel == "coil"
        else PumpChangeover(control, channel)
    )
    pump.off_since = -300
    pump.journal = {bms.SOURCE: [3, 1]}
    raw = {
        **INPUTS,
        bms.WINTER: heat,
        bms.SEASON: int(heat),
        bms.COIL: 0,
        bms.START: False,
        bms.HEAT: False,
        bms.COOL: False,
        bms.OUTPUT: 0,
        "winter_min_duct_temperature": 100,
        "summer_min_duct_temperature": 100,
        "summer_max_duct_temperature": 360,
        "summer_max_duct_humidity": 800,
        "msk_heat_img": heat,
        "msk_cool_img": not heat,
        "msk_dehum_img": False,
        "min_return_fan_set_value": 15,
        "return_fan_request": 150,
        "supply_fan_request": 300,
        "supply_temperature": 225,
        "outdoor_temperature": 142 if heat else 280,
    }
    if channel != "coil":
        raw.update(dict.fromkeys((*pump.commands, *pump.relays, *pump.levels), 0))
        raw[pump.enable] = True
    plan = {
        "fan_gear": 3,
        "supply_speed": 95,
        "return_speed": 15,
        "temperature": sample["target_temperature"],
        "humidity": 45,
        "pump_on": True,
    }
    return control, raw, sample, plan


def start(control, raw, sample):
    pump = control.bms
    heat = sample["heating_season"]
    sample.update(coil_on=True, coil_percent=100)
    if pump.channel == "coil":
        raw.update(
            {
                bms.COIL: 100,
                bms.OUTPUT: 1000,
                bms.START: 1,
                bms.HEAT: heat,
                bms.COOL: not heat,
            }
        )
    else:
        raw[pump.commands[int(not heat)]] = 100
        raw[pump.relays[0]] = 1
        raw[pump.relays[1 if heat else 2]] = 1
        raw[pump.levels[int(not heat)]] = 1000


def command(control, raw, sample, plan):
    raw["supply_fan_request"] = 10 * sample["supply_speed"]
    raw["supply_temperature"] = round(10 * sample["supply_temperature"])
    return AirIntelligence._direct(control, raw, sample, plan)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("channel", ("coil", "pc1", "pc2", "pc3"))
def test_idle_forecast_cannot_spin_up_fans(kind, channel):
    control, raw, sample, plan = setup_run(kind, channel=channel)
    sample.update(temperature=22.9, supply_temperature=27.9)
    assert control.bms.requested(control.bms.view(raw), sample, plan) == "heat"
    for _ in range(8):
        result = command(control, raw, sample, plan)
        assert (result[SUPPLY], result[RETURN]) == (30, 15)
        sample["now"] += 10
    assert plan["supply_speed"] == 95
    assert control.bms.phase == "disabled"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("heat", [True, False])
@pytest.mark.parametrize("channel", ["coil", "pc1"])
def test_minimum_off_start_feedback_and_minimum_run(kind, heat, channel, monkeypatch):
    control, raw, sample, plan = setup_run(kind, heat=heat, channel=channel)
    pump = control.bms
    monkeypatch.setattr(bms, "monotonic", lambda: 10)
    pump.off_since = 0
    assert pump.fan_state(raw, sample, plan) == "idle"
    pump.off_since = -300
    assert pump.fan_state(raw, sample, plan) == "starting"
    first = command(control, raw, sample, plan)[SUPPLY]
    assert 30 < first <= 45
    start(control, raw, sample)
    pump.run_since = 5
    assert pump.fan_state(raw, sample, plan) == "running"
    plan.update(pump_on=False, supply_speed=30)
    sample.update(supply_speed=first)
    sample["now"] += 10
    second = command(control, raw, sample, plan)[SUPPLY]
    assert 30 < second <= 50
    sample.update(supply_speed=second)
    for _ in range(9):
        sample["now"] += 10
        result = command(control, raw, sample, plan)
        assert (
            sample["supply_speed"] - 5 <= result[SUPPLY] <= sample["supply_speed"] + 15
        )
        sample["supply_speed"] = result[SUPPLY]
    rated = continuous_fan_speeds(sample, pump_on=True)[0]
    assert 30 < sample["supply_speed"] < rated
    assert fan_power_kw(sample, sample["supply_speed"], 15) < fan_power_kw(
        sample, rated, 15
    )
    sample["supply_temperature"] = 34 if heat else 12
    sample["now"] += 10
    assert command(control, raw, sample, plan)[SUPPLY] > sample["supply_speed"]


@pytest.mark.parametrize("kind", KINDS)
def test_projection_resets_on_gaps_bad_inputs_and_unconfirmed_run(kind):
    control, raw, sample, plan = setup_run(kind)
    start(control, raw, sample)
    response = control.fan_response

    def load(**changes):
        sample["now"] += 10
        return response.load({**sample, **changes}, "pc1", "running")

    assert load() == 1
    assert 0 < load() < 1
    sample["now"] += 30
    assert load() == 1
    for changes in (
        {"supply_temperature": None},
        {"supply_speed": 0},
        {"air_flow_m3h": 0},
        {"coil_heat_kw": None},
    ):
        assert load(**changes) == 1
        assert load() == 1
    assert load() < 1
    raw[control.bms.relays[0]] = 0
    assert control.bms.fan_state(raw, sample, plan) == "guard"
    assert response.load(sample, "pc1", "guard") == 1
    assert load() == 1
    assert load() < 1
    assert response.load(sample, "pc1", "idle") == 0
    assert load() == 1


def test_water_response_and_rapid_rise():
    loads = []
    for kind in KINDS:
        control, _, sample, _ = setup_run(kind)
        observe = control.fan_response.load
        assert observe(sample, "pc1", "running") == 1
        sample["now"] += 10
        loads.append(observe(sample, "pc1", "running"))
        sample["now"] += 10
        assert observe({**sample, "supply_temperature": 29}, "pc1", "running") == 1
    assert 0 < loads[1] < loads[0] < 1


def test_idle_still_honors_air_quality_balance_and_duct_protection():
    control, raw, sample, plan = setup_run()
    sample.update(temperature=22.9, co2=1400)
    assert command(control, raw, sample, plan)[SUPPLY] > 30
    sample.update(co2=None, supply_temperature=35.2)
    assert command(control, raw, sample, plan)[SUPPLY] > 30
    sample.update(
        supply_temperature=23,
        fan_topology="balanced",
        rated_wet_flow_m3h=3600,
        supply_speed=50,
        wet_speed=50,
    )
    raw["return_fan_request"] = 500
    result = command(control, raw, sample, plan)
    assert result[SUPPLY] == result[RETURN] == 45


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("heat", [True, False])
@pytest.mark.parametrize("period", [5, 10, 20])
def test_closed_loop_load_step_keeps_duct_margin_without_hunting(kind, heat, period):
    """Drive the writer from simulated outlet measurements, including fan feedback."""
    control, raw, sample, plan = setup_run(kind, heat=heat)
    inlet = Air.from_rh(sample["temperature"], sample["humidity"])
    level = 0
    speeds = []
    for seconds in range(0, 600, period):
        if seconds == period:
            start(control, raw, sample)
        sample["now"] += period
        speed = command(control, raw, sample, plan)[SUPPLY]
        sample["supply_speed"] = speed
        pump = configured_pump(sample, 36 * speed)
        _, level, *_ = pump.advance(level, 0.3 if seconds < 240 else 1, period)
        supply = pump.leaving(inlet, level).t
        sample["supply_temperature"] = supply
        assert pump.low + pump.duct_margin <= supply <= pump.high - pump.duct_margin
        speeds.append(speed)
    assert max(speeds[120 // period : 240 // period]) < min(speeds[-3:])
    assert speeds[240 // period :] == sorted(speeds[240 // period :])


@pytest.mark.parametrize("kind", KINDS)
def test_start_inhibited_by_changeover_or_reversed_feedback(kind):
    control, raw, sample, plan = setup_run(kind)
    pump = control.bms
    assert pump.fan_state(raw, sample, plan) == "starting"
    for overrides in (
        {bms.SOURCE: 3},
        {bms.SEASON: 0},
        {pump.enable: False},
        {bms.TRANSITION: 1},
    ):
        assert pump.fan_state({**raw, **overrides}, sample, plan) == "idle"
    assert pump.fan_state(raw, {**sample, "window_open": True}, plan) == "idle"
    assert pump.fan_state(raw, {**sample, "supply_temperature": 35}, plan) == "idle"
    assert pump.fan_state({**raw, pump.relays[2]: 1}, sample, plan) == "guard"


def test_other_compressor_or_untracked_start_requires_rated_airflow():
    control, raw, sample, plan = setup_run()
    pump = control.bms
    assert pump.fan_state({**raw, pump.commands[0]: 100}, sample, plan) == "guard"
    start(control, raw, sample)
    assert pump.fan_state({**raw, bms.START: 1}, sample, plan) == "guard"
    assert pump.fan_state({**raw, "do_pc2_com_dout_val": 1}, sample, plan) == "guard"


def test_measured_flow_and_inlet_reduce_uncertainty_and_rebinding_resets():
    control, _, sample, _ = setup_run()
    observe = control.fan_response.load

    def read(**changes):
        sample["now"] += 10
        return observe({**sample, **changes}, "pc1", "running")

    assert read() == 1
    projected = read()
    measured = {"air_flow_m3h": 1080, "coil_inlet_temperature": 22.4}
    assert read(**measured) == 1
    assert read(**measured) < projected
    assert read(**measured, supply_meter_source="replacement") == 1
    assert read() == 1


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("heat", [True, False])
@pytest.mark.parametrize("channel", ("coil", "pc1", "pc2", "pc3"))
@pytest.mark.parametrize("output_first", [True, False])
def test_flat_outlet_during_startup_does_not_ratchet_to_rated_speed(
    kind, heat, channel, output_first, monkeypatch
):
    control, raw, sample, plan = setup_run(kind, heat=heat, channel=channel)
    pump = control.bms
    clock = [0]
    monkeypatch.setattr(bms, "monotonic", lambda: clock[0])
    speeds = []
    for seconds in (0, 5, 10, 15, 19, 20, 25, 30, 40, 50, 60):
        clock[0] = seconds
        sample["now"] = 10000 + seconds
        if seconds == 5:
            pump.direction = heat
            pump.start_since = 0
            raw[pump.command()] = 100
            if output_first:
                output = bms.OUTPUT if channel == "coil" else pump.levels[int(not heat)]
                raw[output] = 1000
        if seconds == 20:
            start(control, raw, sample)
            pump.start_since = None
        assert pump.fan_state(raw, sample, plan) == (
            "starting" if seconds < 20 else "running"
        )
        sample["supply_speed"] = command(control, raw, sample, plan)[SUPPLY]
        speeds.append(sample["supply_speed"])
    assert 30 < speeds[0] <= 45
    assert max(speeds) <= 50
    assert max(speeds[1:]) - min(speeds[1:]) <= 1


@pytest.mark.parametrize("heat", [True, False])
def test_pending_start_yields_to_duct_protection_and_expires(heat, monkeypatch):
    control, raw, sample, plan = setup_run(heat=heat)
    pump = control.bms
    clock = [0]
    monkeypatch.setattr(bms, "monotonic", lambda: clock[0])
    sample["supply_speed"] = command(control, raw, sample, plan)[SUPPLY]
    pump.direction = heat
    pump.start_since = 0
    raw[pump.command()] = 100
    sample["now"] += 5
    clock[0] = 5
    sample["supply_temperature"] = 33 if heat else 13
    assert command(control, raw, sample, plan)[SUPPLY] == sample["supply_speed"] + 15
    raw[pump.relays[2 if heat else 1]] = 1
    assert pump.fan_state(raw, sample, plan) == "guard"
    raw[pump.relays[2 if heat else 1]] = 0
    clock[0] = bms.START_GRACE_S
    assert pump.fan_state(raw, sample, plan) == "guard"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("heat", [True, False])
@pytest.mark.parametrize("period", [5, 10, 20])
def test_full_power_start_preserves_duct_interlock(kind, heat, period):
    """Run the writer and binary sequencer together, including delayed scans."""
    control, raw, sample, plan = setup_run(kind, heat=heat)
    seq = control.bms
    seq.request = "heat" if heat else "cool"
    inlet = Air.from_rh(sample["temperature"], sample["humidity"])
    level = 0
    for seconds in range(0, 120, period):
        sample["now"] += period
        speed = command(control, raw, sample, plan)[SUPPLY]
        pump = configured_pump(sample, 36 * speed)
        output = seq.operating_point(seq.view(raw), sample, plan, seconds)
        supply = sample["supply_temperature"]
        assert pump.low < supply < pump.high
        margin = pump.high - supply if heat else supply - pump.low
        if margin <= pump.duct_margin:
            # At full DX output a late scan can consume the safety margin.
            # The minimum run timer must not keep the compressor on.
            assert period == 20 and kind == "air_to_air"
            assert output == 0 and seq.phase == "inhibited"
            return
        assert output == 100
        if seconds == 0:
            start(control, raw, sample)
        sample["supply_speed"] = speed
        _, level, *_ = pump.advance(level, 1, period)
        sample["supply_temperature"] = pump.leaving(inlet, level).t
