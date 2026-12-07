"""Deterministic executor harness; no live Home Assistant or device commands."""

import copy
import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / "custom_components" / "hombee" / "autopilot"
PACKAGE = "custom_components.hombee.hombee_autopilot_contract"
if PACKAGE not in sys.modules:
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(RUNTIME)]
    sys.modules[PACKAGE] = package


def load(name):
    qualified = PACKAGE + "." + name
    if qualified in sys.modules:
        return sys.modules[qualified]
    spec = importlib.util.spec_from_file_location(qualified, RUNTIME / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[qualified] = module
    spec.loader.exec_module(module)
    return module


engine = load("engine")
Mapping, Sample, Executor, RejectedError = (
    engine.Mapping,
    engine.Sample,
    engine.Executor,
    engine.RejectedError,
)


def ev(device="ev", **settings):
    return Mapping(
        device,
        "ev",
        "switch." + device,
        True,
        {
            "adapter": "generic",
            "current_entity": "number." + device,
            "power_entity": "sensor." + device + "_power",
            "min_amps": 6,
            "max_amps": 16,
            "phases": [0],
            **settings,
        },
    )


def climate(device="climate", **settings):
    return Mapping(
        device,
        "climate",
        "climate." + device,
        True,
        {
            "min_temperature": 17,
            "max_temperature": 28,
            "temperature_step": 0.5,
            "hvac_modes": ["heat", "cool", "heat_cool", "fan_only"],
            "fan_modes": ["auto", "1", "2", "3"],
            "max_power_kw": 2,
            "power_entity": "sensor." + device + "_power",
            "phases": [0],
            **settings,
        },
    )


def air(**settings):
    return Mapping(
        "air",
        "air_register",
        "sensor.air_setpoint",
        True,
        {
            "address": 20,
            "hub": "air",
            "slave": 1,
            "power_entity": "sensor.air_power",
            "max_power_kw": 2,
            "phases": [0],
            "room_temperature_entity": "sensor.air_room",
            "program_entity": "sensor.air_program",
            "unit_status_entity": "sensor.air_status",
            "season_entity": "binary_sensor.air_winter",
            "fans_running_entity": "binary_sensor.air_fans",
            "air_quality_entity": "binary_sensor.air_co2",
            **settings,
        },
    )


class SimulatedPort:
    def __init__(self):
        self.time = 1000
        self.samples = {}
        self.writes = []
        self.saved = None
        self.commit = True
        self.fail_device = None
        self.site_data = {
            "safe": True,
            "updated_at": 1000,
            "headroom_kw": 12,
            "phase_headroom_amps": [25, 25, 25],
        }
        self.on_persist = None
        self.connection_id = "plug"

    def now(self):
        return self.time

    def set(self, device, kind, value, age=0, available=True):
        self.samples[(device, kind)] = Sample(value, self.time - age, available)

    async def read(self, mapping, kind):
        if kind == "charging_energy_kwh":
            return self.samples.get((mapping.device_id, kind), Sample(0, self.time))
        if kind == "protection":
            return self.samples.get((mapping.device_id, kind), Sample(False, self.time))
        return self.samples.get((mapping.device_id, kind), Sample(None, 0, False))

    async def write(self, mapping, kind, value):
        self.writes.append((mapping.device_id, kind, value))
        if mapping.device_id == self.fail_device:
            raise RejectedError("Simulated device write failed")
        if self.commit:
            self.set(mapping.device_id, kind, value)

    async def persist(self, state):
        self.saved = copy.deepcopy(state)
        if self.on_persist:
            self.on_persist(state)

    async def connection(self, _mapping):
        return self.connection_id

    async def site(self):
        return self.site_data


def action(device="ev", kind="ev_current", value=6, action_id=None):
    return {
        "action_id": action_id or device + "_" + kind,
        "device_id": device,
        "kind": kind,
        "value": value,
        "not_before": 999,
        "expires_at": 1100,
        **(
            {"connection_id": "plug", "stop_charging_energy_kwh": 10}
            if kind == "ev_current"
            else {}
        ),
    }


def plan(*actions, sequence=1):
    return {
        "schema_version": 1,
        "plan_id": "plan_" + str(sequence),
        "sequence": sequence,
        "installation_id": "site",
        "executor_id": "executor",
        "issued_at": 999,
        "expires_at": 1100,
        "lease_id": "lease",
        "lease_expires_at": 1060,
        "actions": list(actions),
    }
