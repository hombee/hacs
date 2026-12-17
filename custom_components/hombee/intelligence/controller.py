"""One local writer per Air entry, with recoverable compare-and-restore."""

from __future__ import annotations

import asyncio
import logging
from time import time

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.storage import Store

from ..autopilot import linked
from ..modbus_client import HombeeAirModbusError, build_read_plan
from ..registers import REGISTERS_BY_KEY
from . import components, defrost
from .inputs import (
    ALARMS,
    CONTROL_KEYS,
    CURRENT,
    FIELDS,
    OVERRIDES,
    active_keys,
    guard,
    hourly_forecast,
    interlock,
    make_sample,
)
from .meters import read_meters
from .optimizer import decide, sample_fault
from .telemetry import Telemetry

_LOGGER = logging.getLogger(__name__)
_CYCLE = 300
_MANUAL = 1800
_ERRORS = (
    HomeAssistantError,
    HombeeAirModbusError,
    OSError,
    TimeoutError,
    ValueError,
    TypeError,
    KeyError,
    ArithmeticError,
)
_STORE = "hombee.air.intelligence."


async def async_remove_state(hass, entry):
    await Store(hass, 1, _STORE + entry.entry_id).async_remove()


def _allowed(key, value):
    if key in components.DIRECT:
        return 0 <= value <= components.AUTO
    # Some seasonal temperature rows have no catalog bounds. Apply the same
    # limits as the climate entity for every seasonal variant and journal.
    if key.endswith("_temperature_setpoint"):
        return 5 <= value <= 35
    if key.endswith("_humidity_setpoint"):
        return 20 <= value <= 80
    return key.endswith("_fan_gear") and value in (1, 2, 3)


def _proposal(keys, sample, decision):
    """Independently bound every move, even for an erroneous solver proposal."""
    result = {}
    for key, field, current, base, limit in zip(
        keys,
        FIELDS,
        CURRENT,
        ("target_temperature", "target_humidity", "fan_gear"),
        (sample["comfort_band"], 3, 2),
        strict=True,
    ):
        value = decision.get(field)
        if value is None:
            continue
        register = REGISTERS_BY_KEY[key]
        if not _allowed(key, value) or abs(value - sample[base]) > limit + 1e-6:
            raise ValueError("outside_local_limits")
        if field == "fan_gear" and (
            value < sample["min_gear"]
            or abs(value - sample[current]) > 1
            or (
                value < sample[base]
                and not (
                    sample["ventilation_calibrated"]
                    and sample["occupied"] is False
                    and 0 < (sample["fresh_air_m3h"] or 0) <= 10000
                    and 300 <= (sample["co2"] or 0) < sample["co2_target"] - 50
                )
            )
        ):
            raise ValueError("ventilation_floor")
        result[key] = register.encode_numeric(value)
    return result


class AirIntelligence:
    def __init__(self, hass, entry, runtime):
        self.hass, self.entry, self.runtime = hass, entry, runtime
        self.signal = _STORE + entry.entry_id
        self.store = Store(hass, 1, self.signal, private=True, atomic_writes=True)
        self.telemetry = Telemetry(hass, entry, runtime.slug)
        self.enabled = False
        self.heaters = frozenset()
        self.heater_types = {}
        self.trim = defrost.Trim()
        self.owned = {}
        self.model = {}
        self.reason = "native"
        self.status = "off"
        self.manual_until = 0
        self.next_cycle = 0
        self.settle_until = 0
        self.lock = asyncio.Lock()
        self.closed = False
        self.linked_site = None
        self.hint = {}
        self.source = None
        self.previous = {}
        self.previous_meters = {}
        self.last_decision = {}
        self.last_application = 0
        self._task = None
        self.unsubscribe = None
        self.stop_listener = None
        self.expected = {}

    def matches(self, mapping):
        entity = er.async_get(self.hass).async_get(mapping.entity_id)
        return entity is not None and entity.config_entry_id == self.entry.entry_id

    def mapped(self):
        for runner in self.hass.data.get("hombee_autopilot", {}).values():
            for mapping in runner.engine.mappings.values():
                if self.matches(mapping):
                    yield runner, mapping

    def blocked(self):
        return any(
            any(
                key.startswith(mapping.device_id + ":")
                for key in runner.engine.state["owned"]
            )
            or runner.engine.state["manual"].get(mapping.device_id, 0) > time()
            for runner, mapping in self.mapped()
        )

    def advice(self):
        forecast = linked.current(self.hass) if self.enabled else None
        return {**self.hint, **forecast.advice()} if forecast else self.hint

    @property
    def attributes(self):
        advice = self.advice()
        return {
            "control_status": self.status,
            "reason": self.reason,
            "direct_outputs": {
                k: v[1] for k, v in self.owned.items() if k in components.DIRECT
            },
            "analytics": self.telemetry.status(),
            "restore_pending": bool(self.owned) and self.status == "error",
            "manual_until": self.manual_until if self.manual_until > time() else None,
            "autopilot": bool(advice),
            "autopilot_site": advice.get("site_id"),
            "autopilot_plan": advice.get("plan_id"),
            "last_decision": self.last_decision,
        }

    async def save(self):
        await self.store.async_save(
            {
                "enabled": self.enabled,
                "heaters": sorted(self.heaters),
                "heater_types": self.heater_types,
                "model": self.model,
                "owned": {k: v for k, v in self.owned.items() if k in CONTROL_KEYS},
                "outputs": {
                    k: v for k, v in self.owned.items() if k in components.DIRECT
                },
                "manual_until": self.manual_until,
            }
        )

    async def async_start(self):
        state = await self.store.async_load() or {}
        self.enabled = state.get("enabled") is True
        types = state.get("heater_types")
        if isinstance(types, dict):
            self.heater_types = {
                k: v for k, v in types.items() if v in defrost.TYPE_OPTIONS.get(k, ())
            }
        allowed = state.get("heaters")
        if isinstance(allowed, list):
            self.heaters = frozenset(
                i
                for i in allowed
                if type(i) is int
                and self.heater_types.get(f"intelligence_heater_{i}_type")
                in (*defrost.PUMPS, "resistive")
            )
        self.model = state.get("model", {})
        self.manual_until = state.get("manual_until", 0)
        self.owned = {
            key: value
            for key, value in state.get("owned", {}).items()
            if key in CONTROL_KEYS
            and isinstance(value, list)
            and 2 <= len(value) <= 3
            and all(
                type(v) is int
                and _allowed(key, REGISTERS_BY_KEY[key].decode_numeric(v))
                for v in value
            )
        }
        for key, values in state.get("outputs", {}).items():
            if (
                key in components.DIRECT
                and isinstance(values, list)
                and len(values) in (2, 3)
                and values[0] == components.AUTO
                and all(type(v) is int and _allowed(key, v) for v in values)
            ):
                self.owned[key] = values
        await self.telemetry.async_load()
        if self.enabled:
            await self.telemetry.async_enable()
        elif self.telemetry.pending:
            await self.telemetry.async_disable()
        self.hass.data.setdefault("hombee_air_intelligence", {})[
            self.entry.entry_id
        ] = self
        self.unsubscribe = self.runtime.fast.async_add_listener(self.tick)
        self.unsubscribe_plan = async_dispatcher_connect(
            self.hass, linked.SIGNAL, self.tick
        )
        self.stop_listener = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self.stop
        )
        if self.enabled or self.owned:
            await self.run(force=True)

    @callback
    def tick(self):
        if (
            (self.enabled or self.owned)
            and not self.closed
            and (self._task is None or self._task.done())
        ):
            self._task = self.hass.async_create_task(self.run())

    async def stop(self, _event):
        self.stop_listener = None
        await self.async_close()

    async def async_close(self):
        if self.closed:
            return
        self.closed = True
        if self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe_plan()
        if self.stop_listener:
            self.stop_listener()
        async with self.lock:
            self.clear_hint()
            restored = await self.handback("unload")
            if self.enabled:
                await self.record("handback", self.raw(), writes=restored)
            await self.telemetry.async_close()
            self.hass.data.get("hombee_air_intelligence", {}).pop(
                self.entry.entry_id, None
            )

    async def async_set_enabled(self, enabled):
        async with self.lock:
            if self.closed or self.enabled == enabled:
                return
            if enabled and self.blocked():
                raise HomeAssistantError("Release existing Autopilot control first")
            self.enabled = enabled
            try:
                await self.save()
            except _ERRORS:
                self.enabled = not enabled
                raise
            if enabled:
                await self.telemetry.async_enable()
                await self._process(True)
            else:
                self.clear_hint()
                await self.telemetry.async_disable()
                await self.handback("native")
                self.previous = {}
            self.notify()
            if not enabled and self.owned:
                raise HomeAssistantError("Control restore pending until reconnection")

    @property
    def direct_configured(self):
        return bool(self.heaters) or components.configured(self.entry.options)

    @property
    def resistive(self):
        return defrost.channels(self.heater_types, self.heaters, "resistive")

    async def async_set_heater_type(self, key, option):
        if option not in defrost.TYPE_OPTIONS.get(key, ()):
            raise HomeAssistantError("Unknown heater type")
        async with self.lock:
            if self.closed:
                raise HomeAssistantError("Air controller is closing")
            if self.heater_types.get(key, "unconfigured") == option:
                return
            # A new source invalidates the previous pairing with every backup.
            revoke = self.resistive | {defrost.CHANNELS.get(key)}
            previous, old_types = self.heaters, self.heater_types
            self.heaters = previous - revoke
            self.heater_types = {**old_types, key: option}
            try:
                await self.save()
            except _ERRORS:
                self.heaters, self.heater_types = previous, old_types
                raise
            self.trim = defrost.Trim()
            self.next_cycle = 0
            outputs = [
                k
                for k, n in components.HEATERS.items()
                if n in revoke and k in self.owned
            ]
            writes = await self.restore(outputs)
            self.notify()
            if self.enabled:
                await self.record(
                    "manual",
                    self.raw(),
                    writes=writes,
                    decision={f"{key}_{option}": True},
                )
            if any(k in self.owned for k in outputs):
                raise HomeAssistantError("Heater release pending until reconnection")

    async def async_set_heater_permission(self, channel, allowed):
        """Granting permission alone never starts a heater or writes to the PLC."""
        key = f"heater_{channel}_manual_override"
        if key not in components.HEATERS:
            raise HomeAssistantError("Unknown heater channel")
        async with self.lock:
            if self.closed:
                raise HomeAssistantError("Air controller is closing")
            if (
                allowed
                and self.heater_types.get(
                    f"intelligence_heater_{channel}_type", "unconfigured"
                )
                == "unconfigured"
            ):
                raise HomeAssistantError("Select a heater type first")
            previous = self.heaters
            self.heaters = previous | {channel} if allowed else previous - {channel}
            try:
                await self.save()
            except _ERRORS:
                self.heaters = previous
                raise
            writes = {}
            if not allowed and key in self.owned:
                writes = await self.restore([key])
            self.notify()
            if self.enabled and (previous != self.heaters or writes):
                await self.record(
                    "manual",
                    self.raw(),
                    writes=writes,
                    decision={f"intelligence_heater_{channel}": allowed},
                )
            if not allowed and key in self.owned:
                raise HomeAssistantError("Heater release pending until reconnection")

    def clear_hint(self):
        if self.source:
            engine, device = self.source
            engine.state["reservations"].pop(device, None)
        self.hint = {}
        self.source = None

    def renewing(self, engine, mapping, value):
        return (
            self.source == (engine, mapping.device_id)
            and self.hint.get("temperature") == value
            and self.hint.get("expires_at", 0) > time()
        )

    async def advise(self, engine, mapping, value, expires):
        """Consume a validated, leased objective. Only PLC readback counts."""
        async with self.lock:
            now = time()
            if (
                not self.enabled
                or self.closed
                or now >= expires
                or self.check(self.raw(), now)
                or self.status != "active"
            ):
                return None, False
            if self.source and self.source != (engine, mapping.device_id):
                return None, False
            renewal = self.renewing(engine, mapping, value)
            previous = self.last_application
            self.source = (engine, mapping.device_id)
            self.hint = {
                "temperature": value,
                "expires_at": expires,
                "power_limit_kw": mapping.settings.get("max_power_kw"),
            }
            if not renewal and now - self.last_application >= _CYCLE:
                await self._process(True)
            else:
                await self.record("autopilot", self.raw())
            self.notify()
            moved = self.last_application != previous
            return await self.confirmed_target(), moved

    async def confirmed_target(self):
        keys = active_keys(self.raw())
        if self.status != "active" or not keys:
            return None
        try:
            current = await self.read(["current_temperature_setpoint", keys[0]])
        except HombeeAirModbusError:
            return None
        if current[keys[0]] != current["current_temperature_setpoint"]:
            return None
        return current["current_temperature_setpoint"] / 10

    async def withdraw(self, engine, actions):
        if not self.source or self.source[0] is not engine:
            return
        async with self.lock:
            if not self.source or self.source[0] is not engine:
                return
            device = self.source[1]
            if any(
                a["action_id"] in engine.advised
                and a["device_id"] == device
                and a["kind"] in ("climate_temperature", "modbus_register")
                and a["value"] == self.hint.get("temperature")
                and a["not_before"] <= time() < a["expires_at"]
                for a in actions
            ):
                return
            self.clear_hint()
            if self.enabled and not self.closed:
                await self._process(True)
                self.notify()

    def notify(self):
        async_dispatcher_send(self.hass, self.signal)

    def raw(self):
        runtime = self.runtime
        data = {**(runtime.fast.data or {}), **(runtime.slow.data or {})}
        if runtime.panel and runtime.panel.last_update_success:
            data.update({"panel_" + k: v for k, v in runtime.panel.data.items()})
        return data

    async def read(self, keys):
        return await self.runtime.client.async_read(
            build_read_plan(tuple(REGISTERS_BY_KEY[k] for k in keys))
        )

    async def write(self, key, value):
        await self.runtime.client.async_write(REGISTERS_BY_KEY[key], value)
        if (await self.read([key]))[key] != value:
            raise HombeeAirModbusError("Unconfirmed control write")
        await self.runtime.slow.async_request_refresh()

    async def handback(self, reason):
        self.expected = {}
        self.status = "hold" if self.enabled else "off"
        self.reason = reason
        return await self.restore(self.owned)

    async def restore(self, keys):
        writes = {}
        # A rejected release on one register must not strand the other outputs.
        for key in sorted(
            keys,
            key=lambda k: (k not in components.HEATERS, k not in components.DIRECT),
        ):
            values = self.owned[key]
            try:
                actual = (await self.read([key]))[key]
                if actual != values[0] and actual in values[1:]:
                    await self.write(key, values[0])
                    writes[key] = values[0]
                del self.owned[key]
                await self.save()
            except _ERRORS:
                self.status = "error"
                self.reason = "restore_pending"
                _LOGGER.warning("Air restoration pending for %s", key, exc_info=True)
                if not self.runtime.fast.last_update_success:
                    break
        if writes:
            await self.runtime.slow.async_refresh()
        return writes

    async def async_user_write(self, register, value):
        async with self.lock:
            if self.enabled or self.owned:
                self.manual_until = time() + _MANUAL
                self.clear_hint()
                restored = await self.handback("manual")
                if restored and self.enabled:
                    await self.record("handback", self.raw(), writes=restored)
                await self.save()
            await self.runtime.client.async_write(register, value)
            if self.enabled:
                await self.record("manual", self.raw(), writes={register.key: value})
                self.notify()

    def defrost_active(self, raw, now):
        return defrost.signal(
            self.hass, self.entry.options, now, raw, self.heater_types
        )

    def backup(self, raw, now, active):
        return self.trim.plan(
            self.hass,
            self.entry.options,
            now,
            raw,
            types=self.heater_types,
            allowed=self.heaters,
            owned=self.owned,
            active=active,
        )

    def native_view(self, raw, *, defrost_only=False):
        """Allow the PC defrost indication only inside its dedicated cycle."""
        signals = defrost.native_signals(raw, self.heater_types) if defrost_only else ()
        return {
            **raw,
            **dict.fromkeys(signals, 0),
            **{
                k: components.AUTO
                for k, v in self.owned.items()
                if k in components.DIRECT and raw.get(k) == v[1]
            },
        }

    def check(self, raw, now):
        if (
            not self.runtime.fast.last_update_success
            or not self.runtime.slow.last_update_success
        ):
            return "communication"
        if now < self.manual_until or self.blocked():
            return "manual"
        programs = {k: v[1] for k, v in self.owned.items() if k in CONTROL_KEYS}
        if (programs.keys() | self.expected.keys()) - set(active_keys(raw) or ()):
            return "program_changed"
        expected = self.expected or programs
        if any(raw.get(k) != value for k, value in expected.items()):
            self.manual_until = now + _MANUAL
            return "manual"
        reason = guard(
            self.native_view(raw, defrost_only=self.defrost_active(raw, now))
        )
        if reason == "native_regulation" and now < self.settle_until:
            return None
        return reason

    async def verify(self, keys, raw, key, value):
        direct = key in components.DIRECT
        fresh = await self.read(
            dict.fromkeys(
                [
                    key,
                    *keys,
                    *ALARMS,
                    *OVERRIDES,
                    "program_mode",
                    "current_program",
                    "unit_status",
                    "unit_cool_heat_mode",
                    "fans_running",
                    *(components.PERMITS if direct else ()),
                ]
            )
        )
        now = time()
        live = {**self.raw(), **fresh}
        backup = components.HEATERS.get(key) in self.resistive
        active = self.defrost_active(live, now)
        if active and not backup and (not direct or value != components.AUTO):
            raise ValueError("defrost_started")
        if interlock(
            self.native_view(
                live, defrost_only=active and (backup or value == components.AUTO)
            )
        ):
            raise ValueError("native_interlock")
        if (
            active_keys(fresh) != keys
            or fresh[key] != raw[key]
            or any(fresh[k] != raw[k] for k in keys)
        ):
            self.manual_until = time() + _MANUAL
            raise ValueError("program_or_setpoint_changed")
        if backup and value != components.AUTO:
            outputs, _ = self.backup(live, now, active)
            if key not in outputs or value > outputs[key]:
                raise ValueError("defrost_permit_changed")
            if value and any(
                live[k] != 0 or live[f"heater{components.HEATERS[k]}_req_final"] != 0
                for k in outputs
                if k != key
            ):
                raise ValueError("another_heater_active")
        elif (
            direct
            and value != components.AUTO
            and components.permit_changed(key, raw, fresh, self.heaters)
        ):
            raise ValueError("permit_changed")
        if self.hint and self.hint["expires_at"] <= time():
            raise ValueError("expired_plan")

    async def apply(self, keys, raw, changes):
        writes = {}
        try:
            await self.write_changes(keys, raw, changes, writes)
        except _ERRORS:
            if writes:
                await self.record(
                    "cycle", raw, writes=writes, decision=self.last_decision
                )
            raise
        return writes

    async def write_changes(self, keys, raw, changes, writes):
        snapshot = raw.copy()
        for key, value in changes.items():
            if raw[key] == value:
                continue
            if key not in CONTROL_KEYS and key not in components.DIRECT:
                raise ValueError("unknown_output")
            if not _allowed(key, REGISTERS_BY_KEY[key].decode_numeric(value)):
                raise ValueError("outside_local_limits")
            await self.verify(keys, snapshot, key, value)
            base = self.owned.get(key, [raw[key]])[0]
            # Journal both sides of an ambiguous write before touching Modbus.
            self.owned[key] = [base, value, raw[key]]
            await self.save()
            await self.write(key, value)
            writes[key] = snapshot[key] = value
            if value == base:
                del self.owned[key]
            else:
                self.owned[key] = [base, value]
            if key in CONTROL_KEYS:
                self.settle_until = time() + 40
                self.last_application = time()
            await self.save()
        if writes:
            await self.runtime.slow.async_refresh()

    async def record(
        self, kind, raw, *, sample=None, decision=None, writes=None, meters=None
    ):
        if meters is None:
            meters = read_meters(self.hass, self.entry, self.runtime.slug)
        delta = {k: v for k, v in raw.items() if self.previous.get(k) != v}
        if (
            kind == "sample"
            and not writes
            and not delta
            and meters == self.previous_meters
        ):
            return
        await self.telemetry.async_record(
            {
                "ts": time(),
                "kind": kind,
                "readings": delta if kind == "sample" else raw,
                "sample": sample or {},
                "meters": meters,
                "decision": {
                    **{
                        f"{key}_{kind}": True for key, kind in self.heater_types.items()
                    },
                    **(decision or {}),
                },
                "autopilot": (sample or {}).get("autopilot", self.advice()),
                "outcome": {
                    "status": self.status,
                    "reason": self.reason,
                    "writes": writes or {},
                },
            }
        )
        self.previous = raw
        self.previous_meters = meters

    async def run(self, force=False):
        async with self.lock:
            if self.closed:
                return
            if self.enabled:
                await self._process(force)
            elif self.owned:
                await self.handback("native")
            self.notify()

    async def _process(self, force):
        try:
            await self.cycle(force)
        except _ERRORS:
            _LOGGER.exception("Air control unavailable, releasing control")
            self.next_cycle = time() + 60
            self.clear_hint()
            writes = await self.handback("control_error")
            self.status = "error"
            await self.record(
                "handback", self.raw(), writes=writes, decision=self.last_decision
            )

    async def observe(self, force, now):
        """Refresh after a PLC restart before treating changes as user edits."""
        if not self.runtime.fast.last_update_success:
            return self.raw(), "communication", force
        resume = self.reason in (
            "communication",
            "restore_pending",
            "native_program",
            "program_changed",
            "native_regulation",
            "panel_unavailable",
        )
        planning = force or now >= self.next_cycle or resume
        direct = self.direct_configured
        if planning or not self.runtime.slow.last_update_success:
            await self.runtime.slow.async_refresh()
        raw = self.raw()
        if not self.runtime.slow.last_update_success:
            return raw, "communication", force
        if direct and self.runtime.panel and not self.runtime.panel.last_update_success:
            return raw, "panel_unavailable", force
        if direct and not planning and self.status == "active":
            raw.update(await self.read([*OVERRIDES, *(active_keys(raw) or ())]))
        if self.resistive or any(
            t in defrost.PUMPS for t in self.heater_types.values()
        ):
            raw.update(
                await self.read(
                    [
                        *components.PERMITS,
                        *ALARMS,
                        "fans_running",
                        "unit_cool_heat_mode",
                    ]
                )
            )
        # A reboot may clear service overrides and/or restore the original
        # program. Never replay a persisted percentage over a new state.
        outputs = self.owned.keys() & components.DIRECT
        released = {k for k in outputs if raw[k] == components.AUTO}
        if not resume and self.status == "active" and released and released != outputs:
            self.manual_until = now + _MANUAL
        if resume or self.status == "off" or released:
            self.expected = {}
            for key, values in list(self.owned.items()):
                if raw[key] == values[0]:
                    del self.owned[key]
                elif len(values) == 3 and raw[key] == values[2]:
                    self.owned[key] = [values[0], values[2]]
            planning = True
        reason = self.check(raw, now)
        if planning:
            reason = reason or guard(
                self.native_view(raw, defrost_only=self.defrost_active(raw, now))
            )
        return raw, reason, planning

    def forecast(self, linked_plan, now):
        rows = next(
            (runner.current_forecast for runner, _ in self.mapped() if runner.active),
            [],
        )
        forecast = hourly_forecast(rows, now)
        if linked_plan:
            for index, slot in enumerate(hourly_forecast(linked_plan.rows, now)):
                if index == len(forecast):
                    forecast.append({})
                forecast[index].update(slot)
        return forecast

    async def cycle(self, force):
        now = time()
        if self.hint and now >= self.hint["expires_at"]:
            self.clear_hint()
            force = True
        linked_plan = linked.current(self.hass)
        site = linked_plan.site if linked_plan else None
        raw, reason, planning = await self.observe(
            force or site != self.linked_site, now
        )
        self.linked_site = site
        active = self.defrost_active(raw, now)
        planning = planning or bool(active) or self.reason == "defrost"
        if not planning and not (
            self.status == "active" and (reason or self.direct_configured)
        ):
            await self.record("sample", raw)
            return
        meters = read_meters(self.hass, self.entry, self.runtime.slug)
        sample = make_sample(
            self.hass,
            self.entry.options,
            now,
            raw,
            self.owned,
            meters=meters,
            hint={**self.hint, **linked_plan.advice()} if linked_plan else self.hint,
            forecast=self.forecast(linked_plan, now),
        )
        if "window_entity" in self.entry.options and sample["window_open"] is None:
            reason = reason or "window_unavailable"
        reason = reason or sample_fault(sample)
        if reason:
            decision = {"hold": True, "reason": reason}
        elif active:
            decision = {"reason": "defrost"}
        elif not planning:
            decision = self.last_decision
        else:
            decision, model = await self.hass.async_add_executor_job(
                decide, sample, self.model
            )
            if site != linked.site_id(self.hass):
                self.next_cycle = 0
                return
            if model:
                self.model = model
        self.last_decision = decision
        self.reason = decision["reason"]
        if decision.get("hold"):
            self.clear_hint()
            writes = await self.handback(self.reason)
            self.trim.last = None
        else:
            self.status = "active"
            writes = await self.dispatch(raw, sample, active=active, planning=planning)
            self.trim.observe(active, now, raw, self.last_decision)
            decision = self.last_decision
        if planning or self.status != "active":
            self.next_cycle = now + (_CYCLE if self.status == "active" else 60)
            await self.save()
        await self.record(
            "cycle" if planning or reason else "sample",
            raw,
            sample=sample,
            decision=decision,
            writes=writes,
            meters=meters,
        )

    async def dispatch(self, raw, sample, *, active, planning):
        decision = self.last_decision
        keys = active_keys(raw)
        changes = {} if active else _proposal(keys, sample, decision)
        water = defrost.channels(self.heater_types, self.heaters, "air_to_water")
        if self.heater_types.get(defrost.COIL) == "air_to_water":
            water.add(0)
        direct = (
            components.targets(
                self.hass,
                self.entry.options,
                raw,
                sample,
                decision,
                heaters=self.heaters - self.resistive,
                resistive=self.resistive,
                water=water,
            )
            if self.direct_configured and not active
            else {}
        )
        backup, diagnostics = self.backup(raw, sample["now"], active)
        off = {k: 0 for k, v in backup.items() if not v}
        direct.update(backup)
        release = {
            k: components.AUTO
            for k in self.owned
            if k in components.DIRECT and k not in direct
        }
        decision = {
            **{k: v for k, v in decision.items() if k not in components.DIRECT},
            **direct,
            **diagnostics,
        }
        self.last_decision = decision
        self.expected = {k: changes.get(k, raw[k]) for k in keys}
        return await self.apply(
            keys, raw, {**off, **release, **(changes if planning else {}), **direct}
        )
