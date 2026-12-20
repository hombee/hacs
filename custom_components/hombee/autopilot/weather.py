"""One local HA weather cache shared by linked and standalone Air units."""

import asyncio
from datetime import UTC, datetime
from math import exp, radians, sin
from time import time

from aiohttp import ClientError
from astral.sun import elevation
from homeassistant.components.weather import WeatherEntityFeature
from homeassistant.const import UnitOfSpeed, UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.sun import get_astral_observer
from homeassistant.util.unit_conversion import SpeedConverter, TemperatureConverter


def _provider(hass):
    candidates = [
        state
        for state in hass.states.async_all("weather")
        if state.state not in ("unknown", "unavailable")
        and isinstance(state.attributes.get("supported_features"), int)
        and state.attributes["supported_features"]
        & WeatherEntityFeature.FORECAST_HOURLY
    ]
    return candidates[0] if len(candidates) == 1 else None


def _number(value, low, high):
    return type(value) in (float, int) and low <= value <= high


def _solar(observer, at, clouds):
    """Haurwitz clear-sky horizontal irradiance with cloud attenuation, W/m²."""
    if not _number(clouds, 0, 100):
        return None
    altitude = elevation(
        observer, datetime.fromtimestamp(at, UTC), with_refraction=False
    )
    mu = sin(radians(altitude))
    if mu <= 0:
        return 0.0
    return round(1098 * mu * exp(-0.059 / mu) * (1 - 0.75 * (clouds / 100) ** 3.4), 1)


def _wind(data, unit):
    speed = data.get("wind_speed")
    if _number(speed, 0, 1000) and unit:
        try:
            speed = SpeedConverter.convert(speed, unit, UnitOfSpeed.METERS_PER_SECOND)
        except HomeAssistantError, ValueError, TypeError:
            return None
        if _number(speed, 0, 75):
            return round(speed, 3)
    return None


def current_conditions(hass, now):
    """Only recent current observations may train the model, never future rows."""
    entity = _provider(hass)
    if not entity or not 0 <= now - entity.last_reported.timestamp() <= 7200:
        return {}
    attrs = entity.attributes
    wind = _wind(attrs, attrs.get("wind_speed_unit"))
    solar = _solar(get_astral_observer(hass), now, attrs.get("cloud_coverage"))
    values = {"wind_m_s": wind, "solar_estimate_w_m2": solar}
    return {k: v for k, v in values.items() if v is not None}


def _hour_values(item, unit, wind_unit):
    row = {}
    temp = item.get("temperature")
    if _number(temp, -150, 400):
        try:
            temp = TemperatureConverter.convert(temp, unit, UnitOfTemperature.CELSIUS)
        except HomeAssistantError, ValueError, TypeError:
            temp = None
        if _number(temp, -60, 65):
            row["outdoorTemperatureC"] = temp
    if _number(item.get("humidity"), 1, 100):
        row["outdoorHumidity"] = item["humidity"]
    if (wind := _wind(item, wind_unit)) is not None:
        row["windSpeedMps"] = wind
    return row


def _quarters(hass, entity, items, now):
    """Map each hourly row only to covered UTC quarters, without extrapolation."""
    attrs = entity.attributes
    unit = attrs.get("temperature_unit", hass.config.units.temperature_unit)
    observer = get_astral_observer(hass)
    first = int(now // 900) * 900
    result = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            dt = datetime.fromisoformat(item["datetime"])
            if dt.tzinfo is None:
                continue
            start = dt.timestamp()
        except ValueError, KeyError, TypeError, OverflowError, OSError:
            continue
        if start < first - 3600 or start >= first + 86400:
            continue
        row = _hour_values(item, unit, attrs.get("wind_speed_unit"))
        at = int(start // 900) * 900
        if at < start:
            at += 900
        for point in range(at, at + 3600, 900):
            if not first <= point < first + 86400:
                continue
            values = row.copy()
            solar = _solar(observer, point + 450, item.get("cloud_coverage"))
            if solar is not None:
                values["solarEstimateWm2"] = solar
            if values:
                result[point] = values
    return result


class WeatherCache:
    """Bounded, optional forecast. No HA service waits on the PLC control path."""

    def __init__(self, hass):
        self.hass = hass
        self.rows = {}
        self.local_rows = {}
        self.due = 0
        self.provider = None

    def _due(self, now):
        entity = (
            _provider(self.hass)
            if self.hass.services.has_service("weather", "get_forecasts")
            else None
        )
        provider = entity.entity_id if entity else None
        if self.provider != provider:
            self.provider = provider
            self.rows = {}
            self.local_rows = {}
            self.due = 0
        if entity and now >= self.due:
            self.due = now + 900
            return entity
        return None

    async def _fetch(self, entity):
        try:
            async with asyncio.timeout(3):
                data = await self.hass.services.async_call(
                    "weather",
                    "get_forecasts",
                    {"entity_id": entity.entity_id, "type": "hourly"},
                    blocking=True,
                    return_response=True,
                )
            rows = _quarters(
                self.hass, entity, data[entity.entity_id]["forecast"], time()
            )
        except (
            TimeoutError,
            HomeAssistantError,
            ClientError,
            KeyError,
            TypeError,
            ValueError,
            OverflowError,
            AttributeError,
        ):
            rows = {}
        if self.provider == entity.entity_id:
            self.rows = rows
            self.local_rows = {
                at: {"start": datetime.fromtimestamp(at, UTC).isoformat(), **values}
                for at, values in rows.items()
            }
            if not rows:
                self.due = time() + 60

    async def refresh(self):
        if entity := self._due(time()):
            await self._fetch(entity)

    def local(self, now):
        if entity := self._due(now):
            self.hass.async_create_background_task(
                self._fetch(entity), "hombee_air_weather", eager_start=False
            )
        return [
            row for at, row in self.local_rows.items() if now - 900 < at < now + 86400
        ]
