"""Commissioning data shared by the HA options form and admin API."""

from datetime import date

import voluptuous as vol
from homeassistant.helpers import selector

from ..air_panel import PANEL_FLAGS

FAN_TOPOLOGIES = ("wet_exhaust", "balanced")
FLUIDS = ("water", "propylene", "ethylene")
CHOICES = {"fan_topology": FAN_TOPOLOGIES, "glycol_type": FLUIDS}
PROBE_SLOTS = tuple(f"aux{n}" for n in range(1, 5)) + tuple(
    f"free{n}" for n in range(1, 4)
)
# Smart Controls unit code and plausible limits in physical units.
PROBE_ROLES = {
    "room_temperature": (1, 2, 45),
    "room_humidity": (2, 1, 100),
    "outdoor_temperature": (1, -60, 65),
    "outdoor_humidity": (2, 0, 100),
    "co2": (5, 300, 20000),
    "supply_flow": (4, 0, 100000),
    "fresh_air": (4, 0, 100000),
    "water_return_temperature": (1, -60, 120),
}


def _number(value):
    if type(value) not in (int, float):
        raise vol.Invalid("Expected a number")
    return value


def _range(low, high):
    return vol.All(_number, vol.Range(min=low, max=high))


def _iso_day(value):
    if not isinstance(value, str):
        raise vol.Invalid("Use YYYY-MM-DD")
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise vol.Invalid("Use YYYY-MM-DD")


_SENSOR = vol.All(str, vol.Match(r"^sensor\.[a-z0-9]+(?:_[a-z0-9]+)*\Z"))
_TEXT = vol.All(str, vol.Length(min=1, max=64))
_FILTER = vol.Schema(
    {
        vol.Optional("type"): _TEXT,
        vol.Optional("class"): _TEXT,
        vol.Optional("clean_pa"): _range(0, 5000),
        vol.Optional("final_pa"): _range(1, 5000),
        vol.Optional("reference_flow_m3h"): _range(1, 100000),
        vol.Optional("interval_days"): vol.All(
            _number, int, vol.Range(min=1, max=3650)
        ),
        vol.Optional("replaced_on"): _iso_day,
        vol.Optional("stream"): vol.In(("supply", "fresh", "exhaust", "recirculation")),
        vol.Optional("switch_pa"): _range(1, 5000),
        vol.Optional("pressure_exponent"): _range(1, 2),
        vol.Optional("service_volume_m3"): _range(1, 1_000_000_000),
        vol.Optional("pressure_entity"): _SENSOR,
        vol.Optional("flow_entity"): _SENSOR,
    }
)


def _filter(value):
    config = _FILTER(value)
    if config.get("clean_pa", -1) >= config.get("final_pa", 5001):
        raise vol.Invalid("Final pressure drop must exceed clean pressure drop")
    return config


def _roles(value):
    roles = vol.Schema({vol.In(PROBE_SLOTS): vol.In(PROBE_ROLES)})(value)
    if len(roles) != len(set(roles.values())):
        raise vol.Invalid("Assign each probe role once")
    return roles


def _curve(value):
    if not isinstance(value, list) or not 2 <= len(value) <= 21:
        raise vol.Invalid("Expected 2 to 21 fan curve points")
    last_speed = last_flow = -1
    for point in value:
        if not isinstance(point, list) or len(point) != 2:
            raise vol.Invalid("Each fan curve point needs speed and airflow")
        speed, flow = map(_number, point)
        if not last_speed < speed <= 100 or not last_flow < flow <= 100000:
            raise vol.Invalid("Fan speed and airflow must increase within range")
        last_speed, last_flow = speed, flow
    if value[0] != [0, 0] or last_speed != 100 or last_flow < 1:
        raise vol.Invalid("A fan curve must start at [0, 0] and end at 100%")
    return value


STRUCTURED = {
    "filters": vol.Schema(
        {vol.Optional(p.key): _filter for p in PANEL_FLAGS if "_filter_" in p.key}
    ),
    "probe_roles": _roles,
    "supply_fan_curve": _curve,
    "exhaust_fan_curve": _curve,
}


class OccupantsSelector(selector.NumberSelector):
    """Match the integer field in the hosted Air contract."""

    def __init__(self, field):
        super().__init__(
            selector.NumberSelectorConfig(
                min=field.minimum,
                max=field.maximum,
                step=1,
                mode=selector.NumberSelectorMode.BOX,
            )
        )

    def __call__(self, value):
        if type(value) is not int:
            raise vol.Invalid("Occupants must be a whole number")
        super().__call__(value)
        return value


class AirSensorSelector(selector.EntitySelector):
    """Keep the stored value addressable by both hass.states and Hombee."""

    def __init__(self):
        super().__init__(selector.EntitySelectorConfig(domain="sensor"))

    def __call__(self, value):
        return _SENSOR(super().__call__(value))


class InstallationSelector(selector.ObjectSelector):
    """Keep the editor serializable while validating structured data on submission."""

    def __init__(self, key):
        super().__init__()
        self._validate = STRUCTURED[key]

    def __call__(self, data):
        return self._validate(data)


def installation_schema():
    return {
        **{vol.Optional(key): InstallationSelector(key) for key in STRUCTURED},
        **{
            vol.Optional(key): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(values),
                    translation_key=key,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
            for key, values in CHOICES.items()
        },
    }
