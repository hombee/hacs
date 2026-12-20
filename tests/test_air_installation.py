"""Commissioning data in HA, local decision inputs and the admin WebSocket."""

import json
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.helpers.config_validation import custom_serializer
from probatio import to_field_list
from test_air_intelligence import _air_read, _air_update, unit

from custom_components.hombee.intelligence.api import _patch
from custom_components.hombee.intelligence.auxiliary import read_roles
from custom_components.hombee.intelligence.options import option_schema

__all__ = ["unit"]

INSTALLATION = {
    "ventilated_volume_m3": 850,
    "occupants": 4,
    "use_wet_flow": True,
    "fan_topology": "balanced",
    "supply_fan_curve": [[0, 0], [50, 1650], [100, 3600]],
    "exhaust_fan_curve": [[0, 0], [100, 2850]],
    "minimum_supply_flow_m3h": 480,
    "minimum_exhaust_flow_m3h": 180,
    "rated_cop": 3.8,
    "rated_eer": 3.1,
    "glycol_type": "propylene",
    "glycol_pct": 25,
    "fluid_freezing_point_c": -10,
    "supply_filter_loss_pct": 10,
    "exhaust_filter_loss_pct": 12,
    "filters": {
        "supply_filter_2": {
            "type": "bag",
            "class": "ePM1",
            "clean_pa": 35,
            "final_pa": 240,
            "reference_flow_m3h": 2800,
            "pressure_entity": "sensor.supply_drop",
            "flow_entity": "sensor.measured_flow",
            "replaced_on": "2025-01-02",
            "interval_days": 180,
        }
    },
    "probe_roles": {"free1": "room_temperature", "aux2": "co2"},
    "coil_inlet_temperature_entity": "sensor.before_coil",
    "wet_inlet_temperature_entity": "sensor.wet_inlet",
}


def test_serializable_form_and_all_filter_slots():
    fields = to_field_list(option_schema({}), custom_serializer=custom_serializer)
    assert "panel_diagnostics" not in json.dumps(fields)
    assert INSTALLATION.keys() <= {item["name"] for item in fields}
    filters = {
        f"{side}_filter_{n}": {"class": "ePM1"}
        for side in ("supply", "return", "hepa")
        for n in range(1, 7 if side == "hepa" else 3)
    }
    assert _patch({}, {"filters": filters}, []) == {"filters": filters}


@pytest.mark.parametrize(
    "bad",
    [
        {"panel_diagnostics": True},
        {"occupants": 1.2},
        {"occupants": True},
        {"ventilated_volume_m3": 0},
        {"fan_topology": "auto"},
        {"glycol_type": "sugar"},
        {"rated_cop": float("nan")},
        {"glycol_pct": 61},
        {"probe_roles": {"aux3": "co2", "free1": "co2"}},
        {"probe_roles": {"free0": "co2"}},
        {"probe_roles": {"aux1": "fire_alarm"}},
        {"supply_fan_curve": [[0, 0], [10, 230], [20, 230], [100, 2100]]},
        {"supply_fan_curve": [[0, 0], [100, 2300], [100, 2400]]},
        {"supply_fan_curve": [[0, 100], [100, 2400]]},
        {"exhaust_fan_curve": [[0, 0], [99, 1000]]},
        {"exhaust_fan_curve": [[0, 0], [100, True]]},
        {"exhaust_fan_curve": [[0, 0], [50], [100, 750]]},
        {"filters": {"hepa_filter_7": {}}},
        {"filters": {"hepa_filter_1": {"clean_pa": 40, "final_pa": 40}}},
        {"filters": {"hepa_filter_1": {"replaced_on": "2026-02-29"}}},
        {"filters": {"hepa_filter_1": {"pressure_entity": "switch.heater"}}},
        {"filters": {"hepa_filter_1": {"flow_entity": "sensor.invalid name"}}},
        {"filters": {"hepa_filter_1": {"interval_days": True}}},
        {"filters": {"hepa_filter_1": {"type": "X" * 65}}},
        {"filters": {"hepa_filter_1": {"secret": 5}}},
    ],
)
def test_bad_commissioning_data_fails_atomically(bad):
    current = {"occupants": 4}
    with pytest.raises(vol.Invalid):
        _patch(current, bad, [])
    assert current == {"occupants": 4}


@pytest.mark.parametrize("channel", [6, 8])
def test_read_verified_assignments_and_units(channel):
    readings = {
        "panel_AIN_FreeSensor1.Index": channel,
        "panel_FreeSensorUnit[1]": 1,
        f"panel_BIn[{channel}].Enable": 1,
        f"panel_BIn[{channel}].RealVal": 21.5,
        "panel_AIN_Aux2_Prb.Enabled": 1,
        "ain_aux2_prb_val": 7400,
    }
    assert read_roles(readings, INSTALLATION) == {"room_temperature": 21.5, "co2": 740}
    readings["panel_FreeSensorUnit[1]"] = 2
    readings["panel_AIN_Aux2_Prb.Enabled"] = 0
    assert not read_roles(readings, INSTALLATION)
    readings["panel_FreeSensorUnit[1]"] = 1
    readings["panel_AIN_FreeSensor1.Index"] = 5
    readings["panel_AIN_Aux2_Prb.Enabled"] = 1
    readings["ain_aux2_prb_val"] = -32768
    assert not read_roles(readings, INSTALLATION)


async def test_roundtrip_options_in_ha_and_admin_api(hass, unit, hass_ws_client):
    client, control = unit
    entry = control.entry
    admin = await hass_ws_client(hass)
    before = (await _air_read(admin))["result"]["units"][0]
    assert "panel_diagnostics" not in before["options"]
    response = await _air_update(admin, 2, before, options=INSTALLATION)
    assert response["success"], response
    updated = response["result"]["units"][0]
    assert all(updated["options"][k] == v for k, v in INSTALLATION.items())
    assert entry.runtime_data.intelligence is control
    assert not client.writes
    reset = await _air_update(admin, 3, updated, resetOptions=list(INSTALLATION))
    assert reset["result"]["units"][0]["options"] == before["options"]
    flow = hass.config_entries.options
    with patch("custom_components.hombee.HombeeAirModbusClient", return_value=client):
        result = await flow.async_init(entry.entry_id)
        saved = await flow.async_configure(result["flow_id"], dict(INSTALLATION))
        assert saved["type"] == "create_entry", saved
        await hass.async_block_till_done()
    assert all(entry.options[k] == v for k, v in INSTALLATION.items())


@pytest.mark.parametrize(
    "bad",
    [
        {"minimum_supply_flow_m3h": 2300, "maximum_air_flow_m3h": 1100},
        {"minimum_exhaust_flow_m3h": 250},
        {
            "minimum_exhaust_flow_m3h": 250,
            "use_wet_flow": True,
            "rated_wet_flow_m3h": 100,
        },
        {"supply_fan_curve": [[0, 0], [100, 0.9]]},
        {"filters": {"supply_filter_2": {"flow_entity": "sensor.b__a"}}},
        {"wet_inlet_temperature_entity": "a" * 32},
        {"coil_inlet_temperature_entity": "sensor.b__a"},
    ],
)
def test_impossible_or_unaddressable_commissioning_options(bad):
    with pytest.raises(vol.Invalid):
        _patch({}, bad, [])


def test_options_form_rejects_fractional_occupancy_and_unresolvable_ids():
    for options in (
        {"occupants": True},
        {"occupants": 1.9},
        {"coil_inlet_temperature_entity": "b" * 32},
    ):
        with pytest.raises(vol.Invalid):
            option_schema({})(options)
