"""Interval observations of a differential pressure switch at stable flows."""

from dataclasses import dataclass
from math import ceil
from statistics import correlation, linear_regression

from .model import clamp, valid

# A slow panel poll is normally 60-70 s. Do not join widely separated runs.
_MAX_GAP = 180
_MAX_EDGE = 360
_WINDOW = 28


@dataclass(frozen=True, slots=True)
class Point:
    stamp: float
    flow: float
    on: bool


class SwitchTrack:
    """Short-lived evidence only. A restart cannot complete a pending edge."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.anchor = self.candidate = self.extreme = None
        self.last = self.since = self.stamp = self.flow = None

    def observe(self, now, stamp, flow, on):
        if on is None or not valid(flow, 1, 100000) or stamp is None:
            self.reset()
            return None
        if self.last is not None and not 0 <= now - self.last <= 25:
            self.reset()
        self.last = now
        if self.flow is None or abs(flow - self.flow) > 0.03 * self.flow:
            self.flow, self.since, self.candidate = flow, now, None
        if self.anchor:
            # Crossing, overshooting and backing off can leave the contact
            # latched inside its hysteresis band. Discard that interval.
            rising = not self.anchor.on
            self.extreme = (max if rising else min)(self.extreme, flow)
            reversed_flow = (
                flow < self.extreme * 0.97 if rising else flow > self.extreme * 1.03
            )
            if reversed_flow or now - self.anchor.stamp > _MAX_EDGE:
                self.anchor = None
        if stamp == self.stamp or not 0 <= now - stamp <= 20:
            return None
        self.stamp = stamp
        if stamp - self.since < 20:
            return None
        before = self.candidate
        point = self.candidate = Point(stamp, flow, on)
        if not before or before.on != on or not 5 <= stamp - before.stamp <= _MAX_GAP:
            return None
        prior, self.anchor = self.anchor, point
        self.extreme = flow
        return prior, point


def _trend(rows, today, target):
    """Fit only repeated, narrow rising brackets on seven distinct days."""
    if len(rows) < 7 or today - rows[-1][0] > 1:
        return {}
    x, y = zip(*[(day, value) for day, _, value in rows], strict=True)
    fit = linear_regression(x, y)
    if fit.slope * (x[-1] - x[0]) < max(3, 0.1 * y[0]) or correlation(x, y) < 0.9:
        return {}
    result = {"switch_trend_pa_day": round(fit.slope, 2)}
    if target:
        days = ceil((target - fit.intercept) / fit.slope - today)
        if 0 < days <= 365:
            result["switch_forecast_days"] = days
    return result


def _pressure(config, flow):
    reference, trip = config.get("reference_flow_m3h"), config.get("switch_pa")
    if reference and trip:
        return trip * (reference / flow) ** config.get("pressure_exponent", 2)
    return None


def _record(history, config, day, low, high):
    # Reject broad brackets for numeric estimates, keep their raw limits.
    history["trip"] = [day, low, high]
    if high > 1.15 * low:
        return
    if config.get("replaced_on"):
        history.setdefault("baseline", (low + high) / 2)
    value = _pressure(config, (low + high) / 2)
    if not valid(value, 0.01, 10000):
        return
    rows = history.setdefault("trips", [])
    if not rows or rows[-1][0] != day:
        rows.append([day, 0, value])
    row = rows[-1]
    row[1] += 1
    row[2] += (value - row[2]) / row[1]


def _edge(history, config, day, pair):
    if pair:
        before, point = pair
        if not point.on:
            prior = history.get("clear")
            if not prior or prior[0] != day or prior[1] < point.flow:
                history["clear"] = [day, point.flow]
        if before and before.on != point.on:
            if point.on and point.flow > before.flow * 1.03:
                _record(history, config, day, before.flow, point.flow)
            elif not point.on and before.flow > point.flow * 1.03:
                history["release"] = [day, point.flow, before.flow]


def switch_evidence(history, config, day, pair):
    """A clear contact alone gives a lower bound on trip flow, never a load."""
    rows = history["trips"] = [
        r for r in history.get("trips", []) if 0 <= day - r[0] < _WINDOW
    ]
    for field in ("trip", "release", "clear"):
        if field in history and not 0 <= day - history[field][0] < 7:
            history.pop(field)
    _edge(history, config, day, pair)
    result = {}
    if clear := history.get("clear"):
        result["clear_flow_m3h"] = round(clear[1], 1)
    for field in ("trip", "release"):
        if edge := history.get(field):
            result[field + "_low_m3h"] = round(edge[1], 1)
            result[field + "_high_m3h"] = round(edge[2], 1)
    if trip := history.get("trip"):
        _bounds(result, config, trip, rows, day)
        if history.get("baseline") and trip[2] <= 1.15 * trip[1]:
            result["trip_shift_pct"] = round(
                100 * (1 - (trip[1] + trip[2]) / 2 / history["baseline"]), 1
            )
    return result


def _bounds(result, config, trip, rows, day):
    _, low, high = trip
    lower, upper = _pressure(config, high), _pressure(config, low)
    if valid(lower, 0, 10000) and valid(upper, 0, 10000):
        result.update(
            resistance_low_pa=round(lower, 1), resistance_high_pa=round(upper, 1)
        )
        clean, final = config.get("clean_pa"), config.get("final_pa")
        if clean is not None and final and final > clean:
            for key, pressure in (("low", lower), ("high", upper)):
                result[f"loading_{key}_pct"] = round(
                    clamp(100 * (pressure - clean) / (final - clean), 0, 100), 1
                )
        if high <= 1.15 * low:
            result["estimated_pressure_pa"] = round(
                _pressure(config, (low + high) / 2), 1
            )
            result.update(_trend(rows, day, final))
