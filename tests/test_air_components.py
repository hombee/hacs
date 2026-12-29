"""Simulate local output commands and HA/PLC restarts without a physical unit."""

from time import time
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from test_air_intelligence import RAW, _switch
from test_climate import _setup_mock_client

from custom_components.hombee.intelligence import components
from custom_components.hombee.intelligence.inputs import ALARMS, OVERRIDES
from custom_components.hombee.intelligence.ventilation import MIXER
from custom_components.hombee.registers import REGISTERS_BY_KEY

SUPPLY = "supply_fan_manual_override"
RETURN = "return_fan_manual_override"
COIL = "heating_cooling_manual_override"
AUX = "aux_reg_2_manual_override"
FLOWS = {"nominal_air_flow_m3h": 3300, "maximum_air_flow_m3h": 3000}
INPUTS = {
    **RAW,
    "do_run_dout_val": True,
    "winter_min_duct_temperature": 150,
    "winter_max_duct_temperature": 360,
    "winter_max_duct_humidity": 800,
    "do_heat_cool_com_dout_val": True,
    "do_heat_cool_heat_dout_val": True,
    "ao_heat_cool_aout_val": 750,
    "temp_to_regulation": 200,
    "do_on_off_damp_do1_val": True,
    "msk_heat_exchg_img": True,
    "en_heat_exchg": True,
    "do_heat_exchg_do1_val": True,
    "heat_exchg_req_final": 1000,
    "en_mix_damp": True,
    "mix_damper_request": 9,
    "season_source": 1,
    "unit_season_bms": 1,
    "auto_season": 0,
    "unit_season_transition_period_unlock": 0,
    "outdoor_temperature": 100,
}
for _side in ("return_fan", "supply_fan"):
    INPUTS.update(
        {
            f"en_{_side}": True,
            f"do_{_side}_do1_val": True,
            f"{_side}_speed_regulation_active": True,
            f"min_{_side}_set_value": 30,
            f"max_{_side}_set_value": 100,
            f"{_side}_speed_gear_2": 1,
            f"{_side}_speed_gear_3": 2,
        }
    )


@pytest.fixture
async def direct(hass):
    with patch("custom_components.hombee.async_start_controller_time_sync"):
        client, entry = await _setup_mock_client(hass, INPUTS)
        hass.config_entries.async_update_entry(
            entry,
            options={
                "aux_reg_2_entity": "sensor.zone",
            },
        )
        yield client, entry.runtime_data.intelligence
        await hass.config_entries.async_unload(entry.entry_id)


async def _scan(hass, control):
    await control.runtime.fast.async_refresh()
    await hass.async_block_till_done()


async def test_direct_command_and_release(hass, direct):
    client, control = direct
    hass.states.async_set("sensor.zone", "37", {"unit_of_measurement": "%"})
    await _switch(hass, True)
    assert control.status == "active", control.reason
    assert control.attributes["direct_outputs"] == {
        SUPPLY: 91,
        RETURN: 91,
        COIL: 100,
        AUX: 37,
        "on_off_damper_manual_override": 100,
        "heat_exchanger_manual_override": 100,
        "mix_damper_manual_override": 14,
    }
    client.raw["ao_heat_cool_aout_val"] = 1000
    hass.states.async_set("sensor.zone", "unavailable")
    await _scan(hass, control)
    assert client.raw[COIL] == 100 and client.raw[AUX] == 101
    count = len(client.writes)
    await _scan(hass, control)
    assert len(client.writes) == count
    client.raw["do_heat_cool_heat_dout_val"] = False
    await _scan(hass, control)
    assert client.raw[COIL] == 101 and client.raw[SUPPLY] == 91
    await _switch(hass, False)
    assert not control.owned
    assert all(client.raw[k] == 101 for k in OVERRIDES)
    assert all(not k.startswith("heater_") for k, _ in client.writes)


@pytest.mark.parametrize("reset", [True, False])
async def test_plc_restart(hass, direct, reset):
    client, control = direct
    await _switch(hass, True)
    client.fail_writes = True
    control.runtime.fast.last_update_success = False
    await control.run()
    assert control.status == "error"
    client.fail_writes = False
    if reset:
        client.raw.update(INPUTS)
    await _scan(hass, control)
    assert control.status == "active", control.reason
    assert "manual_until" not in control.attributes and client.raw[COIL] == 100
    client.raw["unit_status"] = 9
    await _scan(hass, control)
    assert not control.owned and client.raw[COIL] == 101
    client.raw["unit_status"] = 13
    await _scan(hass, control)
    assert control.status == "active" and client.raw[COIL] == 100


async def test_ha_reload_returns_to_auto_then_resumes(hass, direct):
    client, control = direct
    await _switch(hass, True)
    client.writes.clear()
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        assert await hass.config_entries.async_reload(control.entry.entry_id)
        await hass.async_block_till_done()
    current = control.entry.runtime_data.intelligence
    assert current.enabled and current.status == "active"
    assert [v for k, v in client.writes if k == COIL] == [101, 100]


async def test_unclean_restart_uses_new_measurements(hass, direct):
    client, control = direct
    client.raw[COIL] = 45
    await control.store.async_save({"enabled": True, "outputs": {COIL: [101, 50, 45]}})
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        assert await hass.config_entries.async_reload(control.entry.entry_id)
        await hass.async_block_till_done()
    assert client.raw[COIL] == 100
    assert (COIL, 50) not in client.writes


async def test_other_writer_and_alarm(hass, direct):
    client, control = direct
    await _switch(hass, True)
    # External override on an HAI-controlled channel is re-asserted rather than held.
    client.raw[SUPPLY] = 54
    await _scan(hass, control)
    assert control.status == "active" and client.raw[SUPPLY] == 91
    # Unpermitted heater override still trips the safety interlock.
    client.raw["heater_1_manual_override"] = 50
    await _scan(hass, control)
    assert control.reason == "service_override"
    assert client.raw["heater_1_manual_override"] == 50 and client.raw[RETURN] == 101
    client.raw["heater_1_manual_override"] = 101
    await _scan(hass, control)
    await control.run(force=True)
    assert client.raw[COIL] == 100
    client.raw[ALARMS[0]] = True
    await _scan(hass, control)
    assert not control.owned and client.raw[COIL] == 101


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("supply_temperature", 360),
        ("supply_temperature", 150),
        ("heater1_req_final", 100),
        ("do_run_dout_val", False),
    ],
)
async def test_duct_limits_and_heater_exclusion(hass, direct, key, value):
    client, control = direct
    await _switch(hass, True)
    client.raw[key] = value
    await _scan(hass, control)
    assert not control.attributes["direct_outputs"]
    assert all(not k.startswith("heater_") for k, _ in client.writes)


@pytest.mark.parametrize("heat", [False, True])
async def test_commissioned_outputs_and_season(hass, direct, heat):
    _client, control = direct
    raw = control.raw()
    mode = "heat" if heat else "cool"
    raw.update(
        unit_cool_heat_mode=heat,
        msk_heat_img=heat,
        msk_cool_img=not heat,
        do_heat_cool_heat_dout_val=heat,
        do_heat_cool_cool_dout_val=not heat,
        summer_min_duct_temperature=120,
        summer_max_duct_temperature=400,
        summer_max_duct_humidity=800,
        msk_hum_img=True,
        en_humidification=True,
        en_hum_reg_msk=True,
        humidifier_request=300,
    )
    for i in range(1, 5):
        raw[f"en_cooler{i}"] = True
        raw[f"cooler{i}_req_final"] = 500
    for i in range(1, 4):
        raw[f"en_pc{i}"] = True
        raw[f"do_pc{i}_com_dout_val"] = True
        raw[f"do_pc{i}_{mode}_dout_val"] = True
        raw[f"pc{i}_{mode}_req_final"] = 500
    hass.states.async_set("sensor.zone", "55", {"unit_of_measurement": "%"})
    sample = {
        "now": time(),
        "temperature": 18 if heat else 27,
        "outdoor_temperature": 5,
        "heating_season": heat,
        "humidity": 30,
        "co2": 1200,
        "co2_target": 900,
    }
    options = {
        **{name + "_entity": "sensor.zone" for name in components.MAPPED},
    }
    result = components.targets(
        hass, options, raw, sample, {"temperature": 22, "humidity": 45, "fan_gear": 2}
    )
    assert {REGISTERS_BY_KEY[k].address for k in components.DIRECT} == set(
        range(400, 428)
    )
    assert result.keys() == {
        k
        for k in components.DIRECT
        if k not in components.HEATERS
        and not (heat and k.startswith("cooler_"))
        and (not k.startswith("heat_pump_") or mode + "ing" in k)
    }
    assert all(0 <= v <= 100 for v in result.values())


async def test_ui_can_save_and_clear_air_options(hass, direct):
    client, control = direct
    flow = hass.config_entries.options
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        for flows in (FLOWS, {}):
            result = await flow.async_init(control.entry.entry_id)
            assert result["step_id"] == "air"
            data = flows
            saved = await flow.async_configure(result["flow_id"], data)
            await hass.async_block_till_done()
            assert saved["type"] == "create_entry"
            for key in FLOWS:
                assert control.entry.options.get(key) == flows.get(key)
            assert "aux_reg_2_entity" not in control.entry.options


async def test_rejected_handback_does_not_strand_others(hass, direct):
    client, control = direct
    await _switch(hass, True)
    original = control.write

    async def reject(key, value):
        if key == SUPPLY:
            raise OSError("channel unavailable")
        await original(key, value)

    with patch.object(control, "write", reject):
        client.raw[ALARMS[0]] = True
        await _scan(hass, control)
        assert set(control.owned) == {SUPPLY}
        assert client.raw[COIL] == 101
    await _scan(hass, control)
    assert not control.owned and client.raw[SUPPLY] == 101


async def test_rereads_permit_before_command(hass, direct):
    client, control = direct
    original = control.verify

    async def lose_permit(raw, key, value, **kwargs):
        if key == COIL:
            client.raw["do_heat_cool_heat_dout_val"] = False
        await original(raw, key, value, **kwargs)

    with patch.object(control, "verify", lose_permit):
        await _switch(hass, True)
    assert not control.owned
    assert (COIL, 80) not in client.writes
    assert control.status == "error"


def _permission(hass, channel):
    return er.async_get(hass).async_get_entity_id(
        "switch", "hombee", f"hombee_test_unit_intelligence_heater_{channel}"
    )


@pytest.mark.parametrize("channel", range(1, 5))
async def test_heater_permission_is_local_and_never_starts_plant(hass, direct, channel):
    client, control = direct
    await control.async_set_heater_type(
        f"intelligence_heater_{channel}_type", "air_to_air"
    )
    entity = _permission(hass, channel)
    assert hass.states.get(entity).state == "off"
    assert er.async_get(hass).async_get(entity).entity_category == "config"
    await hass.services.async_call(
        "homeassistant", "turn_on", {"entity_id": entity}, blocking=True
    )
    await hass.async_block_till_done()
    assert control.heaters == {channel}
    assert not control.enabled and not client.writes
    assert (await control.store.async_load())["heaters"] == [channel]
    key = f"heater_{channel}_manual_override"
    await _switch(hass, True)
    assert client.raw[key] == 101 and client.raw[COIL] == 100
    client.raw[f"en_heater{channel}"] = True
    await _scan(hass, control)
    assert client.raw[key] == 101
    client.raw[f"heater{channel}_req_final"] = 300
    await _scan(hass, control)
    assert client.raw[key] == 100
    assert all(k == key for k, _ in client.writes if k.startswith("heater_"))
    await hass.services.async_call(
        "homeassistant", "turn_off", {"entity_id": entity}, blocking=True
    )
    await hass.async_block_till_done()
    assert client.raw[key] == 101 and client.raw[COIL] == 100
    assert not control.heaters and key not in control.owned
    assert not any(k.startswith("en_heater") for k, _ in client.writes)


async def test_heater_permission_reload_and_stop(hass, direct):
    client, control = direct
    await control.async_set_heater_type("intelligence_heater_1_type", "air_to_air")
    await control.async_set_heater_permission(1, True)
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        assert await hass.config_entries.async_reload(control.entry.entry_id)
        await hass.async_block_till_done()
    control = control.entry.runtime_data.intelligence
    assert control.heaters == {1} and not control.enabled
    assert hass.states.get(_permission(hass, 1)).state == "on"
    client.raw.update(en_heater1=True, heater1_req_final=450)
    await _scan(hass, control)
    await _switch(hass, True)
    assert client.raw["heater_1_manual_override"] == 100
    client.raw["en_heater1"] = False
    await _scan(hass, control)
    assert client.raw["heater_1_manual_override"] == 101
    client.raw["heater1_req_final"] = 0
    await _scan(hass, control)
    assert client.raw[COIL] == 100


async def test_permission_required_even_when_plc_requests_heat(hass, direct):
    client, control = direct
    client.raw.update(en_heater1=True, heater1_req_final=600)
    await control.async_set_heater_type("intelligence_heater_2_type", "air_to_air")
    await control.async_set_heater_permission(2, True)
    await _scan(hass, control)
    await _switch(hass, True)
    assert not control.attributes["direct_outputs"]
    assert not any(k.startswith("heater_") for k, _ in client.writes)


RESISTOR = "heater_1_manual_override"
HEATER_TYPE = "intelligence_heater_1_type"
COIL_TYPE = "intelligence_coil_type"
BACKUP = {"heater_1_kw": 3}


async def _select(hass, key, option):
    entity = er.async_get(hass).async_get_entity_id(
        "select", "hombee", f"hombee_test_unit_{key}"
    )
    assert er.async_get(hass).async_get(entity).entity_category == "config"
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": entity, "option": option},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity).state == option


async def _commission(hass, direct, source="air_to_air", *, flow=600, **options):
    client, control = direct
    hass.config_entries.async_update_entry(
        control.entry, options={**control.entry.options, **BACKUP, **options}
    )
    await control.async_set_target("target_temperature", 21, allow_inactive=True)
    await _select(hass, COIL_TYPE, source)
    await _select(hass, HEATER_TYPE, "resistive")
    await control.async_set_heater_permission(1, True)
    client.raw.update(
        en_heater1=True,
        en_pc1=True,
        supply_temperature=190,
        supply_air_flow_val_mdb=flow,
    )
    orig_write = client.async_write

    async def write_with_pump(point, value):
        res = await orig_write(point, value)
        if point.key == COIL and value == 0:
            client.raw.update(
                do_heat_cool_com_dout_val=False,
                do_heat_cool_heat_dout_val=False,
                ao_heat_cool_aout_val=0,
            )
        return res

    client.async_write = write_with_pump
    await _scan(hass, control)
    return client, control


async def test_defrost_closed_loop(hass, direct):
    client, control = await _commission(hass, direct)
    await _switch(hass, True)
    assert client.raw[RESISTOR] == 0
    client.raw["alarm_pc1_defrost"] = True
    await _scan(hass, control)
    assert control.reason == "defrost"
    assert client.raw[COIL] == 101
    assert client.raw[RESISTOR] == 14
    assert control.last_decision["backup_kw"] == 0.42
    client.raw.update(heater1_req_final=140, supply_temperature=212)
    await _scan(hass, control)
    assert 0 < client.raw[RESISTOR] < 14
    client.raw["supply_temperature"] = 240
    await _scan(hass, control)
    assert client.raw[RESISTOR] == 0
    client.raw.update(heater1_req_final=0, supply_temperature=190)
    await _scan(hass, control)
    assert client.raw[RESISTOR] == 14
    client.raw["alarm_pc1_defrost"] = False
    await _scan(hass, control)
    assert client.raw[RESISTOR] == 0
    assert control.reason != "defrost"
    await _switch(hass, False)
    assert client.raw[RESISTOR] == 101


async def test_defrost_with_pressure_and_rated_fan(hass, direct):
    client, control = await _commission(hass, direct, flow=0, nominal_air_flow_m3h=3600)
    client.raw.update(
        alarm_pc1_defrost=True,
        supply_air_flow_val_mdb=0,
        supply_air_pval_mdb=72,
        supply_fan_request=500,
    )
    await _switch(hass, True)
    decision = control.last_decision
    assert decision["supply_flow_source"] == "pressure"
    assert decision["supply_flow_measured"] is False
    assert decision["supply_flow_m3h"] == 1800
    assert client.raw[RESISTOR] == 42
    client.raw.update(supply_temperature=210, heater1_req_final=420)
    await _scan(hass, control)
    assert client.raw[RESISTOR] == 0
    client.raw.update(
        supply_temperature=190, heater1_req_final=0, supply_fan_request=300
    )
    await _scan(hass, control)
    assert control.last_decision["supply_flow_m3h"] == 1080
    assert client.raw[RESISTOR] == 25
    client.raw["supply_air_pval_mdb"] = 0
    await _scan(hass, control)
    assert client.raw[RESISTOR] == 0
    assert control.last_decision["supply_flow_source"] == "unconfirmed"


async def test_defrost_meter_takes_priority_and_loss_blocks_estimation(hass, direct):
    client, control = await _commission(hass, direct, nominal_air_flow_m3h=3600)
    client.raw.update(
        alarm_pc1_defrost=True, supply_air_pval_mdb=60, supply_fan_request=500
    )
    await _switch(hass, True)
    assert control.last_decision["supply_flow_measured"]
    assert control.last_decision["supply_flow_m3h"] == 600
    assert client.raw[RESISTOR] == 14
    client.raw["supply_air_flow_val_mdb"] = 0
    await _scan(hass, control)
    assert client.raw[RESISTOR] == 0


async def test_defrost_pressure_switch_and_inhibits(hass, direct):
    client, control = await _commission(hass, direct, flow=0, nominal_air_flow_m3h=3600)
    raw = {
        **client.raw,
        **await control.read(components.PERMITS),
        "supply_air_flow_val_mdb": 0,
        "supply_air_pval_mdb": 0,
        "supply_fan_request": 500,
        "panel_DIN_SupplyAirFlwSw.Enabled": 1,
        "panel_DIN_SupplyAirFlwSw.Val": 0,
    }
    outputs, info = control.backup(raw, time(), True)
    assert info["supply_flow_source"] == "pressure_switch"
    assert outputs[RESISTOR] == 42
    for changes in (
        {"panel_DIN_SupplyAirFlwSw.Enabled": 0},
        {"panel_DIN_SupplyAirFlwSw.Val": 1},
        {"panel_AIN_SupplyAirP.Enabled": 1},
        {"supply_air_pval_mdb": -32768},
        {"supply_air_flow_val_mdb": -32768},
        {"supply_fan_airflow_regulation_active": 1},
        {"supply_fan_request": 0},
        {"supply_fan_request": 1001},
        {"supply_fan_request": 299},
        {"fans_running": 0},
    ):
        outputs, _ = control.backup({**raw, **changes}, time(), True)
        assert outputs[RESISTOR] == 0, changes
    hass.config_entries.async_update_entry(
        control.entry,
        options={**control.entry.options, "supply_flow_entity": "sensor.missing"},
    )
    assert control.backup(raw, time(), True)[0][RESISTOR] == 0


async def test_water_slow_coil_and_never_resistance(hass, direct):
    client, control = await _commission(hass, direct, "air_to_water")
    await _switch(hass, True)
    assert client.raw[COIL] == 100
    client.raw["alarm_pc1_defrost"] = True
    await _scan(hass, control)
    assert control.reason == "defrost"
    assert client.raw[RESISTOR] == 0
    assert not any(k == RESISTOR and 0 < v <= 100 for k, v in client.writes)
    await _select(hass, COIL_TYPE, "air_to_air")
    assert control.heaters == set()
    assert client.raw[RESISTOR] == 101


@pytest.mark.parametrize(
    "changes",
    [
        {"do_heat_cool_cool_dout_val": True},
        {"msk_dehum_img": True},
        {"cooler1_req_final": 100},
        {"msk_cool_img": True, "msk_heat_img": False},
        {"en_supply_fan": False},
        {"supply_air_flow_val_mdb": 0},
        {"en_heater1": False},
        {"alarm_heater_ovld": True},
        {"en_pc1": False},
        {"fans_running": False},
        {"supply_temperature": 140},
    ],
)
async def test_no_resistance_on_interlock(hass, direct, changes):
    client, control = await _commission(hass, direct)
    client.raw.update(alarm_pc1_defrost=True, **changes)
    await _scan(hass, control)
    await _switch(hass, True)
    assert not any(k == RESISTOR and 0 < v <= 100 for k, v in client.writes)


async def test_ha_defrost_signal_and_loss(hass, direct):
    client, control = await _commission(
        hass,
        direct,
        defrost_entity="binary_sensor.defrost",
        supply_flow_entity="sensor.air",
    )
    hass.states.async_set("binary_sensor.defrost", "on")
    hass.states.async_set("sensor.air", "300", {"unit_of_measurement": "m³/h"})
    await _switch(hass, True)
    assert client.raw[RESISTOR] == 7
    hass.states.async_set("sensor.air", "unavailable")
    await _scan(hass, control)
    assert client.raw[RESISTOR] == 0
    hass.states.async_set("sensor.air", "300", {"unit_of_measurement": "m³/h"})
    await _scan(hass, control)
    assert client.raw[RESISTOR] == 7
    hass.states.async_set("binary_sensor.defrost", "unavailable")
    await _scan(hass, control)
    assert client.raw[RESISTOR] == 0


@pytest.mark.parametrize(
    "options",
    [{"heater_1_kw": 0}, {"heater_1_kw": -1}],
)
async def test_invalid_rating_blocks_pwm(hass, direct, options):
    client, control = await _commission(hass, direct, **options)
    client.raw["alarm_pc1_defrost"] = True
    await _scan(hass, control)
    await _switch(hass, True)
    assert client.raw[RESISTOR] == 0


async def test_recheck_before_backup_write(hass, direct):
    client, control = await _commission(hass, direct)
    client.raw["alarm_pc1_defrost"] = True
    await _scan(hass, control)
    original = control.verify

    async def lost_defrost(raw, key, value, **kwargs):
        if key == RESISTOR:
            client.raw["alarm_pc1_defrost"] = False
        await original(raw, key, value, **kwargs)

    with patch.object(control, "verify", lost_defrost):
        await _switch(hass, True)
    assert control.status == "error"
    assert not any(k == RESISTOR and 0 < v <= 100 for k, v in client.writes)


async def test_supply_prediction_over_complete_defrost(hass, direct):
    client, control = await _commission(hass, direct)
    client.raw.update(alarm_pc1_defrost=True, supply_temperature=230)
    await _scan(hass, control)
    await _switch(hass, True)
    now = time()
    control.trim.last = (now, 23)
    delivered = []
    watts = []
    # Synthetic 5-minute defrost with 10-second transport delay. The
    # temperature ahead of the heater drops 0.5 K/scan and then recovers.
    for step in range(1, 31):
        inlet = 23 - 0.5 * min(step, 10, 30 - step)
        pct = client.raw[RESISTOR]
        delivered.append(inlet + (pct / 100 * 3) / (600 * 0.000335))
        watts.append(pct * 30)
        client.raw.update(
            supply_temperature=round(delivered[-1] * 10), heater1_req_final=pct * 10
        )
        with patch(
            "custom_components.hombee.intelligence.controller.time",
            return_value=now + step * 10,
        ):
            await _scan(hass, control)
            assert control.reason == "defrost"
    assert min(delivered) >= control.targets["target_temperature"]
    assert max(watts) < 1000
    assert sum(watts) * 10 / 3_600_000 < 0.05
    assert client.raw[RESISTOR] == 0


async def test_defrost_timeout_and_cooling_transition(hass, direct):
    client, control = await _commission(hass, direct)
    client.raw["alarm_pc1_defrost"] = True
    await _scan(hass, control)
    await _switch(hass, True)
    assert client.raw[RESISTOR] == 14
    control.trim.started = time() - 901
    await _scan(hass, control)
    assert client.raw[RESISTOR] == 0
    control.trim.started = time()
    await _scan(hass, control)
    assert client.raw[RESISTOR] == 14
    client.raw.update(msk_heat_img=False, msk_cool_img=True)
    await _scan(hass, control)
    assert client.raw[RESISTOR] == 0


async def test_heater_permission_needs_classification(hass, direct):

    client, control = direct
    with pytest.raises(HomeAssistantError, match="heater type"):
        await control.async_set_heater_permission(1, True)
    with pytest.raises(HomeAssistantError, match="heater type"):
        await control.async_set_heater_type(COIL_TYPE, "resistive")
    assert not control.heaters and not client.writes


async def test_one_bank_and_mixed_sources(hass, direct):
    client, control = await _commission(hass, direct, heater_2_kw=1)
    await _select(hass, "intelligence_heater_2_type", "resistive")
    await control.async_set_heater_permission(1, True)
    await control.async_set_heater_permission(2, True)
    client.raw.update(en_heater2=True, alarm_pc1_defrost=True)
    await _scan(hass, control)
    await _switch(hass, True)
    assert client.raw[RESISTOR] == 0
    assert client.raw["heater_2_manual_override"] == 42
    await _select(hass, "intelligence_heater_3_type", "air_to_water")
    assert not control.heaters
    await control.async_set_heater_permission(1, True)
    await _scan(hass, control)
    assert client.raw[RESISTOR] == 0
    assert client.raw["heater_2_manual_override"] == 101


async def test_options_save_and_clear_backup(hass, direct):
    client, control = direct
    flow = hass.config_entries.options
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        for options in (
            {
                **BACKUP,
                "defrost_entity": "binary_sensor.defrost",
                "supply_flow_entity": "sensor.air",
            },
            {},
        ):
            result = await flow.async_init(control.entry.entry_id)
            saved = await flow.async_configure(result["flow_id"], options)
            await hass.async_block_till_done()
            assert saved["type"] == "create_entry"
            for key in (*BACKUP, "defrost_entity", "supply_flow_entity"):
                assert control.entry.options.get(key) == options.get(key)


async def test_max_airflow_validated_and_caps_fan_speeds(hass, direct):
    client, control = direct
    flow = hass.config_entries.options
    result = await flow.async_init(control.entry.entry_id)
    data = {
        "nominal_air_flow_m3h": 3000,
        "maximum_air_flow_m3h": 3300,
    }
    saved = await flow.async_configure(result["flow_id"], data)
    assert saved["errors"] == {"maximum_air_flow_m3h": "invalid_max_air_flow"}

    # With 3300 nominal / 3000 max, high gear and auto mode cap at 90% (2970 m³/h).
    client.raw["ret_air_co2_lev_mdb"] = 600
    await _scan(hass, control)
    hass.config_entries.async_update_entry(control.entry, options=FLOWS)
    await control.async_set_target("fan_mode", "high", allow_inactive=True)
    await _switch(hass, True)
    assert control.status == "active"
    assert client.raw[SUPPLY] == 90 and client.raw[RETURN] == 90
    await control.async_set_target("fan_mode", "medium")
    assert client.raw[SUPPLY] == 68 and client.raw[RETURN] == 68
    await control.async_set_target("fan_mode", "low")
    assert client.raw[SUPPLY] == 36 and client.raw[RETURN] == 36
    await control.async_set_target("fan_mode", "auto")
    assert 30 <= client.raw[SUPPLY] <= 90 and 30 <= client.raw[RETURN] <= 90


async def test_control_without_native_pid_demand(hass, direct):
    client, control = direct
    client.raw.update(
        msk_heat_img=False,
        msk_heat_exchg_img=False,
        msk_hum_img=False,
        ao_heat_cool_aout_val=0,
        en_humidification=True,
        en_hum_reg_msk=True,
        hum_to_regulation=300,
        humidifier_request=0,
        ret_air_co2_lev_mdb=600,
    )
    await _scan(hass, control)
    await _switch(hass, True)
    assert client.raw[COIL] == 100
    assert client.raw["humidifier_manual_override"] == 5
    assert client.raw["heat_exchanger_manual_override"] == 100
    assert 30 <= client.raw[SUPPLY] <= 100 and 30 <= client.raw[RETURN] <= 100
    assert all(key in components.DIRECT for key, _ in client.writes)
    await _switch(hass, False)
    assert all(client.raw[k] == 101 for k in OVERRIDES)


async def test_mixed_journal_only_releases_confirmed_outputs(hass, direct):
    client, control = direct
    preset = "comfort_heating_temperature_setpoint"
    client.raw.update({COIL: 53, SUPPLY: 42, RETURN: 73, preset: 238})
    await control.store.async_save(
        {
            "enabled": False,
            "outputs": {
                COIL: [101, 53],
                SUPPLY: [101, 54],
                RETURN: [88, 73],
                preset: [101, 238],
            },
        }
    )
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        assert await hass.config_entries.async_reload(control.entry.entry_id)
        await hass.async_block_till_done()
    assert client.writes == [(COIL, 101), (RETURN, 88)]
    assert (
        client.raw[SUPPLY] == 42
        and client.raw[RETURN] == 88
        and client.raw[preset] == 238
    )


async def test_local_profiles_only_drive_outputs_and_persist(hass, direct):
    client, control = direct
    client.raw.update(ret_air_co2_lev_mdb=0, hum_to_regulation=400, ain_ext_hum_val=400)
    hass.config_entries.async_update_entry(
        control.entry, options={**control.entry.options, "nominal_air_flow_m3h": 1500}
    )
    await control.runtime.fast.async_refresh()
    await _switch(hass, True)
    entity = "climate.hombee_air"
    assert hass.states.get(entity).attributes["preset_modes"] == [
        "economy",
        "comfort",
        "comfort_plus",
    ]
    for profile, people, expected_supply, opening in [
        ("economy", 0, 65, 4),
        ("comfort", 3, 65, 7),
        ("comfort_plus", 10, 84, 16),
    ]:
        await hass.services.async_call(
            "climate",
            "set_preset_mode",
            {"entity_id": entity, "preset_mode": profile},
            blocking=True,
        )
        await hass.async_block_till_done()
        assert hass.states.get(entity).attributes["preset_mode"] == profile
        assert control.last_decision["people"] == people
        assert control.last_decision["fresh_air_shortfall_m3h"] == 0
        assert client.raw[MIXER] == opening
        assert client.raw[SUPPLY] == expected_supply
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        assert await hass.config_entries.async_reload(control.entry.entry_id)
        await hass.async_block_till_done()
    assert hass.states.get(entity).attributes["preset_mode"] == "comfort_plus"
    await _switch(hass, False)
    assert client.raw[MIXER] == 101
    assert hass.states.get(entity).attributes["preset_mode"] == "comfort"
    assert all(k in components.DIRECT for k, _ in client.writes)


async def test_damper_limit_and_old_journal_release(hass, direct):
    client, control = direct
    for value in (17, 100):
        with pytest.raises(ValueError, match="invalid_actuator_command"):
            await control.write(MIXER, value)
    client.raw[MIXER] = 65
    await control.store.async_save({"enabled": False, "outputs": {MIXER: [101, 65]}})
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        assert await hass.config_entries.async_reload(control.entry.entry_id)
        await hass.async_block_till_done()
    assert client.writes == [(MIXER, 101)]


async def test_flow_configuration_and_clear(hass, direct):
    client, control = direct
    flow = hass.config_entries.options
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        for values in (
            {
                "nominal_air_flow_m3h": 1300,
                "minimum_fresh_air_m3h": 85,
                "rated_wet_flow_m3h": 150,
                "use_wet_flow": True,
            },
            {},
        ):
            result = await flow.async_init(control.entry.entry_id)
            saved = await flow.async_configure(result["flow_id"], values)
            await hass.async_block_till_done()
            assert saved["type"] == "create_entry"
            for key in (
                "nominal_air_flow_m3h",
                "minimum_fresh_air_m3h",
                "rated_wet_flow_m3h",
                "use_wet_flow",
            ):
                assert control.entry.options.get(key) == values.get(key)


async def test_supply_lead_uses_return_for_the_building(hass, direct):
    client, control = direct
    client.raw.update(
        temperature_lead_sensor=0,
        temp_to_regulation=310,
        supply_temperature=310,
        return_temperature=200,
    )
    await control.runtime.fast.async_refresh()
    await _switch(hass, True)
    assert control.model["observed"] == 20
    assert hass.states.get("climate.hombee_air").attributes["current_temperature"] == 20
    assert client.raw[COIL] == 100
    await _switch(hass, False)
    assert hass.states.get("climate.hombee_air").attributes["current_temperature"] == 31


async def test_estimated_ventilation_never_authorizes_resistance(hass, direct):
    client, control = await _commission(hass, direct, flow=0, nominal_air_flow_m3h=1500)
    client.raw.update(alarm_pc1_defrost=True, supply_air_flow_val_mdb=0)
    await _scan(hass, control)
    await _switch(hass, True)
    assert client.raw[RESISTOR] == 0
    assert all(v in (0, 101) for k, v in client.writes if k == RESISTOR)


async def test_optional_external_co2_can_appear_and_disappear(hass, direct):
    client, control = direct
    hass.config_entries.async_update_entry(
        control.entry,
        options={
            **control.entry.options,
            "nominal_air_flow_m3h": 1500,
            "co2_entity": "sensor.zone_co2",
        },
    )
    client.raw.update(hum_to_regulation=400, ain_ext_hum_val=400)
    await control.runtime.fast.async_refresh()
    await _switch(hass, True)
    assert control.status == "active"
    assert control.last_decision["diagnostics"]["mode"] == "auto_fan"
    assert client.raw[SUPPLY] == 65 and client.raw[MIXER] == 7
    for value, available in [
        ("65535", False),
        ("1300", True),
        ("unavailable", False),
        ("600", True),
    ]:
        hass.states.async_set("sensor.zone_co2", value, {"unit_of_measurement": "ppm"})
        await _scan(hass, control)
        assert control.status == "active"
        assert control.last_decision["diagnostics"]["co2_available"] is available
        boosted = value in ("1300", "unavailable")
        assert client.raw[SUPPLY] == (100 if boosted else 65)
        assert client.raw[MIXER] == (16 if boosted else 7)
    client.raw["alarm_ret_air_co2_lev_prb"] = True
    await _scan(hass, control)
    assert control.reason == "native_alarm"
    assert client.raw[MIXER] == 101


async def test_balance_tracks_commands_during_fan_ramp(hass, direct):
    client, control = direct
    hass.config_entries.async_update_entry(
        control.entry,
        options={
            "nominal_air_flow_m3h": 3600,
            "rated_wet_flow_m3h": 600,
        },
    )
    client.raw.update(
        supply_fan_request=1000, return_fan_request=800, min_return_fan_set_value=15
    )
    await _scan(hass, control)
    await _switch(hass, True)
    plan = control.last_decision
    assert plan[SUPPLY] != plan["supply_speed"]
    assert plan[RETURN] != plan["return_speed"]
    assert plan["supply_flow_m3h"] == 36 * plan[SUPPLY]
    assert plan["wet_flow_m3h"] == 6 * plan[RETURN]
    fresh = plan["supply_flow_m3h"] * plan[MIXER] / 100
    assert plan["air_balance_m3h"] == pytest.approx(
        fresh - plan["wet_flow_m3h"], abs=0.05
    )
    assert not plan["supply_flow_measured"] and not plan["wet_flow_measured"]


async def test_equipment_ratings_and_pump_reach_ha_dispatch(hass, direct):
    client, control = direct
    hass.config_entries.async_update_entry(
        control.entry,
        options={
            **control.entry.options,
            "nominal_air_flow_m3h": 2200,
            "coil_heat_kw": 8.1,
            "use_wet_flow": True,
        },
    )
    await _select(hass, COIL_TYPE, "air_to_water")
    client.raw.update(
        ret_air_co2_lev_mdb=0,
        return_air_flow_val_mdb=225,
        return_fan_request=750,
        supply_temperature=350,
    )
    await _scan(hass, control)
    await _switch(hass, True)
    plan = control.last_decision
    assert plan["diagnostics"]["coil_type"] == "air_to_water"
    assert plan["nominal_air_flow_m3h"] == 2200
    assert plan["measured_return_flow_m3h"] == 225
    assert plan[RETURN] != 75 and not plan["wet_flow_measured"]
    assert plan["return_flow_source"] == "measurement_projection"
    assert client.raw[COIL] == 0
    assert all(k in components.DIRECT for k, _ in client.writes)


async def test_reload_unit_and_edit_rating(hass, direct):
    client, control = direct
    entry = control.entry
    registry = er.async_get(hass)
    prefix = "hombee_test_unit_intelligence_"
    expected = {
        "nominal_air_flow_m3h": 3700,
        "rated_wet_flow_m3h": 600,
        "recovery_efficiency_pct": 91,
        "supply_fan_w": 1234,
        "exhaust_fan_w": 194,
        "coil_heat_kw": 13.5,
        "coil_cool_kw": 13,
        "steam_kg_h": 5,
        "steam_kw": 4.24,
    }
    hass.config_entries.async_update_entry(entry, options={**entry.options, **expected})
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    for key, value in expected.items():
        assert entry.options[key] == value
        entity = registry.async_get_entity_id("number", "hombee", prefix + key)
        assert float(hass.states.get(entity).state) == value
    entity = registry.async_get_entity_id("number", "hombee", prefix + "steam_kw")
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity, "value": 3.1}, blocking=True
    )
    assert entry.options["steam_kw"] == 3.1


async def test_pump_channel_select_reload(hass, direct):
    client, control = direct
    assert control.bms.channel == "coil"
    await _select(hass, "intelligence_pump_channel", "pc1")
    assert control.bms.channel == "pc1"
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        assert await hass.config_entries.async_reload(control.entry.entry_id)
        await hass.async_block_till_done()
    reloaded = control.entry.runtime_data.intelligence
    assert reloaded.bms.channel == "pc1"
    assert reloaded.heater_types == control.heater_types
    await _select(hass, "intelligence_pump_channel", "coil")
    assert reloaded.bms.channel == "coil"
    assert not client.writes


async def test_defrost_follows_climate_target(hass, direct):
    client, control = await _commission(hass, direct)
    client.raw.update(alarm_pc1_defrost=True)
    await _switch(hass, True)
    assert control.last_decision["supply_floor"] == 21
    await control.async_set_target("target_temperature", 23)
    assert control.last_decision["supply_floor"] == 23
    assert client.raw[RESISTOR] == 28
    await control.async_set_target("hvac_mode", "heat_cool")
    assert (
        control.last_decision["supply_floor"]
        == control.targets["target_temperature_low"]
    )
    await control.async_set_target("hvac_mode", "fan_only")
    assert control.last_decision["defrost"]
    assert client.raw[RESISTOR] == 0


async def test_heater_rating_reload_keeps_automatic_controls_hidden(hass, direct):
    client, control = direct
    registry = er.async_get(hass)
    entry = control.entry
    prefix = "hombee_test_unit_intelligence_"
    obsolete = (
        "bms_min_off_s",
        "bms_min_run_s",
        "defrost_supply_target",
        "defrost_max_kw",
    )
    hass.config_entries.async_update_entry(entry, options={"heater_2_kw": 9})
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert dict(entry.options) == {"heater_2_kw": 9}
    assert registry.async_get_entity_id("number", "hombee", prefix + "heater_2_kw")
    for key in obsolete:
        assert registry.async_get_entity_id("number", "hombee", prefix + key) is None


@pytest.mark.parametrize("alarm", [False, True])
async def test_pc1_replans_after_stopping_native_resistance(hass, direct, alarm):
    client, control = direct
    await control.async_set_pump_channel("pc1")
    await _select(hass, COIL_TYPE, "air_to_air")
    await _select(hass, "intelligence_heater_2_type", "resistive")
    await control.async_set_heater_permission(2, True)
    key = "heater_2_manual_override"
    client.raw.update(
        en_heater2=True,
        en_pc1=True,
        heater2_req_final=669,
        supply_temperature=338,
        do_pc1_com_dout_val=True,
        do_pc1_heat_dout_val=True,
        pc1_heat_req_final=1000,
    )
    await _scan(hass, control)
    write = client.async_write

    def plc(point, value):
        result = write(point, value)
        if point.key == key and value == 0:
            client.raw["heater2_req_final"] = 0
            if alarm:
                client.raw[ALARMS[0]] = True
        if point.key == control.bms.commands[0] and value == 0:
            client.raw.update(
                do_pc1_com_dout_val=False,
                do_pc1_heat_dout_val=False,
                pc1_heat_req_final=0,
            )
        return result

    client.async_write = plc
    await _switch(hass, True)
    assert client.writes[0] == (key, 0)
    if alarm:
        assert client.raw[key] == 101
        assert not control.owned
        assert not any(
            k in (SUPPLY, RETURN, *control.bms.commands) for k, _ in client.writes
        )
    else:
        assert control.status == "active", control.reason
        assert client.raw[key] == 0
        assert (key, 101) not in client.writes
        assert SUPPLY in control.owned
        assert all(client.raw[k] == 0 for k in control.bms.commands)
