"""Commissioned fan-bank curves and short-lived calibration for planning only.

A curve describes the whole bank driven by one output. No result from this
module proves that a fan ran or that a flow interlock is satisfied.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil, floor

from .model import clamp, valid

SUPPLY = "supply"
EXHAUST = "exhaust"
_STREAMS = {
    SUPPLY: ("nominal_air_flow_m3h", "supply_speed", "air_flow_m3h", "supply_filter_"),
    EXHAUST: ("rated_wet_flow_m3h", "wet_speed", "wet_flow_m3h", "return_filter_"),
}
_MAX_AGE = 900


def _interpolate(points, value, axis):
    """Piecewise linear interpolation or inverse on a strictly rising curve."""
    left = points[0]
    for right in points[1:]:
        if value <= right[axis]:
            ratio = (value - left[axis]) / (right[axis] - left[axis])
            return left[1 - axis] + ratio * (right[1 - axis] - left[1 - axis])
        left = right
    return left[1 - axis]


@dataclass(frozen=True, slots=True)
class Fan:
    """A stream's nominal speed/flow relation with one observed scale factor."""

    points: tuple
    factor: float
    source: str
    measured: float | None = None

    def flow(self, speed):
        if self.measured is not None:
            return self.measured
        if not self.points or not valid(speed, 0, 100):
            return None
        return _interpolate(self.points, speed, 0) * self.factor

    def speed(self, target):
        if not self.points or not self.factor:
            return None
        return _interpolate(self.points, target / self.factor, 1)

    def ceiling(self, target, high):
        """Largest whole-percent command satisfying a delivery cap."""
        speed = self.speed(target)
        if speed is None:
            return 0 if self.measured is not None and self.measured > target else high
        return min(high, floor(speed + 1e-9))

    def floor(self, target, low, high):
        """Round up and saturate when the configured minimum is unreachable."""
        if not valid(target, 1, 100000):
            return low
        speed = self.speed(target)
        if speed is None:
            return high
        return int(clamp(ceil(speed - 1e-9), low, high))


def _points(data, stream):
    curve = data.get(f"{stream}_fan_curve")
    if curve:
        # Validated at commissioning. Keep JSON-compatible points in stored state.
        return curve
    nominal = data.get(_STREAMS[stream][0])
    if valid(nominal, 1, 100000):
        return [[0, 0], [100, nominal]]
    return []


def _filter_factor(data, stream):
    loss = data.get(f"{stream}_filter_loss_pct")
    loading = data.get(f"{stream}_filter_loading_pct")
    if valid(loss, 0, 60) and valid(loading, 0, 100):
        return 1 - loss * loading / 10000
    return 1.0


def fan(data, stream):
    """Prefer a live reading, projected along the commissioned speed curve."""
    _, speed_key, meter_key, _ = _STREAMS[stream]
    points = _points(data, stream)
    measured = data.get(meter_key)
    if valid(measured, 0, 100000):
        current = data.get(speed_key)
        if not valid(current, 1, 100):
            return Fan((), 1, "measured", measured)
        if not points:
            points = [[0, 0], [100, 100]]
        reference = _interpolate(points, current, 0)
        if reference < 1:
            return Fan((), 1, "measured", measured)
        return Fan(tuple(points), measured / reference, "measured")
    if not points:
        return Fan((), 1, "unavailable")
    factor = _filter_factor(data, stream)
    source = "curve" if data.get(f"{stream}_fan_curve") else "rating"
    if factor < 1:
        source = "filter_estimate"
    learned = data.get(f"{stream}_calibration")
    if valid(learned, 0.4, 1):
        factor *= learned
        source = "calibrated"
    return Fan(tuple(points), factor, source)


def flow_evidence(data, stream, gear, speed):
    """Distinguish a sensor reading from a projection at another command."""
    _, speed_key, meter_key, _ = _STREAMS[stream]
    meter = data.get(meter_key)
    if not valid(meter, 0, 100000):
        return None, fan(data, stream).source
    prefix = "speed" if stream == SUPPLY else "wet_speed"
    target = speed if valid(speed, 1, 100) else data.get(f"{prefix}_{int(gear)}")
    if target is not None and data.get(speed_key) != target:
        return meter, "measurement_projection"
    return meter, "measured"


def _basis(sample, stream):
    """Only inputs affecting the delivery ratio can invalidate calibration."""
    loss = sample.get(f"{stream}_filter_loss_pct")
    return {
        "curve": _points(sample, stream),
        "topology": sample.get("fan_topology"),
        "loss": loss,
        "loading": sample.get(f"{stream}_filter_loading_pct") if loss else None,
        "meter": sample.get(f"{stream}_meter_source"),
    }


def _prior(sample, model, stream):
    """Reject stale or incompatible factors after a change of commissioned data."""
    stored = model.get("fan_calibration") if isinstance(model, dict) else None
    prior = stored.get(stream) if isinstance(stored, dict) else None
    now = sample["now"]
    basis = _basis(sample, stream)
    if (
        isinstance(prior, dict)
        and valid(prior.get("at"), now - _MAX_AGE, now)
        and valid(prior.get("speed"), 10, 100)
        and valid(prior.get("factor"), 0.4, 1)
        and valid(prior.get("count"), 1, 1000)
        and all(key in prior and prior[key] == value for key, value in basis.items())
    ):
        return {
            **basis,
            **{key: prior[key] for key in ("at", "speed", "factor", "count")},
        }
    return {}


def calibration_inputs(sample, model, filters=None):
    """Project only comparable filter readings and recent stable flow evidence."""
    result = {}
    for stream, (*_, prefix) in _STREAMS.items():
        if filters:
            # One commissioned loss per bank. Do not double-count series filters.
            loads = [
                item["loading_pct"]
                for key, item in filters.items()
                if item.get("stream", stream if key.startswith(prefix) else None)
                == stream
                and valid(item.get("loading_pct"), 0, 100)
            ]
            if loads:
                result[f"{stream}_filter_loading_pct"] = max(loads)
        prior = _prior({**sample, **result}, model, stream)
        if prior.get("count", 0) >= 3:
            result[f"{stream}_calibration"] = prior["factor"]
    return result


def update_calibration(sample, model):
    """Learn bounded delivery losses from steady measured flow, never predictions.

    Require three readings in a stable operating range. Correct for independently
    commissioned filter loss before learning to avoid applying the same loss twice.
    """
    now = sample["now"]
    result = {}
    for stream, (_, speed_key, meter_key, _) in _STREAMS.items():
        curve = _points(sample, stream)
        if not curve:
            continue
        prior = _prior(sample, model, stream)
        speed, measured = sample.get(speed_key), sample.get(meter_key)
        if measured is None and prior:
            result[stream] = prior
            continue
        if not (valid(speed, 10, 100) and valid(measured, 1, 100000)):
            continue
        expected = _interpolate(curve, speed, 0) * _filter_factor(sample, stream)
        if expected < 1:
            continue
        ratio = measured / expected
        if not valid(ratio, 0.4, 1.4):
            continue
        ratio = min(1.0, ratio)
        stable = (
            prior
            and 30 <= now - prior["at"] <= 120
            and abs(speed - prior["speed"]) <= 2
            and abs(ratio - prior["factor"]) <= 0.1
        )
        result[stream] = {
            **_basis(sample, stream),
            "at": now,
            "speed": speed,
            "count": min(1000, prior["count"] + 1) if stable else 1,
            "factor": 0.75 * prior["factor"] + 0.25 * ratio if stable else ratio,
        }
    return result
