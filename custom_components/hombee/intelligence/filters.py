"""Per-stage observations. An input switch alone cannot measure pressure or life."""

from datetime import date, timedelta
from math import ceil
from statistics import linear_regression

from ..air_panel import PANEL_FLAGS
from .model import clamp, valid

POINTS = {p.key: p for p in PANEL_FLAGS if "_filter_" in p.key}
FILTER_KEYS = tuple(POINTS)


def _alarms(key):
    side, _, n = key.split("_")
    yield f"alarm_{side}_filtr{n}"
    if side != "hepa":
        yield f"alarm_{side}_filter{n}_press"


def _flag(value):
    return bool(value) if value in (0, 1) else None


def _due(config, today):
    replaced = config.get("replaced_on")
    interval = config.get("interval_days")
    if not replaced or not valid(interval, 1, 3650):
        return None
    try:
        start = date.fromisoformat(replaced)
        if start <= today:
            return start + timedelta(days=interval)
    except ValueError, TypeError, OverflowError:
        return None
    return None


def _trend(days, clean, final):
    # At least seven comparable days with half an hour of observations each.
    # Reject flat, noisy or discontinuous series. Don't extrapolate beyond a year.
    usable = [(day, mean) for day, seconds, mean in days if seconds >= 1800]
    if len(usable) < 7 or usable[-1][0] < days[-1][0] - 1:
        return {}
    x, y = zip(*usable, strict=True)
    slope, intercept = linear_regression(x, y)
    if slope * (x[-1] - x[0]) < max(3, (final - clean) * 0.05):
        return {}
    mean = sum(y) / len(y)
    deviation = sum((p - mean) ** 2 for p in y)
    residual = sum((p - (slope * d + intercept)) ** 2 for d, p in usable)
    if not deviation or residual > 0.2 * deviation:
        return {}
    # Anchor the projection to the fit, not a single outlying live pressure.
    fitted = slope * days[-1][0] + intercept
    estimate = ceil((final - fitted) / slope)
    return {
        "pressure_trend_pa_day": round(slope, 2),
        "forecast_days": estimate if 0 < estimate <= 365 else None,
    }


def _update_pressure(history, pressure, elapsed, day):
    """Bound storage and weight averages by time, independent of poll rate."""
    days = history.setdefault("days", [])
    if days and days[-1][0] > day:
        days.clear()
    while days and days[0][0] <= day - 28:
        days.pop(0)
    if not days or days[-1][0] != day:
        days.append([day, 0, pressure])
    if elapsed > 0:
        _, seconds, mean = days[-1]
        seconds += elapsed
        days[-1] = [day, seconds, mean + elapsed * (pressure - mean) / seconds]
    return days


def _pressure(config, history, pressure, flow, *, running, today, elapsed):
    clean, final = config.get("clean_pa"), config.get("final_pa")
    reference = config.get("reference_flow_m3h")
    comparable = (
        running
        and pressure is not None
        and valid(reference, 1, 100000)
        and valid(flow, 0.95 * reference, 1.05 * reference)
    )
    result = {
        "pressure_pa": pressure,
        "flow_m3h": flow if config.get("pressure_entity") else None,
        "at_reference_flow": bool(comparable),
        "loading_pct": None,
        "forecast_days": None,
    }
    if not comparable:
        return result
    # Compare like-for-like pressure drops within the narrow measured band.
    # Fan affinity gives a local approximation, never an airflow measurement.
    normalized = round(
        pressure * (reference / flow) ** config.get("pressure_exponent", 2), 3
    )
    result["reference_pressure_pa"] = normalized
    days = _update_pressure(history, normalized, elapsed, today.toordinal())
    result["observed_days"] = len(days)
    if valid(clean, 0, 5000) and valid(final, 1, 5000) and clean < final:
        # Fraction of available pressure rise consumed, never a lifetime fraction.
        result["loading_pct"] = round(
            clamp(100 * (normalized - clean) / (final - clean), 0, 100), 1
        )
        result.update(_trend(days, clean, final))
    return result


def _status(alert, due, switch, enabled, pressure):
    if alert:
        return "alarm"
    if due:
        return "service_due"
    if switch is not None or pressure is not None:
        return "monitoring"
    return "disabled" if enabled is False else "unknown"


def observe_filter(
    key, config, history, previous, *, raw, panel, pressure, flow, today, elapsed
):
    """Return one stage. Missing or disabled contacts never report 'clean'."""
    point = POINTS[key]
    enabled = _flag(panel.get(point.enabled_by))
    switch = _flag(panel.get(point.variable)) if enabled else None
    alarms = [_flag(raw.get(k)) for k in _alarms(key)]
    alarm = True if any(alarms) else (None if None in alarms else False)
    active = enabled or config or alarm
    running = bool(active and raw.get("fans_running") == 1)
    if history.get("replacement") != config.get("replaced_on"):
        history.clear()
        history["replacement"] = config.get("replaced_on")
        previous = {}
    if running and previous.get("running"):
        history["seconds"] = history.get("seconds", 0) + elapsed
    if (
        elapsed
        and switch is not None
        and previous.get("switch") is not None
        and previous["switch"] != switch
    ):
        history["switch_changes"] = history.get("switch_changes", 0) + 1
    if alarm or switch:
        history["last_alarm"] = today.isoformat()

    # Do not combine readings after changing a sensor or its flow reference.
    identity = [
        config.get(k)
        for k in (
            "pressure_entity",
            "flow_entity",
            "reference_flow_m3h",
            "pressure_exponent",
            "stream",
        )
    ]
    if history.get("source") != identity:
        history.pop("days", None)
        history["source"] = identity
        elapsed = 0
    data = _pressure(
        config,
        history,
        pressure,
        flow,
        running=running,
        today=today,
        elapsed=elapsed if previous.get("at_reference_flow") else 0,
    )
    due = _due(config, today)
    scheduled = (due - today).days if due else None
    pressure_due = (
        data["at_reference_flow"]
        and valid(config.get("final_pa"), 1, 5000)
        and data["reference_pressure_pa"] >= config["final_pa"]
    )
    status = _status(
        alarm or switch,
        pressure_due or (scheduled is not None and scheduled <= 0),
        switch,
        enabled,
        pressure,
    )
    remaining = min(
        (n for n in (scheduled, data["forecast_days"]) if n is not None), default=None
    )
    return {
        **data,
        "status": status,
        "enabled": enabled,
        "switch": switch,
        "alarm": alarm,
        "last_alarm": history.get("last_alarm"),
        "running": running,
        "runtime_h": (
            round(history.get("seconds", 0) / 3600, 2)
            if active or history.get("seconds")
            else None
        ),
        "switch_changes": history.get("switch_changes", 0),
        "service_on": due.isoformat() if due else None,
        "scheduled_days": scheduled,
        "remaining_days": (
            0 if pressure_due else max(0, remaining) if remaining is not None else None
        ),
    }
