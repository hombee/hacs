"""Exercise backend-produced plans through the production local executor."""

import json
from pathlib import Path

import pytest

from .ha_autopilot_support import engine


class Port:
    def __init__(self, payload):
        self.clock = payload["now"]
        self.values = {
            "charger-device:ev_current": 0,
            "room-device:climate_temperature": 20,
            "charger-device:soc_percent": 20,
            "charger-device:vehicle_energy_kwh": 12,
            "charger-device:charging_energy_kwh": 0,
            "room-device:modbus_register": 20,
            "room-device:air_ready": True,
            "room-device:climate_mode": "heat",
            "room-device:protection": False,
        }
        self.writes = []

    def now(self):
        return self.clock

    async def persist(self, state):
        self.persisted = json.loads(json.dumps(state))

    async def read(self, mapping, kind):
        value = self.values.get(mapping.device_id + ":" + kind, 0)
        return engine.Sample(value, self.clock)

    async def connection(self, mapping):
        return "plug-session-1"

    async def site(self):
        return {
            "safe": True,
            "updated_at": self.clock,
            "headroom_kw": 8,
            "phase_headroom_amps": [25, 25, 25],
        }

    async def write(self, mapping, kind, value):
        self.values[mapping.device_id + ":" + kind] = value
        if kind == "ev_current":
            self.values[mapping.device_id + ":ev_measured_current"] = value
            self.values[mapping.device_id + ":power_kw"] = value * 0.23
        self.writes.append(
            {"device_id": mapping.device_id, "kind": kind, "value": value}
        )


FIXTURES = json.loads(
    (Path(__file__).parent / "fixtures" / "household-executor-plans.json").read_text()
)


@pytest.mark.parametrize("scenario", ["air", "climate"])
async def test_worker_plan_executes_and_hands_back_after_expiry(scenario):
    payload = FIXTURES[scenario]
    port = Port(payload)
    mappings = [
        engine.Mapping(
            "charger-device",
            "ev",
            "switch.charger",
            True,
            {
                "adapter": "generic",
                "current_entity": "number.charger_amps",
                "power_entity": "sensor.charger_power",
                "min_amps": 6,
                "max_amps": 16,
                "phases": [0],
                "volts": 230,
            },
        ),
        engine.Mapping(
            "room-device",
            "climate",
            "climate.room",
            True,
            {
                "min_temperature": 19,
                "max_temperature": 24,
                "temperature_step": 0.5,
                "max_power_kw": 2,
                "power_entity": "sensor.plant_power",
                "phases": [1],
            },
        ),
    ]
    if payload.get("air"):
        mappings[1] = engine.Mapping(
            "room-device",
            "air_register",
            "sensor.air_setpoint",
            True,
            {
                "address": 20,
                "hub": "ventilation",
                "slave": 1,
                "min_temperature": 19,
                "max_temperature": 24,
                "max_power_kw": 2,
                "power_entity": "sensor.plant_power",
                "phases": [1],
                "room_temperature_entity": "sensor.room",
                "program_entity": "sensor.program",
                "unit_status_entity": "sensor.status",
                "season_entity": "binary_sensor.season",
                "fans_running_entity": "binary_sensor.fans",
                "air_quality_entity": "binary_sensor.co2",
            },
        )
    executor = engine.Executor(port, "test-installation", "test-executor", mappings)
    results = await executor.execute(payload["plan"])
    port.clock += 121
    fallback = await executor.fallback()
    assert [result["status"] for result in results] == ["verified", "verified"]
    assert [result["status"] for result in fallback] == ["verified", "verified"]
    assert port.values["charger-device:ev_current"] == 0
    assert (
        port.values[
            (
                "room-device:modbus_register"
                if payload["air"]
                else "room-device:climate_temperature"
            )
        ]
        == 20
    )
    assert port.persisted["sequence"] == 1
    assert port.persisted["owned"] == {}
