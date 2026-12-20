"""Read-only, time-aligned observations of PLC outputs and air-side performance."""

from math import log
from statistics import median

from ..air_panel import PANEL_OUTPUTS
from ..probes import probe_value
from . import bms, defrost
from .model import valid
from .pump import AIR_KW

_REQUESTS = {
    "supply_fan": "supply_fan_request",
    "return_fan": "return_fan_request",
    "heat_recovery": "heat_exchg_req_final",
    "mix_damper": "mix_damper_request",
    "heater": "heater1_req_final",
    "humidifier": "humidifier_request",
}
OUTPUT_KEYS = tuple(_REQUESTS)
_STABILIZATION_SECONDS = 600


def _track(history, before, current, elapsed):
    if elapsed and before is not None and current is not None:
        if before > 0 and current > 0:
            history["seconds"] = history.get("seconds", 0) + elapsed
        if before != current:
            history["changes"] = history.get("changes", 0) + 1
        if before == 0 and current > 0:
            history["starts"] = history.get("starts", 0) + 1
    return {
        "runtime_h": round(history.get("seconds", 0) / 3600, 2),
        "changes": history.get("changes", 0),
        "starts": history.get("starts", 0),
    }


class Outputs:
    """Compare each new AO to a steady request, never to a later command."""

    def __init__(self):
        self.last = {}

    def observe(self, history, raw, panel, *, stamp, now, elapsed):
        result = {}
        for point in PANEL_OUTPUTS:
            name = point.key.removesuffix("_output")
            key = _REQUESTS[name]
            request = probe_value(key, raw.get(key), {})
            if not valid(request, 0, 100):
                request = None
            output = (
                panel.get(point.variable) if panel.get(point.enabled_by) == 1 else None
            )
            if not valid(output, 0, 100):
                output = None
            prev = self.last.get(name, {})
            counters = _track(
                history.setdefault(name, {}), prev.get("request"), request, elapsed
            )
            steady = bool(
                elapsed and request is not None and prev.get("request") == request
            )
            since = prev["since"] if steady else now
            skew = delta = None
            misses = 0
            if (
                steady
                and output is not None
                and stamp is not None
                and since + 20 <= stamp
            ):
                if prev.get("stamp") == stamp:
                    skew = prev["skew"]
                    misses = prev["misses"]
                elif abs(now - stamp) <= 15:
                    skew = round(abs(now - stamp), 1)
                    if abs(output - request) > 5:
                        misses = prev["misses"] + 1
                if skew is not None:
                    delta = round(output - request, 1)
            self.last[name] = {
                "request": request,
                "since": since,
                "stamp": stamp,
                "skew": skew,
                "misses": misses,
            }
            result[name] = {
                **counters,
                "request_pct": request,
                "output_pct": output,
                "delta_pct": delta,
                "skew_s": skew,
                "tracking_fault": misses >= 3 if delta is not None else None,
            }
        return result


def recovery(raw, temperatures, options):
    """Exhaust-side sensible temperature ratio. Supply is mixed and conditioned."""
    result = {
        "efficiency_pct": None,
        "return_proxy_pct": None,
        "reason": "inactive_or_partial_recovery",
        "rated_pct": options.get("recovery_efficiency_pct"),
    }
    intake, exhaust = temperatures["outdoor"], temperatures["exhaust"]
    wet = temperatures["wet_inlet"]
    direct = "wet_inlet_temperature_entity" in options
    inlet = wet if direct else temperatures["return"]
    if (
        raw.get("fans_running") == 1
        and raw.get("do_heat_exchg_do1_val") == 1
        and raw.get("alarm_heat_exchg_alrm") == 0
        and valid(raw.get("heat_exchg_req_final"), 950, 1000)
    ):
        if None in (intake, exhaust, inlet):
            return {**result, "reason": "check_recovery_probes"}
        if abs(inlet - intake) < 5:
            return {**result, "reason": "low_temperature_difference"}
        ratio = (inlet - exhaust) / (inlet - intake)
        result["reason"] = "check_recovery_probes"
        if 0 <= ratio <= 1:
            result["reason"] = None if direct else "return_proxy"
            result["efficiency_pct" if direct else "return_proxy_pct"] = round(
                100 * ratio, 1
            )
    return result


def _direction(raw, channel):
    if channel == "coil":
        signals = raw
    else:
        signals = {
            k: raw.get(f"do_{channel}_{name}_dout_val")
            for k, name in ((bms.START, "com"), (bms.HEAT, "heat"), (bms.COOL, "cool"))
        }
        mode = "heat" if signals[bms.HEAT] else "cool"
        signals[bms.OUTPUT] = raw.get(f"{channel}_{mode}_req_final", 0)
    if signals.get(bms.START) == 0:
        return "off"
    for heat in (True, False):
        if bms.running_in_direction(signals, heat):
            return "heat" if heat else "cool"
    return None


def _isolated(raw, channel):
    # A single downstream supply probe cannot partition simultaneous loads.
    return (
        raw.get("fans_running") == 1
        and raw.get("msk_dehum_img") == 0
        and raw.get("humidifier_request") == 0
        and all(
            raw.get(f"{kind}{n}_req_final") == 0
            for n in range(1, 5)
            for kind in ("heater", "cooler")
        )
        and all(raw.get(key) == 0 for key in defrost.SIGNALS)
        and all(
            _direction(raw, name) == "off"
            for name in ("coil", "pc1", "pc2", "pc3")
            if name != channel
        )
    )


def _qualified(row):
    return row[1] >= 600 and valid(row[2], 0.25, 10)


def _compare(history, key, day, ratio, elapsed):
    """Compare medians of separate days at similar temperatures and airflow."""
    bins = history.setdefault("bins", {})
    if key not in bins and len(bins) >= 32:
        oldest = min(bins, key=lambda k: bins[k][-1][0])
        del bins[oldest]
    days = bins.setdefault(key, [])
    if days and days[-1][0] > day:
        # A clock correction must not destroy the original reference.
        return {"matched_days": 0}
    if not days or days[-1][0] != day:
        # Pin the first three qualifying days independently of the rolling
        # comparison window. Keep chronological order across storage reloads.
        reference = [row for row in days if _qualified(row)][:3]
        recent = [row for row in days if row[0] > day - 180 and row not in reference]
        days[:] = sorted(reference + recent[-10:])
        days.append([day, 0, ratio])
    _, seconds, mean = days[-1]
    if elapsed:
        seconds += elapsed
        days[-1] = [day, seconds, mean + elapsed * (ratio - mean) / seconds]
    comparable = [row[2] for row in days if _qualified(row)]
    data = {"matched_days": len(comparable)}
    if len(comparable) >= 6:
        baseline = median(comparable[:3])
        recent = median(comparable[-3:])
        if max(comparable[:3]) - min(comparable[:3]) <= 0.2 * baseline:
            data.update(
                baseline_cop=round(baseline, 2),
                degradation_pct=round(100 * (1 - recent / baseline), 1),
            )
    return data


class PumpPerformance:
    """Require independent electrical, temperature and airflow evidence."""

    def __init__(self):
        self.last = None
        self.steady = 0
        self.condition = None

    def _stable(self, key, power, lift, elapsed):
        # Compare with the start of the run so slow ramps also restart the timer.
        if (
            self.condition is not None
            and self.condition[0] == key
            and 0 < elapsed <= 25
            and abs(power - self.condition[1]) <= 0.1 * self.condition[1]
            and abs(lift - self.condition[2]) <= 0.5
        ):
            self.steady += elapsed
        else:
            self.condition = (key, power, lift)
            self.steady = 0
        return self.steady >= _STABILIZATION_SECONDS

    def observe(
        self,
        history,
        raw,
        temperatures,
        *,
        flow,
        power,
        channel,
        kind,
        defrosting,
        options,
        day,
        elapsed,
    ):
        source = [
            channel,
            kind,
            *(
                options.get(k)
                for k in (
                    "pump_power_entity",
                    "supply_flow_entity",
                    "coil_inlet_temperature_entity",
                )
            ),
        ]
        if history.get("source") != source:
            if history.get("source", [])[:2] != source[:2]:
                history.clear()
            history.pop("bins", None)
            history["source"] = source
            self.last = self.condition = None
        direction = _direction(raw, channel)
        mode = direction if direction in ("heat", "cool") else None
        previous = self.last
        running = {"heat": 1, "cool": 1, "off": 0, None: None}
        data = {
            **_track(history, running[previous], running[direction], elapsed),
            "direction": mode,
            "reason": "inactive" if not mode else "unconfirmed_measurements",
            "measured_power_kw": power,
            "sensible_kw": None,
            "sensible_cop": None,
            "baseline_cop": None,
            "degradation_pct": None,
            "matched_days": 0,
            "rated_cop": (
                options.get("rated_cop" if mode == "heat" else "rated_eer")
                if mode
                else None
            ),
        }
        inlet, supply, outside = (
            temperatures["coil_inlet"],
            temperatures["supply"],
            temperatures["outdoor"],
        )
        self.last = direction
        if (
            not mode
            or kind not in defrost.PUMPS
            or defrosting is not False
            or not _isolated(raw, channel)
            or not valid(power, 0.05, 1000)
            or not valid(flow, 1, 100000)
            or None in (inlet, supply, outside)
        ):
            self.condition = None
            self.steady = 0
            return data
        lift = (supply - inlet) * (1 if mode == "heat" else -1)
        kw = AIR_KW * flow * lift
        ratio = kw / power
        if not (2 <= lift <= 40 and 0.25 <= ratio <= 10):
            self.condition = None
            self.steady = 0
            return data
        flow_bin = round(log(flow, 1.1))
        output = raw[bms.OUTPUT if channel == "coil" else f"{channel}_{mode}_req_final"]
        # PLC output in tenths of a percent. Keep different loads separate
        # across days while allowing power and delivered heat to change.
        load_bin = round(output / 50)
        key = f"{mode}/{round(outside / 2)}/{round(inlet / 2)}/{flow_bin}/{load_bin}"
        data["reason"] = "stabilizing"
        if self._stable(key, power, lift, elapsed):
            data.update(
                sensible_kw=round(kw, 2), sensible_cop=round(ratio, 2), reason=None
            )
            accepted = min(elapsed, self.steady - _STABILIZATION_SECONDS)
            data.update(_compare(history, key, day, ratio, accepted))
        return data
