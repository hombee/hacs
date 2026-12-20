"""Out-of-sample room-temperature errors for the selected nominal plan."""

from math import sqrt

from .model import valid

HORIZONS = (1, 3, 6, 24)
_GRACE = 300


def _scores(model, hours):
    history = model.get("forecast_quality") if isinstance(model, dict) else None
    row = history.get(str(hours)) if isinstance(history, dict) else None
    if (
        isinstance(row, list)
        and len(row) == 4
        and type(row[0]) is int
        and 0 < row[0] <= 10_000_000
        and valid(row[1], 0, 200)
        and valid(row[2], -200, 200)
        and valid(row[3], 0, 40000)
    ):
        return row
    return [0, 0, 0, 0]


def metrics(model, hours):
    count, mae, bias, mse = _scores(model, hours)
    if not count:
        return {"samples": 0}
    return {
        "samples": count,
        "mae_c": round(mae, 3),
        "bias_c": round(bias, 3),
        "rmse_c": round(sqrt(mse), 3),
    }


def update_quality(model, now=None, observed=None, predictions=None):
    """Score each frozen forecast once. Skip missed deadlines and invalid scans."""
    scores = {str(h): _scores(model, h) for h in HORIZONS}
    if predictions is None:
        return scores
    history = model.get("forecast_quality")
    queue = history.get("pending") if isinstance(history, dict) else None
    pending = []
    last = -3600
    for row in queue[-25:] if isinstance(queue, list) else ():
        if not (
            isinstance(row, list)
            and len(row) == 1 + len(HORIZONS)
            and valid(row[0], max(0, last + 3600, now - 86400 - _GRACE), now)
        ):
            continue
        last = row[0]
        remaining = [last]
        for hours, prediction in zip(HORIZONS, row[1:], strict=True):
            age = now - last - 3600 * hours
            value = prediction if valid(prediction, -100, 100) else None
            if value is not None and 0 <= age <= _GRACE:
                error = value - observed
                count, *means = scores[str(hours)]
                count = min(count + 1, 10_000_000)
                errors = (abs(error), error, error**2)
                scores[str(hours)] = [
                    count,
                    *(m + (e - m) / count for m, e in zip(means, errors, strict=True)),
                ]
            remaining.append(value if age < 0 else None)
        if any(v is not None for v in remaining[1:]):
            pending.append(remaining)
    if now - last >= 3600:
        pending.append([now, *(predictions[h] for h in HORIZONS)])
    return {**scores, "pending": pending}
