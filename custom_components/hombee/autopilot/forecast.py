"""Validate explicit tariff/forecast rows; never synthesize household prices."""

from datetime import UTC, datetime

from .engine import RejectedError, number


def normalized_forecast(rows, now):
    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise RejectedError("Forecast rows must be objects")
        start = datetime.fromisoformat(row["start"].replace("Z", "+00:00"))
        timestamp = start.timestamp()
        if (
            start.tzinfo is None
            or start.utcoffset().total_seconds() != 0
            or timestamp % 900
            or timestamp in seen
        ):
            raise RejectedError("Forecast requires unique UTC quarter-hour slots")
        if timestamp + 900 <= now or timestamp > now + 48 * 3600:
            continue
        seen.add(timestamp)
        output = {"start": start.astimezone(UTC).isoformat().replace("+00:00", "Z")}
        for key in (
            "buyPrice",
            "sellPrice",
            "baseLoadKw",
            "pvKw",
            "outdoorTemperatureC",
        ):
            output[key] = number(row[key])
        if (
            output["baseLoadKw"] < 0
            or output["pvKw"] < 0
            or not -80 <= output["outdoorTemperatureC"] <= 65
        ):
            raise RejectedError("Forecast values outside physical bounds")
        result.append(output)
    return sorted(result, key=lambda row: row["start"])[:192]
