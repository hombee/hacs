"""Climate entity for the Hombee Air unit.

The unit's programs map to climate presets (off, economy, comfort, comfort+,
manual). Home Assistant only allows built-in HVAC modes, so Hombee Air exposes
its user-facing program choice through presets and keeps HVAC mode as the
internal auto/off operating state. While Intelligence is enabled, comfort controls edit
local objectives. Otherwise they edit the active program's register pair.
"""

from __future__ import annotations

from time import monotonic
from typing import Any, ClassVar

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN,
    FAN_MODE_TO_GEAR,
    GEAR_TO_FAN_MODE,
    HAI_FAN_MODES,
    HAI_HVAC_MODES,
    KEY_AUTO_SEASON,
    KEY_COOLING_DEMAND,
    KEY_CURRENT_FAN_GEAR,
    KEY_CURRENT_HUMIDITY_SETPOINT,
    KEY_CURRENT_PROGRAM,
    KEY_CURRENT_TEMPERATURE_SETPOINT,
    KEY_DRYING_DEMAND,
    KEY_FANS_RUNNING,
    KEY_HEATING_DEMAND,
    KEY_PROGRAM_MODE,
    KEY_ROOM_HUMIDITY,
    KEY_ROOM_TEMPERATURE,
    KEY_SEASON_SOURCE,
    KEY_UNIT_SEASON_BMS,
    NATIVE_FAN_MODES,
    NATIVE_HVAC_MODES,
    OPTIMISTIC_HOLD_SECONDS,
    PRESET_COMFORT,
    PRESET_OFF,
    PRESET_SETPOINTS,
    PRESET_STANDBY,
    PRESET_TO_PROGRAM,
    PROGRAM_OFF,
    PROGRAM_TO_PRESET,
    PresetSetpoints,
)
from .coordinator import (
    HombeeAirConfigEntry,
    HombeeAirCoordinator,
    HombeeAirRuntime,
)
from .entity import device_info
from .intelligence.ventilation import PEOPLE
from .modbus_client import HombeeAirModbusError
from .registers import REGISTERS_BY_KEY, HombeeAirRegister


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HombeeAirConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Sets up the climate entity for one Hombee Air unit."""
    async_add_entities([HombeeAirClimate(entry.runtime_data, entry.title)])


class HombeeAirClimate(CoordinatorEntity[HombeeAirCoordinator], ClimateEntity):
    """Native climate device backed by the unit's Modbus registers."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_translation_key = "air_climate"
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = 0.1
    _attr_min_temp = 5.0
    _attr_max_temp = 35.0
    _attr_min_humidity = 0
    _attr_max_humidity = 100
    _attr_target_humidity_step = 1
    _attr_hvac_modes: ClassVar[list[HVACMode]] = list(NATIVE_HVAC_MODES)
    _attr_fan_modes: ClassVar[list[str]] = list(NATIVE_FAN_MODES)
    _attr_preset_modes: ClassVar[list[str]] = list(PRESET_TO_PROGRAM)
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TARGET_HUMIDITY
        | ClimateEntityFeature.FAN_MODE
        | ClimateEntityFeature.PRESET_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(self, runtime: HombeeAirRuntime, title: str) -> None:
        super().__init__(runtime.fast)
        self._runtime = runtime
        self._optimistic: dict[str, int] = {}
        self._optimistic_deadlines: dict[str, float] = {}
        self._last_active_program = PRESET_TO_PROGRAM[PRESET_COMFORT]
        self._last_hai_hvac_mode = HVACMode.AUTO
        self._last_native_hvac_mode = HVACMode.AUTO
        self._last_non_bms_season_source = 0
        self._attr_unique_id = f"{DOMAIN}_{runtime.slug}_climate"
        self._attr_device_info = device_info(runtime.slug, title)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self._runtime.slow.async_add_listener(self._handle_coordinator_update)
        )

        if control := self._runtime.intelligence:
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass, control.signal, self._handle_coordinator_update
                )
            )

    @property
    def _local(self):
        control = self._runtime.intelligence
        return control if control and control.enabled else None

    @property
    def min_humidity(self):
        return self._attr_min_humidity

    @property
    def max_humidity(self):
        return 80 if self._local else self._attr_max_humidity

    @property
    def available(self) -> bool:
        return (
            self._runtime.fast.last_update_success
            and self._runtime.slow.last_update_success
        )

    @property
    def native_current_temperature(self) -> float | None:
        lead = self._raw("temperature_lead_sensor")
        if self._local and lead == 0:
            return (
                self._numeric("return_temperature")
                if self._raw("return_temperature") != -32768
                else None
            )
        if lead in (0, 1):
            return self._regulation_value(
                "temp_to_regulation",
                "supply_temperature" if lead == 0 else "return_temperature",
            )
        return self._numeric(KEY_ROOM_TEMPERATURE)

    @property
    def current_humidity(self) -> float | None:
        if self._raw("humidity_lead_sensor") == 0:
            return self._regulation_value("hum_to_regulation", "return_humidity")
        return self._numeric(KEY_ROOM_HUMIDITY)

    def _regulation_value(self, key: str, fallback: str) -> float | None:
        """Prefer the controller feedback, retaining real zero readings."""
        for source in (key, fallback):
            if (
                self._raw(source) != -32768
                and (value := self._numeric(source)) is not None
            ):
                return value
        return None

    def _uses_temperature_range(self) -> bool:
        if self.hvac_mode != HVACMode.HEAT_COOL:
            return False
        if self._local:
            return True
        preset = self._active_preset()
        return preset is not None and len(preset.temperature_keys) == 2

    @property
    def native_target_temperature(self) -> float | None:
        if self._uses_temperature_range() or self.hvac_mode == HVACMode.FAN_ONLY:
            return None
        if control := self._local:
            return control.temperature_goal
        return self._numeric(KEY_CURRENT_TEMPERATURE_SETPOINT)

    @property
    def native_target_temperature_low(self) -> float | None:
        if not self._uses_temperature_range():
            return None
        if control := self._local:
            return control.targets["target_temperature_low"]
        preset = self._active_preset()
        if preset is None or len(preset.temperature_keys) != 2:
            return None
        return self._numeric(preset.temperature_keys[0])

    @property
    def native_target_temperature_high(self) -> float | None:
        if not self._uses_temperature_range():
            return None
        if control := self._local:
            return control.targets["target_temperature_high"]
        preset = self._active_preset()
        if preset is None or len(preset.temperature_keys) != 2:
            return None
        return self._numeric(preset.temperature_keys[1])

    @property
    def target_humidity(self) -> float | None:
        if control := self._local:
            return control.targets["target_humidity"]
        return self._numeric(KEY_CURRENT_HUMIDITY_SETPOINT)

    @property
    def hvac_modes(self) -> list[HVACMode]:
        return list(HAI_HVAC_MODES) if self._local else list(NATIVE_HVAC_MODES)

    def _native_hvac_mode(self) -> HVACMode | None:
        program = self._program()
        if program is None:
            return None
        if program == PROGRAM_OFF:
            return HVACMode.OFF
        if self._raw(KEY_AUTO_SEASON) == 1:
            return HVACMode.HEAT_COOL
        if self._raw(KEY_SEASON_SOURCE) == 1:
            season = self._raw(KEY_UNIT_SEASON_BMS)
            if season in (0, 1):
                return HVACMode.HEAT if season == 1 else HVACMode.COOL
        return HVACMode.AUTO

    @property
    def hvac_mode(self) -> HVACMode | None:
        if control := self._local:
            configured = control.targets.get("hvac_mode", HVACMode.AUTO.value)
            if configured == HVACMode.OFF or self._program() == PROGRAM_OFF:
                return HVACMode.OFF
            return HVACMode(configured)
        return self._native_hvac_mode()

    @property
    def hvac_action(self) -> HVACAction | None:
        program = self._program()
        if program is None:
            return None
        if program == PROGRAM_OFF:
            return HVACAction.OFF
        if self._flag(KEY_HEATING_DEMAND) or (
            self._flag("do_heat_cool_com_dout_val")
            and self._flag("do_heat_cool_heat_dout_val")
        ):
            return HVACAction.HEATING
        if self._flag(KEY_COOLING_DEMAND) or (
            self._flag("do_heat_cool_com_dout_val")
            and self._flag("do_heat_cool_cool_dout_val")
        ):
            return HVACAction.COOLING
        demand_actions = (
            (KEY_DRYING_DEMAND, HVACAction.DRYING),
            (KEY_FANS_RUNNING, HVACAction.FAN),
        )
        for key, action in demand_actions:
            if self._flag(key):
                return action
        return HVACAction.IDLE

    @property
    def preset_modes(self) -> list[str]:
        return list(PEOPLE) if self._local else self._attr_preset_modes

    @property
    def preset_mode(self) -> str | None:
        if control := self._local:
            return control.current_profile
        program = self._program()
        if program in PROGRAM_TO_PRESET:
            return PROGRAM_TO_PRESET[program]
        resolved = self._raw(KEY_CURRENT_PROGRAM)
        if isinstance(resolved, int) and resolved in PROGRAM_TO_PRESET:
            return PROGRAM_TO_PRESET[resolved]
        return None

    @property
    def supported_features(self) -> ClimateEntityFeature:
        features = (
            ClimateEntityFeature.FAN_MODE
            | ClimateEntityFeature.PRESET_MODE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )
        if not self._local and self.preset_mode == PRESET_STANDBY:
            # Standby has independent start/stop thresholds, not a single target.
            return features
        features |= ClimateEntityFeature.TARGET_HUMIDITY
        if self._uses_temperature_range():
            features |= ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        elif self.hvac_mode != HVACMode.FAN_ONLY:
            features |= ClimateEntityFeature.TARGET_TEMPERATURE
        return features

    @property
    def fan_modes(self) -> list[str]:
        return list(HAI_FAN_MODES) if self._local else list(NATIVE_FAN_MODES)

    @property
    def fan_mode(self) -> str | None:
        if control := self._local:
            return str(control.targets["fan_mode"])
        # The fan control edits the selected program's configured gear. CurrFanGear
        # is independent feedback and can still describe the previous program.
        mode = self.preset_mode
        if mode is None:
            return self._gear_mode(self._raw(KEY_CURRENT_FAN_GEAR))
        if mode == PRESET_OFF:
            return None
        preset = PRESET_SETPOINTS.get(mode)
        if preset is not None:
            gear = self._gear_mode(self._raw(preset.fan_gear_key))
            if gear is not None:
                return gear
            if self._raw(KEY_CURRENT_PROGRAM) != PRESET_TO_PROGRAM[mode]:
                return None
        return self._gear_mode(self._raw(KEY_CURRENT_FAN_GEAR))

    @staticmethod
    def _gear_mode(raw: int | bool | None) -> str | None:
        if isinstance(raw, int) and not isinstance(raw, bool):
            return GEAR_TO_FAN_MODE.get(raw)
        return None

    def _heating_active(self) -> bool:
        return self._flag(KEY_HEATING_DEMAND) or (
            self._flag("do_heat_cool_com_dout_val")
            and self._flag("do_heat_cool_heat_dout_val")
        )

    def _cooling_active(self) -> bool:
        return self._flag(KEY_COOLING_DEMAND) or (
            self._flag("do_heat_cool_com_dout_val")
            and self._flag("do_heat_cool_cool_dout_val")
        )

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if control := self._local:
            if hvac_mode not in HAI_HVAC_MODES:
                raise HomeAssistantError(f"Unsupported HVAC mode: {hvac_mode}")
            if hvac_mode != HVACMode.OFF:
                self._last_hai_hvac_mode = hvac_mode
            await control.async_set_target("hvac_mode", hvac_mode)
            return
        if hvac_mode not in NATIVE_HVAC_MODES:
            raise HomeAssistantError(f"Unsupported HVAC mode: {hvac_mode}")
        if hvac_mode == HVACMode.OFF:
            await self._write_program(PROGRAM_OFF)
            return
        await self._async_set_native_hvac_mode(hvac_mode)

    def _native_mode_writes(self, hvac_mode: HVACMode) -> list[tuple[str, int]]:
        if hvac_mode in (HVACMode.HEAT, HVACMode.COOL):
            current_source = self._raw(KEY_SEASON_SOURCE)
            if isinstance(current_source, int) and current_source in (0, 2, 3, 4):
                self._last_non_bms_season_source = current_source
        if hvac_mode == HVACMode.HEAT:
            if self._cooling_active():
                raise HomeAssistantError(
                    "Cannot switch to heating while cooling is active"
                )
            return [
                (KEY_AUTO_SEASON, 0),
                (KEY_UNIT_SEASON_BMS, 1),
                (KEY_SEASON_SOURCE, 1),
            ]
        if hvac_mode == HVACMode.COOL:
            if self._heating_active():
                raise HomeAssistantError(
                    "Cannot switch to cooling while heating is active"
                )
            return [
                (KEY_AUTO_SEASON, 0),
                (KEY_UNIT_SEASON_BMS, 0),
                (KEY_SEASON_SOURCE, 1),
            ]
        if hvac_mode == HVACMode.HEAT_COOL:
            return [(KEY_AUTO_SEASON, 1)]
        updates = [(KEY_AUTO_SEASON, 0)]
        if self._raw(KEY_SEASON_SOURCE) == 1:
            if self._heating_active() or self._cooling_active():
                raise HomeAssistantError(
                    "Cannot change season source while heating or cooling is active"
                )
            updates.append((KEY_SEASON_SOURCE, self._last_non_bms_season_source))
        return updates

    async def _async_set_native_hvac_mode(self, hvac_mode: HVACMode) -> None:
        updates = self._native_mode_writes(hvac_mode)
        if self._program() == PROGRAM_OFF:
            updates.append((KEY_PROGRAM_MODE, self._last_active_program))
        optimistic: dict[str, int] = {}
        writes: list[tuple[HombeeAirRegister, int]] = []
        for key, raw_val in updates:
            if self._raw(key) != raw_val:
                optimistic[key] = raw_val
                writes.append((REGISTERS_BY_KEY[key], raw_val))
        self._last_native_hvac_mode = hvac_mode
        if writes:
            await self._write_optimistic(optimistic, writes)

    async def async_turn_on(self) -> None:
        target_mode = (
            self._last_hai_hvac_mode if self._local else self._last_native_hvac_mode
        )
        await self.async_set_hvac_mode(target_mode)

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        if control := self._local:
            await control.async_set_target("profile", preset_mode)
            return
        program = PRESET_TO_PROGRAM.get(preset_mode)
        if program is None:
            raise HomeAssistantError(f"Unknown mode: {preset_mode}")
        await self._write_program(program)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        if (requested_mode := kwargs.get(ATTR_HVAC_MODE)) is not None:
            await self.async_set_hvac_mode(HVACMode(requested_mode))
        low = kwargs.get(ATTR_TARGET_TEMP_LOW)
        high = kwargs.get(ATTR_TARGET_TEMP_HIGH)
        if low is not None or high is not None:
            if control := self._local:
                eff_low = (
                    control.targets["target_temperature_low"]
                    if low is None
                    else float(low)
                )
                eff_high = (
                    control.targets["target_temperature_high"]
                    if high is None
                    else float(high)
                )
                await control.async_set_temperature_range(eff_low, eff_high)
                return
            preset = self._require_active_preset()
            if len(preset.temperature_keys) != 2:
                raise HomeAssistantError(
                    "This program has no dual temperature range to change"
                )
            eff_low = (
                self._numeric(preset.temperature_keys[0]) if low is None else float(low)
            )
            eff_high = (
                self._numeric(preset.temperature_keys[1])
                if high is None
                else float(high)
            )
            if eff_low is not None and eff_high is not None and eff_low > eff_high:
                raise HomeAssistantError(
                    "Lower target temperature cannot exceed upper target temperature"
                )
            writes: list[tuple[HombeeAirRegister, int]] = []
            optimistic: dict[str, int] = {}
            for key, value in (
                (preset.temperature_keys[0], low),
                (preset.temperature_keys[1], high),
            ):
                if value is not None:
                    register = REGISTERS_BY_KEY[key]
                    raw = register.encode_numeric(float(value))
                    writes.append((register, raw))
                    optimistic[key] = raw
            if writes:
                await self._write_optimistic(optimistic, writes)
            return
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return
        if control := self._local:
            await control.async_set_target("target_temperature", temperature)
            return
        preset = self._require_active_preset()
        await self._write_setpoints(preset.temperature_keys, temperature)

    async def async_set_humidity(self, humidity: int) -> None:
        if control := self._local:
            await control.async_set_target("target_humidity", humidity)
            return
        preset = self._require_active_preset()
        await self._write_setpoints(preset.humidity_keys, humidity)

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        if control := self._local:
            if fan_mode not in HAI_FAN_MODES:
                raise HomeAssistantError(f"Unknown fan mode: {fan_mode}")
            await control.async_set_target("fan_mode", fan_mode)
            return
        gear = FAN_MODE_TO_GEAR.get(fan_mode)
        if gear is None:
            raise HomeAssistantError(f"Unknown fan mode: {fan_mode}")
        preset = self._require_active_preset()
        register = REGISTERS_BY_KEY[preset.fan_gear_key]
        await self._write_optimistic(
            {register.key: gear},
            [(register, gear)],
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        self._prune_optimistic()
        program = self._program()
        if program is not None and program != PROGRAM_OFF:
            self._last_active_program = program
        source = self._raw(KEY_SEASON_SOURCE)
        if isinstance(source, int) and source in (0, 2, 3, 4):
            self._last_non_bms_season_source = source
        mode = self.hvac_mode
        if mode is not None and mode != HVACMode.OFF:
            if self._local:
                self._last_hai_hvac_mode = mode
            else:
                self._last_native_hvac_mode = mode
        self.async_write_ha_state()

    async def _write_program(self, program: int) -> None:
        register = REGISTERS_BY_KEY[KEY_PROGRAM_MODE]
        await self._write_optimistic({KEY_PROGRAM_MODE: program}, [(register, program)])

    async def _write_setpoints(self, keys: tuple[str, ...], value: float) -> None:
        if not keys:
            raise HomeAssistantError("This program has no shared setpoint to change")
        writes: list[tuple[HombeeAirRegister, int]] = []
        optimistic: dict[str, int] = {}
        for key in keys:
            register = REGISTERS_BY_KEY[key]
            raw = register.encode_numeric(value)
            writes.append((register, raw))
            optimistic[key] = raw
        readback_key = (
            KEY_CURRENT_TEMPERATURE_SETPOINT
            if keys[0].endswith("temperature_setpoint")
            else KEY_CURRENT_HUMIDITY_SETPOINT
        )
        optimistic[readback_key] = REGISTERS_BY_KEY[readback_key].encode_numeric(value)
        await self._write_optimistic(optimistic, writes)

    async def _write_optimistic(
        self,
        optimistic: dict[str, int],
        writes: list[tuple[HombeeAirRegister, int]],
    ) -> None:
        if self._runtime.plc_writes_blocked:
            raise HomeAssistantError(
                "Cannot write controller parameters while "
                "Hombee Air Intelligence is enabled"
            )
        self._optimistic.update(optimistic)
        expires_at = monotonic() + OPTIMISTIC_HOLD_SECONDS
        for key in optimistic:
            self._optimistic_deadlines[key] = expires_at
        self.async_write_ha_state()
        try:
            for register, raw in writes:
                await self._runtime.async_write(register, raw)
        except HombeeAirModbusError as error:
            for key in optimistic:
                self._optimistic.pop(key, None)
                self._optimistic_deadlines.pop(key, None)
            self.async_write_ha_state()
            raise HomeAssistantError(str(error)) from error

    def _active_preset(self) -> PresetSetpoints | None:
        preset_mode = self.preset_mode
        if preset_mode is None or preset_mode == PRESET_OFF:
            return None
        return PRESET_SETPOINTS.get(preset_mode)

    def _require_active_preset(self) -> PresetSetpoints:
        preset = self._active_preset()
        if preset is None:
            raise HomeAssistantError("Select an active mode before changing setpoints")
        return preset

    def _raw(self, key: str) -> int | bool | None:
        self._prune_optimistic_key(key)
        if key in self._optimistic:
            return self._optimistic[key]
        return self._runtime.raw_value(key)

    def _numeric(self, key: str) -> float | None:
        raw = self._raw(key)
        register = REGISTERS_BY_KEY[key]
        if not isinstance(raw, int) or raw == register.unavailable_raw_value:
            return None
        value = register.decode_numeric(raw)
        if register.precision is not None:
            return round(value, register.precision)
        return value

    def _program(self) -> int | None:
        raw = self._raw(KEY_PROGRAM_MODE)
        return raw if isinstance(raw, int) else None

    def _flag(self, key: str) -> bool:
        return bool(self._raw(key))

    def _prune_optimistic(self) -> None:
        for key in tuple(self._optimistic):
            self._prune_optimistic_key(key)

    def _prune_optimistic_key(self, key: str) -> None:
        if key not in self._optimistic:
            self._optimistic_deadlines.pop(key, None)
            return
        if self._runtime.raw_value(key) == self._optimistic[key]:
            self._clear_optimistic_key(key)
            return
        deadline = self._optimistic_deadlines.get(key)
        if deadline is not None and monotonic() >= deadline:
            self._clear_optimistic_key(key)

    def _clear_optimistic_key(self, key: str) -> None:
        self._optimistic.pop(key, None)
        self._optimistic_deadlines.pop(key, None)
