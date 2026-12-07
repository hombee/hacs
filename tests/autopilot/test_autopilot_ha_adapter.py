"""HA service contracts with reported controls and physical EV readback."""

import copy
import json
import sys
import types
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from .ha_autopilot_support import (
    Executor,
    Mapping,
    RejectedError,
    action,
    air,
    ev,
    load,
    plan,
)

core = types.ModuleType("homeassistant.core")
core.Context = lambda: types.SimpleNamespace(id="autopilot", user_id=None)
exceptions = types.ModuleType("homeassistant.exceptions")
exceptions.HomeAssistantError = type("HomeAssistantError", (Exception,), {})
with patch.dict(
    sys.modules, {"homeassistant.core": core, "homeassistant.exceptions": exceptions}
):
    adapter = load("adapter")


class States:
    def __init__(self):
        self.values = {}

    def get(self, entity_id):
        return self.values.get(entity_id)

    def async_all(self):
        return list(self.values.values())

    def set(self, entity_id, value, attributes=None, timestamp=1000):
        self.values[entity_id] = types.SimpleNamespace(
            entity_id=entity_id,
            state=str(value),
            attributes=attributes or {},
            last_reported=datetime.fromtimestamp(timestamp, UTC),
            last_updated=datetime.fromtimestamp(timestamp, UTC),
        )


class HaAdapterTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.states = States()
        self.calls = []
        self.commit = True
        self.physical = True
        self.port = adapter.HaPort(
            types.SimpleNamespace(
                states=self.states,
                services=types.SimpleNamespace(async_call=self.service),
            ),
            None,
            {
                "import_entity": "sensor.import",
                "phase_current_entities": ["sensor.l1"],
                "phase_limit_amps": [25],
                "import_limit_kw": 5,
                "reserve_kw": 0.5,
            },
        )
        self.port.now = lambda: 1000
        self.states.set("sensor.import", 1000, {"unit_of_measurement": "W"})
        self.states.set("sensor.l1", 5, {"unit_of_measurement": "A"})
        self.states.set("switch.ev", "off")
        self.states.set(
            "number.ev", 6, {"min": 6, "max": 16, "step": 1, "unit_of_measurement": "A"}
        )
        self.states.set("sensor.ev_power", 0, {"unit_of_measurement": "W"})
        self.states.set("sensor.air_room", 20, {"unit_of_measurement": "°C"})
        self.states.set("sensor.air_program", 6)
        self.states.set("sensor.air_status", 15)
        self.states.set("binary_sensor.air_winter", "on")
        self.states.set("binary_sensor.air_fans", "on")
        self.states.set("binary_sensor.air_co2", "on")
        self.states.set("sensor.air_power", 300, {"unit_of_measurement": "W"})

    async def service(self, domain, service, data, **kwargs):
        self.calls.append((domain, service, copy.deepcopy(data), kwargs))
        if not self.commit:
            return
        entity = data.get("entity_id")
        previous = self.states.get(entity)
        attrs = dict(previous.attributes) if previous else {}
        state = previous.state if previous else "0"
        if service in {"turn_on", "turn_off"}:
            state = "on" if service == "turn_on" else "off"
        elif service == "set_value":
            state = data["value"]
        elif service == "set_temperature":
            attrs["temperature"] = data["temperature"]
        elif service == "set_hvac_mode":
            state = data["hvac_mode"]
        elif service == "set_fan_mode":
            attrs["fan_mode"] = data["fan_mode"]
        elif service == "select_option":
            state = data["option"]
        elif service == "write_register":
            self.states.set("sensor.air_setpoint", data["value"] / 10)
            return
        elif service == "write_coil":
            self.states.set("binary_sensor.air_co2", "on" if data["state"] else "off")
            return
        self.states.set(entity, state, attrs)
        if domain in {"switch", "number"} and self.physical:
            enabled = self.states.get("switch.ev").state == "on"
            amps = float(self.states.get("number.ev").state)
            self.states.set(
                "sensor.ev_power",
                amps * 230 if enabled else 0,
                {"unit_of_measurement": "W"},
            )

    async def test_start_stop_and_current_are_real_ha_service_shapes(self):
        await self.port.write(ev(), "ev_current", 10)
        self.assertEqual(
            [(d, s, x) for d, s, x, _ in self.calls],
            [
                ("number", "set_value", {"entity_id": "number.ev", "value": 10}),
                ("switch", "turn_on", {"entity_id": "switch.ev"}),
            ],
        )
        self.assertEqual((await self.port.read(ev(), "ev_current")).value, 10)
        self.assertEqual((await self.port.read(ev(), "power_kw")).value, 2.3)
        await self.port.write(ev(), "ev_current", 0)
        self.assertEqual(
            self.calls[-1][:3], ("switch", "turn_off", {"entity_id": "switch.ev"})
        )
        self.assertTrue(all(kwargs["blocking"] for _, _, _, kwargs in self.calls))
        self.assertTrue(
            all(kwargs["context"].id == "autopilot" for _, _, _, kwargs in self.calls)
        )

    async def test_service_ack_without_physical_reduction_is_not_success(self):
        self.states.set("switch.ev", "on")
        self.states.set("sensor.ev_power", 3680, {"unit_of_measurement": "W"})
        self.physical = False
        clock = iter((0, 9))
        loop = types.SimpleNamespace(time=lambda: next(clock))
        with (
            patch.object(adapter.asyncio, "get_running_loop", return_value=loop),
            self.assertRaisesRegex(RejectedError, "actual device readback"),
        ):
            await self.port.write(ev(), "ev_current", 0)

    async def test_expiry_guard_between_number_and_switch_blocks_start(self):
        def guard(_mapping):
            if self.calls:
                raise RejectedError("Lease expired")

        self.port.guard = guard
        with self.assertRaisesRegex(RejectedError, "Lease expired"):
            await self.port.write(ev(), "ev_current", 10)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.states.get("switch.ev").state, "off")

    async def test_victron_requires_confirmed_manual_mode_before_current(self):
        self.states.set("select.ev_mode", "Auto")
        await self.port.write(
            ev(adapter="victron_evcs", mode_entity="select.ev_mode"), "ev_current", 6
        )
        self.assertEqual(
            self.calls[0][:3],
            (
                "select",
                "select_option",
                {"entity_id": "select.ev_mode", "option": "Manual"},
            ),
        )
        self.assertEqual(self.states.get("select.ev_mode").state, "Manual")

    async def test_native_number_bounds_and_optimistic_states_are_rejected(self):
        self.states.set(
            "number.ev", 6, {"min": 6, "max": 8, "step": 1, "unit_of_measurement": "A"}
        )
        with self.assertRaisesRegex(RejectedError, "charger capabilities"):
            await self.port.write(ev(), "ev_current", 10)
        self.states.set("number.ev", 6, {"assumed_state": True})
        self.states.set("switch.ev", "on")
        self.assertFalse((await self.port.read(ev(), "ev_current")).available)
        self.assertFalse(self.calls)

    async def test_hombee_air_uses_ha_write_register_and_write_coil_contracts(self):
        register = air()
        self.states.set("sensor.air_setpoint", 20)
        await self.port.write(register, "modbus_register", 21.5)
        self.assertEqual(
            self.calls[-1][:3],
            (
                "modbus",
                "write_register",
                {"hub": "air", "slave": 1, "address": 20, "value": 215},
            ),
        )
        coil = Mapping(
            "co2",
            "air_coil",
            "binary_sensor.air_co2",
            True,
            {"address": 1007, "hub": "air", "slave": 1},
        )
        self.states.set("binary_sensor.air_co2", "off")
        await self.port.write(coil, "modbus_coil", True)
        self.assertEqual(
            self.calls[-1][:3],
            (
                "modbus",
                "write_coil",
                {"hub": "air", "slave": 1, "address": 1007, "state": True},
            ),
        )

    async def test_air_plan_to_allowlisted_register_and_engineering_readback(self):
        self.states.set("sensor.air_setpoint", 20, {"unit_of_measurement": "°C"})

        async def persist(_state):
            return None

        self.port.persist = persist
        engine = Executor(self.port, "site", "executor", [air()])
        result = (await engine.execute(plan(action("air", "modbus_register", 21.6))))[0]
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["observed_value"], 21.6)
        self.assertEqual(
            self.calls[-1][:3],
            (
                "modbus",
                "write_register",
                {"hub": "air", "slave": 1, "address": 20, "value": 216},
            ),
        )

    async def test_air_frost_auto_program_and_ventilation_prevent_optimizer_writes(
        self,
    ):
        self.states.set("sensor.air_setpoint", 20)

        async def persist(_state):
            return None

        self.port.persist = persist
        for entity, value in (
            ("sensor.air_status", 5),
            ("sensor.air_program", 5),
            ("binary_sensor.air_co2", "off"),
        ):
            original = self.states.get(entity)
            self.states.set(entity, value)
            engine = Executor(self.port, "site", "executor", [air()])
            result = (await engine.execute(plan(action("air", "modbus_register", 21))))[
                0
            ]
            self.assertEqual(result["status"], "failed")
            self.assertFalse(self.calls)
            self.states.values[entity] = original

    async def test_three_climates_preserve_two_capability_profiles(self):
        profiles = json.loads(
            (
                Path(__file__).parent / "fixtures" / "climate_capabilities.json"
            ).read_text()
        )
        entities = {
            f"climate.contract_zone_{index}": attrs
            for index, attrs in enumerate(profiles, start=1)
        }
        self.assertEqual(len(entities), 3)
        ranges = set()
        for entity, attrs in entities.items():
            ranges.add(
                (attrs["min_temp"], attrs["max_temp"], tuple(attrs["fan_modes"]))
            )
            self.assertEqual(attrs["target_temp_step"], 0.5)
            self.states.set(
                entity, "heat", {**attrs, "temperature": 21, "fan_mode": "auto"}
            )
            mapping = Mapping(
                entity,
                "climate",
                entity,
                True,
                {
                    "min_temperature": attrs["min_temp"],
                    "max_temperature": attrs["max_temp"],
                    "temperature_step": attrs["target_temp_step"],
                    "hvac_modes": attrs["hvac_modes"],
                    "fan_modes": attrs["fan_modes"],
                },
            )
            await self.port.write(mapping, "climate_temperature", 21.5)
            self.assertEqual(
                (await self.port.read(mapping, "climate_temperature")).value, 21.5
            )
            with self.assertRaisesRegex(RejectedError, "device step"):
                await self.port.write(mapping, "climate_temperature", 21.25)
            with self.assertRaisesRegex(RejectedError, "unsupported"):
                await self.port.write(mapping, "climate_fan", "6")
        self.assertEqual(
            ranges,
            {
                (17, 28, ("auto", "1", "2", "3")),
                (10, 31, ("auto", "1", "2", "3", "4", "5")),
            },
        )
        candidates = self.port.discover()
        self.assertEqual(len(candidates), 3)
        self.assertEqual({c["temperature_step"] for c in candidates}, {0.5})

    async def test_local_meter_units_and_all_phase_reports_are_required(self):
        site = await self.port.site()
        self.assertEqual(site["headroom_kw"], 3.5)
        self.assertEqual(site["phase_headroom_amps"], [19])
        self.states.set("sensor.l1", 5, {"unit_of_measurement": "kW"})
        self.assertFalse((await self.port.site())["safe"])

    async def test_fahrenheit_temperature_is_normalized_and_written_in_native_units(
        self,
    ):
        self.states.set(
            "climate.us",
            "heat",
            {
                "temperature_unit": "°F",
                "temperature": 68,
                "current_temperature": 70,
                "min_temp": 50,
                "max_temp": 86,
                "target_temp_step": 0.5,
            },
        )
        mapping = Mapping("zone", "climate", "climate.us", True)
        self.assertEqual(
            (await self.port.read(mapping, "climate_temperature")).value, 20
        )
        await self.port.write(mapping, "climate_temperature", 21.11111111111111)
        self.assertAlmostEqual(self.calls[-1][2]["temperature"], 70)
        self.states.set("sensor.outdoor", 41, {"unit_of_measurement": "°F"})
        self.assertEqual(self.port.temperature("sensor.outdoor").value, 5)
        capabilities = adapter.climate_capabilities(
            self.port.hass, self.states.get("climate.us")
        )
        self.assertEqual(capabilities["min_temp"], 10)
        self.assertAlmostEqual(capabilities["target_temp_step"], 5 / 18)

    async def test_restored_meter_state_cannot_be_used_as_live_measurement(self):
        self.states.set(
            "sensor.import", 1000, {"unit_of_measurement": "W", "restored": True}
        )
        self.assertFalse((await self.port.site())["safe"])

    async def test_telemetry_unknown_is_not_zero(self):
        self.states.set("sensor.ev_power", "unavailable", {"unit_of_measurement": "W"})
        sample = await self.port.read(ev(), "power_kw")
        self.assertFalse(sample.available)
        self.assertIsNone(sample.value)


if __name__ == "__main__":
    unittest.main()
