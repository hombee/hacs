"""Airflow switch trials, live pressure proof and native alarm priority."""

from unittest.mock import patch

import pytest
from homeassistant.helpers import issue_registry as ir
from test_air_components import INPUTS, RETURN, SUPPLY, _scan, direct
from test_air_intelligence import COIL, _panel, _switch

from custom_components.hombee.const import DOMAIN
from custom_components.hombee.intelligence.fan_pressure import (
    FILTER_NOTICES,
    FanMinimum,
)
from custom_components.hombee.intelligence.inputs import ALARMS, guard
from custom_components.hombee.intelligence.ventilation import (
    fan_commands,
    verify_fan_speed,
)

__all__ = ["direct"]
CONTACT = "panel_DIN_SupplyAirFlwSw"
RETURN_CONTACT = "panel_DIN_ReturnAirFlwSw"
SUMMARY = "alarm_air_flw_sw"
A24 = "alarm_supply_air_flw_sw"
A25 = "alarm_ret_air_flw_sw"
FILTER = "alarm_supply_filtr1"
START = 1_800_000_000


def readings(speed=30):
    return {
        **INPUTS,
        **dict.fromkeys(ALARMS, 0),
        "panel_UnitWorkPermit": 1,
        CONTACT + ".Enabled": 1,
        CONTACT + ".Val": 0,
        RETURN_CONTACT + ".Enabled": 0,
        RETURN_CONTACT + ".Val": 0,
        "min_supply_fan_set_value": 15,
        "min_return_fan_set_value": 15,
        "supply_fan_request": speed * 10,
        "return_fan_request": 300,
        SUPPLY: speed,
        RETURN: 30,
        "fans_running": 1,
        "humidifier_request": 0,
        "msk_dehum_img": 0,
        **{
            f"do_{plant}_com_dout_val": 0
            for plant in ("heat_cool", "pc1", "pc2", "pc3")
        },
        **{
            f"{kind}{n}_req_final": 0
            for kind in ("heater", "cooler")
            for n in range(1, 5)
        },
    }


def scan(state, seconds, speed=30, *, changes=None, permitted=True, **kwargs):
    raw = {**readings(speed), **(changes or {})}
    sample = {
        "now": START + seconds,
        "supply_fan_min": 15,
        "supply_fan_max": 100,
        "return_fan_min": 15,
        "return_fan_max": 100,
        "supply_speed": speed,
        "wet_speed": 30,
        "temperature": 22,
        "target_temperature": 22,
        "heating_season": True,
        "humidity": 45,
        "outdoor_temperature": 18,
        "fan_mode": "auto",
        **kwargs,
    }
    state.plan(
        raw,
        sample,
        {SUPPLY: [101, speed], RETURN: [101, 30]},
        seconds,
        permitted=permitted,
    )
    return sample


def trial():
    state = FanMinimum()
    state.start()
    for seconds in range(0, 31, 10):
        sample = scan(state, seconds)
    assert sample["supply_fan_min"] == 29 and state.testing
    return state


def test_manual_sweep_confirms_each_step_and_respects_the_configured_floor():
    state = trial()
    for seconds in range(40, 71, 10):
        sample = scan(state, seconds, 29, supply_fan_min=28)
    assert state.target == 28 and state.banks["supply"].minimum == 30
    for seconds in range(80, 111, 10):
        sample = scan(state, seconds, 28, supply_fan_min=28)
    assert state.result == "complete" and state.confirmed == {"supply": 28}
    assert sample["supply_fan_min"] == 28
    assert scan(state, 390, 28, heating=True)["supply_fan_min"] == 30
    assert scan(state, 400, 28, supply_fan_min=35)["supply_fan_min"] == 35
    assert scan(state, 410, 28, supply_fan_max=26)["supply_fan_min"] == 26
    stored = FanMinimum()
    stored.restore(state.saved())
    assert stored.banks["supply"].minimum == 28 and not stored.testing


def test_no_automatic_probes_even_after_long_periods():
    state = FanMinimum()
    for seconds in range(0, 3600, 10):
        assert scan(state, seconds)["supply_fan_min"] == 30
        assert state.result == "idle"


@pytest.mark.parametrize(
    "changes",
    [
        {"heating": True},
        {"target_temperature": 23},
        {"heating_season": False, "target_temperature": 21},
        {"changes": {FILTER: 1}},
        {"cooling": True},
        {"coil_on": True},
        {"permitted": False},
        {"window_open": True},
        {"filter_test_floor": 40},
        {"changes": {"heater1_req_final": 100}},
        {"changes": {"do_pc1_com_dout_val": 1}},
        {"changes": {"supply_fan_request": 300}},
        {"co2": 1300},
        {"outdoor_temperature": 0},
        {"changes": {"panel_UnitWorkPermit": 0}},
    ],
)
def test_interrupt_trial_and_restore_confirmed_floor(changes):
    state = trial()
    scan(state, 40, 29)
    assert scan(state, 50, 29, **changes)["supply_fan_min"] == 30
    assert not state.testing


def test_gaps_restart_and_corrupt_state_cannot_certify_a_trial():
    state = trial()
    saved = state.saved()
    assert scan(state, 350, 29)["supply_fan_min"] == 30
    restored = FanMinimum()
    restored.restore(saved)
    assert restored.saved() == saved and not restored.testing
    for value in (None, {}, {"supply": dict(saved["supply"], minimum=2)}):
        fresh = FanMinimum()
        fresh.restore(value)
        assert fresh.banks["supply"].minimum == 30


def test_failed_trial_backs_off_without_scheduling_a_second_drop():
    state = FanMinimum()
    bank = state.banks["supply"]
    state.start()
    for i in range(7):
        for seconds in range(0, 31, 10):
            scan(state, i * 40 + seconds, 30 - i)
    assert state.target == 23
    scan(state, 280, 23)
    state.fault({**readings(23), CONTACT + ".Val": 1}, {SUPPLY: [101, 23]}, 285)
    assert state.result == "pressure_loss"
    assert bank.minimum == 26 and not bank.service
    for seconds in range(90000, 90301, 10):
        assert scan(state, seconds, 26)["supply_fan_min"] == 26
    assert not state.testing


def test_ceiling_service_latch_clears_after_proven_recovery():
    state = FanMinimum()
    scan(state, 0)
    state.fault({**readings(), A24: 1, CONTACT + ".Val": 1}, {SUPPLY: [101, 30]}, 5)
    assert state.banks["supply"].service
    restored = FanMinimum()
    restored.restore(state.saved())
    for seconds in range(10, 310, 10):
        scan(restored, seconds)
        assert restored.banks["supply"].service
    scan(restored, 310)
    assert not restored.banks["supply"].service


def test_two_pressure_switches_test_only_one_path_and_never_test_without_proof():
    state = FanMinimum()
    state.start()
    for seconds in range(0, 31, 10):
        scan(state, seconds, changes={RETURN_CONTACT + ".Enabled": 1})
    assert state.effective == {"supply": 29, "return": 30}
    scan(state, 310, changes={CONTACT + ".Enabled": 0})
    assert not state.effective
    assert scan(state, 320, fan_mode="low")["supply_fan_min"] == 15


def test_writer_respects_learned_floor_and_uses_thermal_reserve():
    state = FanMinimum()
    state.banks["supply"].minimum = 26
    sample = scan(state, 0, 26)
    plan = {"supply_speed": 15, "return_speed": 30}
    assert (
        fan_commands(readings(26), 1, {}, sample=sample, plan=plan)["supply_fan"] == 26
    )
    assert (
        fan_commands(readings(26), 1, {}, sample=sample, plan=plan, pump_on=True)[
            "supply_fan"
        ]
        == 30
    )
    with pytest.raises(ValueError, match="fan_limits_changed"):
        verify_fan_speed(sample, SUPPLY, 25)


@pytest.mark.parametrize(
    "changes",
    [
        {CONTACT + ".Enabled": 0},
        {CONTACT + ".Val": None},
        {CONTACT + ".Val": 1},
        {"panel_UnitWorkPermit": 0},
        {"panel_UnitWorkPermit": None},
        {"fans_running": 0},
        {"do_supply_fan_do1_val": 0},
        {"supply_fan_request": 0},
        {"do_run_dout_val": 0},
        {A25: 1},
        {A24: None},
        {A24: 2},
        {A24: 1},
        {SUMMARY: 1},
        {"alarm_filtr_work_hrs": 1},
        {"alarm_supply_filter1_press": 1},
        {FILTER: None},
        {FILTER: 2},
        {"panel_DIN_FireAlarm.Val": 1},
    ],
)
def test_pressure_loss_or_another_interlock_remains_blocking(changes):
    raw = {**readings(), SUPPLY: 101, RETURN: 101, FILTER: 1}
    assert guard(raw) is None
    assert guard({**raw, **changes}) is not None


def test_return_pressure_proof_is_independent():
    raw = {
        **readings(),
        SUPPLY: 101,
        RETURN: 101,
        A25: 1,
        RETURN_CONTACT + ".Enabled": 1,
    }
    assert guard(raw) == "native_alarm"
    assert guard({**raw, RETURN_CONTACT + ".Val": 1}) == "native_alarm"


@pytest.mark.parametrize("key", sorted(FILTER_NOTICES))
def test_dirty_filter_indications_allow_proven_running_unit(key):
    raw = {**readings(), SUPPLY: 101, RETURN: 101, key: 1}
    assert key in ALARMS and guard(raw) is None
    assert guard({**raw, CONTACT + ".Val": 1}) is not None
    assert guard({**raw, A24: 1}) == "native_alarm"


async def test_filter_warning_keeps_heat_and_pressure_loss_releases(hass, direct):
    client, control = direct
    client.raw.update(supply_fan_request=300, return_fan_request=300)
    panel = _panel(
        {
            "UnitWorkPermit": 1,
            "DIN_SupplyAirFlwSw.Enabled": 1,
            "DIN_SupplyAirFlwSw.Val": 0,
        }
    )
    with patch.object(control.runtime, "panel", panel):
        await _switch(hass, True)
        assert client.raw[COIL] == 100
        client.raw["supply_fan_request"] = 10 * client.raw[SUPPLY]
        client.raw[FILTER] = 1
        await _scan(hass, control)
        assert control.status == "active" and client.raw[COIL] == 100
        client.raw[A24] = client.raw[SUMMARY] = 1
        panel.data["DIN_SupplyAirFlwSw.Val"] = 1
        await _scan(hass, control)
        assert control.enabled and control.status == "hold"
        assert client.raw[COIL] == 101
        panel.data["DIN_SupplyAirFlwSw.Val"] = 0
        await _scan(hass, control)
        issue = ir.async_get(hass).async_get_issue(DOMAIN, "fan_pressure_test_unit")
        assert issue and issue.translation_key == "fan_pressure_service"
        await control.run(force=True)
        assert control.status == "hold"
        client.raw[A24] = client.raw[SUMMARY] = 0
        await control.run(force=True)
        assert control.status == "active" and client.raw[COIL] == 100
        assert not any(
            key in (A24, SUMMARY, FILTER, "min_supply_fan_set_value")
            for key, _ in client.writes
        )


def test_filter_notice_during_write_vetoes_pending_trial():
    state = trial()
    sample = scan(state, 40, 29)
    state.apply(sample, {**readings(29), FILTER: 1})
    assert sample["supply_fan_min"] == 30
    with pytest.raises(ValueError, match="fan_limits_changed"):
        verify_fan_speed(sample, SUPPLY, 29)


def test_no_learning_without_fresh_ownership_or_from_summary_only():
    state = FanMinimum()
    bank = state.banks["supply"]
    bank.minimum = 20
    for changes, owners, delay in [
        ({A24: 1}, {}, 5),
        ({A24: 1}, {SUPPLY: [101, 29]}, 5),
        ({A24: 1}, {SUPPLY: [101, 20]}, 26),
        ({SUMMARY: 1}, {SUPPLY: [101, 20]}, 5),
        ({A25: 1}, {SUPPLY: [101, 20]}, 5),
    ]:
        scan(state, 0, 20)
        state.fault({**readings(20), **changes}, owners, delay)
        assert bank.minimum == 20 and not bank.service


def test_return_pressure_trip_only_raises_return_and_caps_at_thirty():
    state = FanMinimum()
    state.banks["return"].minimum = 28
    changes = {RETURN_CONTACT + ".Enabled": 1, "return_fan_request": 280, RETURN: 28}
    raw = {**readings(), **changes}
    owned = {RETURN: [101, 28], SUPPLY: [101, 30]}
    sample = scan(FanMinimum(), 0)
    sample.update(return_fan_min=15)
    state.plan(raw, sample, owned, 0, permitted=True)
    state.fault({**raw, A25: 1, "return_fan_request": 0}, owned, 5)
    assert state.banks["return"].minimum == 30
    assert not state.banks["supply"].service


def test_independent_operating_floor_thirty_blocks_a_lower_test():
    state = FanMinimum()
    state.start()
    for seconds in range(0, 600, 10):
        sample = scan(state, seconds, supply_fan_min=30)
        assert sample["supply_fan_min"] == 30
    assert state.result == "complete" and state.confirmed == {"supply": 30}


def test_delayed_feedback_requires_another_thirty_seconds():
    state = trial()
    state.note_command({SUPPLY: 29}, 30)
    scan(state, 35, 29, changes={"supply_fan_request": 300})
    for second in (40, 50, 60, 69):
        scan(state, second, 29)
        assert state.target == 29
    scan(state, 70, 29)
    assert state.target == 28
