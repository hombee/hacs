"""Optional weekly excitation of the supply path, through the normal planner only."""

from time import monotonic

from homeassistant.util import dt as dt_util

from ..const import FAN_AUTO
from .model import valid

_INTERVAL = 7 * 86400
_HOLD = 90
_STEPS = (0, 5, 10, 15)


def eligible(raw, sample, filters):
    # No dedicated test mode on the PLC. Never switch profiles to run a test.
    if (
        sample.get("hvac_mode") != "fan_only"
        or sample.get("fan_mode") != FAN_AUTO
        or sample.get("window_open")
        or sample.get("coil_on")
        or not valid(sample.get("humidity"), 25, 65)
        or not valid(sample.get("outdoor_temperature"), 12, 26)
        or not valid(sample.get("temperature"), 17, 27)
        or abs(sample["temperature"] - sample["outdoor_temperature"]) > 5
        or not valid(sample.get("supply_speed"), 1, 100)
        or not valid(sample.get("supply_fan_max"), 1, 100)
        or raw.get("fans_running") != 1
        or raw.get("humidifier_request") != 0
        or raw.get("do_heat_cool_com_dout_val") != 0
        or any(raw.get(f"do_pc{n}_com_dout_val") != 0 for n in range(1, 4))
        or any(
            raw.get(f"{kind}{n}_req_final") != 0
            for kind in ("heater", "cooler")
            for n in range(1, 5)
        )
    ):
        return False
    enabled = [item for item in filters.values() if item.get("enabled")]
    return (
        not any(item.get("enabled") is None for item in filters.values())
        and any(item["stream"] == "supply" for item in enabled)
        and all(
            item.get("switch") is False and item.get("alarm") is False
            for item in enabled
        )
        and not any(
            item.get("status") in ("alarm", "service_due") for item in filters.values()
        )
    )


class FilterScan:
    """A temporary planning floor. All operating limits and ramp checks still apply."""

    def __init__(self):
        self.target = self.base = self.started = self.last = None

    def stop(self):
        self.target = self.base = self.started = self.last = None

    def advance(self, now, clock, history, *, speed, maximum, hour):
        if self.started is None:
            if not (
                10 <= hour < 15
                and speed + _STEPS[-1] <= maximum
                and now - history.get("started", 0) >= _INTERVAL
            ):
                return
            self.started = self.last = clock
            self.base = int(speed)
            history["started"] = now
        index = int((clock - self.started) // _HOLD)
        if not 0 <= index < len(_STEPS) or not 0 <= clock - self.last <= 30:
            self.stop()
            return
        self.last = clock
        next_target = self.base + _STEPS[index]
        if (
            self.target is not None
            and next_target != self.target
            and abs(speed - self.target) > 3
        ):
            self.stop()
            return
        self.target = next_target
        if self.target > maximum or speed > self.target + 5:
            self.stop()

    def plan(self, runtime, options, raw, sample, permitted):
        previous = self.target
        if not options.get("filter_test_enabled") and previous is None:
            return False
        panel = runtime.panel
        monitor = runtime.maintenance
        clock = monotonic()
        if (
            permitted
            and options.get("filter_test_enabled")
            and panel
            and monitor
            and eligible(raw, sample, monitor.snapshot().get("filters", {}))
            and all(
                group.fresh and group.age <= (25 if previous else 90)
                for group in (panel.groups["filters"], panel.groups["hepa"])
            )
        ):
            self.advance(
                sample["now"],
                clock,
                monitor.scan_history(),
                speed=sample["supply_speed"],
                maximum=sample["supply_fan_max"],
                hour=dt_util.now().hour,
            )
        else:
            self.stop()
        if panel:
            panel.filter_scan_until = clock + 25 if self.target is not None else 0
        if self.target is not None:
            sample["filter_test_floor"] = self.target
        return previous != self.target
