"""Optional equipment ratings shared by the configuration UI and planner."""

from typing import NamedTuple

from .model import valid


class Field(NamedTuple):
    minimum: float
    maximum: float
    step: float
    unit: str
    icon: str


FIELDS = {
    "rated_wet_flow_m3h": Field(1, 100000, 1, "m³/h", "mdi:weather-windy"),
    "recovery_efficiency_pct": Field(0, 100, 0.1, "%", "mdi:heat-exchanger"),
    "supply_fan_w": Field(1, 100000, 1, "W", "mdi:fan"),
    "exhaust_fan_w": Field(1, 100000, 1, "W", "mdi:fan"),
    "coil_heat_kw": Field(0.01, 1000, 0.01, "kW", "mdi:fire"),
    "coil_cool_kw": Field(0.01, 1000, 0.01, "kW", "mdi:snowflake"),
    "steam_kg_h": Field(0.01, 1000, 0.01, "kg/h", "mdi:water"),
    "steam_kw": Field(0.01, 1000, 0.01, "kW", "mdi:flash"),
}


def ratings(options):
    """Keep only valid scalar inputs, including zero recovery efficiency."""
    return {
        key: options[key]
        for key, field in FIELDS.items()
        if valid(options.get(key), field.minimum, field.maximum)
    }
