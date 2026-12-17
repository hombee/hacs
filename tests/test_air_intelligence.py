"""End-to-end opt-in, PLC ownership and household plan execution in HA."""

from __future__ import annotations

from time import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from autopilot.ha_autopilot_support import SimulatedPort, action, climate, plan
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from test_climate import _setup_mock_client

from custom_components.hombee.autopilot import Runner
from custom_components.hombee.autopilot.engine import Executor
from custom_components.hombee.intelligence.inputs import ALARMS, OVERRIDES
from custom_components.hombee.registers import REGISTERS_BY_KEY

SWITCH = "switch.hombee_air_intelligence"
TEMP = "comfort_heating_temperature_setpoint"
FAN = "comfort_program_fan_gear"
HUMIDITY = "comfort_heating_humidity_setpoint"
RAW = {
    **dict.fromkeys(OVERRIDES, 101),
    "unit_status": 13,
    "unit_cool_heat_mode": True,
    TEMP: 240,
    FAN: 2,
    HUMIDITY: 500,
    "outdoor_temperature": 30,
    "supply_temperature": 310,
    "supply_humidity": 300,
    "temperature_lead_sensor": 1,
    "humidity_lead_sensor": 0,
    "temp_to_regulation": 236,
    "hum_to_regulation": 490,
    "room_temperature": 0,
    "room_humidity": 0,
    "ret_air_co2_lev_mdb": 1200,
}


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir):
    return hass_tmp_config_dir


@pytest.fixture
async def unit(hass):
    with patch("custom_components.hombee.async_start_controller_time_sync"):
        client, entry = await _setup_mock_client(hass, RAW)
        yield client, entry.runtime_data.intelligence
        await hass.config_entries.async_unload(entry.entry_id)


async def _switch(hass, enabled, user_id=None):
    await hass.services.async_call(
        "switch",
        "turn_on" if enabled else "turn_off",
        {"entity_id": SWITCH},
        context=Context(user_id=user_id),
        blocking=True,
    )
    await hass.async_block_till_done()


async def test_real_mpc_sensor_choice_switch_and_handback(hass, unit):
    client, control = unit
    state = hass.states.get(SWITCH)
    assert state.state == "off"
    assert state.name == "Hombee Air Intelligence"
    registered = er.async_get(hass).async_get(SWITCH)
    assert registered.entity_category == "config"
    assert (
        registered.device_id
        == er.async_get(hass).async_get("climate.hombee_air").device_id
    )
    assert not client.writes and not control.telemetry.pending
    await _switch(hass, True)
    assert control.status == "active", control.reason
    assert control.model["observed"] == 23.6
    assert control.telemetry.pending == 1
    assert control.last_decision["diagnostics"]["horizon_hours"] == 24
    assert client.raw[FAN] == 3
    assert {k for k, _ in client.writes} <= {TEMP, HUMIDITY, FAN}
    await _switch(hass, False)
    assert not control.owned and not control.telemetry.pending
    assert all(client.raw[k] == RAW[k] for k in (TEMP, HUMIDITY, FAN))
    assert hass.states.get(SWITCH).state == "off"


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("unit_status", 5, "native_program"),
        ("program_mode", 5, "native_program"),
        (OVERRIDES[0], 0, "service_override"),
        (ALARMS[0], True, "native_alarm"),
        ("current_temperature_setpoint", 220, "native_regulation"),
        ("temp_to_regulation", -32768, "invalid_temperature"),
    ],
)
async def test_interlocks(hass, unit, key, value, reason):
    client, control = unit
    client.raw[key] = value
    await control.runtime.slow.async_refresh()
    await control.runtime.fast.async_refresh()
    await _switch(hass, True)
    assert control.status == "hold"
    assert control.reason == reason
    assert not client.writes


async def test_other_writer_wins_and_user_requests_pause(hass, unit):
    client, control = unit
    await _switch(hass, True)
    client.raw[FAN] = 1
    await control.runtime.async_write(REGISTERS_BY_KEY[TEMP], 225)
    assert not control.owned
    assert client.raw[TEMP] == 225
    assert client.raw[FAN] == 1
    assert control.manual_until > time()
    await control.run(force=True)
    assert control.reason == "manual"
    await _switch(hass, False)
    assert client.raw[TEMP] == 225 and client.raw[FAN] == 1


async def test_reconnect_retries_restore_after_explicit_disable(hass, unit):
    client, control = unit
    await _switch(hass, True)
    client.fail_writes = True
    with pytest.raises(HomeAssistantError, match="restore pending"):
        await control.async_set_enabled(False)
    assert not control.telemetry.enabled
    assert control.attributes["restore_pending"]
    assert (await control.store.async_load())["owned"]
    client.fail_writes = False
    await control.run()
    assert client.raw[FAN] == 2
    assert not (await control.store.async_load())["owned"]


async def test_unverified_write_fails_closed(hass, unit):
    client, control = unit
    client.reflect_writes = False
    await _switch(hass, True)
    assert control.status == "error"
    assert not control.owned
    assert len(client.writes) == 1


async def test_alarm_before_next_planning_cycle_releases_gear(hass, unit):
    client, control = unit
    await _switch(hass, True)
    client.raw[ALARMS[0]] = True
    await control.runtime.fast.async_refresh()
    await hass.async_block_till_done()
    assert control.reason == "native_alarm"
    assert not control.owned and client.raw[FAN] == 2


async def test_validated_autopilot_plan_uses_one_writer(hass, unit):
    client, control = unit
    port = SimulatedPort()
    now = int(time())
    port.time = now
    port.site_data["updated_at"] = now
    mapping = climate("hombee_air", temperature_step=0.1)
    port.set(mapping.device_id, "climate_mode", "auto")
    port.set(mapping.device_id, "climate_temperature", 24)
    port.set(mapping.device_id, "power_kw", 0.6)
    engine = Executor(port, "site", "executor", [mapping])
    runner = Runner(
        hass,
        SimpleNamespace(entry_id="executor"),
        {"installation_id": "site", "endpoint": "https://hombee.app"},
        engine,
        port,
    )
    hass.data["hombee_autopilot"] = {"executor": runner}
    target = action(mapping.device_id, "climate_temperature", 24)
    target.update(not_before=now - 1, expires_at=now + 100)
    request = plan(target)
    request.update(issued_at=now - 1, expires_at=now + 100, lease_expires_at=now + 60)
    assert (await engine.execute(request))[0]["status"] == "failed"
    await _switch(hass, True)
    client.raw[TEMP] = 240
    client.raw["current_temperature_setpoint"] = 240
    assert (await engine.execute(request))[0]["status"] == "verified"
    assert control.hint["temperature"] == 24
    assert control.hint["expires_at"] == now + 60
    assert not engine.state["owned"] and not port.writes
    assert (await engine.execute(request))[0]["status"] == "verified"
    assert (await runner._telemetry_capabilities())[0]["kinds"] == [
        "climate_temperature"
    ]
    client.raw["current_temperature_setpoint"] = 230
    assert (await engine.execute(request))[0]["status"] == "failed"
    client.raw["current_temperature_setpoint"] = 240
    port.set(mapping.device_id, "protection", True)
    assert (await engine.execute(request))[0]["status"] == "failed"
    await runner.release_air(request["actions"])
    assert not control.hint
    assert control.enabled
    hass.data.pop("hombee_autopilot")


async def test_restart_recovery_never_overwrites_panel(hass, unit):
    client, control = unit
    await control.store.async_save(
        {
            "enabled": False,
            "owned": {TEMP: [240, 238], FAN: [2, 3], OVERRIDES[0]: [101, 0]},
        }
    )
    client.raw[TEMP] = 238
    client.raw[FAN] = 1
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        assert await hass.config_entries.async_reload(control.entry.entry_id)
        await hass.async_block_till_done()
    assert client.writes == [(TEMP, 240)]
    assert client.raw[FAN] == 1
    assert not (await control.store.async_load())["owned"]
    assert hass.states.get(SWITCH).state == "off"


async def test_reload_preserves_consent_and_history(hass, unit, hass_admin_user):
    client, control = unit
    await _switch(hass, True, hass_admin_user.id)
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        assert await hass.config_entries.async_reload(control.entry.entry_id)
        await hass.async_block_till_done()
    current = control.entry.runtime_data.intelligence
    assert current.enabled and current.telemetry.enabled
    assert current.telemetry.pairing_user == hass_admin_user.id
    assert current.telemetry.pending >= 2
    assert hass.states.get(SWITCH).state == "on"
    await _switch(hass, False)
    assert not current.telemetry.pending
    assert current.telemetry.pairing_user is None


async def test_expired_advice_reverts_to_local_planner(hass, unit):
    client, control = unit
    await _switch(hass, True)
    client.raw["current_temperature_setpoint"] = client.raw[TEMP]
    client.raw["current_fan_gear"] = client.raw[FAN]
    await control.runtime.fast.async_refresh()
    await hass.async_block_till_done()
    control.hint = {"temperature": 23.7, "expires_at": time() - 1}
    await control.run()
    assert not control.hint
    assert control.status == "active"
    assert control.last_decision["diagnostics"]["source"] == "local"


async def test_panel_change_pauses_even_when_key_not_owned(hass, unit):
    client, control = unit
    await _switch(hass, True)
    client.raw[HUMIDITY] = 450
    client.raw["current_humidity_setpoint"] = 450
    control.settle_until = 0
    await control.runtime.slow.async_refresh()
    await control.runtime.fast.async_refresh()
    await hass.async_block_till_done()
    assert control.reason == "manual"
    assert client.raw[HUMIDITY] == 450
    assert client.raw[FAN] == 2


async def test_optional_panel_alarm_holds_control(hass, unit):
    client, control = unit
    control.runtime.panel = SimpleNamespace(
        last_update_success=True, data={"Al_BPC_HiPress.Active": 1}
    )
    await _switch(hass, True)
    assert not client.writes
    assert control.reason == "panel_alarm"
    control.runtime.panel = None


async def test_approved_air_objective_moves_only_the_active_program(hass, unit):
    client, control = unit
    client.raw["ret_air_co2_lev_mdb"] = 800
    client.raw["temp_to_regulation"] = 240
    await control.runtime.fast.async_refresh()
    await _switch(hass, True)
    for key, current in (
        (TEMP, "current_temperature_setpoint"),
        (FAN, "current_fan_gear"),
    ):
        client.raw[current] = client.raw[key]
    await control.runtime.slow.async_refresh()
    await control.runtime.fast.async_refresh()
    await hass.async_block_till_done()
    control.last_application = time() - 301
    mapping = climate("hombee_air", temperature_step=0.1)
    engine = SimpleNamespace(state={"reservations": {}})
    confirmed, moved = await control.advise(engine, mapping, 24.5, time() + 90)
    assert moved and confirmed is None
    assert client.raw[TEMP] > 240
    assert control.last_decision["diagnostics"]["source"] == "autopilot"
    assert "comfort_cooling_temperature_setpoint" not in client.raw
    client.raw["current_temperature_setpoint"] = client.raw[TEMP]
    assert await control.confirmed_target() == client.raw[TEMP] / 10
    await _switch(hass, False)
    assert client.raw[TEMP] == 240
