"""Normal operation is the only training input. No test actuations."""

import json

import pytest
from test_air_fan_response import KINDS, SUPPLY, command, setup_run, start

from custom_components.hombee.intelligence.fan_response import FanResponse
from custom_components.hombee.intelligence.plant import Air
from custom_components.hombee.intelligence.pump import LAG_SECONDS, configured_pump


def steady(kind, heat):
    channel = "pc1" if kind == "air_to_air" else "coil"
    control, raw, sample, plan = setup_run(kind, heat=heat, channel=channel)
    start(control, raw, sample)
    sample.update(supply_speed=40, supply_temperature=26.4 if heat else 18.4)
    raw.update(humidifier_request=0)
    for n in range(1, 5):
        raw[f"heater{n}_req_final"] = raw[f"cooler{n}_req_final"] = 0
    return control, raw, sample, plan


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("heat", [True, False])
def test_learning_progressively_changes_live_commands(kind, heat):
    control, raw, sample, plan = steady(kind, heat)
    response = control.fan_response
    commands = []
    weights = []
    for second in range(0, 600, 10):
        sample["now"] += 10
        commands.append(command(control, raw, sample, plan)[SUPPLY])
        weights.append(response.thermal.weight)
        if second < LAG_SECONDS[kind] + 60:
            assert weights[-1] == 0
    assert 0 < weights[-1] <= 0.30
    assert weights == sorted(weights)
    assert commands[-1] < commands[1]
    assert set(response.thermal.profiles) == {"heat" if heat else "cool"}
    assert "air_flow_m3h" not in sample
    # Extra heat and rapidly approaching supply limits veto the learned bias.
    raw["heater2_req_final"] = 20
    sample["now"] += 10
    assert command(control, raw, sample, plan) == {}
    assert response.thermal.weight == 0
    raw["heater2_req_final"] = 0
    sample.update(supply_temperature=34 if heat else 12)
    sample["now"] += 10
    assert command(control, raw, sample, plan)[SUPPLY] > commands[-1]
    assert response.thermal.weight == 0


def trained():
    _, _, sample, _ = steady("air_to_air", True)
    response = FanResponse()
    for _ in range(25):
        sample["now"] += 10
        response.load(sample, "pc1", "running")
    assert response.thermal.weight > 0
    return response, sample


@pytest.mark.parametrize(
    "changes",
    [
        {"coil_type": "air_to_water"},
        {"coil_heat_kw": 10},
        {"heating_season": False, "supply_temperature": 18},
        {"outdoor_temperature": -5},
        {"supply_meter_source": "other"},
        {"supply_fan_curve": [[0, 0], [100, 3600]]},
        {"window_open": True},
        {"supply_temperature": None},
        {"now": 900000},
        {"now": 500},
    ],
)
def test_profiles_only_reused_in_comparable_conditions(changes):
    response, sample = trained()
    sample.update(changes)
    for _ in range(2):
        sample["now"] += 10
        response.load(sample, "pc1", "running")
        assert response.thermal.weight == 0


def test_restart_restores_only_evidence_and_never_relaxes_unconfirmed_start():
    response, sample = trained()
    restored = FanResponse()
    saved = json.loads(json.dumps(response.thermal.profiles))
    restored.thermal.restore(saved)
    for state in ("idle", "starting", "guard", "running", "running"):
        sample["now"] += 10
        restored.load(sample, "pc1", state)
        if state != "running":
            assert not restored.thermal.weight
    assert restored.thermal.weight > 0
    sample["now"] += 30
    assert restored.load(sample, "pc1", "running") == 1
    assert not restored.thermal.weight
    saved["heat"]["fraction"] = float("nan")
    restored.thermal.restore(saved)
    assert not restored.thermal.profiles


def test_short_cycles_or_duplicate_samples_do_not_train():
    _, _, sample, _ = steady("air_to_water", False)
    response = FanResponse()
    for _ in range(12):
        for state in ["starting", *(["running"] * 8), "idle"]:
            sample["now"] += 10
            response.load(sample, "coil", state)
    for _ in range(100):
        response.load(sample, "coil", "running")
    assert not response.thermal.profiles


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("heat", [True, False])
def test_closed_loop_after_learning_reacts_to_abrupt_full_capacity(kind, heat):
    control, raw, sample, plan = steady(kind, heat)
    inlet = Air.from_rh(sample["temperature"], sample["humidity"])
    level = 0.3
    weights = []
    speeds = []
    for seconds in range(0, 1200, 10):
        sample["now"] += 10
        speed = command(control, raw, sample, plan)[SUPPLY]
        pump = configured_pump(sample, 36 * speed)
        _, level, *_ = pump.advance(level, 0.3 if seconds < 720 else 1, 10)
        supply = pump.leaving(inlet, level).t
        assert pump.low + pump.duct_margin <= supply <= pump.high - pump.duct_margin
        sample.update(supply_speed=speed, supply_temperature=supply)
        weights.append(control.fan_response.thermal.weight)
        speeds.append(speed)
    assert max(weights[:72]) > 0
    assert min(weights[73:]) == 0
    assert max(speeds[72:]) > max(speeds[60:72])


def test_water_probe_quantization_skips_a_scan_without_restarting_transport_lag():
    response = FanResponse()
    _, _, sample, _ = steady("air_to_water", True)
    for _ in range(32):
        sample["now"] += 10
        response.load(sample, "coil", "running")
        before = response.thermal.profiles.copy()
        sample["now"] += 2
        sample["supply_temperature"] += 0.1
        response.load(sample, "coil", "running")
        assert response.thermal.weight == 0
        assert response.thermal.profiles == before
        sample["supply_temperature"] -= 0.1
    assert response.thermal.profiles["heat"]["count"] >= 3
    sample["now"] += 10
    response.load(sample, "coil", "running")
    assert response.thermal.weight > 0
