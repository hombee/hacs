"""Fan minimum tests and pressure supervision for automatic ventilation."""

from dataclasses import dataclass

from ..const import FAN_AUTO
from .model import valid

CEILING = 30
_MAX_GAP = 25
_STEP_SECONDS = 30
# PremiumBox+ 1.0.019 pp. 31 and 33 explicitly classify these as indication
# only (A29-A36, A75-A78). A23-A25 and A37 remain blocking.
FILTER_NOTICES = frozenset(
    f"alarm_{side}_filtr{n}"
    for side, count in (("supply", 2), ("return", 2), ("hepa", 8))
    for n in range(1, count + 1)
)
PRESSURE_ALARMS = {
    "supply": "alarm_supply_air_flw_sw",
    "return": "alarm_ret_air_flw_sw",
}


def _contact(side):
    return f"panel_DIN_{side.title()}AirFlwSw"


def pressure_contact_ok(raw, side):
    contact = _contact(side)
    return raw.get(contact + ".Enabled") == 1 and raw.get(contact + ".Val") == 0


def _proven(raw, side):
    return (
        pressure_contact_ok(raw, side)
        and raw.get(f"en_{side}_fan") == 1
        and raw.get(f"do_{side}_fan_do1_val") == 1
        and valid(raw.get(f"{side}_fan_request"), 10, 1000)
    )


def filter_warning(raw):
    return any(raw.get(name) == 1 for name in FILTER_NOTICES)


def filter_operation_permitted(raw):
    """A service indication alone cannot prove airflow or permit a start."""
    return (
        raw.get("panel_UnitWorkPermit") == 1
        and raw.get("fans_running") == 1
        and raw.get("do_run_dout_val") == 1
        and _proven(raw, "supply")
    )


def thermal_floor(raw, sample, side, bounds, pump_on):
    """Respect the planning floor even when the writer recomputes fan targets."""
    low, high = bounds
    if _proven(raw, side):
        minimum = CEILING if pump_on else sample.get(f"{side}_fan_min")
        if valid(minimum, 1, 100):
            low = max(low, min(high, minimum))
    return low, high


def _thermal_request(sample):
    if sample.get("hvac_mode") == "fan_only":
        return False
    room = sample.get("temperature")
    if not valid(room, 5, 40):
        return True
    if sample.get("hvac_mode") == "heat_cool":
        return (
            not sample["target_temperature_low"]
            <= room
            <= sample["target_temperature_high"]
        )
    target = sample.get("target_temperature")
    if not valid(target, 5, 40):
        return True
    return room < target if sample.get("heating_season") else room > target


def _quiet(raw, sample):
    """No tests across a thermal demand, filter warning or unknown output."""
    return (
        not _thermal_request(sample)
        and not filter_warning(raw)
        and not sample.get("coil_on")
        and not sample.get("heating")
        and not sample.get("cooling")
        and raw.get("humidifier_request") == 0
        and raw.get("msk_dehum_img") == 0
        and all(
            raw.get(f"do_{plant}_com_dout_val") == 0
            for plant in ("heat_cool", "pc1", "pc2", "pc3")
        )
        and all(
            raw.get(f"{kind}{n}_req_final") == 0
            for kind in ("heater", "cooler")
            for n in range(1, 5)
        )
    )


@dataclass
class Floor:
    minimum: int = CEILING
    service: bool = False
    last: float | None = None
    recovered: float | None = None
    recent: int | None = None

    def saved(self):
        return {"minimum": self.minimum, "service": self.service}

    def stop(self):
        self.last = self.recovered = self.recent = None

    def observe(self, speed, clock):
        if self.last is None or not 0 <= clock - self.last <= _MAX_GAP:
            self.stop()
        self.last = clock
        self.recent = speed
        if self.service and speed == CEILING:
            if self.recovered is None:
                self.recovered = clock
            if clock - self.recovered >= 300:
                self.service = False
        else:
            self.recovered = None


def _feedback(raw, owned, side):
    key = f"{side}_fan_manual_override"
    command = raw.get(key)
    if (
        key in owned
        and owned[key][1] == command
        and valid(command, 1, 100)
        and raw.get(f"{side}_fan_request") == 10 * command
    ):
        return command
    return None


def _test_block(raw, sample, permitted):
    if sample["fan_mode"] != FAN_AUTO:
        return "automatic_required"
    if not _quiet(raw, sample):
        return "plant_busy"
    if (
        not permitted
        or raw.get("panel_UnitWorkPermit") != 1
        or raw.get("fans_running") != 1
        or sample.get("window_open")
        or sample.get("filter_test_floor")
        or sample.get("co2_boost_until")
        or (sample.get("co2") or 0) > sample.get("co2_target", 900)
    ):
        return "inhibited"
    if not (
        valid(sample.get("outdoor_temperature"), 12, 26)
        and valid(sample.get("temperature"), 18, 26)
        and valid(sample.get("humidity"), 25, 65)
    ):
        return "weather"
    return None


def test_permitted(raw, sample, owned, side, value):
    """Require healthy current feedback before a commissioned minimum change."""
    return (
        _test_block(raw, sample, True) is None
        and _proven(raw, side)
        and _feedback(raw, owned, side) == value
    )


class FanMinimum:
    """A manual sweep relaxes only one floor. The normal writer retains control."""

    def __init__(self):
        self.banks = {side: Floor() for side in PRESSURE_ALARMS}
        self.effective = {}
        self.reduce = False
        self.result = "idle"
        self.confirmed = {}
        self.side = self.target = self.since = self.started = self.commanded = None

    @property
    def testing(self):
        return self.result in ("starting", "supply", "return")

    def start(self):
        self.confirmed = {}
        self.result = "starting"

    def finish(self, result):
        self.reduce = False
        self.result = result
        self.side = self.target = self.since = self.started = self.commanded = None

    def note_command(self, writes, clock):
        """Use the command time only if the next feedback confirms the step."""
        if self.side and writes.get(f"{self.side}_fan_manual_override") == self.target:
            self.commanded = clock

    def saved(self):
        return {side: bank.saved() for side, bank in self.banks.items()}

    def status(self):
        return {
            side: {**bank.saved(), "effective": self.effective.get(side)}
            for side, bank in self.banks.items()
        }

    def restore(self, data):
        for side, bank in self.banks.items():
            row = data.get(side) if isinstance(data, dict) else None
            if (
                isinstance(row, dict)
                and type(row.get("minimum")) is int
                and 15 <= row["minimum"] <= CEILING
                and type(row.get("service")) is bool
            ):
                bank.minimum = row["minimum"]
                bank.service = row["service"]

    def stop(self):
        if self.testing:
            self.finish("inhibited")
        for bank in self.banks.values():
            bank.stop()
        self.effective = {}

    def fault(self, raw, owned, clock):
        """Use only recent HAI feedback. A PLC stop can zero the live request."""
        for side, bank in self.banks.items():
            contact = _contact(side)
            key = f"{side}_fan_manual_override"
            if (
                bank.last is None
                or not 0 <= clock - bank.last <= _MAX_GAP
                or raw.get(contact + ".Enabled") != 1
                or not (
                    raw.get(contact + ".Val") == 1
                    or raw.get(PRESSURE_ALARMS[side]) == 1
                )
                or key not in owned
                or owned[key][1] != raw.get(key)
            ):
                continue
            speed = _feedback(raw, owned, side) or bank.recent
            if speed is None:
                continue
            previous = (
                self.confirmed.get(side, bank.minimum)
                if self.side == side
                else bank.minimum
            )
            bank.minimum = min(CEILING, max(previous, speed + 3))
            bank.service |= speed >= CEILING
            bank.stop()
            if self.testing:
                self.finish("pressure_loss")

    def _advance(self, raw, sample, owned, clock, permitted):
        if reason := _test_block(
            raw, sample, permitted and not any(b.service for b in self.banks.values())
        ):
            self.finish(reason)
            return
        if self.side is None:
            self.side = next(
                (side for side in self.effective if side not in self.confirmed), None
            )
            if self.side is None:
                self.finish("complete" if self.confirmed else "no_switch")
                return
            self.result = self.side
            self.target = self.effective[self.side]
            self.started = clock
        side = self.side
        bank = self.banks[side]
        low = sample.get(f"{side}_fan_min")
        if (
            side not in self.effective
            or low is None
            or self.target < low
            or self.target > min(CEILING, sample[f"{side}_fan_max"])
            or (bank.last is not None and not 0 <= clock - bank.last <= _MAX_GAP)
        ):
            self.finish("inhibited")
            return
        if _feedback(raw, owned, side) != self.target:
            self.commanded = None
            if self.since is not None or clock - self.started >= 60:
                self.finish("limited")
            return
        if self.since is None:
            self.since = clock if self.commanded is None else self.commanded
            self.commanded = None
        if clock - self.since < _STEP_SECONDS:
            return
        self.confirmed[side] = self.target
        self.since = None
        self.started = clock
        if self.target <= max(15, low):
            bank.minimum = self.target
            self.effective[side] = self.target
            if self.target > 15 and raw.get(f"min_{side}_fan_set_value") == self.target:
                self.reduce = True
                return
            self.side = self.target = None
            if all(key in self.confirmed for key in self.effective):
                self.finish("complete")
        else:
            self.target -= 1

    def plan(self, raw, sample, owned, clock, *, permitted):
        previous = self.effective
        checkpoint = self.saved()
        self.effective = {}
        if sample["fan_mode"] != FAN_AUTO:
            if self.testing:
                self.finish("automatic_required")
            self.stop()
            return bool(previous)
        quiet = _quiet(raw, sample) and raw.get("panel_UnitWorkPermit") == 1
        for side, bank in self.banks.items():
            low, high = sample.get(f"{side}_fan_min"), sample.get(f"{side}_fan_max")
            if not _proven(raw, side) or low is None or high is None:
                bank.stop()
                continue
            floor = bank.minimum if quiet and not bank.service else CEILING
            self.effective[side] = min(high, max(low, floor))
        if self.testing:
            self._advance(raw, sample, owned, clock, permitted)
            if self.side is not None:
                self.effective[self.side] = self.target
        for side in self.effective:
            self.banks[side].observe(_feedback(raw, owned, side), clock)
        self.apply(sample, raw)
        return previous != self.effective or checkpoint != self.saved()

    def apply(self, sample, raw):
        """Recheck the live floor after saving a pending command."""
        for side, planned in self.effective.items():
            key = f"{side}_fan_min"
            high = sample.get(f"{side}_fan_max")
            if sample.get(key) is None or high is None:
                continue
            restore = (
                not _quiet(raw, sample)
                or not _proven(raw, side)
                or raw.get("panel_UnitWorkPermit") != 1
            )
            floor = min(high, CEILING) if restore else planned
            sample[key] = max(sample[key], floor)
