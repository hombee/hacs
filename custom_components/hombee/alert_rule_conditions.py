"""Typed, side-effect-free Home Assistant alert conditions."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from math import isfinite

import voluptuous as vol
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers import config_validation as cv

from .doorbell_models import KEY

_INVALID = frozenset((STATE_UNKNOWN, STATE_UNAVAILABLE, ""))
_MAX_DELAY = 86_400


def _number(value):
    if type(value) not in (int, float) or not isfinite(value):
        raise vol.Invalid("Expected a finite number")
    return value


def _state(value):
    if not isinstance(value, str) or value in _INVALID or len(value) > 255:
        raise vol.Invalid("Select a known state")
    return value


CONDITION = vol.Any(
    vol.Schema(
        {
            vol.Required("kind"): "state",
            vol.Optional("fromState"): _state,
            vol.Optional("toState"): _state,
            vol.Optional("cooldownSeconds", default=0): vol.All(
                int, vol.Range(min=0, max=_MAX_DELAY)
            ),
        }
    ),
    vol.Schema(
        {
            vol.Required("kind"): "numeric",
            vol.Required("direction"): vol.In(("above", "below")),
            vol.Required("threshold"): _number,
            vol.Required("unit"): vol.Any(None, KEY),
            vol.Optional("resetThreshold"): _number,
            vol.Optional("sustainedSeconds", default=0): vol.All(
                int, vol.Range(min=0, max=_MAX_DELAY)
            ),
            vol.Optional("cooldownSeconds", default=0): vol.All(
                int, vol.Range(min=0, max=_MAX_DELAY)
            ),
        }
    ),
)
DEFINITION = vol.Schema(
    {
        vol.Required("ruleId"): KEY,
        vol.Required("revision"): vol.All(int, vol.Range(min=1)),
        vol.Required("entityId"): cv.entity_id,
        vol.Required("condition"): CONDITION,
    }
)


def usable(state):
    return bool(
        state is not None
        and state.state not in _INVALID
        and not state.attributes.get("restored", False)
    )


def measurement(state, unit):
    """Convert temperatures explicitly and require exact units elsewhere."""
    if not usable(state):
        return None
    actual = state.attributes.get("unit_of_measurement")
    try:
        value = Decimal(state.state)
        if not value.is_finite() or abs(value) > Decimal("1e100"):
            return None
        if unit == actual:
            return value
        if actual == "°F" and unit == "°C":
            return (value - 32) * 5 / 9
        if actual == "°C" and unit == "°F":
            return value * 9 / 5 + 32
    except InvalidOperation, TypeError, ValueError:
        pass
    return None


def check_definition(definition, source):
    if not usable(source):
        raise vol.Invalid("The current entity state is unavailable")
    condition = definition["condition"]
    if condition["kind"] == "state":
        if condition.get("fromState") == condition.get("toState") and (
            "fromState" in condition
        ):
            raise vol.Invalid("Pick two different states")
        return
    if measurement(source, condition["unit"]) is None:
        raise vol.Invalid("The source does not provide a number in compatible units")
    reset = condition.get("resetThreshold")
    if reset is not None and (
        (condition["direction"] == "above" and reset > condition["threshold"])
        or (condition["direction"] == "below" and reset < condition["threshold"])
    ):
        raise vol.Invalid("The reset threshold must be outside the alert range")


def state_transition(condition, old, new):
    return (
        old.state != new.state
        and condition.get("fromState", old.state) == old.state
        and condition.get("toState", new.state) == new.state
    )


def triggered(condition, value):
    if value is None:
        return False
    limit = Decimal(str(condition["threshold"]))
    return value >= limit if condition["direction"] == "above" else value <= limit


def reset_ready(condition, value):
    if value is None:
        return False
    limit = Decimal(str(condition.get("resetThreshold", condition["threshold"])))
    return value < limit if condition["direction"] == "above" else value > limit
