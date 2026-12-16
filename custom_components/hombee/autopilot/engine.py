"""Persistent household plan executor. Planning belongs to the shared optimizer.

Only locally confirmed device mappings can be addressed. A journal is durably
saved before each write; a crash after a write is reconciled from device state.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Protocol

SCHEMA_VERSION = 1
MAX_PLAN_SECONDS = 86400
MAX_LEASE_SECONDS = 120
EV_LIMITS = {
    "stop_soc_percent": "soc_percent",
    "stop_vehicle_energy_kwh": "vehicle_energy_kwh",
    "stop_charging_energy_kwh": "charging_energy_kwh",
}
EV_CONTROL_LIMITS = (*EV_LIMITS, "max_combined_charging_kw", "charging_device_ids")
# Runtime user controls only. Never expose commissioning, alarms, interlocks,
# frost protection, PID settings, BMS power disable or firmware registers.
AIR_REGISTERS = {
    20: (5.0, 35.0, 0.1),
    21: (20.0, 80.0, 0.1),
    22: (400.0, 1500.0, 0.1),
    45: (1.0, 3.0, 1.0),
}
AIR_COILS = {1007: {True}}  # CO2 ventilation regulation may only be enabled.


class RejectedError(ValueError):
    """A plan or local device condition prevents a safe write."""


def number(value: Any) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise RejectedError("Expected a finite number")
    return float(value)


@dataclass(frozen=True)
class Sample:
    value: Any
    updated_at: float
    available: bool = True


@dataclass
class Mapping:
    device_id: str
    kind: str
    entity_id: str
    confirmed: bool = False
    settings: dict = field(default_factory=dict)

    def validate(self) -> None:
        if (
            self.confirmed is not True
            or not isinstance(self.device_id, str)
            or not self.device_id
            or ":" in self.device_id
            or not isinstance(self.entity_id, str)
            or not self.entity_id
        ):
            raise RejectedError("A local confirmed device mapping is required")
        domains = {
            "ev": ("switch",),
            "climate": ("climate",),
            "air_register": ("sensor", "number"),
            "air_coil": ("binary_sensor", "switch"),
        }
        if (
            self.kind not in domains
            or self.entity_id.split(".")[0] not in domains[self.kind]
        ):
            raise RejectedError("Unsupported control entity")
        if self.kind == "ev":
            self._validate_charger()
        if self.kind.startswith("air_"):
            address = self.settings.get("address")
            allowlist = AIR_REGISTERS if self.kind == "air_register" else AIR_COILS
            if (
                address not in allowlist
                or not self.settings.get("hub")
                or not 1 <= int(self.settings.get("slave", 0)) <= 247
            ):
                raise RejectedError("Modbus mapping is outside the runtime allowlist")
            if self.kind == "air_register" and address == 20:
                required = {
                    "room_temperature_entity": "sensor.",
                    "program_entity": "sensor.",
                    "unit_status_entity": "sensor.",
                    "season_entity": "binary_sensor.",
                    "fans_running_entity": "binary_sensor.",
                    "air_quality_entity": "binary_sensor.",
                }
                if any(
                    not str(self.settings.get(key, "")).startswith(domain)
                    for key, domain in required.items()
                ):
                    raise RejectedError(
                        "Air temperature requires observed native program, "
                        "ventilation, season and room sensors"
                    )

    def _validate_charger(self):
        if self.settings.get("adapter") not in {
            "generic",
            "tesla_fleet",
            "victron_evcs",
        }:
            raise RejectedError(
                "Charger requires a writable integration; Wall Connector is read-only"
            )
        if not str(self.settings.get("current_entity", "")).startswith("number."):
            raise RejectedError("A current control entity is required")
        if not str(self.settings.get("power_entity", "")).startswith("sensor."):
            raise RejectedError("An actual charger power sensor is required")
        minimum, maximum = number(self.settings.get("min_amps", 6)), number(
            self.settings.get("max_amps", 16)
        )
        if not 6 <= minimum <= maximum <= 80:
            raise RejectedError("Invalid charger current bounds")
        phases = self.settings.get("phases", [0])
        if (
            not phases
            or len(set(phases)) != len(phases)
            or any(type(p) is not int or p not in (0, 1, 2) for p in phases)
        ):
            raise RejectedError("Charger phases must be explicitly mapped")
        if self.settings.get("adapter") == "victron_evcs" and not str(
            self.settings.get("mode_entity", "")
        ).startswith("select."):
            raise RejectedError("Victron EVCS requires a manual mode selector")


class Port(Protocol):
    async def read(self, mapping: Mapping, kind: str) -> Sample: ...
    async def write(self, mapping: Mapping, kind: str, value: Any) -> None: ...
    async def persist(self, state: dict) -> None: ...
    async def site(self) -> dict: ...
    async def connection(self, mapping: Mapping) -> str | None: ...
    def now(self) -> float: ...


class Executor:
    def __init__(
        self,
        port: Port,
        installation_id: str,
        executor_id: str,
        mappings: list[Mapping],
        state: dict | None = None,
    ):
        self.port = port
        self.local_controller = None
        self.advised = set()
        self.installation_id = installation_id
        self.executor_id = executor_id
        for mapping in mappings:
            mapping.validate()
        self.mappings = {m.device_id: m for m in mappings}
        if len(self.mappings) != len(mappings):
            raise RejectedError("Duplicate device mapping")
        self.state = state or {"sequence": 0, "journal": {}, "manual": {}, "owned": {}}
        self.state.setdefault("reservations", {})
        self.state.setdefault("last_write", {})
        self.state.setdefault("manual_since", {})
        self.state.setdefault("last_manual_reset", {})
        self.last_expires = 0
        self.write_deadline = 0

    def fresh(self, sample: Sample, max_age: int = 90) -> Any:
        if (
            not sample.available
            or not 0 <= self.port.now() - sample.updated_at <= max_age
        ):
            raise RejectedError("Telemetry unavailable or stale")
        return sample.value

    async def save(self):
        await self.port.persist(self.state)

    def validate_plan(self, plan: dict):
        now = self.port.now()
        if (
            plan.get("schema_version") != SCHEMA_VERSION
            or plan.get("installation_id") != self.installation_id
            or plan.get("executor_id") != self.executor_id
        ):
            raise RejectedError("Plan identity or version mismatch")
        sequence = plan.get("sequence")
        if type(sequence) is not int or sequence < max(1, self.state["sequence"]):
            raise RejectedError("Old plan sequence")
        if sequence == self.state["sequence"] and plan.get("plan_id") != self.state.get(
            "plan_id"
        ):
            raise RejectedError("Sequence reused for another plan")
        issued, expires, lease = map(
            number,
            (
                plan.get("issued_at"),
                plan.get("expires_at"),
                plan.get("lease_expires_at"),
            ),
        )
        if (
            not issued <= now < expires <= issued + MAX_PLAN_SECONDS
            or not now < lease <= now + MAX_LEASE_SECONDS
            or not plan.get("lease_id")
        ):
            raise RejectedError("Plan or executor lease expired")
        self._validate_actions(plan, issued, sequence)

    def _validate_actions(self, plan, issued, sequence):
        if not isinstance(plan.get("actions"), list) or len(plan["actions"]) > 128:
            raise RejectedError("Invalid action list")
        if any(not isinstance(a, dict) for a in plan["actions"]):
            raise RejectedError("Invalid action object")
        if not isinstance(plan.get("plan_id"), str) or not plan["plan_id"]:
            raise RejectedError("Plan ID is required")
        if any(
            not isinstance(a.get("device_id"), str)
            or not isinstance(a.get("kind"), str)
            for a in plan["actions"]
        ):
            raise RejectedError("Action device and kind must be strings")
        digest = self.plan_digest(plan)
        if (
            sequence == self.state["sequence"]
            and self.state.get("plan_digest") != digest
        ):
            raise RejectedError("Plan payload changed without a new sequence")
        resets = plan.get("manual_resets", {})
        if not isinstance(resets, dict) or any(
            not isinstance(device, str) for device in resets
        ):
            raise RejectedError("Invalid manual resume directive")
        for timestamp in resets.values():
            if not 0 <= number(timestamp) <= issued:
                raise RejectedError("Invalid manual resume timestamp")
        controls = [(a.get("device_id"), a.get("kind")) for a in plan["actions"]]
        if len(set(controls)) != len(controls):
            raise RejectedError("A plan may address each control only once")
        ids = [a.get("action_id") for a in plan["actions"]]
        if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(
            ids
        ):
            raise RejectedError("Action IDs must be unique")

    @staticmethod
    def plan_digest(plan):
        return hashlib.sha256(
            json.dumps(
                {
                    **{
                        key: plan[key]
                        for key in (
                            "plan_id",
                            "sequence",
                            "installation_id",
                            "executor_id",
                            "issued_at",
                            "expires_at",
                            "actions",
                        )
                    },
                    "manual_resets": plan.get("manual_resets", {}),
                },
                sort_keys=True,
                allow_nan=False,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()

    async def execute(self, plan: dict) -> list[dict]:
        self.validate_plan(plan)
        self.advised.clear()
        requested = {
            action["device_id"] + ":" + action["kind"] for action in plan["actions"]
        }
        removed = set(self.state["owned"]) - requested
        handback = await self.fallback(removed) if removed else []
        if plan["sequence"] > self.state["sequence"]:
            # Keep unresolved writes for restart reconciliation and ownership;
            # terminal action records belong to the current plan only.
            self.state["journal"] = {}
        self.state.update(
            sequence=plan["sequence"],
            plan_id=plan["plan_id"],
            plan_digest=self.plan_digest(plan),
        )
        self.last_expires = min(plan["expires_at"], plan["lease_expires_at"])
        self.state["expires_at"] = self.last_expires
        for device, timestamp in plan.get("manual_resets", {}).items():
            since = self.state["manual_since"].get(device)
            if (
                device in self.mappings
                and (since is None or timestamp > since)
                and timestamp > self.state["last_manual_reset"].get(device, 0)
            ):
                self.state["manual"].pop(device, None)
                self.state["last_manual_reset"][device] = timestamp
                self.state["target_observations"] = {
                    key: value
                    for key, value in self.state.get("target_observations", {}).items()
                    if not key.startswith(device + ":")
                }
        await self.save()
        actions = plan["actions"]
        # Verify charger reductions before any load increases, including HVAC.
        ranked = []
        for action in actions:
            rank = 1
            if action.get("kind") == "ev_current":
                mapping = self.mappings.get(action.get("device_id"))
                if mapping:
                    try:
                        current = number(
                            self.fresh(await self.port.read(mapping, "ev_current"))
                        )
                        rank = 0 if number(action["value"]) < current else 2
                    except RejectedError, KeyError:
                        rank = 0 if action.get("value") == 0 else 2
            ranked.append((rank, action))
        results = []
        reductions_ok = all(result["status"] == "verified" for result in handback)
        for rank, action in sorted(ranked, key=lambda item: item[0]):
            if results:
                # A slow readback on one device cannot defer local shedding
                # until every household action in the batch has completed.
                await self.enforce_local_safety()
            if rank > 0 and not reductions_ok:
                results.append(
                    {
                        "action_id": action["action_id"],
                        "status": "failed",
                        "message": "A load reduction was not verified",
                    }
                )
                continue
            result = await self.action(plan, action)
            if rank == 0 and result["status"] != "verified":
                reductions_ok = False
            results.append(result)
        return results

    async def action(self, plan: dict, action: dict) -> dict:
        action_id = action["action_id"]
        result = {"action_id": action_id, "status": "failed"}
        try:
            mapping = self.mappings.get(action.get("device_id"))
            if mapping is None:
                raise RejectedError("Device has no confirmed local mapping")
            kind, value = action["kind"], action["value"]
            key = mapping.device_id + ":" + kind
            if self.state["manual"].get(mapping.device_id, 0) > self.port.now():
                return dict(result, status="manual", message="Local manual override")
            if (
                not number(action["not_before"])
                <= self.port.now()
                < min(number(action["expires_at"]), self.last_expires)
            ):
                raise RejectedError("Action outside validity window")
            journal = self.state["journal"].get(action_id)
            if journal and journal["action"] != action:
                raise RejectedError("Action ID payload changed")
            observed = self.fresh(await self.port.read(mapping, kind))
            owned = self.state["owned"].get(key)
            if self.local_controller and not owned:
                control = self.local_controller(mapping)
                if control is not None:
                    return await self._advise_air(control, mapping, action)
            if (
                owned
                and not self.equal(observed, owned["value"])
                and not (journal and journal["status"] == "pending")
            ):
                await self.manual_override(mapping.device_id)
                return dict(
                    result,
                    status="manual",
                    observed_value=observed,
                    message="Control changed outside Autopilot",
                )
            if kind == "ev_current":
                await self._check_vehicle_action(mapping, action, observed, owned=owned)
            if journal:
                await self._reconcile(action, observed, owned, journal)
            if self.equal(observed, value):
                if owned and kind == "ev_current":
                    owned["limits"] = {
                        k: action[k] for k in EV_CONTROL_LIMITS if k in action
                    }
                    await self.save()
                return dict(result, status="verified", observed_value=observed)
            actual = await self._write_action(
                mapping, action, observed=observed, owned=owned
            )
            return dict(result, status="verified", observed_value=actual)
        except (RejectedError, ValueError, KeyError, TypeError, RuntimeError) as error:
            return dict(result, message=str(error))

    async def _reconcile(self, action, observed, owned, journal):
        # Never blindly replay an ambiguous write across reconnects.
        if not self.equal(observed, action["value"]):
            raise RejectedError("Previous action not verified; a new plan is required")
        journal["status"] = "verified"
        key = action["device_id"] + ":" + action["kind"]
        self.state["owned"][key] = {
            "value": action["value"],
            "fallback": owned["fallback"] if owned else observed,
            "solar_only": action.get("solar_only") is True,
            "connection_id": action.get("connection_id"),
            "limits": {k: action[k] for k in EV_CONTROL_LIMITS if k in action},
        }
        await self.save()

    async def _advise_air(self, control, mapping, action):
        """Delegate without acquiring an independent setpoint restoration journal."""
        kind, value = action["kind"], action["value"]
        if not control.enabled:
            raise RejectedError("Hombee Air Intelligence is disabled")
        if not (
            (kind == "climate_temperature" and mapping.kind == "climate")
            or (
                kind == "modbus_register"
                and mapping.kind == "air_register"
                and mapping.settings["address"] == 20
            )
        ):
            raise RejectedError("Hombee Air accepts only a temperature objective")
        # A renewal can keep its existing objective during dwell. It cannot
        # initiate a second move. All protection and power checks still run.
        renewing = control.renewing(self, mapping, value)
        await self.bounds(mapping, kind, value, restoring=renewing)
        expires = min(self.last_expires, number(action["expires_at"]))
        observed, moved = await control.advise(self, mapping, value, expires)
        if control.renewing(self, mapping, value):
            self.advised.add(action["action_id"])
        else:
            self.state["reservations"].pop(mapping.device_id, None)
        if moved:
            self.state["last_write"][mapping.device_id] = self.port.now()
        await self.save()
        result = {"action_id": action["action_id"], "status": "failed"}
        if observed is not None:
            result["observed_value"] = observed
            if self.equal(observed, value) and self.port.now() < expires:
                return dict(result, status="verified")
        return dict(result, message="Requested setpoint not confirmed by Hombee Air")

    async def _check_vehicle_action(self, mapping, action, observed, *, owned):
        value = action["value"]
        if value > 0:
            connection = await self.port.connection(mapping)
            if (
                not isinstance(action.get("connection_id"), str)
                or connection != action["connection_id"]
            ):
                raise RejectedError(
                    "Vehicle must be associated with the current physical plug session"
                )
        if value > 0 and await self.target_reached(mapping, action):
            if owned:
                owned["limits"] = {
                    k: action[k] for k in EV_CONTROL_LIMITS if k in action
                }
                await self.enforce_local_safety()
            raise RejectedError("The requested vehicle target has already been reached")
        if value > number(observed):
            await self.charging_cap(mapping, value, action)
        if self.equal(observed, value):
            measured_kw = number(
                self.fresh(await self.port.read(mapping, "power_kw"), 30)
            )
            limit_kw = (
                value
                * mapping.settings.get("volts", 230)
                * len(mapping.settings.get("phases", [0]))
                / 1000
                + 0.15
            )
            if measured_kw > limit_kw:
                raise RejectedError(
                    "Actual charger power does not confirm requested current"
                )

    async def _write_action(self, mapping, action, *, observed, owned):
        kind, value = action["kind"], action["value"]
        action_id = action["action_id"]
        key = mapping.device_id + ":" + kind
        await self.bounds(mapping, kind, value)
        if kind == "ev_current" and value > 0 and action.get("solar_only") is True:
            site = await self.port.site()
            measured = number(self.fresh(await self.port.read(mapping, "power_kw"), 30))
            required = max(
                0,
                value
                * len(mapping.settings.get("phases", [0]))
                * mapping.settings.get("volts", 230)
                / 1000
                - measured,
            )
            if number(site.get("import_kw")) > 0.1 or required > number(
                site.get("export_kw")
            ):
                raise RejectedError("Actual solar surplus cannot support charging")
        self.state["journal"][action_id] = {"status": "pending", "action": action}
        self.state["owned"][key] = {
            "value": value,
            "fallback": owned["fallback"] if owned else observed,
            "solar_only": action.get("solar_only") is True,
            "connection_id": action.get("connection_id"),
            "limits": {k: action[k] for k in EV_CONTROL_LIMITS if k in action},
        }
        await self.save()
        # Recheck expiry after durable storage, immediately before I/O.
        if self.port.now() >= min(action["expires_at"], self.last_expires):
            raise RejectedError("Lease expired before write")
        if self.state["manual"].get(mapping.device_id, 0) > self.port.now():
            raise RejectedError("Manual override began before write")
        self.write_deadline = min(action["expires_at"], self.last_expires)
        await self.port.write(mapping, kind, value)
        if self.state["manual"].get(mapping.device_id, 0) > self.port.now():
            raise RejectedError("Manual override began during write")
        self.state["last_write"][mapping.device_id] = self.port.now()
        actual = self.fresh(await self.port.read(mapping, kind))
        if not self.equal(actual, value):
            raise RejectedError("Device readback did not confirm target")
        if kind == "ev_current" and value == 0:
            self.state["reservations"].pop(mapping.device_id, None)
        self.state["journal"][action_id]["status"] = "verified"
        await self.save()
        return actual

    @staticmethod
    def equal(left, right):
        if type(left) in (int, float) and type(right) in (int, float):
            return math.isclose(left, right, abs_tol=0.01)
        return left == right

    async def bounds(self, mapping: Mapping, kind: str, value: Any, restoring=False):
        settings = mapping.settings
        if mapping.kind != "ev":
            protection = await self.port.read(mapping, "protection")
            if not protection.available or protection.value:
                raise RejectedError("Native HVAC protection is active or unavailable")
            if not restoring and self.port.now() - self.state["last_write"].get(
                mapping.device_id, 0
            ) < max(300, settings.get("min_action_interval_seconds", 300)):
                raise RejectedError("Native HVAC minimum dwell time")
        if mapping.kind == "ev" and kind == "ev_current":
            await self._check_charger_bounds(mapping, kind, value)
        elif mapping.kind == "climate" and kind == "climate_temperature":
            await self._check_temperature_bounds(mapping, kind, value)
        elif mapping.kind == "climate" and kind in {"climate_mode", "climate_fan"}:
            choices = settings.get(
                "hvac_modes" if kind == "climate_mode" else "fan_modes", []
            )
            if value not in choices or value == "off":
                raise RejectedError(
                    "Unsupported mode or native ventilation/protection "
                    "would be disabled"
                )
            if (
                kind == "climate_mode"
                and self.fresh(await self.port.read(mapping, kind)) == "off"
            ):
                raise RejectedError(
                    "Enable native HVAC locally before allowing optimization"
                )
            await self.reserve_hvac(mapping)
        elif mapping.kind == "air_register" and kind == "modbus_register":
            await self._check_air_register_bounds(mapping, kind, value)
        elif mapping.kind == "air_coil" and kind == "modbus_coil":
            if type(value) is not bool or value not in AIR_COILS[settings["address"]]:
                raise RejectedError(
                    "Native air-quality ventilation must remain enabled"
                )
            await self.reserve_hvac(mapping)
        else:
            raise RejectedError("Action is not supported by confirmed capability")

    async def charging_cap(self, mapping, amps, limits):
        cap = limits.get("max_combined_charging_kw")
        if cap is None:
            return
        cap = number(cap)
        devices = limits.get("charging_device_ids")
        if (
            cap < 0
            or not isinstance(devices, list)
            or mapping.device_id not in devices
            or len(set(devices)) != len(devices)
        ):
            raise RejectedError("Invalid combined charging limit")
        total = (
            amps
            * len(mapping.settings.get("phases", [0]))
            * mapping.settings.get("volts", 230)
            / 1000
        )
        for device_id in devices:
            if device_id == mapping.device_id:
                continue
            other = self.mappings.get(device_id)
            if other is None or other.kind != "ev":
                raise RejectedError(
                    "Combined charging limit requires all charger mappings"
                )
            measured = max(
                0, number(self.fresh(await self.port.read(other, "power_kw"), 30))
            )
            reservation = self.state["reservations"].get(device_id, {})
            total += max(
                measured, reservation.get("baseline_kw", 0) + reservation.get("kw", 0)
            )
        if total > cap + 0.000001:
            raise RejectedError("Combined charging power limit exceeded")

    async def reserve_hvac(self, mapping):
        # Confirmed electrical input bounds are required; thermal ratings do
        # not describe compressor/fan demand. A shared plant uses one power
        # sensor and one plant_id, so zones cannot reserve the same power twice.
        rated = number(mapping.settings.get("max_power_kw"))
        if not 0 < rated <= 50:
            raise RejectedError("A confirmed maximum electrical input is required")
        measured = number(self.fresh(await self.port.read(mapping, "power_kw"), 30))
        await self.reserve(mapping, rated, measured)

    async def reserve(self, mapping, target_kw, measured):
        site = await self.port.site()
        if (
            not site.get("safe")
            or not 0 <= self.port.now() - number(site.get("updated_at")) <= 30
        ):
            raise RejectedError("Local meter or phase telemetry stale")
        phases = mapping.settings.get("phases", [0])
        if len(phases) not in (1, 3) or any(
            type(p) is not int or p < 0 or p >= len(site["phase_headroom_amps"])
            for p in phases
        ):
            raise RejectedError("Electrical phase mapping is invalid")
        plant = mapping.settings.get("plant_id", mapping.device_id)
        remaining_kw = 0
        remaining_amps = [0.0] * len(site["phase_headroom_amps"])
        grouped = {}
        for owner, reservation in self.state["reservations"].items():
            if reservation["plant"] == plant:
                continue
            other = self.mappings.get(owner)
            residual = reservation["kw"]
            if other:
                try:
                    current = number(
                        self.fresh(await self.port.read(other, "power_kw"), 30)
                    )
                    residual = max(
                        0, residual - max(0, current - reservation["baseline_kw"])
                    )
                except RejectedError:
                    pass  # Unknown retained load continues consuming capacity.
            previous = grouped.get(reservation["plant"])
            if previous is None or residual > previous[0]:
                grouped[reservation["plant"]] = (residual, reservation)
        for residual, reservation in grouped.values():
            remaining_kw += residual
            amps = residual * 1000 / (reservation["volts"] * len(reservation["phases"]))
            for phase in reservation["phases"]:
                remaining_amps[phase] += amps
        delta_kw = max(0, target_kw - max(0, measured))
        if delta_kw + remaining_kw > number(site["headroom_kw"]):
            raise RejectedError("Local import headroom exceeded")
        volts = number(mapping.settings.get("volts", 230))
        if not 200 <= volts <= 250:
            raise RejectedError("Electrical voltage outside supported bounds")
        delta_amps = delta_kw * 1000 / (volts * len(phases))
        if any(
            delta_amps + remaining_amps[p] > number(site["phase_headroom_amps"][p])
            for p in phases
        ):
            raise RejectedError("Local phase headroom exceeded")
        self.state["reservations"][mapping.device_id] = {
            "plant": plant,
            "kw": delta_kw,
            "baseline_kw": measured,
            "phases": phases,
            "volts": volts,
        }

    async def manual_override(self, device_id: str):
        # Physical/user overrides are sticky until an authenticated, newer
        # explicit resume directive; elapsed time alone never restores control.
        self.state["manual"][device_id] = 253402300799
        self.state["manual_since"][device_id] = self.port.now()
        self.state["owned"] = {
            k: v
            for k, v in self.state["owned"].items()
            if not k.startswith(device_id + ":")
        }
        await self.save()

    async def target_reached(self, mapping, limits):
        configured = [key for key in EV_LIMITS if key in limits]
        if not configured:
            raise RejectedError("A measured local vehicle target stop is required")
        reached = False
        observations = self.state.setdefault("target_observations", {})
        for key in configured:
            target = number(limits[key])
            if target < 0 or (key == "stop_soc_percent" and target > 100):
                raise RejectedError("Invalid local vehicle target limit")
            sample = number(
                self.fresh(await self.port.read(mapping, EV_LIMITS[key]), 30)
            )
            if sample < 0 or (key == "stop_soc_percent" and sample > 100):
                raise RejectedError("Invalid measured vehicle target state")
            identity = (
                mapping.device_id
                + ":"
                + str(await self.port.connection(mapping))
                + ":"
                + key
            )
            previous = observations.get(identity)
            if (
                key == "stop_charging_energy_kwh"
                and previous is not None
                and sample + 0.001 < previous
            ):
                raise RejectedError(
                    "Charging meter reset invalidated the local target cap"
                )
            observations[identity] = sample
            reached = reached or sample >= target
        return reached

    async def enforce_local_safety(self):
        """An owned charger never waits for the cloud to shed unsafe load."""
        site = await self.port.site()
        fresh = (
            site.get("safe")
            and 0 <= self.port.now() - number(site.get("updated_at")) <= 30
        )
        results = []
        for key, owned in list(self.state["owned"].items()):
            device_id, kind = key.split(":", 1)
            if kind != "ev_current" or owned["value"] == 0:
                continue
            mapping = self.mappings.get(device_id)
            physical_safe = False
            if mapping:
                try:
                    actual_kw = number(
                        self.fresh(await self.port.read(mapping, "power_kw"), 30)
                    )
                    limit_kw = (
                        owned["value"]
                        * mapping.settings.get("volts", 230)
                        * len(mapping.settings.get("phases", [0]))
                        / 1000
                        + 0.15
                    )
                    await self.charging_cap(
                        mapping, owned["value"], owned.get("limits", {})
                    )
                    physical_safe = actual_kw <= limit_kw
                except RejectedError:
                    pass
            connection_safe = mapping and await self.port.connection(
                mapping
            ) == owned.get("connection_id")
            target_safe = False
            if mapping:
                with contextlib.suppress(RejectedError):
                    target_safe = not await self.target_reached(
                        mapping, owned.get("limits", {})
                    )
            if (
                fresh
                and physical_safe
                and connection_safe
                and target_safe
                and not site.get("overloaded")
                and not (
                    owned.get("solar_only") and number(site.get("import_kw")) > 0.1
                )
            ):
                continue
            if (
                mapping is None
                or self.state["manual"].get(device_id, 0) > self.port.now()
            ):
                continue
            try:
                observed_sample = await self.port.read(mapping, kind)
                if (
                    observed_sample.available
                    and 0 <= self.port.now() - observed_sample.updated_at <= 90
                    and not self.equal(observed_sample.value, owned["value"])
                ):
                    await self.manual_override(device_id)
                    continue
                self.write_deadline = float("inf")
                await self.port.write(mapping, kind, 0)
                actual = self.fresh(await self.port.read(mapping, kind))
                if not self.equal(actual, 0):
                    raise RejectedError("Safety stop not verified")
                owned["value"] = 0
                self.state["reservations"].pop(device_id, None)
                results.append(
                    {
                        "device_id": device_id,
                        "status": "verified",
                        "message": "Local meter/solar guard stopped charging",
                    }
                )
            except (
                RejectedError,
                ValueError,
                KeyError,
                TypeError,
                RuntimeError,
            ) as error:
                results.append(
                    {"device_id": device_id, "status": "failed", "message": str(error)}
                )
        await self.save()
        return results

    async def fallback(self, keys=None) -> list[dict]:
        """On expiry stop owned EV load and restore native HVAC setpoints."""
        results = []
        for key, owned in list(self.state["owned"].items()):
            if keys is not None and key not in keys:
                continue
            device_id, kind = key.split(":", 1)
            mapping = self.mappings.get(device_id)
            if not mapping or self.state["manual"].get(device_id, 0) > self.port.now():
                continue
            try:
                observed_sample = await self.port.read(mapping, kind)
                if kind == "ev_current":
                    if (
                        observed_sample.available
                        and 0 <= self.port.now() - observed_sample.updated_at <= 90
                        and not self.equal(observed_sample.value, owned["value"])
                    ):
                        await self.manual_override(device_id)
                        continue
                elif not self.equal(self.fresh(observed_sample), owned["value"]):
                    await self.manual_override(device_id)
                    continue
                target = 0 if kind == "ev_current" else owned["fallback"]
                await self.bounds(mapping, kind, target, restoring=True)
                self.write_deadline = float("inf")
                await self.port.write(mapping, kind, target)
                actual = self.fresh(await self.port.read(mapping, kind))
                if not self.equal(actual, target):
                    raise RejectedError("Fallback readback unverified")
                self.state["owned"].pop(key, None)
                if kind == "ev_current":
                    self.state["reservations"].pop(device_id, None)
                results.append({"device_id": device_id, "status": "verified"})
            except (
                RejectedError,
                RuntimeError,
                KeyError,
                ValueError,
                TypeError,
            ) as error:
                results.append(
                    {"device_id": device_id, "status": "failed", "message": str(error)}
                )
        await self.save()
        return results

    async def _check_charger_bounds(self, mapping, kind, value):
        settings = mapping.settings
        amps = number(value)
        if amps != int(amps) or not (
            amps == 0
            or settings.get("min_amps", 6) <= amps <= settings.get("max_amps", 16)
        ):
            raise RejectedError("Charger current outside bounds")
        if amps == 0:
            return
        previous = number(self.fresh(await self.port.read(mapping, kind)))
        if amps <= previous:
            return
        measured = number(self.fresh(await self.port.read(mapping, "power_kw"), 30))
        target_kw = (
            amps * len(settings.get("phases", [0])) * settings.get("volts", 230) / 1000
        )
        await self.reserve(mapping, target_kw, measured)

    async def _check_air_register_bounds(self, mapping, kind, value):
        settings = mapping.settings
        minimum, maximum, step = AIR_REGISTERS[settings["address"]]
        raw = number(value)
        if not minimum <= raw <= maximum or not math.isclose(
            raw / step, round(raw / step), abs_tol=1e-6
        ):
            raise RejectedError("Modbus runtime value outside allowlist bounds")
        if settings["address"] == 20:
            if self.fresh(await self.port.read(mapping, "air_ready")) is not True:
                raise RejectedError(
                    "Hombee Air must already run Manual with native "
                    "ventilation and protections active"
                )
            if (
                not max(5, settings.get("min_temperature", 16))
                <= raw
                <= min(35, settings.get("max_temperature", 28))
            ):
                raise RejectedError("Air temperature outside confirmed comfort range")
        previous = number(self.fresh(await self.port.read(mapping, kind)))
        if settings["address"] != 45 or raw > previous:
            await self.reserve_hvac(mapping)

    async def _check_temperature_bounds(self, mapping, kind, value):
        settings = mapping.settings
        temp = number(value)
        low, high = max(5, settings.get("min_temperature", 16)), min(
            35, settings.get("max_temperature", 28)
        )
        step = settings.get("temperature_step", 0.5)
        if (
            not low <= temp <= high
            or step <= 0
            or not math.isclose(
                (temp - settings.get("temperature_origin", low)) / step,
                round((temp - settings.get("temperature_origin", low)) / step),
                abs_tol=1e-6,
            )
        ):
            raise RejectedError("Climate temperature outside comfort range or step")
        previous = number(self.fresh(await self.port.read(mapping, kind)))
        mode = self.fresh(await self.port.read(mapping, "climate_mode"))
        if mode not in {"heat", "cool", "auto", "heat_cool", "dry"}:
            raise RejectedError(
                "Enable native thermal operation locally before optimization"
            )
        increases = (
            (mode == "heat" and temp > previous)
            or (mode == "cool" and temp < previous)
            or mode in {"auto", "heat_cool", "dry"}
        )
        if increases:
            await self.reserve_hvac(mapping)
