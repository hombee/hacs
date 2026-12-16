"""Moist air at standard atmospheric pressure, using the Magnus approximation."""

from math import exp, log


def _saturation(temperature: float) -> float:
    """Water vapour pressure in hPa over liquid water."""
    return 6.112 * exp(17.62 * temperature / (243.12 + temperature))


def humidity_ratio(temperature: float, humidity: float) -> float:
    """Grams of water per kg of dry air."""
    pressure = _saturation(temperature) * humidity / 100
    return 621.945 * pressure / (1013.25 - pressure)


def relative_humidity(temperature: float, ratio: float) -> float:
    """Relative humidity (%) at a given humidity ratio in g/kg."""
    return 101325 * ratio / ((621.945 + ratio) * _saturation(temperature))


def dew_point(temperature: float, humidity: float) -> float:
    """Dew point in degrees Celsius for a positive relative humidity (%)."""
    gamma = log(humidity / 100) + 17.62 * temperature / (243.12 + temperature)
    return 243.12 * gamma / (17.62 - gamma)


def enthalpy(temperature: float, ratio: float) -> float:
    """Specific enthalpy in kJ per kg dry air, ratio in g/kg."""
    return 1.006 * temperature + ratio * (2.501 + 0.00186 * temperature)
