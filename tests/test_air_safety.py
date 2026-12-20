"""HAI control safety checks for commissioned and Modbus-only units."""

from time import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from test_air_bms import heating, pc_unit, pump
from test_air_components import INPUTS, RESISTOR, _commission, direct
from test_air_intelligence import COIL, _panel, _switch, unit
from test_air_panel_transport import Panel
from test_air_pump import commissioned
from test_air_ventilation import PLAN
from test_climate import CLIMATE_ENTITY, MockModbusClient, _setup_mock_client

from custom_components.hombee.intelligence import bms
from custom_components.hombee.intelligence.controller import AirIntelligence
from custom_components.hombee.intelligence.defrost import Trim
from custom_components.hombee.intelligence.inputs import (
    DEFAULT_TARGETS,
    make_sample,
    panel_interlock,
    water_status,
)
from custom_components.hombee.modbus_client import HombeeAirModbusError
from custom_components.hombee.probes import probe_value
from custom_components.hombee.registers import REGISTERS_BY_KEY

__all__ = ["direct", "pc_unit", "pump", "unit"]


def _sample(raw, **options):
    return make_sample(
        None, options, time(), raw, DEFAULT_TARGETS, meters={}, hint={}, forecast=[]
    )


@pytest.mark.parametrize(
    "signals",
    [{"panel_UnitWorkPermit": value} for value in (None, 0, 2, -1, float("nan"))]
    + [
        {"panel_DIN_FireAlarm.Val": 1},
        {"panel_DIN_FireAlarm.Enabled": 1},
        {"panel_DIN_HeaterOvld.Enabled": 2, "panel_DIN_HeaterOvld.Val": 0},
        {"panel_Al_LampUV.Active": None},
        {"panel_Al_BPC_HiPress.Active": 1},
    ],
)
def test_incomplete_or_unsafe_signals(signals):
    assert panel_interlock(signals)
    assert panel_interlock({}) is None


@pytest.mark.parametrize("value", [0, -32768, 210])
def test_probe_disablement_beats_register_values(value):
    flag = "AIN_RoomTemp.Enabled"
    assert probe_value("room_temperature", value, {}, {flag}) is None
    raw = {
        **INPUTS,
        "temperature_lead_sensor": 2,
        "humidity_lead_sensor": 1,
        "room_temperature": value,
        "room_humidity": value,
        "panel_AIN_RoomTemp.Enabled": 0,
        "panel_AIN_RoomHum.Enabled": 0,
        "panel_AIN_RetAir_CO2_Lev.Enabled": None,
    }
    sample = _sample(raw)
    assert sample["temperature"] is sample["humidity"] is sample["co2"] is None
    assert probe_value("outdoor_temperature", 0, {}) == 0
    assert probe_value("outdoor_temperature", -32768, {}) is None


def test_auxiliary_roles_cannot_grant_frost_or_airflow_permission():
    raw = {
        **INPUTS,
        "temperature_lead_sensor": 2,
        "panel_AIN_RoomTemp.Enabled": 0,
        "panel_AIN_Aux1_Prb.Enabled": 1,
        "ain_aux1_prb_val": 207,
        "panel_AIN_Aux2_Prb.Enabled": 1,
        "ain_aux2_prb_val": 6000,
        "supply_air_flow_val_mdb": 0,
        "a_freeze_low_water_temperature_enable": 1,
        "ain_afreeze_ret_wat_sens_val": -32768,
    }
    options = {"probe_roles": {"aux1": "room_temperature", "aux2": "supply_flow"}}
    sample = _sample(raw, **options)
    assert sample["temperature"] == pytest.approx(20.7)
    assert sample["air_flow_m3h"] > 0
    assert not Trim().flow_status(None, options, time(), raw)[
        "heater_airflow_permitted"
    ]
    assert panel_interlock(raw) == "water_frost"


def test_plc_frost_limit_remains_authoritative():
    raw = {
        "a_freeze_low_water_temperature_enable": 1,
        "a_freeze_return_water_min_temperature": 50,
        "ain_afreeze_ret_wat_sens_val": 50,
    }
    assert water_status(raw, {})["water_freeze_margin_c"] is None
    options = {
        "glycol_type": "propylene",
        "glycol_pct": 35,
        "fluid_freezing_point_c": -18,
    }
    water = water_status(raw, options)
    assert water["water_freeze_margin_c"] == 23
    assert water["water_frost_risk"] is True
    assert panel_interlock(raw) == "water_frost"
    raw["ain_afreeze_ret_wat_sens_val"] = 51
    assert panel_interlock(raw) is None
    raw["panel_AIN_AFreezeRetWatSens.Enabled"] = 0
    assert panel_interlock(raw) == "water_frost"


def test_minima_require_proven_flow_and_never_promote_a_lost_meter():
    trim = Trim()
    options = {"nominal_air_flow_m3h": 1500}
    raw = {
        **INPUTS,
        "fans_running": 1,
        "supply_air_flow_val_mdb": 0,
        "return_air_flow_val_mdb": 230,
        "supply_air_pval_mdb": 50,
        "supply_fan_request": 500,
        "supply_fan_airflow_regulation_active": 0,
        "supply_fan_pressure_regulation_active": 0,
    }

    def permitted():
        return trim.flow_status(None, options, time(), raw)["heater_airflow_permitted"]

    assert permitted()
    options["minimum_supply_flow_m3h"] = 600
    assert not permitted()
    raw["supply_air_flow_val_mdb"] = 600
    trim.remember_meter(raw)
    assert permitted()
    options["minimum_exhaust_flow_m3h"] = 230
    assert not permitted()
    options["use_wet_flow"] = True
    assert permitted()
    raw["return_air_flow_val_mdb"] = 229
    assert not permitted()
    raw["return_air_flow_val_mdb"] = 230
    raw["supply_air_flow_val_mdb"] = 599
    assert not permitted()
    options.clear()
    options["nominal_air_flow_m3h"] = 1500
    raw["supply_air_flow_val_mdb"] = 0
    assert not permitted()
    raw.update(supply_air_flow_val_mdb=600, supply_air_pval_mdb=0)
    raw["panel_AIN_SupplyAirP.Enabled"] = 1
    assert not permitted()


async def test_permit_loss_after_journaling_blocks_first_write(hass, unit):
    client, control = unit
    panel = _panel({"UnitWorkPermit": 1})
    save = control.save

    async def lose_permit(**kwargs):
        await save(**kwargs)
        if kwargs.get("pending"):
            panel.data.clear()

    with patch.object(control.runtime, "panel", panel):
        with patch.object(control, "save", lose_permit):
            await _switch(hass, True)
        assert panel.async_refresh_critical.await_count >= 2
        panel.async_refresh_critical.assert_awaited_with(force=True)
        assert not control.owned and not client.writes
        assert not (await control.store.async_load())["outputs"]
        panel.data["UnitWorkPermit"] = 1
        await control.run(True)
        assert COIL in control.owned
        panel.last_update_success = False
        await control.run()
        assert control.reason == "panel_unavailable"
        assert not control.owned and client.raw[COIL] == 101


@pytest.fixture
def healthy_interlocks(aioclient_mock):
    """Provide fresh critical reads while replacing individual probe flags."""
    aioclient_mock.get("http://127.0.0.1/getvar.csv", text="name,val\n")


@pytest.mark.usefixtures("healthy_interlocks")
async def test_climate_and_hai_share_probe_loss_and_recovery(hass, unit):
    client, control = unit
    client.raw.update(
        temperature_lead_sensor=2,
        humidity_lead_sensor=1,
        room_temperature=205,
        room_humidity=456,
    )
    await control.runtime.slow.async_refresh()
    await control.runtime.fast.async_refresh()
    panel = control.runtime.panel
    panel.async_set_updated_data({"AIN_RoomTemp.Enabled": 0, "AIN_RoomHum.Enabled": 0})
    await _switch(hass, True)
    attrs = hass.states.get(CLIMATE_ENTITY).attributes
    assert attrs.get("current_temperature") is attrs.get("current_humidity") is None
    assert control.reason == "invalid_temperature"
    assert not client.writes
    panel.async_set_updated_data({"AIN_RoomTemp.Enabled": 1, "AIN_RoomHum.Enabled": 1})
    await control.run(True)
    attrs = hass.states.get(CLIMATE_ENTITY).attributes
    assert attrs["current_temperature"] == 20.5 and attrs["current_humidity"] == 45.6
    assert control.owned
    panel.async_set_updated_data({})
    await control.run()
    assert not control.owned and control.reason == "invalid_temperature"


@pytest.mark.parametrize(
    ("fluid", "margin"),
    [
        ({"glycol_type": "water"}, 7),
        ({"glycol_type": "propylene", "glycol_pct": 35}, None),
        (
            {
                "glycol_type": "ethylene",
                "glycol_pct": 35,
                "fluid_freezing_point_c": -20,
            },
            27,
        ),
    ],
)
def test_mapped_water_probe_reports_margin_only(fluid, margin):
    raw = {"panel_AIN_Aux1_Prb.Enabled": 1, "ain_aux1_prb_val": 70}
    options = {**fluid, "probe_roles": {"aux1": "water_return_temperature"}}
    assert water_status(raw, options)["water_freeze_margin_c"] == margin
    raw["a_freeze_low_water_temperature_enable"] = 1
    assert water_status(raw, options)["water_frost_risk"] is True
    assert panel_interlock(raw) == "water_frost"


def test_auxiliary_probe_fallback_for_planner_only():
    raw = {
        **INPUTS,
        "humidity_lead_sensor": 1,
        "panel_AIN_RoomHum.Enabled": 0,
        "panel_AIN_ExtTemp.Enabled": 0,
        "panel_AIN_RetAir_CO2_Lev.Enabled": 0,
        "panel_AIN_FreeSensor1.Index": 6,
        "panel_FreeSensorUnit[1]": 4,
        "panel_BIn[6].Enable": 1,
        "panel_BIn[6].RealVal": 200,
    }
    options = {"probe_roles": {"free1": "fresh_air"}}
    for n, (role, value) in enumerate(
        (
            ("room_humidity", 410),
            ("outdoor_temperature", -10),
            ("outdoor_humidity", 680),
            ("co2", 8700),
        ),
        1,
    ):
        options["probe_roles"][f"aux{n}"] = role
        raw[f"panel_AIN_Aux{n}_Prb.Enabled"] = 1
        raw[f"ain_aux{n}_prb_val"] = value
    sample = _sample(raw, **options)
    assert sample["humidity"] == 41
    assert sample["outdoor_temperature"] == -1
    assert sample["outdoor_humidity"] == 68
    assert sample["co2"] == 870
    assert sample["fresh_air_m3h"] == 200


async def test_supply_meter_loss_while_disabled_survives_reload(hass, direct):
    client, control = await _commission(hass, direct, nominal_air_flow_m3h=3600)
    assert not control.enabled and control.trim.flow_seen
    assert (await control.store.async_load())["supply_meter_seen"]
    client.raw.update(
        alarm_pc1_defrost=True,
        supply_air_flow_val_mdb=0,
        supply_air_pval_mdb=70,
        supply_fan_request=500,
    )
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        assert await hass.config_entries.async_reload(control.entry.entry_id)
        await hass.async_block_till_done()
    reloaded = control.entry.runtime_data.intelligence
    assert reloaded.trim.flow_seen
    await _switch(hass, True)
    assert reloaded.reason == "defrost"
    assert reloaded.last_decision["supply_flow_source"] == "plc"
    assert client.raw[RESISTOR] == 0


@pytest.mark.parametrize("running", [False, True])
def test_measured_coil_inlet_blocks_grace_and_minimum_run(running):
    pump = bms.Changeover(
        SimpleNamespace(
            entry=SimpleNamespace(options={}),
            targets={"hvac_mode": "auto"},
            heater_types={"intelligence_coil_type": "air_to_water"},
        )
    )
    pump.start_since = pump.run_since = 1
    pump.request, pump.direction = "heat", True
    raw = {
        **INPUTS,
        bms.COIL: 100,
        bms.START: running,
        bms.HEAT: running,
        bms.COOL: False,
        bms.OUTPUT: 1000 if running else 0,
    }
    sample = commissioned(heating_season=True, supply_temperature=25)
    assert pump.operating_point(raw, sample, PLAN, now=5) == 100
    sample["coil_inlet_temperature"] = 35
    assert pump.operating_point(raw, sample, PLAN, now=5) == 0
    assert pump.phase == "inhibited"


def test_invalid_native_outdoor_cannot_grant_a_pump_start():
    raw = {
        **INPUTS,
        "panel_AIN_ExtTemp.Enabled": 0,
        "panel_AIN_Aux1_Prb.Enabled": 1,
        "ain_aux1_prb_val": -300,
    }
    sample = _sample(raw, probe_roles={"aux1": "outdoor_temperature"})
    assert sample["outdoor_temperature"] == -30
    assert not bms.allowed(raw, {}, True)


async def test_coil_inlet_reading_expires_in_one_minute(hass):
    entity = "sensor.coil_inlet"
    hass.states.async_set(entity, "34", {"unit_of_measurement": "°C"})
    now = hass.states.get(entity).last_reported.timestamp()
    for age, expected in ((60, 34), (61, None)):
        sample = make_sample(
            hass,
            {"coil_inlet_temperature_entity": entity},
            now + age,
            INPUTS,
            DEFAULT_TARGETS,
            meters={},
            hint={},
            forecast=[],
        )
        assert sample["coil_inlet_temperature"] == expected


async def test_restart_denial_preserves_program_and_off_mode(hass, unit):
    client, control = unit
    await _switch(hass, True)
    await control.async_set_target("hvac_mode", "off")
    assert client.raw["program_mode"] == 0
    panel = _panel({"UnitWorkPermit": 0})
    with patch.object(control.runtime, "panel", panel):
        with pytest.raises(HomeAssistantError, match="resume"):
            await control.async_set_target("hvac_mode", "auto")
        state = await control.store.async_load()
        assert state["targets"]["hvac_mode"] == control.targets["hvac_mode"] == "off"
        assert state["pre_off_program"] == control.pre_off_program == 3
        assert client.raw["program_mode"] == 0
        panel.data["UnitWorkPermit"] = 1
        await control.async_set_target("hvac_mode", "auto")
        assert client.raw["program_mode"] == 3 and control.pre_off_program is None


async def test_unconfirmed_journal_prevents_actuation(hass, unit):
    client, control = unit
    save = control.store.async_save

    async def swallow_pending(state):
        if not state["outputs"]:
            await save(state)

    with patch.object(control.store, "async_save", swallow_pending):
        await _switch(hass, True)
    assert control.status == "error"
    assert not control.owned and not client.writes


@pytest.mark.parametrize(("previous", "ceiling"), [(0, 0), (1, 1)])
def test_resistance_pwm_rounding_respects_duct_headroom(previous, ceiling):
    raw = {
        **INPUTS,
        "en_heater1": 1,
        "msk_heat_img": 1,
        "msk_cool_img": 0,
        "msk_dehum_img": 0,
        "fans_running": 1,
        "supply_temperature": 339,
        "supply_air_flow_val_mdb": 120,
        "heater1_req_final": previous * 10,
        RESISTOR: previous,
        **{f"cooler{i}_req_final": 0 for i in range(1, 5)},
        **{
            f"do_{plant}_cool_dout_val": 0
            for plant in ("heat_cool", "pc1", "pc2", "pc3")
        },
    }
    out, info = Trim().plan(
        None,
        {"heater_1_kw": 20},
        time(),
        raw,
        target=34,
        active=True,
        types={
            "intelligence_heater_1_type": "resistive",
            "intelligence_coil_type": "air_to_air",
        },
        allowed={1},
        owned={RESISTOR: [101, previous]},
    )
    assert out[RESISTOR] == ceiling
    assert info["inlet_estimate"] + info["backup_kw"] / (0.000335 * 120) <= 35.5


@pytest.mark.parametrize("channel", ["coil", "pc1"])
async def test_commissioned_inlet_interlock_without_fan_rating(hass, unit, channel):
    _, control = unit
    entity = "sensor.coil_inlet"
    hass.config_entries.async_update_entry(
        control.entry, options={"coil_inlet_temperature_entity": entity}
    )
    await control.async_set_pump_channel(channel)
    control.heater_types["intelligence_coil_type"] = "air_to_water"
    control.last_decision = PLAN
    live = control.raw()
    key = control.bms.commands[0]
    assert control.check(live, time()) == "invalid_coil_inlet_temperature"
    hass.states.async_set(entity, "20", {"unit_of_measurement": "°C"})
    now = hass.states.get(entity).last_reported.timestamp()
    assert control.check(live, now) is None
    assert control.check(live, now + 61) == "invalid_coil_inlet_temperature"
    control.verify_probes(live, key, now)
    # A new inlet reading arriving while the command journal is persisted
    # must veto a previously permissible start.
    hass.states.async_set(entity, "35", {"unit_of_measurement": "°C"})
    with pytest.raises(ValueError, match="duct_limit"):
        control.verify_probes(live, key, time())


async def test_exhaust_minimum_prevents_resetting_meter_alone(hass, unit):
    client, control = unit
    original = {"use_wet_flow": True, "minimum_exhaust_flow_m3h": 150}
    hass.config_entries.async_update_entry(control.entry, options=original)
    with pytest.raises(HomeAssistantError, match="return meter"):
        await control.async_set_option("use_wet_flow", None)
    assert control.entry.options == original
    await control.async_set_option("minimum_exhaust_flow_m3h", None)
    await control.async_set_option("use_wet_flow", None)
    assert not control.entry.options and not client.writes


async def test_real_panel_revokes_permit_between_plan_and_write(hass, unit):
    """The pre-journal cache is still valid when the PLC changes its permit."""
    client, control = unit
    device = Panel()
    device.values = {"UnitWorkPermit": 1}
    save = control.save

    async def revoke(**kwargs):
        await save(**kwargs)
        if kwargs.get("pending"):
            device.values["UnitWorkPermit"] = 0

    with patch(
        "custom_components.hombee.air_panel.async_get_clientsession",
        return_value=device,
    ):
        panel = control.runtime.panel
        await panel.async_refresh()
        assert panel.data["UnitWorkPermit"] == 1
        with patch.object(control, "save", revoke):
            await _switch(hass, True)
        assert not client.writes
        assert panel.data["UnitWorkPermit"] == 0
        assert not control.owned
        assert not (await control.store.async_load())["outputs"]


async def _check_failed_stop_journal(client, control, key, fail_first):
    assert client.raw[key] == control.owned[key][1] == 100
    client.writes.clear()
    with patch.object(control.runtime, "panel", _panel({"UnitWorkPermit": 0})):
        with patch.object(control, "save", side_effect=HomeAssistantError("disk full")):
            if fail_first:
                with patch.object(
                    client, "async_write", side_effect=HombeeAirModbusError("offline")
                ) as failed_write:
                    await control.handback("panel_inhibit")
                failed_write.assert_called_once()
                assert client.raw[key] == 100 and control.owned[key] == [101, 0, 100]
                assert control.attributes["restore_pending"]
            await control.run(force=True)
            assert client.writes == [(key, 0)]
            assert client.raw[key] == control.owned[key][1] == 0
            assert control.bms.journal and control.attributes["restore_pending"]
            assert control.reason == "restore_pending"
        # Handback can finish once storage recovers, without another start.
        await control.run(force=True)
        assert not control.owned and not control.bms.journal
        assert client.raw[key] == 101
        assert (key, 100) not in client.writes


@pytest.mark.parametrize("fail_first", [False, True])
async def test_coil_lost_permit_stops_even_when_journal_fails(pump, fail_first):
    client, control, _ = pump
    await heating(pump)
    await _check_failed_stop_journal(client, control, COIL, fail_first)


@pytest.mark.parametrize("channel", ["pc1"])
@pytest.mark.parametrize("fail_first", [False, True])
async def test_pc_lost_permit_stops_even_when_journal_fails(hass, pc_unit, fail_first):
    client, control, clock = pc_unit
    await _switch(hass, True)
    await control.run(force=True)
    clock[0] += 181
    await control.run(force=True)
    await _check_failed_stop_journal(
        client, control, control.bms.commands[0], fail_first
    )


@pytest.mark.parametrize(
    ("owned", "actual"),
    [(None, 100), ([101, 100], 30), ([100, 0, 100], 100), ([101, 0, 100], 30)],
)
async def test_failed_journal_never_takes_over_a_foreign_output(unit, owned, actual):
    client, control = unit
    if owned:
        control.owned[COIL] = owned
    client.raw[COIL] = actual
    with (
        patch.object(control, "save", side_effect=HomeAssistantError("disk full")),
        pytest.raises(HomeAssistantError),
    ):
        await control.journal_pump_stop(COIL, 100, {})
    assert not client.writes
    assert control.owned.get(COIL) == owned


async def test_failed_meter_checkpoint_retains_modbus_and_retries(hass):
    with (
        patch("custom_components.hombee.async_start_controller_time_sync"),
        patch.object(
            AirIntelligence, "save", side_effect=HomeAssistantError("disk full")
        ),
    ):
        client, entry = await _setup_mock_client(hass, {"supply_air_flow_val_mdb": 850})
        control = entry.runtime_data.intelligence
        assert control.runtime.fast.last_update_success and control.trim.flow_seen
        assert control.attributes["meter_checkpoint_pending"]
        with pytest.raises(HomeAssistantError):
            await control.async_set_enabled(True)
        assert not control.enabled and not client.writes
    client.raw["supply_air_flow_val_mdb"] = 0
    await control.runtime.fast.async_refresh()
    await hass.async_block_till_done()
    assert not control.attributes["meter_checkpoint_pending"]
    assert (await control.store.async_load())["supply_meter_seen"]
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("disable", [False, True])
async def test_failed_coil_release_blocks_program_restart(pump, disable, monkeypatch):
    client, control, _ = pump
    await heating(pump)
    client.writes.clear()
    write = client.async_write
    reject_stop = True

    async def reject_only_pump_stop(point, value):
        if point.key == "program_mode":
            return await MockModbusClient.async_write(client, point, value)
        if reject_stop and point.key == COIL and value == 0:
            raise HombeeAirModbusError("pump stop rejected")
        return await write(point, value)

    monkeypatch.setattr(client, "async_write", reject_only_pump_stop)
    await control.async_set_target("hvac_mode", "off")
    assert client.raw["program_mode"] == 0 and client.raw[COIL] == 100
    assert control.reason == "restore_pending"
    assert control.status == "error" and control.attributes["restore_pending"]
    with pytest.raises(HomeAssistantError, match=r"restore pending|resume"):
        if disable:
            await control.async_set_enabled(False)
        else:
            await control.async_set_target("hvac_mode", "heat")
    assert client.writes == [("program_mode", 0)]
    assert control.attributes["restore_pending"] and control.reason == "restore_pending"
    state = await control.store.async_load()
    assert state["targets"]["hvac_mode"] == control.targets["hvac_mode"] == "off"
    assert state["pre_off_program"] == control.pre_off_program == 3
    assert state["outputs"][COIL] == [101, 0, 100]

    program = REGISTERS_BY_KEY["program_mode"]
    if disable:
        with pytest.raises(HomeAssistantError, match="restore pending"):
            await control.runtime.async_write(program, 3)
        await control.runtime.async_write(program, 0)
        assert client.raw["program_mode"] == 0
    reject_stop = False
    await control.run(force=True)
    assert not control.owned and not control.bms.journal
    assert client.raw[COIL] == 101 and client.raw["program_mode"] == 0
    if disable:
        await control.runtime.async_write(program, 3)
        assert client.raw["program_mode"] == 3
    else:
        await control.async_set_target("hvac_mode", "heat")
        assert client.raw["program_mode"] == 3 and control.pre_off_program is None


async def test_off_reconciles_unacquired_bms_journal_without_taking_over(unit):
    client, control = unit
    control.bms.journal = {bms.SOURCE: [3, 3]}
    await control._apply_hvac_off()
    assert not control.has_control_journal
    assert client.writes == [("program_mode", 0)]
    assert client.raw[COIL] == 101


async def test_unowned_bms_settings_wait_for_neutral_then_retry(unit):
    client, control = unit
    client.raw[bms.SOURCE] = 1
    control.bms.journal = {bms.SOURCE: [3, 1]}
    await control._apply_hvac_off()
    assert client.writes == [("program_mode", 0)]
    assert control.attributes["restore_pending"] and control.bms.journal
    client.raw.update(
        dict.fromkeys((COIL, bms.START, bms.HEAT, bms.COOL, bms.OUTPUT), 0)
    )
    await control.run()
    assert client.writes == [("program_mode", 0), (bms.SOURCE, 3)]
    assert not control.has_control_journal
    assert not (await control.store.async_load())["bms"]
