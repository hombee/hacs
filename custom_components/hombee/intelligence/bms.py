"""Reversible coil sequencing under the Air controller's single writer lock."""

from time import monotonic

from ..registers import REGISTERS_BY_KEY
from . import components, defrost
from .options import bms_enabled, bms_policy, selected_outputs
from .pump import command_step, live_demand
from .ventilation import live_mix, supply_flow

COIL = "heating_cooling_manual_override"
SOURCE = "season_source"
SEASON = "unit_season_bms"
WINTER = "unit_cool_heat_mode"
OUTPUT = "ao_heat_cool_aout_val"
START = "do_heat_cool_com_dout_val"
HEAT = "do_heat_cool_heat_dout_val"
COOL = "do_heat_cool_cool_dout_val"
AUTO_SEASON = "auto_season"
TRANSITION = "unit_season_transition_period_unlock"
EXTRA = (SOURCE, SEASON, AUTO_SEASON, TRANSITION, OUTPUT, "outdoor_temperature")
POINTS = (*EXTRA, COIL, WINTER, START, HEAT, COOL)
SELECTION = {
    SOURCE: range(5),
    SEASON: range(2),
    AUTO_SEASON: range(2),
    TRANSITION: range(2),
}
_RESTORE_ORDER = (SOURCE, SEASON, AUTO_SEASON, TRANSITION)


def neutral(raw):
    return all(raw.get(key) == 0 for key in (COIL, START, HEAT, COOL, OUTPUT))


def aligned(raw, heat):
    return (
        raw.get(SOURCE) == 1
        and raw.get(SEASON) == heat
        and raw.get(WINTER) == heat
        and raw.get(AUTO_SEASON) == 0
        and raw.get(TRANSITION) == 0
    )


def running_in_direction(raw, heat):
    return (
        raw.get(START) == 1
        and raw.get(HEAT) == heat
        and raw.get(COOL) == (not heat)
        and 0 < raw.get(OUTPUT, 0) <= 1000
    )


def running(raw, heat):
    return running_in_direction(raw, heat) and 0 < raw[COIL] <= 100


def allowed(raw, options, heat):
    outdoor = raw["outdoor_temperature"] / 10
    policy = bms_policy(options)
    if heat:
        return policy in ("auto", "heat_only") and -25 <= outdoor <= 35
    return policy in ("auto", "cool_only") and (
        options.get("bms_cooling_min_outdoor_c", 5) <= outdoor <= 48
    )


def demand(sample, plan, options, heat):
    outdoor = (
        live_mix(sample, plan) if "mix_damper" in selected_outputs(options) else None
    )
    load = live_demand(sample, plan, supply_flow(sample, plan["fan_gear"]), outdoor)
    if load is None:
        delta = outdoor.delta_t if outdoor else 0
        error = plan["temperature"] - sample["temperature"] - delta
        load = round(min(100, max(0, (error if heat else -error) * 50)))
    return load


class Changeover:
    """NO4, NO7 and NO8 are feedback only. Never change season under load."""

    def __init__(self, unit):
        self.unit = unit
        self.journal = {}
        self.phase = "disabled"
        self.request = "off"
        self.off_since = self.run_since = None
        self.direction = None
        self.feedback = {}

    @property
    def options(self):
        return self.unit.entry.options

    @property
    def enabled(self):
        return (
            bms_enabled(self.options)
            and "heating_cooling" in selected_outputs(self.options)
            and self.unit.heater_types.get(defrost.COIL) in defrost.PUMPS
        )

    def load(self, journal):
        if (
            not isinstance(journal, dict)
            or not journal
            or not journal.keys() <= SELECTION.keys()
        ):
            return
        loaded = {}
        for key, values in journal.items():
            if (
                not isinstance(values, list)
                or len(values) not in (2, 3)
                or not all(type(v) is int and v in SELECTION[key] for v in values)
            ):
                return
            loaded[key] = values
        self.journal = loaded

    def snapshot(self):
        raw = self.feedback if self.journal else self.unit.raw()
        status = {"phase": self.phase, "requestedMode": self.request}
        for name, key in (
            ("start", START),
            ("heat", HEAT),
            ("cool", COOL),
            ("winter", WINTER),
        ):
            if raw.get(key) in (0, 1):
                status[name] = bool(raw[key])
        for name, key in (
            ("source", SOURCE),
            ("seasonBms", SEASON),
            ("override", COIL),
        ):
            if key in raw:
                status[name] = int(raw[key])
        if OUTPUT in raw:
            status["outputPercent"] = raw[OUTPUT] / 10
        return status

    async def read(self):
        self.feedback = {}
        self.feedback = await self.unit.read(POINTS)
        return self.feedback

    def matches(self, raw):
        return all(raw[k] in values[1:] for k, values in self.journal.items())

    async def select(self, key, value, writes, *, restoring=False):
        """One narrow write path for BMS season and conflict registers."""
        if key not in SELECTION or value not in SELECTION[key]:
            raise ValueError("invalid_bms_selection")
        old = self.journal.get(key, [int(self.feedback[key]), int(self.feedback[key])])
        self.journal[key] = [old[0], value, int(self.feedback[key])]
        await self.unit.save()
        fresh = await self.read()
        if not neutral(fresh) or fresh[key] != self.journal[key][2]:
            raise ValueError("bms_not_neutral")
        if (
            not restoring
            and key in (SOURCE, SEASON)
            and self.request in ("heat", "cool")
            and (
                fresh[AUTO_SEASON]
                or fresh[TRANSITION]
                or not allowed(fresh, self.options, self.request == "heat")
            )
        ):
            raise ValueError("bms_season_inhibited")
        await self.unit.runtime.client.async_write(REGISTERS_BY_KEY[key], value)
        writes[key] = value
        if (await self.read())[key] != value:
            raise ValueError("bms_write_unconfirmed")
        self.journal[key] = [old[0], value]
        await self.unit.save()
        await self.unit.runtime.slow.async_request_refresh()

    async def stop(self, raw, writes):
        self.direction = self.run_since = self.off_since = None
        unit = self.unit
        base = unit.owned[COIL][0] if COIL in unit.owned else int(raw[COIL])
        if raw[COIL] == 0:
            if COIL not in unit.owned:
                unit.owned[COIL] = [base, 0]
                await unit.save()
            return
        unit.owned[COIL] = [base, 0, int(raw[COIL])]
        await unit.save()
        if (await self.read())[COIL] != raw[COIL]:
            raise ValueError("bms_override_changed")
        await unit.write(COIL, 0)
        writes[COIL] = 0
        unit.owned[COIL] = [base, 0]
        await unit.save()
        await self.read()

    async def release(self, writes):
        """Stop first, restore pre-HAI season registers, then allow HR425 restore."""
        self.phase, self.request = "restoring", "off"
        raw = await self.read()
        await self.stop(raw, writes)
        if not neutral(self.feedback):
            raise ValueError("bms_stop_unconfirmed")
        for key in _RESTORE_ORDER:
            values = self.journal.get(key)
            if values is not None and self.feedback[key] != values[0]:
                await self.select(key, values[0], writes, restoring=True)
        fresh = await self.read()
        if not neutral(fresh) or (
            fresh[SOURCE] == 1 and fresh[WINTER] != fresh[SEASON]
        ):
            raise ValueError("bms_restore_unconfirmed")
        self.phase = "disabled"

    def requested(self, raw, sample, plan):
        error = plan["temperature"] - sample["temperature"]
        threshold = sample["comfort_band"] * (0.25 if raw[COIL] else 1)
        if abs(error) < threshold or not allowed(raw, self.options, error > 0):
            return "off"
        return "heat" if error > 0 else "cool"

    def can_run(self, raw, heat):
        return (
            aligned(raw, heat)
            and allowed(raw, self.options, heat)
            and not raw.get("msk_cool_img" if heat else "msk_heat_img")
            and not raw.get("msk_dehum_img")
            and (
                neutral(raw)
                or running(raw, heat)
                or (
                    self.phase == "taking_over"
                    and running_in_direction(raw, heat)
                    and raw.get(COIL) == components.AUTO
                )
            )
        )

    def verify_start(self, fresh):
        if (
            self.direction is None
            or not self.journal
            or not self.matches(fresh)
            or not self.can_run(fresh, self.direction)
        ):
            raise ValueError("bms_start_inhibited")

    def operating_point(self, raw, sample, plan, now):
        """Choose a single direction and an unsigned load."""
        active = raw[COIL] > 0
        heat = self.direction if active else self.request == "heat"
        if heat is None or not self.can_run(raw, heat):
            self.phase = "feedback_mismatch"
            return 0
        if active and self.run_since is None:
            self.run_since = now
        same = self.request == ("heat" if heat else "cool")
        load = demand(sample, plan, self.options, heat) if same else 0
        if not load:
            if active and now - self.run_since < self.options.get("bms_min_run_s", 300):
                self.phase = "minimum_run"
                return 1
            self.phase = "stopping" if active else "idle"
            return 0
        self.phase = "running" if active else "starting"
        self.direction = heat
        self.off_since = None
        step = command_step(sample["coil_type"] == "air_to_water")
        return components.modulate(raw, OUTPUT, load, step)

    async def _override_conflicts(self, raw, writes):
        """Clear PLC season flags that conflict with HAI control while neutral."""
        for key in (AUTO_SEASON, TRANSITION):
            if raw[key] != 0:
                self.phase = "changeover"
                await self.select(key, 0, writes)
                return True
        if self.request == "off" and raw[SOURCE] != 1:
            current_winter = int(bool(raw[WINTER]))
            self.phase = "changeover"
            if raw[SEASON] != current_winter:
                await self.select(SEASON, current_winter, writes)
            else:
                await self.select(SOURCE, 1, writes)
            return True
        return False

    async def prepare(self, raw, now, writes):
        if not neutral(raw):
            self.off_since = None
            self.phase = "waiting_for_stop"
            return False
        if self.off_since is None:
            self.off_since = now
        if await self._override_conflicts(raw, writes):
            return False
        if self.request == "off":
            self.phase = "idle"
            return False
        heat = self.request == "heat"
        if not aligned(raw, heat):
            self.phase = "changeover"
            if now - self.off_since >= self.options.get("bms_changeover_s", 300):
                if raw[SEASON] != heat:
                    await self.select(SEASON, int(heat), writes)
                elif raw[SOURCE] != 1:
                    await self.select(SOURCE, 1, writes)
                else:
                    self.phase = "waiting_for_season"
            return False
        if now - self.off_since < self.options.get("bms_min_off_s", 300):
            self.phase = "minimum_off"
            return False
        return True

    async def take_over(self, raw, sample, plan, writes):
        if any(raw[k] not in choices for k, choices in SELECTION.items()):
            raise ValueError("invalid_bms_configuration")
        self.journal = {k: [int(raw[k]), int(raw[k])] for k in SELECTION}
        req = self.requested(raw, sample, plan)
        heat = req == "heat"
        if (
            req in ("heat", "cool")
            and aligned(raw, heat)
            and running_in_direction(raw, heat)
            and raw.get(COIL) == components.AUTO
            and not sample.get("window_open")
            and components.permitted(raw, self.unit.heaters)
        ):
            self.request = req
            self.direction = heat
            self.run_since = monotonic()
            self.phase = "taking_over"
            load = demand(sample, plan, self.options, heat)
            step = command_step(sample["coil_type"] == "air_to_water")
            value = components.modulate(raw, OUTPUT, load, step)
            if value and value != raw[COIL]:
                writes.update(await self.unit.apply(raw, {COIL: value}))
            elif COIL not in self.unit.owned:
                self.unit.owned[COIL] = [int(raw[COIL]), int(raw[COIL])]
                await self.unit.save()
            self.phase = "running"
            return
        self.phase = "stopping"
        await self.stop(raw, writes)
        if COIL not in writes:
            await self.unit.save()

    def _needs_stop(self, raw, sample):
        return bool(raw[COIL]) and (
            raw[AUTO_SEASON]
            or raw[TRANSITION]
            or raw[SOURCE] != 1
            or not self.matches(raw)
            or raw[WINTER] != sample["heating_season"]
        )

    async def step(self, raw, sample, plan, writes):
        raw = {**raw, **await self.read()}
        if not self.journal:
            await self.take_over(raw, sample, plan, writes)
            return
        for key, choices in SELECTION.items():
            if key not in self.journal and raw[key] in choices:
                self.journal[key] = [int(raw[key]), int(raw[key])]
        if COIL not in self.unit.owned or raw[COIL] not in self.unit.owned[COIL][1:]:
            self.phase = "stopping"
            await self.stop(raw, writes)
            return
        self.request = self.requested(raw, sample, plan)
        if sample.get("window_open") or not components.permitted(
            raw, self.unit.heaters
        ):
            self.phase = "inhibited"
            await self.stop(raw, writes)
            return
        if self._needs_stop(raw, sample):
            self.phase = "stopping"
            await self.stop(raw, writes)
            return
        now = monotonic()
        if not raw[COIL] and not await self.prepare(raw, now, writes):
            return
        value = self.operating_point(raw, sample, plan, now)
        if not value:
            if raw[COIL]:
                await self.stop(raw, writes)
        elif value != raw[COIL]:
            await self._apply_modulation(raw, value, writes)

    async def _apply_modulation(self, raw, value, writes):
        writes.update(await self.unit.apply(raw, {COIL: value}))
        fresh = await self.read()
        # A PLC scan can lag HR425. Allow one scan for the expected
        # contacts, never a scan with the opposite contact energized.
        opposite = COOL if self.direction else HEAT
        if (
            not aligned(fresh, self.direction)
            or fresh[opposite] != 0
            or fresh[COIL] != value
            or not allowed(fresh, self.options, self.direction)
        ):
            self.phase = "feedback_mismatch"
            await self.stop(fresh, writes)
        elif running(fresh, self.direction) and self.run_since is None:
            self.run_since = monotonic()
