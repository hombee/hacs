"""Exercise the Hombee HACS Autopilot package inside Home Assistant."""

import json
import logging
from importlib.metadata import version
from pathlib import Path

from aiohttp import ClientConnectionError
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import callback
from homeassistant.helpers import entity_registry

from custom_components.hombee.autopilot import RUNTIME_KEY, Runner
from custom_components.hombee.const import DOMAIN

ENTITY = "climate.fixture_hvac"
LOG = logging.getLogger(__name__)


def _register_fixture_devices(hass):
    hass.states.async_set("sensor.fixture_import", "500", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.fixture_phase", "2", {"unit_of_measurement": "A"})
    hass.states.async_set(
        "sensor.fixture_hvac_power", "350", {"unit_of_measurement": "W"}
    )
    climate = {
        "temperature": 68,
        "current_temperature": 67,
        "min_temp": 50,
        "max_temp": 86,
        "target_temp_step": 1,
        "temperature_unit": "°F",
        "hvac_modes": ["off", "heat"],
        "fan_modes": ["auto"],
    }
    hass.states.async_set(ENTITY, "heat", climate)
    writes = []
    clock = {}

    async def set_temperature(call):
        assert call.data["entity_id"] == ENTITY
        temperature = call.data["temperature"]
        writes.append(temperature)
        hass.states.async_set(
            ENTITY,
            "heat",
            {**climate, "temperature": temperature},
            context=call.context,
            timestamp=clock.get("reported_at"),
        )

    # The receiver models the device only. HA's actual service dispatch,
    # context, entity state, and read-back stay in the test.
    hass.services.async_register("climate", "set_temperature", set_temperature)

    return writes, clock


async def assert_adapter_contract(hass):
    writes, clock = _register_fixture_devices(hass)
    calls = []
    envelope = {"plan": None}
    offline = False

    async def fixed_transport(self, method, endpoint, payload=None):
        calls.append((method, endpoint))
        if (method, endpoint) == ("GET", "/plan"):
            if offline:
                raise ClientConnectionError("Synthetic offline connection")
            return envelope
        if method == "POST" and endpoint in (
            "/ack",
            "/telemetry",
            "/report",
            "/thermal",
        ):
            return {}
        raise AssertionError((method, endpoint))

    Runner.request = fixed_transport
    entry = await _async_add_autopilot(hass)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED, entry.state
    runner = hass.data[RUNTIME_KEY][entry.entry_id]
    registry = entity_registry.async_get(hass)
    sensor_id = registry.async_get_entity_id(
        "sensor", DOMAIN, entry.entry_id + "_status"
    )
    assert sensor_id
    assert hass.states.get(sensor_id).state == "idle"
    assert runner.port.power("sensor.fixture_import").value == 0.5

    now = runner.port.now()
    target_c = (70 - 32) * 5 / 9
    plan = {
        "schema_version": 1,
        "sequence": 1,
        "plan_id": "fixture_plan",
        "installation_id": "fixture_site",
        "executor_id": "fixture_executor",
        "issued_at": now - 1,
        "expires_at": now + 120,
        "lease_id": "fixture_lease",
        "lease_expires_at": now + 20,
        "actions": [
            {
                "action_id": "fixture_heat",
                "device_id": "fixture_hvac",
                "kind": "climate_temperature",
                "value": target_c,
                "not_before": now - 1,
                "expires_at": now + 120,
            }
        ],
    }
    envelope["plan"] = plan
    runner.next_fetch = 0
    await runner.tick()
    await hass.async_block_till_done()
    assert runner.health["results"][0]["status"] == "verified", runner.health
    assert writes == [70.0], writes
    assert hass.states.get(sensor_id).attributes["sequence"] == 1
    await _assert_persisted_journal(hass, entry)
    assert ("POST", "/ack") in calls

    # Deterministically expire the owned lease while the transport is offline.
    offline = True
    clock["reported_at"] = now + 21
    runner.port.now = lambda: now + 21
    runner.next_fetch = 0
    await runner.tick()
    assert writes == [70.0, 68.0], writes
    assert not runner.engine.state["owned"]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    reloaded = hass.data[RUNTIME_KEY][entry.entry_id]
    assert reloaded.engine.state["sequence"] == 1
    assert reloaded.engine.state["journal"]["fixture_heat"]["status"] == "verified"
    assert not reloaded.engine.state["owned"]
    assert writes == [70.0, 68.0], writes
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.entry_id not in hass.data[RUNTIME_KEY]
    return {
        "homeassistant": version("homeassistant"),
        "meter_kw": 0.5,
        "native_service_values_f": writes,
        "offline_reload_sequence": 1,
        "sensor_registered": True,
        "unloaded": True,
    }


async def _assert_persisted_journal(hass, entry):
    state = await hass.async_add_executor_job(
        Path(hass.config.path(".storage", f"{RUNTIME_KEY}.{entry.entry_id}")).read_text
    )
    stored = json.loads(state)["data"]
    assert stored["sequence"] == 1
    assert stored["journal"]["fixture_heat"]["status"] == "verified"


async def _async_add_autopilot(hass):
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert flow["step_id"] == "user", flow["type"]

    async def enter(next_step, data):
        nonlocal flow
        flow = await hass.config_entries.flow.async_configure(flow["flow_id"], data)
        if next_step:
            assert flow.get("step_id") == next_step and not flow.get("errors"), (
                flow.get("step_id"),
                flow.get("type"),
                flow.get("errors"),
            )
        return flow

    await enter("autopilot", {"next_step_id": "autopilot"})
    await enter(
        "autopilot_meter",
        {
            "endpoint": "https://fixture.invalid",
            "installation_id": "fixture_site",
            "executor_id": "fixture_executor",
            "token": "test-only-token",
        },
    )
    await enter(
        "autopilot_device",
        {
            "import_entity": "sensor.fixture_import",
            "currency": "PLN",
            "tariff_source": "fixed",
            "fixed_import_price": 0.4,
            "fixed_export_price": 0.1,
            "price_unit": "currency_per_kwh",
            "price_slot_minutes": "15",
            "no_pv": True,
            "import_limit_kw": 10,
            "reserve_kw": 0.5,
            "phase_current_entities": ["sensor.fixture_phase"],
            "phase_limits": "25",
        },
    )
    await enter("autopilot_mapping", {"kind": "climate", "entity_id": ENTITY})
    await enter(
        "autopilot_confirm",
        {
            "device_id": "fixture_hvac",
            "power_entity": "sensor.fixture_hvac_power",
            "phases_csv": "0",
            "max_power_kw": 2,
            "min_temperature": 16,
            "max_temperature": 28,
        },
    )
    declined = await enter(None, {"confirm_control": False})
    assert declined["step_id"] == "autopilot_confirm" and declined["errors"]
    completed = await enter(None, {"confirm_control": True})
    assert completed["type"] == "create_entry", completed.get("errors")
    return completed["result"]


async def async_setup(hass, _config):
    async def run():
        result_path = Path(hass.config.path("autopilot-result.json"))
        try:
            result = await assert_adapter_contract(hass)
            await hass.async_add_executor_job(
                result_path.write_text, json.dumps({"status": "passed", **result})
            )
        except AssertionError, KeyError, RuntimeError, ValueError:
            LOG.exception("Hombee Autopilot contract failed")
        finally:
            hass.stop()

    @callback
    def started(_event):
        hass.async_create_background_task(run(), "Hombee Autopilot Docker contract")

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, started)
    return True
