"""Real HA tariff and solar source normalization, with explicit forecast estimates."""

from datetime import UTC, datetime

from .engine import RejectedError, number


def timestamp(value):
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        return number(value)
    if parsed.tzinfo is None:
        raise RejectedError("Source timestamps must include a timezone")
    return parsed.timestamp()


def prices(attributes, currency, price_unit, slot_minutes=15):
    """Nord Pool raw_today/raw_tomorrow and common timestamped price arrays."""
    unit = str(attributes.get("unit_of_measurement", ""))
    source_currency = attributes.get("currency")
    if source_currency and source_currency.upper() != currency.upper():
        raise RejectedError("Tariff currency conversion is not configured")
    for known in ("PLN", "EUR", "USD", "GBP", "NOK", "SEK", "DKK"):
        if known in unit.upper() and known != currency.upper():
            raise RejectedError("Tariff sensor uses a different currency")
    factor = {"currency_per_kwh": 1, "currency_per_mwh": 0.001, "cents_per_kwh": 0.01}[
        price_unit
    ]
    if "/MWh" in unit and price_unit != "currency_per_mwh":
        raise RejectedError("Confirm the sensor's MWh price unit")
    rows = _tariff_rows(attributes, slot_minutes, factor)
    unique = {}
    for start, end, price in rows:
        if start in unique and unique[start] != (end, price):
            raise RejectedError("Conflicting tariff intervals")
        unique[start] = (end, price)
    return [(start, end, price) for start, (end, price) in sorted(unique.items())]


def _tariff_rows(attributes, slot_minutes, factor):
    rows = []
    for field in ("raw_today", "raw_tomorrow", "prices", "data", "forecast"):
        source = attributes.get(field)
        if isinstance(source, dict):
            source = [
                {"start": start, "value": value} for start, value in source.items()
            ]
        if not isinstance(source, list):
            continue
        for row in source:
            if not isinstance(row, dict):
                continue
            start = row.get(
                "start", row.get("start_time", row.get("time", row.get("datetime")))
            )
            value = row.get("value", row.get("price", row.get("total")))
            if start is None or value is None:
                continue
            begin = timestamp(start)
            end = (
                timestamp(row["end"])
                if row.get("end") is not None
                else begin + slot_minutes * 60
            )
            if not begin < end or end - begin > 86400:
                raise RejectedError("Invalid tariff interval")
            rows.append((begin, end, number(value) * factor))
    return rows


def solar(attributes):
    """Solcast detailedForecast (kW), Forecast.Solar watts (W)."""
    result = []
    for key in ("detailedForecast", "detailed_forecast"):
        for row in attributes.get(key, []):
            if (
                not isinstance(row, dict)
                or "period_start" not in row
                or "pv_estimate" not in row
            ):
                continue
            start = timestamp(row["period_start"])
            end = (
                timestamp(row["period_end"]) if row.get("period_end") else start + 1800
            )
            result.append((start, end, max(0, number(row["pv_estimate"]))))
    watts = attributes.get("watts")
    if isinstance(watts, dict):
        for start, value in watts.items():
            begin = timestamp(start)
            result.append((begin, begin + 900, max(0, number(value)) / 1000))
    return result


def value_at(series, at):
    values = [value for start, end, value in series if start <= at < end]
    if len(set(values)) > 1:
        raise RejectedError("Overlapping source intervals disagree")
    return values[0] if values else None


def fixed_tariff(import_price, export_price, now):
    """A confirmed fixed contract supplies 96 quarter-hour price slots."""
    start = int(number(now) // 900) * 900
    end = start + 96 * 900
    return [(start, end, number(import_price))], [(start, end, number(export_price))]


def build_forecast(buy, sell, pv, *, base_kw, outdoor_c, now, has_pv, fixed_sell=None):
    """Only known tariff slots are emitted; no missing-price extrapolation."""
    result = []
    start = int(now // 900) * 900
    for at in range(start, start + 48 * 3600, 900):
        buy_price = value_at(buy, at)
        sell_price = value_at(sell, at) if sell else fixed_sell
        solar_kw = value_at(pv, at) if has_pv else 0
        if buy_price is None or sell_price is None or solar_kw is None:
            continue
        result.append(
            {
                "start": datetime.fromtimestamp(at, UTC)
                .isoformat()
                .replace("+00:00", "Z"),
                "buyPrice": buy_price,
                "sellPrice": sell_price,
                "baseLoadKw": max(0, number(base_kw)),
                "pvKw": solar_kw,
                "outdoorTemperatureC": number(outdoor_c),
            }
        )
    return result
