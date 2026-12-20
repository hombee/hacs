"""End-to-end opt-in, PLC ownership and household plan execution in HA."""

from __future__ import annotations

from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from autopilot.ha_autopilot_support import SimulatedPort, action, climate, plan
from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.core import Context, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from test_climate import _setup_mock_client

from custom_components.hombee.autopilot import Runner, linked
from custom_components.hombee.autopilot.engine import Executor
from custom_components.hombee.intelligence import components
from custom_components.hombee.intelligence.inputs import ALARMS, OVERRIDES
from custom_components.hombee.registers import REGISTERS_BY_KEY


def _live_forecast():
    now = int(time() * 1000)
    return {
        "protocol": 1,
        "siteId": 996506,
        "plan": {
            "planId": 6880,
            "expiresAtMs": now + 55_000,
            "slots": [
                {
                    "startMs": (now // 900_000 + i) * 900_000,
                    "buyPrice": 0.974,
                    "sellPrice": 0.7023,
                    "pvKw": 5.689,
                    "baseLoadKw": 3.605,
                    "solarChargeKw": 0.127,
                    "gridChargeKw": 1.273,
                    "dischargeKw": 0,
                    "socPercent": 21.8,
                }
                for i in range(96)
            ],
        },
    }


async def _discover(hass, hass_ws_client, hass_read_only_access_token, ws_gateway):
    admin = await hass_ws_client(hass)
    viewer = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    await admin.send_json({"id": 1, "type": "hombee/air/status"})
    status = (await admin.receive_json())["result"]
    instance = status["instanceId"]
    assert not status["enabled"] and not status["configured"]
    command = {
        "type": "hombee/autopilot/refresh",
        "instanceId": instance,
        "hash": status["autopilotHash"],
    }
    await viewer.send_json({"id": 1, **command})
    assert not (await viewer.receive_json())["success"]
    await admin.send_json({"id": 2, **command, "instanceId": "wrong"})
    assert not (await admin.receive_json())["success"]
    assert not ws_gateway.calls
    return admin, command, instance


async def _settle(hass, client, control):
    await control.runtime.fast.async_refresh()
    await hass.async_block_till_done()


async def test_automatic_link_tracks_app_without_household_entry(
    hass, unit, hass_ws_client, ws_gateway, hass_read_only_access_token
):
    client, control = unit
    admin, command, instance = await _discover(
        hass, hass_ws_client, hass_read_only_access_token, ws_gateway
    )
    url = f"wss://hombee.app/api/energy/local/instances/{instance}/ws"
    action = "linked-autopilot"
    body = _live_forecast()
    ws_gateway.reply(url, action, body=body)
    await admin.send_json({"id": 3, **command})
    assert (await admin.receive_json())["result"]["active"]
    assert ws_gateway.calls[0]["payload"] == {}
    assert not control.enabled
    await _switch(hass, True)
    assert control.attributes["autopilot_site"] == 996506
    assert control.attributes["autopilot_plan"] == 6880
    assert not control.hint
    assert control.last_decision["diagnostics"]["source"] == "autopilot"
    plan = linked.current(hass)
    first = control.forecast(plan, time())[0]
    assert first["solar_kw"] == pytest.approx(1.957)
    assert first["price"] == pytest.approx(0.974)
    assert first["export_price"] == pytest.approx(0.7023)
    row = {"start": plan.rows[0]["start"], "baseLoadKw": 1, "buyPrice": 3}
    adjusted = linked.household_rows(hass, [row])[0]
    assert adjusted["baseLoadKw"] == 1 and adjusted["buyPrice"] == 0.974
    runtime = hass.data["hombee_linked_autopilot"]
    for status, unavailable in (
        (200, {**body, "plan": None}),
        (200, {}),
        (200, {"protocol": 1, "plan": []}),
        (412, {"reason": "failed.solver.version_mismatch"}),
        (503, {}),
        (None, None),
    ):
        await _settle(hass, client, control)
        if status is None:
            ws_gateway.replies.clear()
        else:
            ws_gateway.reply(url, action, body=unavailable, status=status)
        await runtime.refresh()
        await hass.async_block_till_done()
        assert linked.current(hass) is None
        assert not control.attributes["autopilot"]
        assert control.status == "active" and COIL in control.owned
        assert client.raw[COIL] != 101 and not runtime.payload()
        assert control.last_decision["diagnostics"]["source"] == "local"
        await _settle(hass, client, control)
        ws_gateway.reply(url, action, body=body)
        await runtime.refresh()
        await hass.async_block_till_done()
        assert control.attributes["autopilot"]
    with patch.object(linked, "time", return_value=plan.expires):
        assert linked.current(hass) is None
    ws_gateway.replies.clear()
    await runtime.refresh()
    assert linked.current(hass) is None and runtime.cancel is not None
    ws_gateway.reply(url, action, status=401)
    await runtime.refresh()
    assert runtime.cancel is None
    assert linked.LinkedAutopilot(hass, instance).fingerprint != runtime.fingerprint


def test_reject_stale_future_or_misaligned_plan():
    body = _live_forecast()
    now = time()
    assert linked.decode(body, now + 80) is None
    assert linked.decode(body, now - 80) is None
    body["plan"]["slots"][1]["startMs"] += 1
    with pytest.raises(ValueError, match="Invalid slot"):
        linked.decode(body, now)


SWITCH = "switch.hombee_air_intelligence"
TEMP = "comfort_heating_temperature_setpoint"
FAN = "comfort_program_fan_gear"
HUMIDITY = "comfort_heating_humidity_setpoint"
COIL = "heating_cooling_manual_override"
RAW = {
    "do_run_dout_val": True,
    "winter_min_duct_temperature": 150,
    "winter_max_duct_temperature": 360,
    "do_heat_cool_com_dout_val": True,
    "do_heat_cool_heat_dout_val": True,
    "ao_heat_cool_aout_val": 750,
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
        hass.config_entries.async_update_entry(
            entry, options={"direct_outputs": ["heating_cooling"]}
        )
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
    assert state.name == "Hombee Air HAI: control"
    fast, slow = control.runtime.fast, control.runtime.slow
    original = fast.update_interval, slow.update_interval
    registered = er.async_get(hass).async_get(SWITCH)
    assert registered.entity_category is None
    assert (
        registered.device_id
        == er.async_get(hass).async_get("climate.hombee_air").device_id
    )
    assert not client.writes and not control.telemetry.pending
    await _switch(hass, True)
    assert control.status == "active", control.reason
    assert fast.update_interval.total_seconds() == 5
    assert slow.update_interval.total_seconds() == 30
    assert 0 < control.next_cycle - time() <= 60
    assert control.model["observed"] == 23.6
    assert control.telemetry.pending == 1
    assert control.last_decision["diagnostics"]["horizon_hours"] == 24
    assert control.last_decision["fan_gear"] == 3
    assert client.writes == [(COIL, 0)]
    assert client.raw[FAN] == 2
    await _switch(hass, False)
    assert (fast.update_interval, slow.update_interval) == original
    assert not control.owned and not control.telemetry.pending
    assert all(client.raw[k] == RAW[k] for k in (TEMP, HUMIDITY, FAN))
    assert hass.states.get(SWITCH).state == "off"


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("unit_status", 5, "unit_not_running"),
        ("fans_running", False, "unit_not_running"),
        ("heater_1_manual_override", 0, "service_override"),
        (ALARMS[0], True, "native_alarm"),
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
    assert 0 < control.next_cycle - time() <= 10
    assert not client.writes


async def test_plc_writes_blocked_while_hai_enabled_and_pre_hai_values_restored(
    hass, unit
):
    client, control = unit
    client.raw[COIL] = 55
    await _switch(hass, True)
    assert COIL in control.owned and control.owned[COIL][0] == 55
    assert "manual_until" not in control.attributes
    writes_before = list(client.writes)
    with pytest.raises(HomeAssistantError, match="Hombee Air Intelligence is enabled"):
        await control.runtime.async_write(REGISTERS_BY_KEY[TEMP], 225)
    assert client.writes == writes_before
    # Service writes and direct PLC entities are blocked without touching Modbus.
    with pytest.raises(HomeAssistantError, match="Hombee Air Intelligence is enabled"):
        await hass.services.async_call(
            "hombee",
            "write_register",
            {"installation_id": "test_unit", "key": TEMP, "value": 225},
            blocking=True,
        )
    program_select = er.async_get(hass).async_get_entity_id(
        "select", "hombee", "hombee_test_unit_program_mode"
    )
    assert program_select is not None
    with pytest.raises(HomeAssistantError, match="Hombee Air Intelligence is enabled"):
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": program_select, "option": "economy"},
            blocking=True,
        )
    assert client.writes == writes_before
    # Unpermitted heater override still holds for safety.
    client.raw["heater_1_manual_override"] = 50
    await control.run(force=True)
    assert control.status == "hold" and control.reason == "service_override"
    assert client.raw["heater_1_manual_override"] == 50
    client.raw["heater_1_manual_override"] = 101
    await control.run(force=True)
    assert control.status == "active" and COIL in control.owned
    # Disabling HAI restores the pre-HAI value (55) and unblocks PLC writes.
    await _switch(hass, False)
    assert client.raw[COIL] == 55
    await control.runtime.async_write(REGISTERS_BY_KEY[TEMP], 225)
    assert client.raw[TEMP] == 225


async def test_hai_config_entities_editable_on_and_off(hass, unit):
    _client, control = unit
    registry = er.async_get(hass)
    band_id = registry.async_get_entity_id(
        "number", "hombee", "hombee_test_unit_intelligence_comfort_band"
    )
    mode_id = registry.async_get_entity_id(
        "select", "hombee", "hombee_test_unit_intelligence_bms_coil_mode"
    )
    nominal_id = registry.async_get_entity_id(
        "number", "hombee", "hombee_test_unit_intelligence_nominal_air_flow_m3h"
    )
    max_flow_id = registry.async_get_entity_id(
        "number", "hombee", "hombee_test_unit_intelligence_maximum_air_flow_m3h"
    )
    assert (
        registry.async_get_entity_id(
            "text", "hombee", "hombee_test_unit_intelligence_supply_fan_curve"
        )
        is None
    )
    wet_id = registry.async_get_entity_id(
        "switch", "hombee", "hombee_test_unit_intelligence_use_wet_flow"
    )
    status_id = registry.async_get_entity_id(
        "sensor", "hombee", "hombee_test_unit_intelligence_status"
    )
    assert all((band_id, mode_id, nominal_id, max_flow_id, wet_id, status_id))
    assert registry.async_get(band_id).entity_category == "config"
    assert registry.async_get(status_id).entity_category == "diagnostic"
    assert hass.states.get(status_id).state == "off"

    # Editable while HAI is off
    await hass.services.async_call(
        "number", "set_value", {"entity_id": band_id, "value": 1.0}, blocking=True
    )
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": mode_id, "option": "cool_only"},
        blocking=True,
    )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": nominal_id, "value": 3300}, blocking=True
    )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": max_flow_id, "value": 3000}, blocking=True
    )
    with pytest.raises(HomeAssistantError, match="cannot exceed nominal"):
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": max_flow_id, "value": 3500},
            blocking=True,
        )
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": wet_id}, blocking=True
    )
    assert control.entry.options["comfort_band"] == 1.0
    assert control.entry.options["bms_coil_mode"] == "cool_only"
    assert control.entry.options["nominal_air_flow_m3h"] == 3300
    assert control.entry.options["maximum_air_flow_m3h"] == 3000
    assert control.entry.options["use_wet_flow"] is True

    # Also editable while HAI is on (without blocking!)
    await _switch(hass, True)
    assert hass.states.get(status_id).state == "active"
    await hass.services.async_call(
        "number", "set_value", {"entity_id": band_id, "value": 0.6}, blocking=True
    )
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": mode_id, "option": "auto"},
        blocking=True,
    )
    assert control.entry.options["comfort_band"] == 0.6
    assert control.entry.options["bms_coil_mode"] == "auto"
    assert control.status == "active"
    await _switch(hass, False)


async def test_reconnect_retries_restore_after_explicit_disable(hass, unit):
    client, control = unit
    await _switch(hass, True)
    client.fail_writes = True
    with pytest.raises(HomeAssistantError, match="restore pending"):
        await control.async_set_enabled(False)
    assert not control.telemetry.enabled
    assert control.attributes["restore_pending"]
    assert (await control.store.async_load())["outputs"]
    client.fail_writes = False
    await control.run()
    assert client.raw[COIL] == 101
    assert not (await control.store.async_load())["outputs"]


async def test_unverified_write_fails_closed(hass, unit):
    client, control = unit
    client.reflect_writes = False
    await _switch(hass, True)
    assert control.status == "error"
    assert not control.owned
    assert len(client.writes) == 1


async def test_alarm_before_next_planning_cycle_releases_output(hass, unit):
    client, control = unit
    await _switch(hass, True)
    client.raw[ALARMS[0]] = True
    await control.runtime.fast.async_refresh()
    await hass.async_block_till_done()
    assert control.reason == "native_alarm"
    assert not control.owned and client.raw[COIL] == 101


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
    target = action(mapping.device_id, "climate_temperature", 22.3)
    target.update(not_before=now - 1, expires_at=now + 100)
    request = plan(target)
    request.update(issued_at=now - 1, expires_at=now + 100, lease_expires_at=now + 60)
    assert (await engine.execute(request))[0]["status"] == "failed"
    await _switch(hass, True)
    client.raw[TEMP] = 240
    client.raw["current_temperature_setpoint"] = 240
    assert (await engine.execute(request))[0]["status"] == "verified"
    assert control.hint["temperature"] == 22.3
    assert control.hint["expires_at"] == now + 60
    assert not engine.state["owned"] and not port.writes
    assert (await engine.execute(request))[0]["status"] == "verified"
    assert (await runner._telemetry_capabilities())[0]["kinds"] == [
        "climate_temperature"
    ]
    client.raw["current_temperature_setpoint"] = 230
    assert (await engine.execute(request))[0]["status"] == "verified"
    assert client.raw[TEMP] == 240 and {k for k, _ in client.writes} == {COIL}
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
    assert not client.writes and client.raw[TEMP] == 238
    assert "owned" not in await control.store.async_load()
    assert client.raw[FAN] == 1
    assert not (await control.store.async_load())["outputs"]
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


async def test_plc_program_and_target_changes_do_not_affect_control(hass, unit):
    client, control = unit
    await _switch(hass, True)
    client.raw[HUMIDITY] = 450
    client.raw["current_humidity_setpoint"] = 450
    client.raw.update(
        program_mode=5,
        current_program=4,
        current_temperature_setpoint=-32768,
        current_fan_gear=0,
    )
    client.raw[TEMP] = -32768
    await control.runtime.slow.async_refresh()
    await control.runtime.fast.async_refresh()
    await hass.async_block_till_done()
    await control.run(force=True)
    assert control.status == "active" and control.owned[COIL][1] == 0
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


async def test_local_climate_changes_persist_without_program_writes(hass, unit):
    client, control = unit
    entity = "climate.hombee_air"
    assert hass.states.get(entity).attributes["fan_modes"] == ["low", "medium", "high"]
    assert hass.states.get(entity).attributes["hvac_modes"] == [
        "off",
        "heat",
        "cool",
        "heat_cool",
        "auto",
    ]
    await _switch(hass, True)
    assert hass.states.get(entity).attributes["hvac_modes"] == [
        "off",
        "heat",
        "cool",
        "heat_cool",
        "auto",
        "fan_only",
    ]
    assert hass.states.get(entity).attributes["min_humidity"] == 0
    assert hass.states.get(entity).attributes["fan_modes"] == [
        "auto",
        "low",
        "medium",
        "high",
    ]
    assert hass.states.get(entity).attributes["fan_mode"] == "auto"
    for service, key, value in [
        ("set_temperature", "temperature", 26.2),
        ("set_humidity", "humidity", 53),
        ("set_fan_mode", "fan_mode", "low"),
    ]:
        await hass.services.async_call(
            "climate", service, {"entity_id": entity, key: value}, blocking=True
        )
        await hass.async_block_till_done()
        assert hass.states.get(entity).attributes[key] == value
    assert client.raw[COIL] == 100
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        assert await hass.config_entries.async_reload(control.entry.entry_id)
        await hass.async_block_till_done()
    current = control.entry.runtime_data.intelligence
    assert current.targets == {
        "hvac_mode": "auto",
        "target_temperature": 26.2,
        "target_temperature_low": 20.0,
        "target_temperature_high": 24.0,
        "target_humidity": 53,
        "fan_gear": 1,
        "fan_mode": "low",
    }
    await hass.services.async_call(
        "climate",
        "set_fan_mode",
        {"entity_id": entity, "fan_mode": "auto"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity).attributes["fan_mode"] == "auto"
    await _switch(hass, False)
    assert {k for k, _ in client.writes} == {COIL}
    assert client.raw[COIL] == 101
    assert hass.states.get(entity).attributes["humidity"] == 50
    assert hass.states.get(entity).attributes["temperature"] == 24
    assert hass.states.get(entity).attributes["fan_mode"] == "medium"
    assert hass.states.get(entity).attributes["fan_modes"] == ["low", "medium", "high"]


async def test_default_options_take_full_control_without_editing_program(hass, unit):
    client, control = unit
    hass.config_entries.async_update_entry(control.entry, options={})
    await _switch(hass, True)
    assert control.status == "active" and COIL in control.owned
    assert all(k in components.DIRECT for k, _ in client.writes)
    await _switch(hass, False)
    assert client.raw[COIL] == 101


async def test_writer_rejects_non_actuators_and_invalid_values(hass, unit):
    client, control = unit
    for key, value in [
        (TEMP, 220),
        (FAN, 3),
        (HUMIDITY, 40),
        ("program_mode", 3),
        (COIL, 102),
        (COIL, -1),
        (COIL, True),
        (COIL, 1.2),
    ]:
        with pytest.raises(ValueError, match="invalid_actuator_command"):
            await control.write(key, value)
        with pytest.raises(ValueError, match="invalid_actuator_command"):
            await control.apply(control.raw(), {COIL: 30, key: value})
    assert not client.writes


@pytest.mark.parametrize(
    "channel",
    [
        "FireAlarm",
        "AFreeze_signal",
        "HeaterOvld",
        "SupplyAirFlwSw",
        "ReturnAirFlwSw",
        "Cooler1Alrm",
    ],
)
async def test_enabled_panel_signal_releases_outputs(hass, unit, channel):
    client, control = unit
    await _switch(hass, True)
    control.runtime.panel = SimpleNamespace(
        last_update_success=True,
        data={f"DIN_{channel}.Enabled": 1, f"DIN_{channel}.Val": 1},
    )
    await control.run()
    assert control.reason == "panel_inhibit" and client.raw[COIL] == 101
    control.runtime.panel = None


async def test_frost_input_stops_control_without_native_alarm(hass, unit):
    client, control = unit
    client.raw.update(
        ain_afreeze_ret_wat_sens_val=180, a_freeze_return_water_min_temperature=100
    )
    control.runtime.panel = SimpleNamespace(
        last_update_success=True, data={"AIN_AFreezeRetWatSens.Enabled": 1}
    )
    await _switch(hass, True)
    assert control.owned
    client.raw["ain_afreeze_ret_wat_sens_val"] = 99
    await control.run()
    assert control.reason == "water_frost" and client.raw[COIL] == 101
    control.runtime.panel = None


@pytest.mark.parametrize(
    "changes", [{"temperature": 23}, {"humidity": 44}, {"fan_gear": 1}]
)
async def test_invalid_plan_never_reaches_an_output(hass, unit, changes):
    client, control = unit
    await control.async_set_target("fan_mode", "medium", allow_inactive=True)
    plan = {
        "temperature": 22,
        "humidity": 40,
        "fan_gear": 2,
        "reason": "test",
        **changes,
    }
    with patch(
        "custom_components.hombee.intelligence.controller.decide",
        return_value=(plan, {}),
    ):
        await _switch(hass, True)
    assert control.status == "error" and not client.writes


async def test_same_site_plan_replans_only_on_material_changes(hass, unit, ws_gateway):
    client, control = unit
    runtime = hass.data["hombee_linked_autopilot"]
    url = f"wss://hombee.app/api/energy/local/instances/{runtime.instance}/ws"
    action = "linked-autopilot"
    body = _live_forecast()
    for slot in body["plan"]["slots"]:
        slot.update(
            headroomKw=4, storageKw=1.5, marginalPrice=0.15, surplusKw=0, curtailedKw=0
        )
    ws_gateway.reply(url, action, body=body)
    await runtime.refresh()
    await _switch(hass, True)
    await _settle(hass, client, control)
    with patch.object(control, "solve", wraps=control.solve) as solve:
        body["plan"]["planId"] += 1
        body["plan"]["expiresAtMs"] += 1000
        ws_gateway.reply(url, action, body=body)
        await runtime.refresh()
        await hass.async_block_till_done()
        solve.assert_not_awaited()
        payload = ws_gateway.calls[-1]["payload"]
        assert payload["siteId"] == body["siteId"]
        assert len(payload["offers"][0]) == 96
        assert payload["offers"][0][0]["startMs"] == body["plan"]["slots"][0]["startMs"]
        body["plan"]["slots"][0]["marginalPrice"] = 0.95
        ws_gateway.reply(url, action, body=body)
        await runtime.refresh()
        await hass.async_block_till_done()
        solve.assert_awaited_once()
        assert control.last_decision["diagnostics"]["marginal_price"] == 0.95
        assert control.last_decision["diagnostics"]["forecast_slots"] == 96
    await _switch(hass, False)
    assert runtime.payload() == {}


async def test_changed_during_solve_rejects_stale_result(hass, unit):
    _, control = unit
    runtime = hass.data["hombee_linked_autopilot"]
    body = _live_forecast()
    original = linked.decode(body, time())
    body["plan"]["slots"][1]["gridChargeKw"] = 5
    runtime.plan = linked.decode(body, time())
    with patch.object(
        hass,
        "async_add_executor_job",
        new_callable=AsyncMock,
        return_value=({"reason": "stale"}, {"unsafe": True}),
    ):
        assert await control.solve({}, original) == (None, [])
    assert "unsafe" not in control.model
    assert control.next_cycle == 0


async def test_weather_conversion_and_shared_site_budgets(hass, unit):
    runtime = hass.data["hombee_linked_autopilot"]
    plan = linked.decode(_live_forecast(), time())
    point = {"datetime": plan.rows[0]["start"], "temperature": 50, "humidity": 74}
    hass.states.async_set(
        "weather.site", "cloudy", {"supported_features": 2, "temperature_unit": "°F"}
    )

    async def weather(call):
        assert call.data["type"] == "hourly"
        return {"weather.site": {"forecast": [point]}}

    hass.services.async_register(
        "weather", "get_forecasts", weather, supports_response=SupportsResponse.ONLY
    )
    result = await runtime.with_weather(plan)
    assert result.rows[0]["outdoorTemperatureC"] == pytest.approx(10)
    assert result.rows[3]["outdoorHumidity"] == 74
    assert "outdoorTemperatureC" not in result.rows[4]
    runtime.plan = result
    start = int(time() // 900) * 900
    for device, cop in (("slow", 2), ("fast", 4)):
        linked.publish(
            hass,
            device,
            result,
            [
                {
                    "startMs": 1000 * start,
                    "minKw": 0.2,
                    "maxKw": 2,
                    "cop": cop,
                    "comfortBandC": 0.5,
                }
            ],
        )
    slot = {
        "start": start,
        "headroom_kw": 1.6,
        "solar_kw": 0.2,
        "curtailed_kw": 0.1,
        "storage_kw": 0.4,
    }
    slow, fast = (
        linked.allocate(hass, key, [slot.copy()])[0] for key in ("slow", "fast")
    )
    for key in slot.keys() - {"start"}:
        assert slow[key] + fast[key] == pytest.approx(slot[key])
    assert slow["headroom_kw"] == pytest.approx(0.6)
    assert fast["headroom_kw"] == pytest.approx(1.0)


async def _air_read(ws, number=1):
    await ws.send_json({"id": number, "type": "hombee/air/options/get"})
    return await ws.receive_json()


async def _air_update(ws, number, before, **changes):
    await ws.send_json(
        {
            "id": number,
            "type": "hombee/air/options/update",
            "entryId": before["entryId"],
            "expectedRevision": before["revision"],
            **changes,
        }
    )
    return await ws.receive_json()


async def test_air_admin_only_and_revision(
    hass, unit, hass_ws_client, hass_read_only_access_token
):
    client, control = unit
    admin = await hass_ws_client(hass)
    viewer = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    assert not (await _air_read(viewer))["success"]
    before = (await _air_read(admin))["result"]["units"][0]
    assert before["entryId"] == control.entry.entry_id
    assert "host" not in before["options"]
    assert not (await _air_update(viewer, 2, before, control={"enabled": True}))[
        "success"
    ]
    result = await _air_update(
        admin, 2, before, control={"intelligence_coil_type": "air_to_water"}
    )
    after = result["result"]["units"][0]
    assert after["revision"] != before["revision"]
    assert after["control"]["intelligence_coil_type"] == "air_to_water"
    assert not (await _air_update(admin, 3, before, options={"direct_outputs": []}))[
        "success"
    ]
    assert not (await _air_update(admin, 4, before, control={"enabled": True}))[
        "success"
    ]
    assert not control.enabled and not client.writes


async def test_air_api_patch_and_local_operation(
    hass, unit, hass_ws_client, ws_gateway
):
    client, control = unit
    hass.config_entries.async_update_entry(
        control.entry, options={"nominal_air_flow_m3h": 2700, "private": "keep"}
    )
    await _switch(hass, True)
    assert control.status == "active"
    admin = await hass_ws_client(hass)
    before = (await _air_read(admin))["result"]["units"][0]
    assert "private" not in before["options"]
    result = await _air_update(
        admin,
        2,
        before,
        options={
            "maximum_air_flow_m3h": 2400,
            "power_entity": "sensor.power",
        },
    )
    assert result["success"], result
    active = result["result"]["units"][0]
    assert control.entry.options["private"] == "keep"
    assert active["options"]["nominal_air_flow_m3h"] == 2700
    assert active["options"]["maximum_air_flow_m3h"] == 2400
    assert active["controlStatus"] == "active"
    assert COIL in active["ownedOutputs"]
    assert not active["autopilot"]
    assert active == (await _air_read(admin, 3))["result"]["units"][0]
    assert client.writes and all(key == COIL for key, _ in client.writes)
    reset = await _air_update(admin, 4, active, resetOptions=["power_entity"])
    final = reset["result"]["units"][0]
    assert final["controlStatus"] == "active"
    assert "power_entity" not in final["options"]


async def test_air_api_rejects_bad_patch_without_writing(hass, unit, hass_ws_client):
    client, control = unit
    admin = await hass_ws_client(hass)
    before = (await _air_read(admin))["result"]["units"][0]
    invalid = [
        {},
        {"options": {"host": "remote"}},
        {"options": {"nominal_air_flow_m3h": True}},
        {"options": {"supply_fan_curve": "30,60,90"}},
        {"options": {"nominal_air_flow_m3h": 3000, "maximum_air_flow_m3h": 3300}},
        {"options": {"direct_outputs": ["fans"]}},
        {"options": {"direct_outputs": ["heater_1"]}},
        {"options": {"direct_outputs": "fans"}},
        {"options": {"direct_outputs": ["fans", "fans"]}},
        {"options": {"window_entity": "sensor.power"}},
        {"resetOptions": ["private"]},
        {"resetOptions": ["min_gear"], "options": {"min_gear": 1}},
        {"control": {"enabled": True, "heater_1_allowed": True}},
        {"control": {"heater_1_allowed": True}},
        {"control": {"enabled": "false"}},
        {"control": {"intelligence_coil_type": "resistive"}},
        {"control": {"enabled": True}, "options": {"power_entity": "sensor.power"}},
    ]
    for number, params in enumerate(invalid, 2):
        result = await _air_update(admin, number, before, **params)
        assert not result["success"], params
        assert result["error"]["code"] == "hombee_air_configuration", result
    assert before == (await _air_read(admin, 50))["result"]["units"][0]
    assert not control.enabled and not client.writes


async def test_air_api_controls_and_independent_permissions(
    hass, unit, hass_ws_client, ws_gateway, hass_admin_user
):
    client, control = unit
    admin = await hass_ws_client(hass)
    current = (await _air_read(admin))["result"]["units"][0]
    for number, (key, value) in enumerate(
        [
            ("intelligence_heater_1_type", "air_to_air"),
            ("heater_1_allowed", True),
            ("intelligence_heater_1_type", "unconfigured"),
            ("target_temperature", 21.5),
            ("target_humidity", 52),
            ("fan_gear", 1),
            ("profile", "comfort_plus"),
            ("enabled", True),
            ("profile", "auto"),
            ("enabled", False),
        ],
        2,
    ):
        result = await _air_update(admin, number, current, control={key: value})
        assert result["success"], result
        current = result["result"]["units"][0]
        assert current["control"][key] == value
        if key == "profile" and value == "comfort_plus":
            assert not client.writes and not control.enabled
        if key == "enabled" and value:
            assert control.telemetry.pairing_user == hass_admin_user.id
        if value == "unconfigured":
            assert not current["control"]["heater_1_allowed"]
    assert not control.owned and all(key == COIL for key, _ in client.writes)
    assert client.raw[COIL] == 101


async def test_hai_all_hvac_modes_humidification_and_zero_target(hass, unit):
    client, control = unit
    entity = "climate.hombee_air"
    client.raw.update(
        {
            "en_humidification": True,
            "en_hum_reg_msk": True,
            "humidifier_request": 400,
            "supply_humidity": 400,
            "winter_max_duct_humidity": 800,
            "room_humidity": 300,
            "hum_to_regulation": 300,
            "temp_to_regulation": 200,
        }
    )
    await control.runtime.fast.async_refresh()
    await control.runtime.slow.async_refresh()
    await _switch(hass, True)
    assert control.status == "active"

    # Reject "dry" even under HAI.
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "climate",
            "set_hvac_mode",
            {"entity_id": entity, "hvac_mode": "dry"},
            blocking=True,
        )

    # All 5 active modes expose TARGET_HUMIDITY and accept target_humidity = 0.
    for mode in ("heat", "cool", "heat_cool", "auto", "fan_only"):
        await hass.services.async_call(
            "climate",
            "set_hvac_mode",
            {"entity_id": entity, "hvac_mode": mode},
            blocking=True,
        )
        await hass.async_block_till_done()
        state = hass.states.get(entity)
        assert state.state == mode
        features = state.attributes["supported_features"]
        assert features & ClimateEntityFeature.TARGET_HUMIDITY
        assert bool(features & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE) == (
            mode == "heat_cool"
        )
        assert bool(features & ClimateEntityFeature.TARGET_TEMPERATURE) == (
            mode not in ("heat_cool", "fan_only")
        )

    # In fan_only, coil is forced to 0 while humidifier remains active!
    assert client.raw[COIL] == 0
    assert client.raw["humidifier_manual_override"] > 0

    # Setting target_humidity = 0 turns humidifier directly off (0%).
    await hass.services.async_call(
        "climate",
        "set_humidity",
        {"entity_id": entity, "humidity": 0},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity).attributes["humidity"] == 0
    assert client.raw["humidifier_manual_override"] == 0


async def test_hai_heat_cool_range_and_off_restores_program(hass, unit):
    client, control = unit
    entity = "climate.hombee_air"
    client.raw["temp_to_regulation"] = 200
    await control.runtime.fast.async_refresh()
    await _switch(hass, True)

    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": entity, "hvac_mode": "heat_cool"},
        blocking=True,
    )
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": entity, "target_temp_low": 19.0, "target_temp_high": 25.0},
        blocking=True,
    )
    await hass.async_block_till_done()
    state = hass.states.get(entity)
    assert state.attributes["target_temp_low"] == 19.0
    assert state.attributes["target_temp_high"] == 25.0
    assert client.raw[COIL] == 0
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": entity, "target_temp_low": 26.0, "target_temp_high": 21.0},
            blocking=True,
        )

    # Turning off under HAI releases direct overrides and writes program_mode = 0.
    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": entity, "hvac_mode": "off"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity).state == "off"
    assert control.status == "off" and control.reason == "hvac_off"
    assert not control.owned and client.raw["program_mode"] == 0

    # Turning back on restores program_mode = 3 and resumes heat_cool.
    await hass.services.async_call(
        "climate", "turn_on", {"entity_id": entity}, blocking=True
    )
    await hass.async_block_till_done()
    assert client.raw["program_mode"] == 3
    assert hass.states.get(entity).state == "heat_cool"

    # Disabling HAI while off restores pre-off program_mode = 3.
    await hass.services.async_call(
        "climate", "turn_off", {"entity_id": entity}, blocking=True
    )
    await hass.async_block_till_done()
    assert client.raw["program_mode"] == 0
    await _switch(hass, False)
    assert client.raw["program_mode"] == 3
    assert client.raw[COIL] == 101


async def test_air_custom_ratings_and_legacy_snapshot(hass, unit, hass_ws_client):
    ws = await hass_ws_client(hass)
    before = (await _air_read(ws))["result"]["units"][0]
    values = {"coil_cool_kw": 9.9, "supply_fan_w": 1137, "recovery_efficiency_pct": 0}
    reply = await _air_update(ws, 2, before, options=values, includeRatings=True)
    after = reply["result"]["units"][0]
    assert values.items() <= after["options"].items()
    legacy = (await _air_read(ws, 3))["result"]["units"][0]
    assert values.keys().isdisjoint(legacy["options"])
    assert before["revision"] != legacy["revision"] == after["revision"]
    for number, bad in enumerate(
        (
            {"air_model": "L2700-DX"},
            {"coil_cool_kw": 0},
            {"recovery_efficiency_pct": 101},
        ),
        4,
    ):
        assert not (await _air_update(ws, number, legacy, options=bad))["success"]
    assert not (await _air_update(ws, 7, before, resetOptions=list(values)))["success"]
    reply = await _air_update(
        ws, 8, legacy, resetOptions=list(values), includeRatings=True
    )
    assert values.keys().isdisjoint(reply["result"]["units"][0]["options"])
