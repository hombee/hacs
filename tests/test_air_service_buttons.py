"""Exercise Home Assistant's button services against simulated PLC registers."""

from time import time
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from test_air_components import SUPPLY, direct
from test_air_intelligence import _live_forecast, _panel, _switch

from custom_components.hombee.const import DOMAIN
from custom_components.hombee.intelligence.alarm_reset import RESET
from custom_components.hombee.modbus_client import HombeeAirModbusError

__all__ = ["direct"]

TEST = "test_minimum"
RESET_BUTTON = "reset_alarms"
SUMMARY = "alarm_air_flw_sw"
A24 = "alarm_supply_air_flw_sw"


def entity(hass, key, platform="button"):
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        platform, DOMAIN, f"hombee_test_unit_intelligence_{key}"
    )
    assert entity_id
    return entity_id


async def press(hass, key):
    await hass.services.async_call(
        "button", "press", {"entity_id": entity(hass, key)}, blocking=True
    )
    await hass.async_block_till_done()


def panel(*, return_enabled=False):
    return _panel(
        {
            "UnitWorkPermit": 1,
            "DIN_SupplyAirFlwSw.Enabled": 1,
            "DIN_SupplyAirFlwSw.Val": 0,
            "DIN_ReturnAirFlwSw.Enabled": int(return_enabled),
            "DIN_ReturnAirFlwSw.Val": 0,
        }
    )


async def test_controls_share_device_and_test_is_manual(hass, direct):
    client, control = direct
    registry = er.async_get(hass)
    switch = registry.async_get("switch.hombee_air_intelligence")
    for action in (TEST, RESET_BUTTON):
        button = registry.async_get(entity(hass, action))
        assert button.device_id == switch.device_id and button.entity_category is None
        assert button.translation_key == f"intelligence_{action}"
    result = entity(hass, "minimum_result", "sensor")
    assert hass.states.get(result).state == "idle"
    await press(hass, TEST)
    assert hass.states.get(result).state == "inactive"
    assert not control.enabled and not client.writes
    await _switch(hass, True)
    with patch.object(control.runtime, "panel", panel()):
        await press(hass, TEST)
        assert hass.states.get(result).state == "plant_busy"
        assert not control.fan_minimum.testing
        assert all(key != RESET for key, _ in client.writes)


async def test_start_and_cancel_minimum_on_an_idle_unit(hass, direct):
    client, control = direct
    client.raw.update(
        do_heat_cool_com_dout_val=0,
        do_heat_cool_heat_dout_val=0,
        ao_heat_cool_aout_val=0,
        ret_air_co2_lev_mdb=0,
        msk_heat_img=0,
        temp_to_regulation=220,
        outdoor_temperature=180,
        supply_temperature=220,
        supply_fan_request=300,
        return_fan_request=300,
        min_supply_fan_set_value=20,
    )
    control.targets["hvac_mode"] = "fan_only"
    result = entity(hass, "minimum_result", "sensor")
    with patch.object(control.runtime, "panel", panel()):
        await control.runtime.fast.async_refresh()
        await _switch(hass, True)
        assert control.status == "active"
        await press(hass, TEST)
        assert hass.states.get(result).state == "supply"
        assert hass.states.get(result).attributes["target_pct"] == 30
        assert client.raw[SUPPLY] >= 30
        await press(hass, TEST)
        assert hass.states.get(result).state == "cancelled"
        assert not control.fan_minimum.testing
        assert not any(k.startswith("min_") for k, _ in client.writes)


@pytest.mark.parametrize("enabled", [False, True])
async def test_confirmed_pulse_resumes_hai_without_program_write(hass, direct, enabled):
    client, control = direct
    client.raw.update({A24: 1, SUMMARY: 1})
    original = client.async_write

    def write(register, value):
        if register.key == RESET and value == 1:
            client.raw.update({A24: 0, SUMMARY: 0})
        return original(register, value)

    with (
        patch.object(control.runtime, "panel", panel()),
        patch.object(client, "async_write", write),
    ):
        if enabled:
            await _switch(hass, True)
            assert control.status == "hold"
        await press(hass, RESET_BUTTON)
        assert control.enabled and control.status == "active", control.reason
        assert [v for k, v in client.writes if k == RESET] == [1, 0]
        assert not any(k in (A24, SUMMARY, "program_mode") for k, _ in client.writes)


@pytest.mark.parametrize(
    "fault",
    [
        "alarm_fire_alarm",
        "alarm_heater_ovld",
        "alarm_afreeze_signal",
        "alarm_supply_filtr1",
        "alarm_supply_fan_ovld",
        RESET,
        "contact",
        "disabled",
        "missing",
        "alarm_ret_air_flw_sw",
        "permit",
        "summary",
    ],
)
async def test_reset_cannot_clear_other_alarms_or_override_protection(
    hass, direct, fault
):
    client, control = direct
    flags = panel()
    client.raw.update({A24: 1, SUMMARY: 1})
    if fault == "contact":
        flags.data["DIN_SupplyAirFlwSw.Val"] = 1
    elif fault == "disabled":
        flags.data["DIN_SupplyAirFlwSw.Enabled"] = 0
    elif fault == "missing":
        del flags.data["DIN_SupplyAirFlwSw.Val"]
    elif fault == "permit":
        flags.data["UnitWorkPermit"] = 0
    elif fault == "summary":
        client.raw[A24] = 0
    else:
        client.raw[fault] = 1
    with (
        patch.object(control.runtime, "panel", flags),
        pytest.raises(HomeAssistantError),
    ):
        await press(hass, RESET_BUTTON)
    assert not client.writes and not control.enabled


async def test_persistent_alarm_is_never_retried(hass, direct):
    client, control = direct
    client.raw[A24] = 1
    with (
        patch.object(control.runtime, "panel", panel()),
        pytest.raises(HomeAssistantError),
    ):
        await press(hass, RESET_BUTTON)
    assert client.writes == [(RESET, 1), (RESET, 0)]
    assert not control.enabled


async def test_failed_high_edge_still_releases_reset_without_enabling(direct):
    client, control = direct
    client.raw[A24] = 1
    original = client.async_write

    def write(register, value):
        if register.key == RESET and value:
            raise HombeeAirModbusError("lost confirmation")
        return original(register, value)

    with (
        patch.object(control.runtime, "panel", panel()),
        patch.object(client, "async_write", write),
        pytest.raises(HombeeAirModbusError),
    ):
        await control.async_reset_alarms()
    assert client.writes == [(RESET, 0)]
    assert not control.enabled


async def test_no_alarm_skips_the_reset_pulse(hass, direct):
    client, control = direct
    await press(hass, RESET_BUTTON)
    assert control.enabled and control.status == "active"
    assert not any(key == RESET for key, _ in client.writes)


async def test_stuck_high_readback_does_not_enable(hass, direct):
    client, control = direct
    client.raw[A24] = 1
    original = client.async_write

    def write(register, value):
        future = original(register, value)
        if register.key == RESET:
            client.raw[A24] = 0
            client.raw[RESET] = 1
        return future

    with (
        patch.object(control.runtime, "panel", panel()),
        patch.object(client, "async_write", write),
        pytest.raises(HomeAssistantError),
    ):
        await press(hass, RESET_BUTTON)
    assert not control.enabled and client.writes == [(RESET, 1), (RESET, 0)]


def prepare_sweep(hass, client, control, *, nominal=3600, return_min=15):
    client.raw.update(
        do_heat_cool_com_dout_val=0,
        do_heat_cool_heat_dout_val=0,
        ao_heat_cool_aout_val=0,
        ret_air_co2_lev_mdb=0,
        msk_heat_img=0,
        temp_to_regulation=220,
        outdoor_temperature=180,
        supply_temperature=220,
        supply_fan_request=300,
        return_fan_request=300,
        min_supply_fan_set_value=30,
        min_return_fan_set_value=return_min,
    )
    hass.config_entries.async_update_entry(
        control.entry,
        options={"nominal_air_flow_m3h": nominal, "rated_wet_flow_m3h": 600},
    )
    control.targets["hvac_mode"] = "fan_only"


@pytest.mark.parametrize(
    ("nominal", "return_min", "interrupt"),
    [(3600, 15, "command"), (2700, 30, "pressure")],
)
async def test_manual_minimum_with_linked_forecast(
    hass, direct, ws_gateway, *, nominal, return_min, interrupt
):
    """Advisory renewals allow a step, actual conflicts roll it back."""
    client, control = direct
    prepare_sweep(hass, client, control, nominal=nominal, return_min=return_min)
    contacts = panel(return_enabled=return_min == 30)
    runtime = hass.data["hombee_linked_autopilot"]
    url = f"wss://hombee.app/api/energy/local/instances/{runtime.instance}/ws"
    forecast = _live_forecast()
    ws_gateway.reply(url, "linked-autopilot", body=forecast)
    await runtime.refresh()
    minimum = "min_supply_fan_set_value"
    clock = 1000
    with (
        patch.object(control.runtime, "panel", contacts),
        patch(
            "custom_components.hombee.intelligence.controller.monotonic", lambda: clock
        ),
    ):
        await control.runtime.fast.async_refresh()
        await _switch(hass, True)
        assert control.attributes["autopilot_plan"] == forecast["plan"]["planId"]
        with patch.object(
            control.filter_scan, "plan", wraps=control.filter_scan.plan
        ) as scan:
            await control.run(force=True)
            assert not scan.call_args.kwargs["permitted"]
        await press(hass, TEST)
        assert control.fan_minimum.result == "supply"

        clock += 20
        forecast = _live_forecast()
        forecast["plan"]["planId"] += 1
        forecast["plan"]["slots"][0]["buyPrice"] += 1
        ws_gateway.reply(url, "linked-autopilot", body=forecast)
        await runtime.refresh()
        await hass.async_block_till_done()
        assert control.applied_plan.plan == forecast["plan"]["planId"]
        assert client.raw[minimum] == 30
        clock += 10
        await control.run()
        assert client.raw[minimum] == client.raw[SUPPLY] == 29
        assert control.last_decision["diagnostics"]["source"] == "autopilot"
        assert client.raw["min_return_fan_set_value"] == return_min

        clock += 5
        client.raw["supply_fan_request"] = 290
        if interrupt == "command":
            control.hint = {"temperature": 22, "expires_at": time() + 60}
        else:
            client.raw[A24] = 1
        await control.run()
        assert control.fan_minimum.result == (
            "inhibited" if interrupt == "command" else "pressure_loss"
        )
        assert client.raw[minimum] == 30
        assert control.commission.pending is None


@pytest.mark.parametrize("end", ["cancel", "complete", "pressure"])
async def test_manual_sweep_lowers_controller_minimum_every_thirty_seconds(
    hass, direct, end
):
    client, control = direct
    minimum = "min_supply_fan_set_value"
    prepare_sweep(hass, client, control)
    clock = 1000
    with (
        patch.object(control.runtime, "panel", panel()),
        patch(
            "custom_components.hombee.intelligence.controller.monotonic", lambda: clock
        ),
    ):
        await control.runtime.fast.async_refresh()
        await _switch(hass, True)
        assert client.raw[SUPPLY] == 30
        await press(hass, TEST)
        stop = {"cancel": 28, "complete": 15, "pressure": 24}[end]
        for previous in range(30, stop - 1, -1):
            if previous == stop and end != "complete":
                break
            for elapsed in (5, 10, 15, 20, 25, 29, 30):
                clock = 1000 + (30 - previous) * 30 + elapsed
                client.raw["supply_fan_request"] = 10 * client.raw[SUPPLY]
                await control.run()
                if elapsed < 30:
                    assert client.raw[minimum] == previous
            if previous == 15:
                assert control.fan_minimum.result == "complete"
                break
            assert client.raw[minimum] == client.raw[SUPPLY] == previous - 1, (
                control.fan_minimum.result,
                control.reason,
                client.writes,
            )
            assert (await control.store.async_load())["fan_trial"] == {
                "side": "supply",
                "target": previous - 1,
            }
        expected = list(range(29, stop - 1, -1))
        if end == "cancel":
            await press(hass, TEST)
            expected.append(29)
            assert client.raw[SUPPLY] >= 29
        if end == "pressure":
            clock += 5
            client.raw["supply_fan_request"] = 10 * client.raw[SUPPLY]
            client.raw[A24] = 1
            await control.run()
            assert control.fan_minimum.result == "pressure_loss"
            expected.append(27)
        assert client.raw[minimum] == expected[-1]
        assert [v for k, v in client.writes if k == minimum] == expected
        assert control.fan_minimum.banks["supply"].minimum == expected[-1]
        assert (await control.store.async_load())["fan_trial"] is None
        assert not any(key == "min_return_fan_set_value" for key, _ in client.writes)


@pytest.mark.parametrize("current", [28, 27, 31])
async def test_recover_unfinished_trial_without_overwriting_panel_edit(direct, current):
    client, control = direct
    minimum = "min_return_fan_set_value"
    client.raw[minimum] = current
    control.fan_minimum.banks["return"].minimum = 29
    control.commission.load({"side": "return", "target": 28})
    await control.save()
    assert not control.enabled
    client.fail_writes = True
    await control.run()
    if current == 28:
        assert control.reason == "restore_pending"
        assert (await control.store.async_load())["fan_trial"]["target"] == 28
        client.fail_writes = False
        await control.run()
        assert client.raw[minimum] == 29
    else:
        assert not client.writes
    assert (await control.store.async_load())["fan_trial"] is None
