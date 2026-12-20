"""One local writer per Air entry, with recoverable compare-and-restore."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from time import monotonic, time

from homeassistant.components.climate import HVACMode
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
from ..const import (
    CONF_PANEL_DIAGNOSTICS,
    FAN_AUTO,
    FAN_MODE_TO_GEAR,
    FAST_SCAN_INTERVAL,
    GEAR_TO_FAN_MODE,
    KEY_PROGRAM_MODE,
    PROGRAM_COMFORT,
    PROGRAM_OFF,
    SLOW_SCAN_INTERVAL,
)
from ..modbus_client import HombeeAirModbusError, build_read_plan
from ..registers import REGISTERS_BY_KEY
from . import bms, components, defrost
from .inputs import (
    ALARMS,
    DEFAULT_TARGETS,
    OVERRIDES,
    guard,
    make_sample,
    quarter_forecast,
    valid_target,
)
from .meters import read_meters
from .optimizer import decide, sample_fault
from .options import OPTION_KEYS, airflow_errors, option_schema
from .pc import CHANNELS, PumpChangeover
from .telemetry import Telemetry
from .ventilation import (
    MAX_OPENING,
    MIXER,
    PEOPLE,
    PLAN_SECONDS,
    flow_diagnostics,
    profile_for,
    ventilation_changed,
)

_LOGGER = logging.getLogger(__name__)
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
RETRY_SECONDS = 10


async def async_remove_state(hass, entry):
    await Store(hass, 1, _STORE + entry.entry_id).async_remove()


def _allowed(key, value):
    if key not in components.DIRECT or type(value) is not int:
        return False
    if key == MIXER and value != components.AUTO and value > MAX_OPENING:
        return False
    point = REGISTERS_BY_KEY[key]
    return (
        point.kind == "holding_register"
        and 400 <= point.address <= 427
        and 0 <= value <= components.AUTO
    )


def _validate_plan(sample, plan):
    """Bound the optimizer independently before translating to percentages."""
    gear = plan["fan_gear"]
    auto_fan = sample.get("fan_mode") == FAN_AUTO
    if sample.get("hvac_mode") == HVACMode.HEAT_COOL:
        temp_ok = (
            sample["target_temperature_low"] - sample["comfort_band"] - 1e-6
            <= plan["temperature"]
            <= sample["target_temperature_high"] + sample["comfort_band"] + 1e-6
        )
    else:
        temp_ok = (
            abs(plan["temperature"] - sample["target_temperature"])
            <= sample["comfort_band"] + 1e-6
        )
    if (
        not valid_target("target_temperature", plan["temperature"])
        or not temp_ok
        or not 0 <= plan["humidity"] <= 80
        or abs(plan["humidity"] - sample["target_humidity"]) > 3
        or not valid_target("fan_gear", gear)
        or (not auto_fan and gear < sample["min_gear"])
        or (not auto_fan and abs(gear - sample["previous_gear"]) > 1)
    ):
        raise ValueError("outside_local_limits")
    if auto_fan:
        for speed_key, low_key, high_key in (
            ("supply_speed", "supply_fan_min", "supply_fan_max"),
            ("return_speed", "return_fan_min", "return_fan_max"),
        ):
            speed = plan.get(speed_key)
            if speed is not None:
                low, high = sample.get(low_key), sample.get(high_key)
                if (
                    low is None
                    or high is None
                    or not isinstance(speed, int)
                    or not low <= speed <= high
                ):
                    raise ValueError("outside_local_limits")
        return
    if gear < sample["fan_gear"] and not (
        sample["ventilation_calibrated"]
        and sample["occupied"] is False
        and 0 < (sample["fresh_air_m3h"] or 0) <= 10000
        and 300 <= (sample["co2"] or 0) < sample["co2_target"] - 50
    ):
        raise ValueError("ventilation_floor")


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
        self.bms = bms.Changeover(self)
        self.model = {}
        self.reason = "native"
        self.status = "off"
        self.next_cycle = 0
        self.targets = DEFAULT_TARGETS.copy()
        self.profile = None
        self.pre_off_program = None
        self.lock = asyncio.Lock()
        self.closed = False
        self.applied_plan = None
        self.hint = {}
        self.source = None
        self.previous = {}
        self.previous_meters = {}
        self.last_decision = {}
        self.last_application = 0
        self._task = None
        self.unsubscribe = None
        self.stop_listener = None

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
    def control_status(self):
        return "waiting" if self.status == "active" and not self.owned else self.status

    @property
    def attributes(self):
        advice = self.advice()
        return {
            "control_status": self.control_status,
            "reason": self.reason,
            "direct_outputs": {
                k: v[1] for k, v in self.owned.items() if k in components.DIRECT
            },
            "analytics": self.telemetry.status(),
            "bms": self.bms.snapshot(),
            "pump_channel": self.bms.channel,
            "restore_pending": bool(self.owned) and self.status == "error",
            "autopilot": bool(advice),
            "autopilot_site": advice.get("site_id"),
            "autopilot_plan": advice.get("plan_id"),
            "last_decision": self.last_decision,
        }

    async def save(self):
        await self.store.async_save(
            {
                "enabled": self.enabled,
                "pairing_user": self.telemetry.pairing_user,
                "heaters": sorted(self.heaters),
                "heater_types": self.heater_types,
                "model": self.model,
                "targets": self.targets,
                "profile": self.profile,
                "pre_off_program": self.pre_off_program,
                "bms": self.bms.journal,
                "pump_channel": self.bms.channel,
                "outputs": {
                    k: v for k, v in self.owned.items() if k in components.DIRECT
                },
            }
        )

    def _restore_saved_targets(self, state):
        profile = state.get("profile")
        if isinstance(profile, str) and profile in PEOPLE:
            self.profile = profile
        pre_off = state.get("pre_off_program")
        if type(pre_off) is int and 1 <= pre_off <= 6:
            self.pre_off_program = pre_off
        targets = state.get("targets")
        if isinstance(targets, dict):
            self.targets.update(
                {k: v for k, v in targets.items() if valid_target(k, v)}
            )
            if (
                self.targets["target_temperature_low"]
                > self.targets["target_temperature_high"]
            ):
                self.targets["target_temperature_low"] = DEFAULT_TARGETS[
                    "target_temperature_low"
                ]
                self.targets["target_temperature_high"] = DEFAULT_TARGETS[
                    "target_temperature_high"
                ]

    async def async_start(self):
        state = await self.store.async_load() or {}
        self.enabled = state.get("enabled") is True
        if self.enabled and isinstance(state.get("pairing_user"), str):
            self.telemetry.pairing_user = state["pairing_user"]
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
        # Never replay a previous version's program journal, even on disable.
        self._restore_saved_targets(state)
        outputs = state.get("outputs")
        for key, values in (outputs if isinstance(outputs, dict) else {}).items():
            if (
                key in components.DIRECT
                and isinstance(values, list)
                and len(values) in (2, 3)
                and all(type(v) is int and 0 <= v <= components.AUTO for v in values)
            ):
                self.owned[key] = values
        channel = state.get("pump_channel", "coil")
        if channel not in CHANNELS:
            raise HomeAssistantError("Unknown saved pump channel")
        if channel in CHANNELS[1:]:
            self.bms = PumpChangeover(self, channel)
        if any(k in self.owned for k in self.bms.commands):
            self.bms.load(state.get("bms"))
        if "owned" in state:
            await self.save()
        await self.telemetry.async_load()
        if self.enabled:
            await self.telemetry.async_enable()
        elif self.telemetry.pending:
            await self.telemetry.async_disable()
        self.hass.data.setdefault("hombee_air_intelligence", {})[
            self.entry.entry_id
        ] = self
        self._set_scan_intervals()
        self.unsubscribe = self.runtime.fast.async_add_listener(self.tick)
        self.unsubscribe_plan = async_dispatcher_connect(
            self.hass, linked.SIGNAL, self.plan_changed
        )
        self.stop_listener = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self.stop
        )
        if self.enabled or self.owned:
            await self.run(force=True)

    @callback
    def plan_changed(self):
        if (
            not self.enabled
            or self.closed
            or not linked.changed(self.applied_plan, linked.current(self.hass))
        ):
            return
        if self._task and not self._task.done():
            self._task.add_done_callback(lambda _: self.plan_changed())
        else:
            self.tick()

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

    @asynccontextmanager
    async def edit(self, check):
        """Check the configuration revision under the same lock as HA entity edits."""
        async with self.lock:
            if check is not None:
                check()
            yield

    def _set_scan_intervals(self):
        factor = 2 if self.enabled else 1
        self.runtime.fast.update_interval = FAST_SCAN_INTERVAL / factor
        self.runtime.slow.update_interval = SLOW_SCAN_INTERVAL / factor

    async def async_set_enabled(self, enabled, *, user_id=None, check=None):
        async with self.edit(check):
            if self.closed or self.enabled == enabled:
                return
            if enabled and self.blocked():
                raise HomeAssistantError("Release existing Autopilot control first")
            previous_user = self.telemetry.pairing_user
            self.telemetry.pairing_user = user_id if enabled else None
            self.enabled = enabled
            try:
                await self.save()
            except _ERRORS:
                self.enabled = not enabled
                self.telemetry.pairing_user = previous_user
                raise
            self._set_scan_intervals()
            self.last_decision = {}
            if enabled:
                await self.telemetry.async_enable()
                await self._process(True)
            else:
                self.clear_hint()
                await self.handback("native")
                await self._restore_pre_off_program()
                await self.telemetry.async_disable()
                self.previous = {}
            self.notify()
            if not enabled and self.owned:
                raise HomeAssistantError("Control restore pending until reconnection")

    @property
    def current_profile(self):
        return self.profile or profile_for(self.runtime.raw_value("unit_status"))

    async def _write_program_mode(self, program: int) -> None:
        """Write program_mode directly through HAI's single-writer path."""
        await self.runtime.client.async_write(
            REGISTERS_BY_KEY[KEY_PROGRAM_MODE], program
        )
        if (await self.read([KEY_PROGRAM_MODE]))[KEY_PROGRAM_MODE] != program:
            raise HombeeAirModbusError("Unconfirmed program_mode write")
        await self.runtime.slow.async_refresh()

    async def _restore_pre_off_program(self) -> None:
        """Restore PLC program_mode if HAI turned the unit off."""
        if self.pre_off_program is None:
            return
        restore_program = self.pre_off_program
        self.pre_off_program = None
        await self.save()
        try:
            await self._write_program_mode(restore_program)
        except _ERRORS:
            _LOGGER.warning(
                "Could not restore pre-off program_mode %s",
                restore_program,
                exc_info=True,
            )

    async def _apply_hvac_off(self) -> None:
        """Safely release actuators and command PLC program_mode=OFF."""
        current_program = self.raw().get(KEY_PROGRAM_MODE)
        if (
            self.pre_off_program is None
            and isinstance(current_program, int)
            and current_program != PROGRAM_OFF
        ):
            self.pre_off_program = current_program
            await self.save()
        self.clear_hint()
        if self.owned:
            await self.handback("hvac_off")
        self.status = "off"
        self.reason = "hvac_off"
        if (
            self.runtime.slow.last_update_success
            and self.raw().get(KEY_PROGRAM_MODE) != PROGRAM_OFF
        ):
            await self._write_program_mode(PROGRAM_OFF)

    async def async_set_temperature_range(
        self, low, high, *, check=None, allow_inactive=False
    ):
        """Atomically update heat_cool lower and upper temperature bounds."""
        async with self.edit(check):
            if (
                self.closed
                or (not self.enabled and not allow_inactive)
                or not valid_target("target_temperature_low", low)
                or not valid_target("target_temperature_high", high)
                or round(low, 1) > round(high, 1)
            ):
                raise HomeAssistantError("Invalid or inactive Air Intelligence target")
            old = self.targets
            self.targets = {
                **old,
                "target_temperature_low": round(low, 1),
                "target_temperature_high": round(high, 1),
            }
            try:
                await self.save()
            except _ERRORS:
                self.targets = old
                raise
            self.clear_hint()
            self.last_decision = {}
            if self.enabled:
                await self._process(True)
            self.notify()

    def _updated_targets(self, old, key, value):
        if key == "hvac_mode":
            return {**old, "hvac_mode": value}
        if key == "fan_mode":
            updated = {**old, "fan_mode": value}
            if value in FAN_MODE_TO_GEAR:
                updated["fan_gear"] = FAN_MODE_TO_GEAR[value]
            return updated
        if key == "fan_gear":
            gear_val = int(value)
            return {
                **old,
                "fan_gear": gear_val,
                "fan_mode": GEAR_TO_FAN_MODE[gear_val],
            }
        if key in ("target_temperature_low", "target_temperature_high"):
            rounded = round(value, 1)
            low = (
                rounded
                if key == "target_temperature_low"
                else old["target_temperature_low"]
            )
            high = (
                rounded
                if key == "target_temperature_high"
                else old["target_temperature_high"]
            )
            if low > high:
                raise HomeAssistantError("Invalid or inactive Air Intelligence target")
            return {**old, key: rounded}
        return {
            **old,
            key: round(value, 1) if key == "target_temperature" else int(value),
        }

    async def async_set_target(self, key, value, *, check=None, allow_inactive=False):
        """Edit HA-local objectives without changing any controller program."""
        async with self.edit(check):
            is_profile = key == "profile"
            if key == "hvac_mode" and isinstance(value, HVACMode):
                value = value.value
            valid = (
                (value is None or value in PEOPLE)
                if is_profile
                else valid_target(key, value)
            )
            if self.closed or (not self.enabled and not allow_inactive) or not valid:
                raise HomeAssistantError("Invalid or inactive Air Intelligence target")
            old, old_profile = self.targets, self.profile
            if is_profile:
                self.profile = value
            else:
                self.targets = self._updated_targets(old, key, value)
            try:
                await self.save()
            except _ERRORS:
                self.targets, self.profile = old, old_profile
                raise
            self.clear_hint()
            self.last_decision = {}
            if self.enabled:
                if key == "hvac_mode" and value == HVACMode.OFF:
                    await self._apply_hvac_off()
                else:
                    if key == "hvac_mode" and (
                        self.pre_off_program is not None
                        or self.raw().get(KEY_PROGRAM_MODE) == PROGRAM_OFF
                    ):
                        restore_program = self.pre_off_program or PROGRAM_COMFORT
                        self.pre_off_program = None
                        await self.save()
                        await self._write_program_mode(restore_program)
                        await self.runtime.fast.async_refresh()
                    await self._process(True)
            self.notify()

    @property
    def direct_configured(self):
        return bool(self.heaters) or components.configured(self.entry.options)

    @property
    def managed_overrides(self):
        keys = {
            f"{name}_manual_override"
            for names in components.GROUPS.values()
            for name in names
        }
        keys.update(
            f"{name}_manual_override"
            for name in components.MAPPED
            if self.entry.options.get(name + "_entity")
        )
        keys.update(k for k, n in components.HEATERS.items() if n in self.heaters)
        return keys

    async def async_set_pump_channel(self, channel, *, check=None):
        """Commission only while all previous outputs have been returned."""
        async with self.edit(check):
            if channel == self.bms.channel:
                return
            if channel not in CHANNELS or self.closed:
                raise HomeAssistantError("Invalid pump channel or controller closing")
            if self.enabled or self.owned or self.bms.journal:
                raise HomeAssistantError(
                    "Turn HAI off and wait for output restoration first"
                )
            previous, permissions = self.bms, self.heaters
            # A different heat source invalidates the defrost backup pairing.
            self.heaters = permissions - self.resistive
            self.bms = (
                bms.Changeover(self)
                if channel == "coil"
                else PumpChangeover(self, channel)
            )
            try:
                await self.save()
            except _ERRORS:
                self.bms, self.heaters = previous, permissions
                raise
            self.notify()

    async def async_set_option(self, key, value):
        """Update one HAI configuration option, editable whether HAI is on or off."""
        if key not in OPTION_KEYS:
            raise HomeAssistantError(f"Unknown Air option: {key}")
        reload_entry = False
        async with self.lock:
            if self.closed:
                raise HomeAssistantError("Air controller is closing")
            current = dict(self.entry.options)
            merged = {k: v for k, v in current.items() if k in OPTION_KEYS}
            if value is None or value == "":
                merged.pop(key, None)
                updated = {k: v for k, v in current.items() if k != key}
            else:
                merged[key] = value
                try:
                    parsed = option_schema({})(merged)
                except Exception as err:
                    raise HomeAssistantError(str(err)) from err
                if airflow_errors(parsed):
                    raise HomeAssistantError(
                        "Maximum airflow cannot exceed nominal airflow."
                    )
                updated = {**current, key: parsed[key]}
            if not self.hass.config_entries.async_update_entry(
                self.entry, options=updated
            ):
                self.notify()
                return
            if key == CONF_PANEL_DIAGNOSTICS:
                reload_entry = True
            elif self.enabled:
                self.next_cycle = 0
                await self._process(True)
            self.notify()
        if reload_entry:
            await self.hass.config_entries.async_reload(self.entry.entry_id)

    @property
    def resistive(self):
        return defrost.channels(self.heater_types, self.heaters, "resistive")

    async def async_set_heater_type(self, key, option, *, check=None):
        if option not in defrost.TYPE_OPTIONS.get(key, ()):
            raise HomeAssistantError("Unknown heater type")
        async with self.edit(check):
            if self.closed:
                raise HomeAssistantError("Air controller is closing")
            if key == defrost.COIL and self.bms.enabled and option not in defrost.PUMPS:
                raise HomeAssistantError("Disable BMS before removing the pump type")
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

    async def async_set_heater_permission(self, channel, allowed, *, check=None):
        """Granting permission alone never starts a heater or writes to the PLC."""
        key = f"heater_{channel}_manual_override"
        if key not in components.HEATERS:
            raise HomeAssistantError("Unknown heater channel")
        async with self.edit(check):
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
        """Accept only a bounded local objective for an active thermal output."""
        async with self.lock:
            now = time()
            hvac_mode = self.targets.get("hvac_mode", HVACMode.AUTO.value)
            band = self.entry.options.get("comfort_band", 0.5)
            within_band = (
                self.targets["target_temperature_low"] - band
                <= value
                <= self.targets["target_temperature_high"] + band
                if hvac_mode == HVACMode.HEAT_COOL
                else abs(value - self.targets["target_temperature"]) <= band
            )
            if (
                not self.enabled
                or self.closed
                or hvac_mode in (HVACMode.OFF, HVACMode.FAN_ONLY)
                or now >= expires
                or self.check(self.raw(), now)
                or self.status != "active"
                or not self.thermal_control
                or not valid_target("target_temperature", value)
                or not within_band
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
            if not renewal:
                await self._process(True)
            else:
                await self.record("autopilot", self.raw())
            self.notify()
            moved = self.last_application != previous
            accepted = self.renewing(engine, mapping, value) and self.thermal_control
            return self.temperature_goal if accepted else None, moved

    @property
    def temperature_goal(self):
        if self.hint.get("expires_at", 0) > time() and self.thermal_control:
            return self.hint["temperature"]
        return self.targets["target_temperature"]

    @property
    def thermal_control(self):
        return any(
            k.startswith(("heat_pump_", "heating_cooling_", "cooler_", "heater_"))
            and components.HEATERS.get(k) not in self.resistive
            for k in self.owned
        )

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
                and a["kind"] == "climate_temperature"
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
        if not _allowed(key, value):
            raise ValueError("invalid_actuator_command")
        await self.runtime.client.async_write(REGISTERS_BY_KEY[key], value)
        if (await self.read([key]))[key] != value:
            raise HombeeAirModbusError("Unconfirmed control write")
        await self.runtime.slow.async_request_refresh()

    async def handback(self, reason):
        linked.publish(self.hass, self.entry.entry_id, None, [])
        self.status = "hold" if self.enabled else "off"
        self.reason = reason
        return await self.restore(self.owned)

    async def restore_pc(self, writes):
        if self.bms.journal:
            await self.bms.release(writes)
            self.bms.journal = {}
            await self.save()
        for key in self.bms.commands:
            if key not in self.owned:
                continue
            base, *expected = self.owned[key]
            actual = (await self.read([key]))[key]
            if actual != base and actual in expected:
                await self.write(key, base)
                writes[key] = base
            del self.owned[key]
            await self.save()

    async def restore(self, keys):
        writes = {}
        if self.bms.channel != "coil" and set(keys).intersection(self.bms.commands):
            keys = [k for k in keys if k not in self.bms.commands]
            try:
                await self.restore_pc(writes)
            except _ERRORS:
                self.status, self.reason = "error", "restore_pending"
                _LOGGER.warning("PC restoration pending", exc_info=True)
        # A rejected release on one register must not strand the other outputs.
        for key in sorted(
            keys,
            key=lambda k: (k not in components.HEATERS, k not in components.DIRECT),
        ):
            try:
                if key == bms.COIL and self.bms.channel == "coil" and self.bms.journal:
                    await self.bms.release(writes)
                values = self.owned[key]
                base = values[0]
                actual = (await self.read([key]))[key]
                if actual != base and actual in values[1:]:
                    await self.write(key, base)
                    writes[key] = base
                del self.owned[key]
                if key == bms.COIL and self.bms.channel == "coil":
                    self.bms.journal = {}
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

    def defrost_active(self, raw, now):
        return defrost.signal(
            self.hass, self.entry.options, now, raw, self.heater_types
        )

    def backup(self, raw, now, active):
        mode = self.targets["hvac_mode"]
        key = (
            "target_temperature_low"
            if mode == HVACMode.HEAT_COOL
            else "target_temperature"
        )
        heating = mode in (HVACMode.AUTO, HVACMode.HEAT, HVACMode.HEAT_COOL)
        return self.trim.plan(
            self.hass,
            self.entry.options,
            now,
            raw,
            target=self.targets[key] if heating else None,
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
            **dict.fromkeys(
                self.managed_overrides | self.owned.keys(), components.AUTO
            ),
        }

    def check(self, raw, now):
        if (
            not self.runtime.fast.last_update_success
            or not self.runtime.slow.last_update_success
        ):
            return "communication"
        if self.blocked():
            return "manual"
        if not self.direct_configured:
            return "no_direct_outputs"
        return guard(self.native_view(raw, defrost_only=self.defrost_active(raw, now)))

    async def verify(self, raw, key, value):
        fresh = await self.read(
            [
                *ALARMS,
                *OVERRIDES,
                "unit_status",
                "unit_cool_heat_mode",
                "fans_running",
                *components.PERMITS,
                *(
                    self.bms.extra
                    if key in self.bms.commands and self.bms.enabled
                    else ()
                ),
            ]
        )
        now = time()
        live = {**self.raw(), **fresh}
        backup = components.HEATERS.get(key) in self.resistive
        active = self.defrost_active(live, now)
        if active and not backup and value != components.AUTO:
            raise ValueError("defrost_started")
        if self.runtime.panel and not self.runtime.panel.last_update_success:
            raise ValueError("panel_unavailable")
        if guard(
            self.native_view(
                live, defrost_only=active and (backup or value == components.AUTO)
            )
        ):
            raise ValueError("native_interlock")
        if (
            fresh[key] != raw[key]
            or fresh["unit_cool_heat_mode"] != raw["unit_cool_heat_mode"]
        ):
            raise ValueError("actuator_or_direction_changed")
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
        elif value != components.AUTO and components.permit_changed(
            key, raw, fresh, self.heaters
        ):
            raise ValueError("permit_changed")
        if key in self.bms.commands and self.bms.enabled and value:
            self.bms.verify_start(self.bms.view(fresh))
        if self.hint and self.hint["expires_at"] <= time():
            raise ValueError("expired_plan")

    async def apply(self, raw, changes, *, release=frozenset()):
        writes = {}
        try:
            await self.write_changes(raw, changes, writes, release=release)
        except _ERRORS:
            if writes:
                await self.record(
                    "cycle", raw, writes=writes, decision=self.last_decision
                )
            raise
        return writes

    async def write_changes(self, raw, changes, writes, *, release=frozenset()):
        if any(not _allowed(k, v) for k, v in changes.items()):
            raise ValueError("invalid_actuator_command")
        snapshot = raw.copy()
        for key, value in changes.items():
            if raw[key] == value:
                if key in release and key in self.owned:
                    del self.owned[key]
                    await self.save()
                elif key not in release and key not in self.owned:
                    self.owned[key] = [int(raw[key]), value]
                    await self.save()
                continue
            await self.verify(snapshot, key, value)
            base = self.owned[key][0] if key in self.owned else int(raw[key])
            # Journal both sides of an ambiguous write before touching Modbus.
            self.owned[key] = [base, value, raw[key]]
            await self.save()
            if key in self.bms.commands and self.bms.enabled:
                # The durable journal write can yield for a full PLC scan.
                live = await self.bms.read()
                if live[key] != raw[key]:
                    raise ValueError("bms_override_changed")
                self.bms.verify_start(live)
            await self.write(key, value)
            writes[key] = snapshot[key] = value
            if key in release:
                del self.owned[key]
            else:
                self.owned[key] = [base, value]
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
                    **(
                        {
                            f"bms_phase_{self.bms.phase}": True,
                            f"bms_request_{self.bms.request}": True,
                        }
                        if self.bms.enabled
                        else {}
                    ),
                },
                "autopilot": (sample or {}).get("autopilot", self.advice()),
                "outcome": {
                    "status": self.control_status,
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
            self.next_cycle = time() + RETRY_SECONDS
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
            "unit_not_running",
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
            raw.update(await self.read(OVERRIDES))
        if direct or any(t in defrost.PUMPS for t in self.heater_types.values()):
            raw.update(
                await self.read(
                    [
                        *components.PERMITS,
                        *ALARMS,
                        "unit_status",
                        "fans_running",
                        "unit_cool_heat_mode",
                    ]
                )
            )
        # Reconcile a reboot or an interrupted write against live overrides.
        if self.bms.enabled or self.bms.journal:
            raw.update(await self.read(self.bms.points))
        planning = self.reconcile(raw, resume) or planning
        return raw, self.check(raw, now), planning

    def reconcile(self, raw, resume):
        if resume or self.status == "off":
            for key, values in list(self.owned.items()):
                if (
                    key in self.bms.commands
                    and self.bms.channel != "coil"
                    and self.bms.journal
                ):
                    continue
                if raw[key] == values[0]:
                    del self.owned[key]
                    if key == bms.COIL and not (
                        self.bms.enabled and self.bms.matches(raw)
                    ):
                        self.bms.journal = {}
                elif len(values) == 3 and raw[key] == values[2]:
                    self.owned[key] = [values[0], values[2]]
            return True
        return False

    def forecast(self, linked_plan, now):
        rows = next(
            (runner.current_forecast for runner, _ in self.mapped() if runner.active),
            [],
        )
        slots = quarter_forecast(rows, linked_plan, now)
        return (
            linked.allocate(self.hass, self.entry.entry_id, slots)
            if linked_plan
            else slots
        )

    def publish_offer(self, plan, slots):
        linked.publish(
            self.hass, self.entry.entry_id, plan, slots if self.thermal_control else []
        )

    async def solve(self, sample, plan):
        decision, model = await self.hass.async_add_executor_job(
            decide, sample, self.model
        )
        if linked.changed(plan, linked.current(self.hass)):
            self.next_cycle = 0
            return None, []
        if model:
            self.model = model
        flexibility = decision.pop("flexibility", [])
        return decision, flexibility

    def expire_hint(self, now):
        if self.hint and now >= self.hint["expires_at"]:
            self.clear_hint()
            return True
        return False

    async def plan_cycle(self, sample, linked_plan, reason, active, planning):
        if reason:
            return {"hold": True, "reason": reason}, []
        if active:
            return {"reason": "defrost"}, []
        if not planning:
            return self.last_decision, []
        return await self.solve(sample, linked_plan)

    async def cycle(self, force):
        if self.targets.get("hvac_mode") == HVACMode.OFF:
            await self._apply_hvac_off()
            self.next_cycle = time() + RETRY_SECONDS
            return
        now = time()
        force = self.expire_hint(now) or force
        linked_plan = linked.current(self.hass)
        raw, reason, planning = await self.observe(
            force or linked.changed(self.applied_plan, linked_plan), now
        )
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
            self.bms.view(raw) if self.bms.enabled else raw,
            self.targets,
            previous=self.last_decision,
            coil_type=self.heater_types.get(defrost.COIL),
            profile=self.profile,
            meters=meters,
            hint={**self.hint, **linked_plan.advice()} if linked_plan else self.hint,
            forecast=self.forecast(linked_plan, now),
        )
        if self.bms.enabled:
            mono = monotonic()
            sample["pump_min_run_remaining_s"] = self.bms.remaining_min_run(mono)
            sample["pump_min_off_remaining_s"] = self.bms.remaining_min_off(mono)
        planning = planning or ventilation_changed(sample, self.last_decision)
        if "window_entity" in self.entry.options and sample["window_open"] is None:
            reason = reason or "window_unavailable"
        reason = reason or sample_fault(sample)
        decision, flexibility = await self.plan_cycle(
            sample, linked_plan, reason, active, planning
        )
        if decision is None:
            return
        if planning:
            self.applied_plan = linked_plan
        self.last_decision = decision
        self.reason = decision["reason"]
        if decision.get("hold"):
            self.clear_hint()
            writes = await self.handback(self.reason)
            self.trim.last = None
        else:
            self.status = "active"
            writes = await self.dispatch(raw, sample, active=active)
            if planning:
                self.publish_offer(linked_plan, flexibility)
            self.trim.observe(active, now, raw, self.last_decision)
            decision = self.last_decision
        if planning or self.status != "active":
            self.next_cycle = now + (
                PLAN_SECONDS if self.status == "active" else RETRY_SECONDS
            )
            await self.save()
        if writes.keys() & bms.SELECTION.keys():
            self.next_cycle = 0
        await self.record(
            "cycle" if planning or reason else "sample",
            raw,
            sample=sample,
            decision=decision,
            writes=writes,
            meters=meters,
        )

    async def dispatch(self, raw, sample, *, active):
        decision = self.last_decision
        if not active:
            _validate_plan(sample, decision)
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
        if not active:
            diagnostics.update(
                flow_diagnostics(
                    sample,
                    decision["fan_gear"],
                    direct.get(MIXER),
                    supply_speed=decision.get("supply_speed"),
                    wet_speed=decision.get("return_speed"),
                )
            )
        off = {k: 0 for k, v in backup.items() if not v}
        direct.update(backup)
        managed = self.bms.enabled or bool(self.bms.journal)
        if self.bms.channel != "coil":
            direct = {
                k: v
                for k, v in direct.items()
                if not k.startswith(("heat_pump_", "heating_cooling_"))
            }
        elif managed:
            direct.pop(bms.COIL, None)
        release = {
            k: self.owned[k][0]
            for k in self.owned
            if k in components.DIRECT
            and k not in direct
            and not (managed and k in self.bms.commands)
        }
        decision = {
            **{
                k: decision[k]
                for k in (
                    "temperature",
                    "humidity",
                    "fan_gear",
                    "supply_speed",
                    "return_speed",
                    "pump_on",
                    "reason",
                    "diagnostics",
                )
                if k in decision
            },
            **direct,
            **diagnostics,
        }
        self.last_decision = decision
        writes = await self.apply(
            raw, {**off, **release, **direct}, release=frozenset(release)
        )
        if managed:
            if active or not self.bms.enabled:
                if any(k in self.owned for k in self.bms.commands):
                    writes.update(await self.restore(self.bms.commands))
            else:
                await self.bms.step(raw, sample, decision, writes)
                for key in self.bms.commands:
                    if key in self.owned:
                        decision[key] = self.owned[key][1]
        if self.hint and not self.thermal_control:
            self.clear_hint()
        return writes
