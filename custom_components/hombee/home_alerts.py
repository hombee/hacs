"""Recognize fresh HA alert transitions and authorize their delivery."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5

from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.core import CoreState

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
# Only alarms and leaks are selectable as stronger alerts. The two built-in
# rules need event-specific authorization and never request an alarm sound.
ALERT_KINDS = ("alarmTriggered", "waterLeak")
EVENT_KINDS = (*ALERT_KINDS, "deviceOffline", "alarmDisarmedWhileAway")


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


def _away_at_disarm(person, panel):
    return (
        person.state == "not_home"
        and person.last_changed <= panel.last_changed
        and not person.attributes.get("restored", False)
    )


def _disarm_id(instance_id, panel, people):
    # Bind access checks and retries to the same set of people and states.
    # No person identifiers, names or individual locations leave HA.
    cohort = sorted(
        (
            person.entity_id,
            person.last_changed.isoformat(),
            _away_at_disarm(person, panel),
        )
        for person in people
    )
    return _event_id(instance_id, f"alarmDisarmedWhileAway:{cohort}", panel)


def _observation(hass, instance_id, old, new):
    """Provide transition facts. The gateway applies the rules per home."""
    if hass.state is not CoreState.running or old.state == new.state:
        return None
    if new.state == "unavailable":
        name = old.attributes.get("friendly_name")
        label = name.strip() if isinstance(name, str) else ""
        return {
            "kind": "deviceOffline",
            "eventId": _event_id(instance_id, "deviceOffline", new),
            "deviceName": (label or new.entity_id)[:500],
        }
    if (
        new.domain == "alarm_control_panel"
        and new.state == "disarmed"
        and old.state.startswith("armed_")
    ):
        people = hass.states.async_all("person")
        return {
            "kind": "alarmDisarmedWhileAway",
            "eventId": _disarm_id(instance_id, new, people),
            "previousState": old.state,
            "personCount": len(people),
            "awayCount": sum(_away_at_disarm(person, new) for person in people),
        }
    return None


def alert_event(hass, instance_id, old, new):
    if old.entity_id != new.entity_id or not live_transition(old, new):
        return None
    if old.state in ("unknown", "unavailable"):
        return None
    occurred = new.last_changed
    if not 0 <= (datetime.now(UTC) - occurred).total_seconds() < ALERT_LIFETIME_SECONDS:
        return None
    kind = alert_kind(new)
    if kind is None:
        observation = _observation(hass, instance_id, old, new)
        if observation is None:
            return None
    else:
        if (
            source_kind(old) != kind
            or (kind == "alarmTriggered" and old.state not in ALARM_STATES)
            or (kind == "waterLeak" and old.state != "off")
        ):
            return None
        observation = {"kind": kind, "eventId": _event_id(instance_id, kind, new)}
    return {
        **observation,
        "version": 2,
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
    if state is None or state.attributes.get("restored", False):
        return False
    kind = event["kind"]
    if kind == "alarmDisarmedWhileAway":
        return (
            state.domain == "alarm_control_panel"
            and state.state == "disarmed"
            and _disarm_id(instance_id, state, hass.states.async_all("person"))
            == event["eventId"]
        )
    active = (
        state.state == "unavailable"
        if kind == "deviceOffline"
        else alert_kind(state) == kind
    )
    return active and _event_id(instance_id, kind, state) == event["eventId"]


def can_read_alert_source(hass, user, kind, entity_id):
    state = hass.states.get(entity_id)
    if state is None or not user.permissions.check_entity(entity_id, POLICY_READ):
        return False
    if kind == "deviceOffline":
        return True
    if kind == "alarmDisarmedWhileAway":
        people = hass.states.async_all("person")
        return (
            state.domain == "alarm_control_panel"
            and bool(people)
            and all(
                user.permissions.check_entity(person.entity_id, POLICY_READ)
                for person in people
            )
        )
    return source_kind(state) == kind


def can_subscribe_to_alert(hass, user, kind):
    return any(
        source_kind(state) == kind
        and user.permissions.check_entity(state.entity_id, POLICY_READ)
        for state in hass.states.async_all()
    )
