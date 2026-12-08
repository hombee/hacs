"""Home Assistant service adapter with observed state and local meter limits."""

from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime
from typing import Any

from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError

from .engine import Mapping, RejectedError, Sample, number


def climate_unit(hass, state):
    units = getattr(getattr(hass, "config", None), "units", None)
    return state.attributes.get(
        "temperature_unit", getattr(units, "temperature_unit", "°C")
    )


def climate_capabilities(hass, state):
    attrs = dict(state.attributes)
    unit = climate_unit(hass, state)
    if unit not in {"°C", "°F"}:
        raise RejectedError("Unsupported climate temperature unit")
    if unit == "°F":
        for key in ("min_temp", "max_temp"):
            if key in attrs:
                attrs[key] = (attrs[key] - 32) * 5 / 9
        attrs["target_temp_step"] = attrs.get("target_temp_step", 1) * 5 / 9
    return attrs


class HaPort:
    def __init__(self, hass, store, meter: dict):
        self.hass, self.store, self.meter = hass, store, meter
        self.context = Context()
        self.guard = None
        self.active_mapping = None
        self.active_value = None
        self.connection_reader = None

    def now(self):
        return datetime.now(UTC).timestamp()

    async def persist(self, state):
        await self.store.async_save(state)

    def sample(self, entity_id, attribute=None):
        state = self.hass.states.get(entity_id)
        if state is None:
            return Sample(None, 0, False)
        updated = getattr(state, "last_reported", state.last_updated).timestamp()
        value = state.attributes.get(attribute) if attribute else state.state
        available = (
            state.state not in {"unknown", "unavailable"}
            and not state.attributes.get("assumed_state", False)
            and not state.attributes.get("restored", False)
        )
        return Sample(value, updated, available and value is not None)

    def numeric(self, entity_id, attribute=None):
        sample = self.sample(entity_id, attribute)
        try:
            value = float(sample.value)
            return Sample(
                value if math.isfinite(value) else None,
                sample.updated_at,
                sample.available and math.isfinite(value),
            )
        except TypeError, ValueError:
            return Sample(None, sample.updated_at, False)

    def power(self, entity_id):
        sample = self.numeric(entity_id)
        state = self.hass.states.get(entity_id)
        unit = state.attributes.get("unit_of_measurement") if state else None
        if unit not in {"W", "kW"}:
            return Sample(None, sample.updated_at, False)
        return Sample(
            sample.value / (1000 if unit == "W" else 1) if sample.available else None,
            sample.updated_at,
            sample.available,
        )

    def temperature(self, entity_id, attribute=None):
        sample = self.numeric(entity_id, attribute)
        state = self.hass.states.get(entity_id)
        if state is None:
            return Sample(None, 0, False)
        unit = (
            climate_unit(self.hass, state)
            if attribute
            else state.attributes.get("unit_of_measurement")
        )
        if unit not in {"°C", "°F"}:
            return Sample(None, sample.updated_at, False)
        value = (
            (sample.value - 32) * 5 / 9
            if sample.available and unit == "°F"
            else sample.value
        )
        return Sample(value, sample.updated_at, sample.available)

    def energy(self, entity_id):
        sample = self.numeric(entity_id)
        state = self.hass.states.get(entity_id)
        unit = state.attributes.get("unit_of_measurement") if state else None
        if unit not in {"Wh", "kWh", "MWh"}:
            return Sample(None, sample.updated_at, False)
        multiplier = {"Wh": 0.001, "kWh": 1, "MWh": 1000}[unit]
        return Sample(
            (
                sample.value * multiplier
                if sample.available and sample.value >= 0
                else None
            ),
            sample.updated_at,
            sample.available and sample.value >= 0,
        )

    async def read(self, mapping: Mapping, kind: str):
        settings = mapping.settings
        if kind in {
            "charging_energy_kwh",
            "vehicle_energy_kwh",
            "soc_percent",
            "ev_current",
            "ev_measured_current",
        }:
            return self._read_vehicle(mapping, kind)
        if kind == "air_ready":
            return self._read_air_ready(settings)
        if kind == "protection":
            entities = settings.get("protection_entities", [])
            samples = [self.sample(entity) for entity in entities]
            state = self.hass.states.get(mapping.entity_id)
            protected = any(s.value == "on" for s in samples) or bool(
                state
                and any(
                    state.attributes.get(key)
                    for key in ("defrosting", "frost_protection", "safety_lockout")
                )
            )
            available = all(
                s.available
                and s.value in {"on", "off"}
                and 0 <= self.now() - s.updated_at <= 90
                for s in samples
            )
            return Sample(protected, self.now(), available)
        if kind == "power_kw":
            return self.power(settings.get("power_entity", ""))
        return self._read_native_state(mapping, kind)

    def _read_native_state(self, mapping, kind):
        if kind == "climate_temperature":
            return self.temperature(mapping.entity_id, "temperature")
        if kind == "climate_mode":
            return self.sample(mapping.entity_id)
        if kind == "climate_fan":
            return self.sample(mapping.entity_id, "fan_mode")
        if kind == "modbus_register":
            return self.numeric(mapping.entity_id)
        if kind == "modbus_coil":
            sample = self.sample(mapping.entity_id)
            return Sample(
                sample.value == "on",
                sample.updated_at,
                sample.available and sample.value in {"on", "off"},
            )
        raise RejectedError("Unknown readback capability")

    def _read_vehicle(self, mapping, kind):
        settings = mapping.settings
        if kind in {"charging_energy_kwh", "vehicle_energy_kwh"}:
            return self.energy(
                settings.get(
                    (
                        "energy_entity"
                        if kind == "charging_energy_kwh"
                        else "vehicle_energy_entity"
                    ),
                    "",
                )
            )
        if kind == "soc_percent":
            entity = settings.get("soc_entity", "")
            sample = self.numeric(entity)
            state = self.hass.states.get(entity)
            valid = (
                sample.available
                and state is not None
                and state.attributes.get("unit_of_measurement") == "%"
                and 0 <= sample.value <= 100
            )
            return Sample(sample.value, sample.updated_at, valid)
        if kind == "ev_measured_current":
            power = self.power(settings["power_entity"])
            return Sample(
                (
                    max(0, power.value)
                    * 1000
                    / (settings.get("volts", 230) * len(settings.get("phases", [0])))
                    if power.available
                    else None
                ),
                power.updated_at,
                power.available,
            )
        enabled = self.sample(mapping.entity_id)
        if enabled.available and enabled.value == "off":
            return Sample(0, enabled.updated_at)
        current = self.numeric(settings["current_entity"])
        return Sample(
            current.value,
            min(enabled.updated_at, current.updated_at),
            enabled.available and enabled.value in {"on", "off"} and current.available,
        )

    def _read_air_ready(self, settings):
        samples = [
            self.numeric(settings.get("program_entity", "")),
            self.numeric(settings.get("unit_status_entity", "")),
            self.sample(settings.get("season_entity", "")),
            self.sample(settings.get("fans_running_entity", "")),
            self.sample(settings.get("air_quality_entity", "")),
            self.temperature(settings.get("room_temperature_entity", "")),
        ]
        available = all(
            sample.available and 0 <= self.now() - sample.updated_at <= 90
            for sample in samples
        )
        ready = (
            available
            and samples[0].value == 6
            and samples[1].value == 15
            and samples[2].value in {"on", "off"}
            and samples[3].value == "on"
            and samples[4].value == "on"
        )
        return Sample(ready, min(sample.updated_at for sample in samples), available)

    async def connection(self, mapping):
        return self.connection_reader(mapping) if self.connection_reader else None

    async def site(self):
        """Only fresh locally measured net import and all wired phases count."""
        imported = self.power(self.meter.get("import_entity", ""))
        exported = (
            self.power(self.meter.get("export_entity", ""))
            if self.meter.get("export_entity")
            else Sample(0, imported.updated_at, imported.available)
        )
        phase_entities = self.meter.get("phase_current_entities", [])
        phase_limits = self.meter.get("phase_limit_amps", [])
        if len(phase_entities) not in (1, 3) or len(phase_limits) != len(
            phase_entities
        ):
            return {"safe": False}
        phases = [self.numeric(entity) for entity in phase_entities]
        timestamps = [imported.updated_at, exported.updated_at] + [
            sample.updated_at for sample in phases
        ]
        safe = all(sample.available for sample in [imported, exported, *phases])
        for entity in phase_entities:
            state = self.hass.states.get(entity)
            safe = (
                safe
                and state is not None
                and state.attributes.get("unit_of_measurement") == "A"
            )
        reserve = number(self.meter.get("reserve_kw", 0.5))
        limit = number(self.meter.get("import_limit_kw", 0))
        if (
            limit <= 0
            or reserve < 0
            or any(number(limit) <= 0 for limit in phase_limits)
        ):
            safe = False
        return {
            "safe": safe,
            "updated_at": min(timestamps),
            "headroom_kw": max(0, limit - reserve - max(0, imported.value or 0)),
            "phase_headroom_amps": [
                max(0, number(limit) - abs(sample.value or 0) - 1)
                for limit, sample in zip(phase_limits, phases, strict=False)
            ],
            "overloaded": (imported.available and imported.value > limit)
            or any(
                sample.available and abs(sample.value) > phase_limit
                for sample, phase_limit in zip(phases, phase_limits, strict=False)
            ),
            "import_kw": max(0, imported.value) if imported.available else None,
            "export_kw": max(0, exported.value) if exported.available else None,
        }

    async def call(self, domain, service, data):
        if self.guard and self.active_mapping:
            self.guard(self.active_mapping)
        try:
            await self.hass.services.async_call(
                domain, service, data, blocking=True, context=self.context
            )
        except HomeAssistantError as error:
            raise RejectedError("Home Assistant rejected the device service") from error

    async def write(self, mapping: Mapping, kind: str, value: Any):
        settings = mapping.settings
        self.active_mapping = mapping
        self.active_value = value
        started = self.now()
        if kind == "ev_current":
            await self._write_vehicle(mapping, value)
        elif kind.startswith("climate_"):
            await self._write_climate(mapping, kind, value)
        elif kind in {"modbus_register", "modbus_coil"}:
            await self._write_air(mapping, kind, value)
        else:
            raise RejectedError("Unsupported service capability")
        # HA's blocking service result is transport acknowledgement. Verify
        # new reported state and actual EV power before releasing capacity.
        deadline = asyncio.get_running_loop().time() + 8
        while True:
            observed = await self.read(mapping, kind)
            same = (
                math.isclose(observed.value, value, abs_tol=0.01)
                if type(observed.value) in (int, float) and type(value) in (int, float)
                else observed.value == value
            )
            verified = observed.available and observed.updated_at >= started and same
            if kind == "ev_current":
                control = (
                    self.sample(mapping.entity_id)
                    if value == 0
                    else self.numeric(settings["current_entity"])
                )
                verified = (
                    observed.available
                    and control.updated_at >= started
                    and observed.value == value
                )
                power = self.power(settings["power_entity"])
                maximum_kw = (
                    value
                    * settings.get("volts", 230)
                    * len(settings.get("phases", [0]))
                    / 1000
                    + 0.15
                )
                verified = (
                    verified
                    and power.available
                    and power.updated_at >= started
                    and power.value <= maximum_kw
                )
            if verified:
                return
            if asyncio.get_running_loop().time() >= deadline:
                raise RejectedError(
                    "Service returned but actual device readback is unverified"
                )
            await asyncio.sleep(0.25)

    async def _write_vehicle(self, mapping, value):
        settings = mapping.settings
        if value == 0:
            await self.call("switch", "turn_off", {"entity_id": mapping.entity_id})
        else:
            current_state = self.hass.states.get(settings["current_entity"])
            if (
                current_state is None
                or current_state.state in {"unknown", "unavailable"}
                or current_state.attributes.get("assumed_state")
            ):
                raise RejectedError(
                    "Charger current control is unavailable or optimistic"
                )
            if current_state.attributes.get("unit_of_measurement") != "A":
                raise RejectedError("Charger current control must use amperes")
            minimum = current_state.attributes.get("min", settings.get("min_amps", 6))
            maximum = current_state.attributes.get("max", settings.get("max_amps", 16))
            step = current_state.attributes.get("step", 1)
            if (
                not minimum <= value <= maximum
                or step <= 0
                or abs((value - minimum) / step - round((value - minimum) / step))
                > 1e-6
            ):
                raise RejectedError("Current does not match charger capabilities")
            if settings.get("adapter") == "victron_evcs":
                # Victron Auto mode is a separate optimizer. Local current
                # ownership is valid only with the confirmed manual mode.
                await self.call(
                    "select",
                    "select_option",
                    {
                        "entity_id": settings["mode_entity"],
                        "option": settings.get("manual_option", "Manual"),
                    },
                )
                mode = self.sample(settings["mode_entity"])
                if not mode.available or mode.value != settings.get(
                    "manual_option", "Manual"
                ):
                    raise RejectedError("Victron manual mode not confirmed")
            await self.call(
                "number",
                "set_value",
                {"entity_id": settings["current_entity"], "value": value},
            )
            await self.call("switch", "turn_on", {"entity_id": mapping.entity_id})

    async def _write_climate(self, mapping, kind, value):
        state = self.hass.states.get(mapping.entity_id)
        # Reconcile native capabilities at runtime; installation settings
        # can narrow them but cannot invent a service or widen a bound.
        if state is None or state.state in {"unknown", "unavailable"}:
            raise RejectedError("Climate is unavailable")
        if kind == "climate_temperature":
            native = (
                value * 9 / 5 + 32 if climate_unit(self.hass, state) == "°F" else value
            )
            if (
                not state.attributes.get("min_temp", 5)
                <= native
                <= state.attributes.get("max_temp", 35)
            ):
                raise RejectedError("Temperature outside device bounds")
            step = state.attributes.get("target_temp_step", 0.5)
            if abs(native / step - round(native / step)) > 1e-6:
                raise RejectedError("Temperature does not match device step")
            await self.call(
                "climate",
                "set_temperature",
                {"entity_id": mapping.entity_id, "temperature": native},
            )
        elif kind == "climate_mode":
            if value not in state.attributes.get("hvac_modes", []):
                raise RejectedError("HVAC mode is unsupported")
            await self.call(
                "climate",
                "set_hvac_mode",
                {"entity_id": mapping.entity_id, "hvac_mode": value},
            )
        elif kind == "climate_fan":
            if value not in state.attributes.get("fan_modes", []):
                raise RejectedError("Fan mode is unsupported")
            await self.call(
                "climate",
                "set_fan_mode",
                {"entity_id": mapping.entity_id, "fan_mode": value},
            )
        else:
            raise RejectedError("Unknown climate capability")

    async def _write_air(self, mapping, kind, value):
        settings = mapping.settings
        # Engine validates the fixed runtime allowlist, independently of
        # the configured hub/slave and the backend's proposed action.
        if kind == "modbus_register":
            if settings["address"] == 20:
                ready = await self.read(mapping, "air_ready")
                if not ready.available or ready.value is not True:
                    raise RejectedError(
                        "Hombee Air native program or ventilation changed before write"
                    )
            scale = 0.1 if settings["address"] in {20, 21, 22} else 1
            await self.call(
                "modbus",
                "write_register",
                {
                    "hub": settings["hub"],
                    "slave": settings["slave"],
                    "address": settings["address"],
                    "value": round(value / scale),
                },
            )
        else:
            await self.call(
                "modbus",
                "write_coil",
                {
                    "hub": settings["hub"],
                    "slave": settings["slave"],
                    "address": settings["address"],
                    "state": value,
                },
            )

    def discover(self):
        """Candidates are diagnostics only, never automatic control consent."""
        candidates = []
        for state in self.hass.states.async_all():
            domain = state.entity_id.split(".")[0]
            if domain == "climate":
                attrs = climate_capabilities(self.hass, state)
                candidates.append(
                    {
                        "entity_id": state.entity_id,
                        "kind": "climate",
                        "available": state.state not in {"unknown", "unavailable"},
                        "min_temperature": attrs.get("min_temp"),
                        "max_temperature": attrs.get("max_temp"),
                        "temperature_step": attrs.get("target_temp_step", 0.5),
                        "hvac_modes": attrs.get("hvac_modes", []),
                        "fan_modes": attrs.get("fan_modes", []),
                    }
                )
        return candidates
