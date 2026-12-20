"""Binary (0/100%) reversible coil sequencing under the single writer lock."""

from time import monotonic

from ..probes import panel_values, probe_value
from ..registers import REGISTERS_BY_KEY
from . import components, defrost
from .options import CHANGEOVER_SECONDS, bms_policy
from .pump import (
    BINARY_OFF,
    BINARY_ON,
    binary_hysteresis,
    coil_inlet,
    configured_pump,
    duct_safe,
    live_demand,
)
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
# Seconds after writing HR425=100 for PLC relays (NO4 + NO7/NO8) to energize.
START_GRACE_S = 20
# HAI scheduling minima in seconds. PLC and compressor protections remain in force.
MIN_RUN = {"air_to_air": 180, "air_to_water": 300}
MIN_OFF = {"air_to_air": 180, "air_to_water": 240}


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
    return running_in_direction(raw, heat) and 0 < raw.get(COIL, 0) <= BINARY_ON


def effective_policy(options, hvac_mode=None):
    """Intersect user HVAC mode with the configured BMS safety coil policy."""
    policy = bms_policy(options)
    if hvac_mode in ("off", "fan_only") or policy == "off":
        return "off"
    if hvac_mode == "heat":
        return "heat_only" if policy in ("auto", "heat_only") else "off"
    if hvac_mode == "cool":
        return "cool_only" if policy in ("auto", "cool_only") else "off"
    return policy


def allowed(raw, options, heat, hvac_mode=None):
    outdoor = probe_value(
        "outdoor_temperature", raw.get("outdoor_temperature"), panel_values(raw)
    )
    if outdoor is None:
        return False
    policy = effective_policy(options, hvac_mode)
    if heat:
        return policy in ("auto", "heat_only") and -25 <= outdoor <= 35
    return policy in ("auto", "cool_only") and (
        options.get("bms_cooling_min_outdoor_c", 5) <= outdoor <= 48
    )


def duct_blocked(sample, plan, *, currently_on=True):
    """Return True when live duct temperature breaches the pump's safety margin."""
    outdoor = live_mix(sample, plan)
    flow = supply_flow(sample, plan["fan_gear"], plan.get("supply_speed"))
    pump = configured_pump(sample, flow)
    if pump:
        return not pump.can_run_at(
            coil_inlet(sample, outdoor),
            sample.get("supply_temperature"),
            currently_on=currently_on,
        )
    # A commissioned inlet still protects the coil on sites without a fan rating.
    inlet = sample.get("coil_inlet_temperature")
    if inlet is None:
        return False
    return not duct_safe(
        sample["coil_type"],
        sample["heating_season"],
        sample["duct_min"],
        sample["duct_max"],
        inlet,
        supply=sample["supply_temperature"],
        currently_on=currently_on,
    )


def demand(sample, plan, heat, *, currently_on=False):
    """Return strictly binary 0 or 100 heat pump command."""
    outdoor = live_mix(sample, plan)
    flow = supply_flow(sample, plan["fan_gear"], plan.get("supply_speed"))
    load = live_demand(
        sample,
        plan,
        flow,
        outdoor,
        currently_on=currently_on,
    )
    if load is None:
        delta = outdoor.delta_t if outdoor else 0.0
        error = (plan["temperature"] - sample["temperature"] - delta) * (
            1 if heat else -1
        )
        return binary_hysteresis(error, currently_on=currently_on)
    return BINARY_ON if load else BINARY_OFF


class Changeover:
    """NO4, NO7 and NO8 are binary relays (0/100%). Never change season under load."""

    channel = "coil"
    commands = (COIL,)
    points = POINTS
    extra = EXTRA

    def command(self):
        return COIL

    def feedback_valid(self, raw, heat):
        return raw[COOL if heat else HEAT] == 0

    def view(self, raw):
        return raw

    def __init__(self, unit):
        self.unit = unit
        self.journal = {}
        self.phase = "disabled"
        self.request = "off"
        self.off_since = self.run_since = self.start_since = None
        self.direction = None
        self.feedback = {}

    @property
    def options(self):
        return self.unit.entry.options

    @property
    def enabled(self):
        return self.unit.heater_types.get(defrost.COIL) in defrost.PUMPS

    def remaining_min_run(self, now):
        if self.run_since is None:
            return 0.0
        return max(
            0.0, MIN_RUN[self.unit.heater_types[defrost.COIL]] - (now - self.run_since)
        )

    def remaining_min_off(self, now):
        if self.off_since is None:
            return 0.0
        return max(
            0.0, MIN_OFF[self.unit.heater_types[defrost.COIL]] - (now - self.off_since)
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
        if not self.journal and self.channel != "coil":
            raw = self.view(raw) if all(k in raw for k in self.points) else {}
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
        self.feedback = self.view(await self.unit.read(self.points))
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
        if restoring:
            fresh = await self.read()
        else:
            fresh = self.view(await self.unit.verify_selection(self.points))
            self.feedback = fresh
        if not neutral(fresh) or fresh[key] != self.journal[key][2]:
            raise ValueError("bms_not_neutral")
        if (
            not restoring
            and key in (SOURCE, SEASON)
            and self.request in ("heat", "cool")
            and (
                fresh[AUTO_SEASON]
                or fresh[TRANSITION]
                or not allowed(
                    fresh,
                    self.options,
                    self.request == "heat",
                    hvac_mode=self._hvac_mode(),
                )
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
        self.direction = self.run_since = self.off_since = self.start_since = None
        unit = self.unit
        base = unit.owned[COIL][0] if COIL in unit.owned else int(raw[COIL])
        if raw[COIL] == BINARY_OFF:
            # Retry a pending emergency stop checkpoint before any handback.
            await unit.save(pending={COIL: [base, BINARY_OFF]})
            unit.owned[COIL] = [base, BINARY_OFF]
            return
        await unit.journal_pump_stop(COIL, int(raw[COIL]), writes)
        if (await self.read())[COIL] != raw[COIL]:
            raise ValueError("bms_override_changed")
        await unit.write(COIL, BINARY_OFF)
        writes[COIL] = BINARY_OFF
        unit.owned[COIL] = [base, BINARY_OFF]
        await unit.save()
        await self.read()

    async def release(self, writes):
        """Stop first, restore pre-HAI season registers, then allow HR425 restore."""
        self.phase, self.request = "restoring", "off"
        raw = await self.read()
        owned = not self.unit.owned.keys().isdisjoint(self.commands)
        if owned:
            await self.stop(raw, writes)
        elif not any(
            raw[key] != values[0] and raw[key] in values[1:]
            for key, values in self.journal.items()
        ):
            self.phase = "disabled"
            return
        if not neutral(self.feedback):
            raise ValueError("bms_stop_unconfirmed")
        for key in _RESTORE_ORDER:
            values = self.journal.get(key)
            if (
                values is not None
                and self.feedback[key] != values[0]
                and (owned or self.feedback[key] in values[1:])
            ):
                await self.select(key, values[0], writes, restoring=True)
        fresh = await self.read()
        if not neutral(fresh) or (
            fresh[SOURCE] == 1 and fresh[WINTER] != fresh[SEASON]
        ):
            raise ValueError("bms_restore_unconfirmed")
        self.phase = "disabled"

    def _hvac_mode(self, sample=None):
        source = sample if sample is not None else self.unit.targets
        return source.get("hvac_mode", "auto")

    def _requested_heat_cool(self, raw, sample, plan, winter, band):
        heat_err = sample["target_temperature_low"] - sample["temperature"]
        cool_err = sample["temperature"] - sample["target_temperature_high"]
        if heat_err >= band and not winter:
            return True
        if cool_err >= band and winter:
            return False
        if isinstance(planned_on := plan.get("pump_on"), bool):
            active_err = heat_err if winter else cool_err
            return winter if planned_on or active_err >= band else None
        threshold = band * (0.20 if raw[COIL] else 0.35)
        if heat_err >= threshold:
            return True
        return False if cool_err >= threshold else None

    def _requested_directed(self, raw, sample, plan, *, want_heat, winter, band):
        sign = 1 if want_heat else -1
        err = (sample["target_temperature"] - sample["temperature"]) * sign
        plan_err = (plan["temperature"] - sample["temperature"]) * sign
        if winter != want_heat:
            return want_heat if err >= band * 0.35 else None
        if isinstance(planned_on := plan.get("pump_on"), bool):
            return want_heat if planned_on or err >= band else None
        threshold = band * (0.20 if raw[COIL] else 0.35)
        return want_heat if plan_err >= threshold else None

    def _requested_auto(self, raw, sample, plan, winter, band):
        target_error = sample["target_temperature"] - sample["temperature"]
        plan_error = plan["temperature"] - sample["temperature"]
        # Opposite-season changeover requires an excursion past the comfort band.
        if abs(target_error) >= band and (target_error > 0) != winter:
            return target_error > 0
        if isinstance(planned_on := plan.get("pump_on"), bool):
            active_err = target_error if winter else -target_error
            return winter if planned_on or active_err >= band else None
        threshold = band * (0.20 if raw[COIL] else 0.35)
        return plan_error > 0 if abs(plan_error) >= threshold else None

    def requested(self, raw, sample, plan):
        mode = self._hvac_mode(sample)
        if mode in ("off", "fan_only"):
            return "off"
        winter = bool(raw[WINTER])
        band = sample["comfort_band"]
        if mode == "heat_cool":
            need_heat = self._requested_heat_cool(raw, sample, plan, winter, band)
        elif mode in ("heat", "cool"):
            need_heat = self._requested_directed(
                raw, sample, plan, want_heat=mode == "heat", winter=winter, band=band
            )
        else:
            need_heat = self._requested_auto(raw, sample, plan, winter, band)
        if need_heat is None or not allowed(
            raw, self.options, need_heat, hvac_mode=mode
        ):
            return "off"
        return "heat" if need_heat else "cool"

    def fan_state(self, raw, sample, plan):
        """Preview the selected channel without advancing the sequencer or timers."""
        # Multiple active sources make attribution of the outlet lift unsafe.
        selected = "heat_cool" if self.channel == "coil" else self.channel
        if any(
            raw.get(f"do_{source}_com_dout_val")
            for source in ("heat_cool", "pc1", "pc2", "pc3")
            if source != selected
        ):
            return "guard"
        view = self.view(raw)
        heat = sample["heating_season"]
        now = monotonic()
        if running(view, heat) and self.can_run(view, heat, now):
            return "running"
        # The PLC may take several scans to acknowledge a commanded start.
        # Only the selected, correctly aligned channel gets the startup ramp.
        if (
            self.direction == heat
            and self._starting_within_grace(view, heat, now)
            and self.can_run(view, heat, now)
            and 0 <= view.get(OUTPUT, -1) <= 1000
        ):
            return "starting"
        # AUTO with all relays and final output off is a stopped unit.
        if not neutral(view):
            auto_idle = view[COIL] == components.AUTO and all(
                view.get(key) == 0 for key in (START, HEAT, COOL, OUTPUT)
            )
            return "idle" if auto_idle else "guard"
        if (
            not self.journal
            or self.off_since is None
            or sample.get("window_open")
            or self.remaining_min_off(now) > 0
            or self.requested(view, sample, plan) != ("heat" if heat else "cool")
            or not self.can_run(view, heat, now)
            or not demand(sample, plan, heat)
        ):
            return "idle"
        return "starting"

    def _starting_within_grace(self, raw, heat, now):
        opposite = COOL if heat else HEAT
        return (
            now is not None
            and self.start_since is not None
            and 0 <= now - self.start_since < START_GRACE_S
            and raw.get(COIL) == BINARY_ON
            and not raw.get(opposite)
        )

    def can_run(self, raw, heat, now=None, hvac_mode=None):
        opposite = COOL if heat else HEAT
        return (
            aligned(raw, heat)
            and allowed(
                raw, self.options, heat, hvac_mode=hvac_mode or self._hvac_mode()
            )
            and not raw.get("msk_cool_img" if heat else "msk_heat_img")
            and not raw.get("msk_dehum_img")
            and not raw.get(opposite)
            and (
                neutral(raw)
                or running(raw, heat)
                or self._starting_within_grace(raw, heat, now)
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
            or not self.can_run(fresh, self.direction, monotonic())
        ):
            raise ValueError("bms_start_inhibited")

    def operating_point(self, raw, sample, plan, now):
        """Choose a single direction and a strictly binary 0/100 command."""
        active = raw[COIL] > 0
        heat = self.direction if active else self.request == "heat"
        if heat is None or not self.can_run(raw, heat, now):
            self.phase = "feedback_mismatch"
            return BINARY_OFF
        if duct_blocked(sample, plan, currently_on=active):
            self.phase = "inhibited"
            return BINARY_OFF
        if active:
            if running(raw, heat):
                self.start_since = None
                if self.run_since is None:
                    self.run_since = now
            else:
                self.phase = "starting"
                return BINARY_ON
        same = self.request == ("heat" if heat else "cool")
        want = demand(sample, plan, heat, currently_on=active) if same else BINARY_OFF
        if not want:
            if (
                active
                and self.run_since is not None
                and self.remaining_min_run(now) > 0
            ):
                self.phase = "minimum_run"
                return BINARY_ON
            self.phase = "stopping" if active else "idle"
            return BINARY_OFF
        self.phase = "running" if active else "starting"
        self.direction = heat
        self.off_since = None
        if not active:
            self.start_since = now
        return BINARY_ON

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
            if now - self.off_since >= self.options.get(
                "bms_changeover_s", CHANGEOVER_SECONDS
            ):
                if raw[SEASON] != heat:
                    await self.select(SEASON, int(heat), writes)
                elif raw[SOURCE] != 1:
                    await self.select(SOURCE, 1, writes)
                else:
                    self.phase = "waiting_for_season"
            return False
        if self.remaining_min_off(now) > 0:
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
            self.start_since = None
            self.phase = "taking_over"
            want = demand(sample, plan, heat, currently_on=True)
            if want == BINARY_ON:
                writes.update(await self.unit.apply(raw, {COIL: BINARY_ON}))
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
        if any(
            k not in self.unit.owned or raw[k] not in self.unit.owned[k][1:]
            for k in self.commands
        ):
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
        if self._hvac_mode(sample) in ("off", "fan_only") and raw[COIL]:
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
        writes.update(await self.unit.apply(raw, {self.command(): value}))
        fresh = await self.read()
        # A PLC scan can lag the command. Allow START_GRACE_S for the
        # expected relays, never a single scan with the opposite relay energized.
        if (
            not aligned(fresh, self.direction)
            or not self.feedback_valid(fresh, self.direction)
            or fresh[self.command()] != value
            or not allowed(
                fresh, self.options, self.direction, hvac_mode=self._hvac_mode()
            )
        ):
            self.phase = "feedback_mismatch"
            await self.stop(fresh, writes)
        elif running(fresh, self.direction):
            self.start_since = None
            if self.run_since is None:
                self.run_since = monotonic()
            self.phase = "running"
