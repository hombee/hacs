"""Recognize fresh HA alert transitions and authorize their delivery."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5

from homeassistant.auth.permissions.const import POLICY_READ

ALERT_LIFETIME_SECONDS = 60
ALARM_STATES = frozenset(
    {
        "armed_away",
        "armed_custom_bypass",
        "armed_home",
        "armed_night",
        "armed_vacation",
        "pending",
    }
)
ALERT_KINDS = ("alarmTriggered", "waterLeak")


def alert_kind(state):
    kind = source_kind(state)
    if (kind == "alarmTriggered" and state.state == "triggered") or (
        kind == "waterLeak" and state.state == "on"
    ):
        return kind
    return None


def source_kind(state):
    if state.domain == "alarm_control_panel":
        return "alarmTriggered"
    if (
        state.domain == "binary_sensor"
        and state.attributes.get("device_class") == "moisture"
    ):
        return "waterLeak"
    return None


def alert_event(instance_id, old, new):
    if old.entity_id != new.entity_id or not live_transition(old, new):
        return None
    kind = alert_kind(new)
    if kind is None or source_kind(old) != kind:
        return None
    if kind == "alarmTriggered":
        if old.state not in ALARM_STATES:
            return None
    elif kind != "waterLeak" or old.state != "off":
        return None
    occurred = new.last_changed
    if not 0 <= (datetime.now(UTC) - occurred).total_seconds() < ALERT_LIFETIME_SECONDS:
        return None
    return {
        "version": 2,
        "kind": kind,
        "eventId": _event_id(instance_id, kind, new),
        "entityId": new.entity_id,
        "occurredAt": occurred.isoformat(),
    }


def live_transition(old, new):
    """Ignore restore placeholders and an update older than its predecessor."""
    return (
        not old.attributes.get("restored", False)
        and not new.attributes.get("restored", False)
        and new.last_changed >= old.last_changed
    )


def _event_id(instance_id, kind, state):
    return str(
        uuid5(
            NAMESPACE_URL,
            f"{instance_id}:{kind}:{state.entity_id}:{state.last_changed.isoformat()}",
        )
    )


def is_current_alert(hass, instance_id, event):
    state = hass.states.get(event["entityId"])
    return (
        state is not None
        and alert_kind(state) == event["kind"]
        and _event_id(instance_id, event["kind"], state) == event["eventId"]
    )


def can_read_alert_source(hass, user, kind, entity_id):
    state = hass.states.get(entity_id)
    return (
        state is not None
        and source_kind(state) == kind
        and user.permissions.check_entity(entity_id, POLICY_READ)
    )


def can_subscribe_to_alert(hass, user, kind):
    return any(
        source_kind(state) == kind
        and user.permissions.check_entity(state.entity_id, POLICY_READ)
        for state in hass.states.async_all()
    )
