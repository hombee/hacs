"""Persistent HA runner's authenticated transport, offline guards and overrides."""

import asyncio
import importlib.util
import json
import sys
import types
import unittest
from unittest.mock import patch

from .ha_autopilot_support import (
    PACKAGE,
    RUNTIME,
    Executor,
    RejectedError,
    SimulatedPort,
    action,
    climate,
    ev,
    plan,
)
from .test_autopilot_ha_adapter import (
    States,
    adapter,
)


def module(name, **attributes):
    value = types.ModuleType(name)
    value.__dict__.update(attributes)
    return value


stubs = {
    PACKAGE + ".adapter": adapter,
    "homeassistant.exceptions": module(
        "homeassistant.exceptions", ConfigEntryNotReady=RuntimeError
    ),
    "homeassistant.helpers.aiohttp_client": module(
        "homeassistant.helpers.aiohttp_client", async_get_clientsession=lambda _: None
    ),
    "homeassistant.helpers.dispatcher": module(
        "homeassistant.helpers.dispatcher", async_dispatcher_send=lambda *_: None
    ),
    "homeassistant.helpers.event": module(
        "homeassistant.helpers.event", async_track_time_interval=lambda *_: lambda: None
    ),
    "homeassistant.helpers.storage": module(
        "homeassistant.helpers.storage", Store=object
    ),
    PACKAGE
    + ".config_flow": module(
        PACKAGE + ".config_flow",
        LEGACY_DOMAIN="hombee_autopilot",
        CONF_LEGACY_ENTRY_ID="legacy_entry_id",
    ),
}
spec = importlib.util.spec_from_file_location(
    PACKAGE + ".runtime", RUNTIME / "__init__.py"
)
spec.submodule_search_locations = None
runtime = importlib.util.module_from_spec(spec)
runtime.__package__ = PACKAGE
with patch.dict(sys.modules, stubs):
    spec.loader.exec_module(runtime)


class Content:
    def __init__(self, value):
        self.value = value

    async def read(self, limit):
        value, self.value = self.value[:limit], self.value[limit:]
        return value


class Response:
    def __init__(self, value=b'{"plan":null}', status=200):
        self.status = status
        self.content = Content(value)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None


class Session:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def request(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.response


class RunnerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.port = SimulatedPort()
        self.port.set("ev", "ev_current", 0)
        self.port.set("ev", "power_kw", 0)
        self.engine = Executor(self.port, "site", "executor", [ev()])
        self.port.context = types.SimpleNamespace(id="ours")
        hass = types.SimpleNamespace(config=types.SimpleNamespace(time_zone="UTC"))
        entry = types.SimpleNamespace(entry_id="entry")
        self.config = {
            "installation_id": "site",
            "executor_id": "executor",
            "endpoint": "https://api.hombee.app",
            "token": "scoped-secret",
            "meter": {},
        }
        self.runner = runtime.Runner(hass, entry, self.config, self.engine, self.port)
        self.runner.collect_evidence = lambda: None

        async def telemetry():
            return None

        self.runner.telemetry = telemetry

    async def test_transport_uses_scoped_bearer_and_never_follows_redirects(self):
        session = Session(Response())
        self.runner.session = session
        self.assertEqual(await self.runner.request("GET", "/plan"), {"plan": None})
        args, options = session.calls[0]
        self.assertEqual(
            args,
            (
                "GET",
                "https://api.hombee.app/api/energy/household-executor/home-assistant/site/plan",
            ),
        )
        self.assertEqual(options["headers"], {"Authorization": "Bearer scoped-secret"})
        self.assertFalse(options["allow_redirects"])
        self.assertNotIn("scoped-secret", json.dumps(self.runner.health))

    async def test_redirects_unauthorized_and_oversized_plan_fail_closed(self):
        for response in (
            Response(status=302),
            Response(status=401),
            Response(b"x" * 262145),
        ):
            self.runner.session = Session(response)
            with self.assertRaises(RejectedError):
                await self.runner.request("GET", "/plan")
        self.assertFalse(self.port.writes)

    async def test_only_https_origins_can_receive_credentials(self):
        for endpoint in (
            "http://api.hombee.app",
            "https://user:secret@api.hombee.app",
            "https://api.hombee.app/other",
            "https://api.hombee.app?token=oops",
        ):
            with self.assertRaises(RejectedError):
                runtime.Runner(
                    self.runner.hass,
                    self.runner.entry,
                    {**self.config, "endpoint": endpoint},
                    self.engine,
                    self.port,
                )

    async def test_local_shedding_continues_while_cloud_request_is_stalled(self):
        await self.engine.execute(plan(action()))
        waiting, release = asyncio.Event(), asyncio.Event()

        async def request(method, suffix, payload=None):
            waiting.set()
            await release.wait()
            return {"plan": None}

        self.runner.request = request
        task = asyncio.create_task(self.runner.tick())
        await waiting.wait()
        self.port.site_data["safe"] = False
        await self.runner.tick()
        self.assertEqual(self.port.writes[-1], ("ev", "ev_current", 0))
        self.assertFalse(self.runner.lock.locked())
        release.set()
        await task

    async def test_offline_expiry_stops_charger_without_app_or_cloud(self):
        await self.engine.execute(plan(action()))
        self.port.time = 1061
        self.port.set("ev", "ev_current", 6)
        self.port.set("ev", "power_kw", 1.38)
        self.port.site_data["updated_at"] = 1061
        self.runner.next_fetch = 2000
        await self.runner.tick()
        self.assertEqual(self.port.writes[-1], ("ev", "ev_current", 0))
        self.assertFalse(self.engine.state["owned"])

    async def test_canonical_plan_envelope_executes_and_null_releases_ownership(self):
        responses = [{"plan": plan(action())}, None, {"plan": None}]
        calls = []

        async def request(method, suffix, payload=None):
            calls.append((method, suffix, payload))
            return responses.pop(0)

        self.runner.request = request
        await self.runner.tick()
        self.assertEqual(self.runner.health["state"], "active")
        self.assertEqual(self.port.writes, [("ev", "ev_current", 6)])
        self.assertEqual(calls[1][1], "/ack")
        self.port.time = 1015
        await self.runner.tick()
        self.assertEqual(self.runner.health["state"], "idle")
        self.assertEqual(self.port.writes[-1], ("ev", "ev_current", 0))

    async def test_unwrapped_plan_is_rejected_as_schema_drift(self):
        async def request(*_args):
            return plan(action())

        self.runner.request = request
        await self.runner.tick()
        self.assertEqual(self.runner.health["state"], "disconnected")
        self.assertFalse(self.port.writes)

    async def test_authenticated_metadata_maps_local_device_to_household_zone_asset(
        self,
    ):
        states = States()
        states.set(
            "climate.climate", "heat", {"current_temperature": 20, "temperature": 21}
        )
        states.set("sensor.heat", 50, {"unit_of_measurement": "kWh"})
        states.set("sensor.outdoor", 41, {"unit_of_measurement": "°F"})
        hass = types.SimpleNamespace(
            states=states, config=types.SimpleNamespace(time_zone="UTC")
        )
        port = adapter.HaPort(hass, None, {})
        port.now = lambda: 1000
        engine = Executor(
            port,
            "site",
            "executor",
            [climate(delivered_heat_energy_entity="sensor.heat")],
        )
        engine.state["evidence_config"] = {
            "device_assets": {"climate": "zone_asset"},
            "zone_ids": ["zone_asset"],
            "vehicle_ids": [],
            "has_pv": False,
            "has_storage": False,
            "time_zone": "Europe/Warsaw",
            "currency": None,
            "complete_scope": True,
        }
        config = {
            **self.config,
            "meter": {
                "currency": "PLN",
                "outdoor_temperature_entity": "sensor.outdoor",
            },
        }
        runner = runtime.Runner(hass, self.runner.entry, config, engine, port)
        runner.collect_evidence()
        snapshot = runner.evidence.state["last"]
        self.assertEqual(snapshot["rooms"], {"zone_asset": 20})
        self.assertEqual(snapshot["zones"]["zone_asset"]["heat_kwh"], 50)
        self.assertEqual(snapshot["outdoor_c"], 5)
        self.assertEqual(snapshot["currency"], "PLN")
        self.assertFalse(snapshot["has_ev"])

    async def test_grid_only_forecast_reads_real_tariff_and_measured_load_without_json(
        self,
    ):
        states = States()
        states.set("sensor.import", 1000, {"unit_of_measurement": "W"})
        states.set("sensor.phase", 5, {"unit_of_measurement": "A"})
        states.set("sensor.climate_power", 300, {"unit_of_measurement": "W"})
        states.set(
            "sensor.tariff",
            0.45,
            {
                "currency": "PLN",
                "unit_of_measurement": "PLN/kWh",
                "raw_today": [
                    {
                        "start": "1970-01-01T00:15:00Z",
                        "end": "1970-01-01T01:15:00Z",
                        "value": 0.45,
                    }
                ],
            },
        )
        states.set(
            "weather.home", "sunny", {"temperature": 5, "temperature_unit": "°C"}
        )
        meter = {
            "import_entity": "sensor.import",
            "phase_current_entities": ["sensor.phase"],
            "phase_limit_amps": [25],
            "import_limit_kw": 5,
            "currency": "PLN",
            "buy_price_entity": "sensor.tariff",
            "fixed_export_price": 0,
        }
        hass = types.SimpleNamespace(states=states)
        port = adapter.HaPort(hass, None, meter)
        port.now = lambda: 1000
        engine = Executor(port, "site", "executor", [climate()])
        engine.state["evidence_config"] = {"has_pv": False, "currency": None}
        runner = runtime.Runner(
            hass, self.runner.entry, {**self.config, "meter": meter}, engine, port
        )
        rows = await runner.forecast_rows()
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["buyPrice"], 0.45)
        self.assertAlmostEqual(rows[0]["baseLoadKw"], 0.7)
        self.assertEqual(rows[0]["pvKw"], 0)
        self.assertEqual(rows[0]["outdoorTemperatureC"], 5)
        self.assertEqual(len(runner.health["forecast_assumptions"]), 2)

    async def test_fixed_grid_only_forecast_needs_no_tariff_sensor(self):
        states = States()
        states.set("sensor.import", 1000, {"unit_of_measurement": "W"})
        states.set("sensor.phase", 5, {"unit_of_measurement": "A"})
        states.set("sensor.climate_power", 300, {"unit_of_measurement": "W"})
        states.set(
            "weather.home", "sunny", {"temperature": 5, "temperature_unit": "°C"}
        )
        meter = {
            "import_entity": "sensor.import",
            "phase_current_entities": ["sensor.phase"],
            "phase_limit_amps": [25],
            "import_limit_kw": 5,
            "currency": "PLN",
            "tariff_source": "fixed",
            "fixed_import_price": 0.83,
            "fixed_export_price": 0,
        }
        hass = types.SimpleNamespace(states=states)
        port = adapter.HaPort(hass, None, meter)
        port.now = lambda: 1000
        engine = Executor(port, "site", "executor", [climate()])
        engine.state["evidence_config"] = {
            "has_pv": False,
            "has_storage": False,
            "currency": None,
        }
        runner = runtime.Runner(
            hass, self.runner.entry, {**self.config, "meter": meter}, engine, port
        )
        rows = await runner.forecast_rows()
        self.assertEqual(len(rows), 96)
        self.assertEqual({row["buyPrice"] for row in rows}, {0.83})
        self.assertEqual({row["sellPrice"] for row in rows}, {0})
        self.assertAlmostEqual(rows[0]["baseLoadKw"], 0.7)
        self.assertEqual(rows[0]["outdoorTemperatureC"], 5)
        self.assertNotIn("forecast_entity", meter)
        engine.state["evidence_config"]["has_storage"] = True
        self.assertEqual(await runner.forecast_rows(), [])
        self.assertIn("counting battery flow twice", runner.health["forecast_error"])
        states.set("sensor.base", 700, {"unit_of_measurement": "W"})
        meter["base_load_entity"] = "sensor.base"
        self.assertEqual(len(await runner.forecast_rows()), 96)

    async def test_new_plug_and_unknown_connection_invalidate_vehicle_generation(self):
        states = States()
        states.set("binary_sensor.plug", "on")
        port = adapter.HaPort(types.SimpleNamespace(states=states), None, {})
        port.now = lambda: 1000
        mapping = ev(connected_entity="binary_sensor.plug")
        runner = runtime.Runner(
            self.runner.hass, self.runner.entry, self.config, self.engine, port
        )
        first = runner.connection(mapping)
        self.assertEqual(first, runner.connection(mapping))
        states.set("binary_sensor.plug", "off")
        self.assertIsNone(runner.connection(mapping))
        states.set("binary_sensor.plug", "on")
        second = runner.connection(mapping)
        self.assertNotEqual(first, second)
        states.set("binary_sensor.plug", "on", timestamp=800)
        self.assertIsNone(runner.connection(mapping))
        states.set("binary_sensor.plug", "on")
        self.assertNotEqual(second, runner.connection(mapping))

    async def test_user_override_is_detected_before_next_cloud_poll(self):
        await self.engine.execute(plan(action()))
        event = types.SimpleNamespace(
            data={
                "entity_id": "number.ev",
                "new_state": types.SimpleNamespace(
                    state="6", context=types.SimpleNamespace(id="other", user_id="user")
                ),
            }
        )
        await self.runner.state_changed(event)
        self.assertGreater(self.engine.state["manual"]["ev"], self.port.now())
        with self.assertRaisesRegex(RejectedError, "manual override"):
            self.runner.guard(ev())

    async def test_external_service_call_during_pending_write_revokes_ownership(self):
        await self.engine.execute(plan(action()))
        event = types.SimpleNamespace(
            context=types.SimpleNamespace(id="automation"),
            data={
                "domain": "number",
                "service": "set_value",
                "service_data": {"entity_id": "number.ev", "value": 6},
            },
        )
        await self.runner.service_called(event)
        self.assertIn("ev", self.engine.state["manual"])
        self.assertNotIn("ev:ev_current", self.engine.state["owned"])

    async def test_unloaded_runner_cannot_execute_inflight_fetched_plan(self):
        waiting, release = asyncio.Event(), asyncio.Event()

        async def request(*_args):
            waiting.set()
            await release.wait()
            return {"plan": plan(action())}

        self.runner.request = request
        task = asyncio.create_task(self.runner.tick())
        await waiting.wait()
        self.runner.active = False
        release.set()
        await task
        self.assertFalse(self.port.writes)


if __name__ == "__main__":
    unittest.main()
