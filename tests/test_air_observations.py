"""Air device diagnostics stay live and read-only with HAI switched off."""

from datetime import datetime
from unittest.mock import patch

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from test_climate import _setup_mock_client

from custom_components.hombee.const import DOMAIN
from custom_components.hombee.observations import observation_sensors
from scripts.observation_translations import observation_translations


def _state(hass, key):
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"hombee_test_unit_{key}"
    )
    assert entity_id, key
    return hass.states.get(entity_id)


async def test_observations_on_device_and_translated(hass):
    _, entry = await _setup_mock_client(hass)
    registry = er.async_get(hass)
    device_id = registry.async_get("climate.hombee_air").device_id
    sensors = list(observation_sensors(entry.runtime_data, entry.title))
    assert len({sensor.unique_id for sensor in sensors}) == len(sensors)
    for language in ("en", "pl"):
        entries = observation_translations(language)
        assert entries.keys() == {sensor.translation_key for sensor in sensors}
        for sensor in sensors:
            entity_id = registry.async_get_entity_id("sensor", DOMAIN, sensor.unique_id)
            registered = registry.async_get(entity_id)
            assert registered.device_id == device_id
            assert registered.entity_category == "diagnostic"
            assert registered.disabled_by is None
            assert hass.states.get(entity_id).name.startswith("Hombee Air HAI: ")
            label = entries[sensor.translation_key]
            assert label["name"].format(**sensor.translation_placeholders)
            assert set(label.get("state", {})) == set(sensor.options or ())
    assert "HEPA filter 6" in _state(hass, "intelligence_hepa_filter_6_status").name
    pump = _state(hass, "intelligence_pump_cop")
    recovery = _state(hass, "intelligence_recovery_efficiency")
    assert pump.state == recovery.state == "unknown"
    key = "intelligence_temperature_forecast_error_1h"
    assert _state(hass, key).state == "unknown"
    control = entry.runtime_data.intelligence
    control.model = {"forecast_quality": {"1": [3, 0.5, -0.4, 0.36]}}
    control.notify()
    await hass.async_block_till_done()
    score = _state(hass, key)
    assert float(score.state) == 0.5
    assert score.attributes["samples"] == 3
    assert score.attributes["bias_c"] == -0.4
    assert score.attributes["rmse_c"] == 0.6
    assert pump.attributes["reason"] == "inactive"
    assert recovery.attributes["reason"] == "inactive_or_partial_recovery"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_filter_service_pressure_and_alarm_with_hai_off(hass):
    hass.states.async_set("sensor.filter", "100", {"unit_of_measurement": "Pa"})
    options = {
        "filters": {
            "supply_filter_1": {
                "pressure_entity": "sensor.filter",
                "clean_pa": 50,
                "final_pa": 150,
                "reference_flow_m3h": 1200,
                "replaced_on": dt_util.now().date().isoformat(),
                "interval_days": 30,
            }
        }
    }
    with patch("custom_components.hombee.async_start_controller_time_sync"):
        client, entry = await _setup_mock_client(
            hass, {"supply_air_flow_val_mdb": 1200}, old_options=options
        )
    runtime = entry.runtime_data
    assert not runtime.intelligence.enabled
    prefix = "intelligence_supply_filter_1_"
    assert _state(hass, prefix + "status").state == "monitoring"
    remaining = _state(hass, prefix + "remaining_days")
    assert float(remaining.state) == 30
    assert remaining.attributes["unit_of_measurement"] == "d"
    pressure = _state(hass, prefix + "pressure")
    assert float(pressure.state) == 100
    assert pressure.attributes["unit_of_measurement"] == "Pa"
    assert pressure.attributes["loading_pct"] == 50
    assert _state(hass, prefix + "method").state == "differential"
    assert float(_state(hass, prefix + "loading").state) == 50
    assert (
        _state(hass, "intelligence_hepa_filter_6_status").state == "insufficient_data"
    )
    client.raw["alarm_supply_filtr1"] = True
    await runtime.fast.async_refresh()
    assert _state(hass, prefix + "status").state == "alarm"
    assert _state(hass, "intelligence_recommendation").state == "inspect_filters"
    # An unrelated alarm must not republish unchanged pressure measurements.
    assert _state(hass, prefix + "pressure").last_reported == pressure.last_reported
    hass.states.async_set("sensor.filter", "unavailable")
    await runtime.fast.async_refresh()
    stale = _state(hass, prefix + "pressure")
    assert stale.state == "unknown"
    assert {"loading_pct", "flow_m3h"}.isdisjoint(stale.attributes)
    assert not client.writes
    await hass.config_entries.async_unload(entry.entry_id)


async def test_panel_health_and_probe_recovery_without_modbus_poll(
    hass, aioclient_mock
):
    aioclient_mock.get(
        "http://127.0.0.1/getvar.csv",
        text="name,val\nUnitWorkPermit,1\nAIN_RoomTemp.Enabled,1\n",
    )
    _, entry = await _setup_mock_client(hass, {"room_temperature": 0})
    runtime = entry.runtime_data
    assert float(_state(hass, "room_temperature").state) == 0
    health = _state(hass, "intelligence_panel_health")
    assert health.state == "partial"
    group = health.attributes["groups"]["probes"]
    assert datetime.fromisoformat(group["updated_at"]).tzinfo
    # Loss of a known safety flag leaves a healthy output visible.
    outputs = {"AO_SupplyFanAOUT.Enabled": 1, "AO_SupplyFanAOUT.Val": 50}
    runtime.panel.async_set_updated_data(outputs)
    assert _state(hass, "intelligence_panel_health").state == "critical_data_missing"
    assert float(_state(hass, "panel_supply_fan_output").state) == 50
    delta = _state(hass, "intelligence_supply_fan_delta")
    assert delta.attributes["output_pct"] == 50
    assert delta.state == "unknown"  # No time-aligned pair yet.
    assert _state(hass, "room_temperature").state == "unavailable"
    runtime.panel.async_set_updated_data({**outputs, "AIN_RoomTemp.Enabled": 1})
    assert float(_state(hass, "room_temperature").state) == 0
    runtime.fast.async_set_updated_data(
        {**runtime.fast.data, "room_temperature": -32768}
    )
    assert _state(hass, "room_temperature").state == "unavailable"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_airflow_evidence_and_water_limits_follow_live_inputs(hass):
    _, entry = await _setup_mock_client(
        hass,
        {
            "supply_air_flow_val_mdb": 1270,
            "return_air_flow_val_mdb": 850,
            "a_freeze_low_water_temperature_enable": 1,
            "a_freeze_return_water_min_temperature": 60,
            "ain_afreeze_ret_wat_sens_val": 80,
        },
        old_options={"use_wet_flow": True, "fluid_freezing_point_c": -10},
    )
    runtime = entry.runtime_data
    flow = _state(hass, "intelligence_airflow_source")
    assert flow.state == "plc" and flow.attributes["supply_flow_measured"]
    assert flow.attributes["supply_flow_m3h"] == 1270
    assert flow.attributes["exhaust_flow_m3h"] == 850
    assert flow.attributes["airflow_limits_met"]
    margin = _state(hass, "intelligence_water_freeze_margin")
    assert float(margin.state) == 18
    assert margin.attributes["water_frost_limit_c"] == 6
    assert margin.attributes["water_frost_risk"] is False
    runtime.fast.async_set_update_error(OSError("offline"))
    for sensor in (flow, margin):
        assert hass.states.get(sensor.entity_id).state == "unavailable"
    await runtime.fast.async_refresh()
    assert _state(hass, "intelligence_airflow_source").state == "plc"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_air_setup_accepts_dataclass_device_info(hass, monkeypatch):
    # Simulate removal of the deprecated mapping interface in HA 2027.12.
    monkeypatch.setattr(dr.DeviceInfo, "keys", None, raising=False)
    _, entry = await _setup_mock_client(hass)
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "test_unit"), entry.entry_id
    )
    assert device is not None and device.serial_number == "test_unit"
    assert device.name == entry.title and device.config_entry_id == entry.entry_id
    assert er.async_get(hass).async_get("climate.hombee_air").device_id == device.id
    await hass.config_entries.async_unload(entry.entry_id)
