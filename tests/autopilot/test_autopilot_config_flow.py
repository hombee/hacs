"""Exercise local selector onboarding and explicit device confirmation."""

import copy
import json
import sys
import types
import unittest
from unittest.mock import patch

from homeassistant.helpers.selector import TextSelectorType

from custom_components.hombee.const import DOMAIN

from .ha_autopilot_support import (
    PACKAGE,
    RejectedError,
    load,
)
from .test_autopilot_ha_adapter import (
    States,
    adapter,
)


class Marker:
    def __init__(self, name, **kwargs):
        self.name, self.options = name, kwargs


class Flow:
    def __init_subclass__(cls, **_kwargs):
        super().__init_subclass__()

    async def async_set_unique_id(self, value):
        self.unique = value

    def _abort_if_unique_id_configured(self):
        return None

    def async_show_form(self, **kwargs):
        return {"type": "form", **kwargs}

    def async_create_entry(self, **kwargs):
        return {"type": "create_entry", **kwargs}


class Options(Flow):
    pass


entries = types.ModuleType("homeassistant.config_entries")
entries.ConfigFlow, entries.OptionsFlow = Flow, Options
ha = types.ModuleType("homeassistant")
ha.config_entries = entries
core = types.ModuleType("homeassistant.core")
core.callback = lambda value: value
helpers = types.ModuleType("homeassistant.helpers")
selectors = types.ModuleType("homeassistant.helpers.selector")
for name in (
    "EntitySelector",
    "EntitySelectorConfig",
    "SelectSelector",
    "SelectSelectorConfig",
    "TextSelector",
    "TextSelectorConfig",
):
    setattr(selectors, name, lambda *args, **kwargs: (args, kwargs))
selectors.SelectSelectorMode = types.SimpleNamespace(DROPDOWN="dropdown")
selectors.TextSelectorType = TextSelectorType
helpers.selector = selectors
vol = types.ModuleType("voluptuous")
vol.Schema = lambda value: value
vol.Required = vol.Optional = Marker
vol.Coerce = lambda value: value
with patch.dict(
    sys.modules,
    {
        PACKAGE + ".adapter": adapter,
        f"custom_components.{DOMAIN}.const": sys.modules[
            f"custom_components.{DOMAIN}.const"
        ],
        "homeassistant": ha,
        "homeassistant.config_entries": entries,
        "homeassistant.core": core,
        "homeassistant.helpers": helpers,
        "homeassistant.helpers.selector": selectors,
        "voluptuous": vol,
    },
):
    flow = load("config_flow")


class ConfigFlowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.instance = type("AutopilotConfigFlow", (flow.CapabilitySteps, Flow), {})()
        states = States()
        states.set(
            "climate.room",
            "heat",
            {
                "min_temp": 17,
                "max_temp": 28,
                "target_temp_step": 0.5,
                "hvac_modes": ["off", "heat", "cool"],
                "fan_modes": ["auto", "1", "2", "3"],
            },
        )
        self.instance.hass = types.SimpleNamespace(
            states=states,
            config_entries=types.SimpleNamespace(async_entries=lambda _: []),
        )

    async def to_confirmation(self, **mapping_changes):
        credentials = {
            "endpoint": "https://api.hombee.app",
            "installation_id": "household",
            "executor_id": "executor",
            "token": "scoped",
        }
        self.assertEqual(
            (await self.instance.async_step_autopilot(credentials))["step_id"],
            "autopilot_meter",
        )
        meter = {
            "import_entity": "sensor.import",
            "phase_current_entities": ["sensor.l1"],
            "phase_limits": "25",
            "import_limit_kw": 5,
            "reserve_kw": 0.5,
        }
        self.assertEqual(
            (await self.instance.async_step_autopilot_meter(meter))["step_id"],
            "autopilot_device",
        )
        self.assertEqual(
            (
                await self.instance.async_step_autopilot_device(
                    {"kind": "climate", "entity_id": "climate.room"}
                )
            )["step_id"],
            "autopilot_mapping",
        )
        mapping = {
            "device_id": "zone",
            "power_entity": "sensor.room_power",
            "phases_csv": "0",
            "plant_id": "heat_pump",
            "max_power_kw": 2,
            "min_temperature": 17,
            "max_temperature": 28,
            **mapping_changes,
        }
        return await self.instance.async_step_autopilot_mapping(mapping)

    async def test_native_selectors_infer_real_capabilities_and_require_consent(self):
        self.assertEqual((await self.to_confirmation())["step_id"], "autopilot_confirm")
        result = await self.instance.async_step_autopilot_confirm(
            {"confirm_control": False}
        )
        self.assertEqual(result["errors"], {"base": "invalid_mapping"})
        result = await self.instance.async_step_autopilot_confirm(
            {"confirm_control": True}
        )
        self.assertEqual(result["type"], "create_entry")
        mapping = result["data"]["mappings"][0]
        self.assertTrue(mapping["confirmed"])
        self.assertEqual(mapping["settings"]["temperature_step"], 0.5)
        self.assertEqual(mapping["settings"]["fan_modes"], ["auto", "1", "2", "3"])
        self.assertEqual(result["data"]["meter"]["phase_limit_amps"], [25])

    async def test_comfort_limits_cannot_exceed_native_device_bounds(self):
        result = await self.to_confirmation(max_temperature=31)
        self.assertEqual(result["step_id"], "autopilot_mapping")
        self.assertEqual(result["errors"], {"base": "invalid_mapping"})

    async def test_nonexistent_entity_cannot_be_confirmed(self):
        result = await self.instance.async_step_autopilot_device(
            {"kind": "climate", "entity_id": "climate.missing"}
        )
        self.assertEqual(result["errors"], {"base": "invalid_mapping"})

    async def test_hvac_only_requires_local_meter_and_complete_phase_mapping(self):
        await self.to_confirmation()
        result = await self.instance.async_step_autopilot_confirm(
            {"confirm_control": True}
        )
        data = copy.deepcopy(result["data"])
        data["meter_json"] = "{}"
        with self.assertRaises(RejectedError):
            flow.validate_settings(data)

    async def test_fixed_tariff_selector_accepts_actual_rates_without_price_sensor(
        self,
    ):
        await self.instance.async_step_autopilot(
            {
                "endpoint": "https://api.hombee.app",
                "installation_id": "site",
                "executor_id": "executor",
                "token": "scoped",
            }
        )
        meter = {
            "import_entity": "sensor.import",
            "phase_current_entities": ["sensor.l1"],
            "phase_limits": "25",
            "import_limit_kw": 5,
            "reserve_kw": 0.5,
            "tariff_source": "fixed",
            "fixed_import_price": 0.83,
            "fixed_export_price": 0,
            "currency": "PLN",
        }
        result = await self.instance.async_step_autopilot_meter(meter)
        self.assertEqual(result["step_id"], "autopilot_device")
        self.assertNotIn("buy_price_entity", self.instance._meter)
        self.assertEqual(self.instance._meter["fixed_import_price"], 0.83)

    async def test_fixed_tariff_missing_rate_is_not_replaced_with_default(self):
        await self.instance.async_step_autopilot(
            {
                "endpoint": "https://api.hombee.app",
                "installation_id": "site",
                "executor_id": "executor",
                "token": "scoped",
            }
        )
        result = await self.instance.async_step_autopilot_meter(
            {
                "import_entity": "sensor.import",
                "phase_current_entities": ["sensor.l1"],
                "phase_limits": "25",
                "import_limit_kw": 5,
                "tariff_source": "fixed",
                "fixed_export_price": 0,
                "currency": "PLN",
            }
        )
        self.assertEqual(result["step_id"], "autopilot_meter")
        self.assertEqual(result["errors"], {"base": "invalid_mapping"})
        import_marker = next(
            key for key in result["data_schema"] if key.name == "fixed_import_price"
        )
        self.assertNotIn("default", import_marker.options)
        with self.assertRaises(RejectedError):
            flow.validate_tariff(
                {
                    "tariff_source": "fixed",
                    "fixed_import_price": 1,
                    "fixed_export_price": 0,
                }
            )

    async def test_zone_meter_cannot_be_double_counted_across_zones(self):
        await self.to_confirmation(delivered_heat_energy_entity="sensor.heat")
        result = await self.instance.async_step_autopilot_confirm(
            {"confirm_control": True}
        )
        data = result["data"]
        other = copy.deepcopy(data["mappings"][0])
        other.update(device_id="zone2", entity_id="climate.room2")
        data["mappings_json"] = json.dumps(data["mappings"] + [other])
        with self.assertRaisesRegex(RejectedError, "multiple zones"):
            flow.validate_settings(data)


if __name__ == "__main__":
    unittest.main()
