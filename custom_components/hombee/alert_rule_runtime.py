"""Observe authorized personal rules at the source without restoring dwell."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

import voluptuous as vol
from homeassistant.auth import EVENT_USER_REMOVED, EVENT_USER_UPDATED
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store

from .alert_rule_conditions import (
    check_definition,
    measurement,
    reset_ready,
    state_transition,
    triggered,
    usable,
)
from .home_alerts import ALERT_LIFETIME_SECONDS, live_transition

RULE_KIND = "personalRule"
LEASE_SECONDS = 900
TOMBSTONE_SECONDS = 86400


@dataclass
class Observation:
    entity_id: str
    unsubscribe: Callable[[], None] | None = None
    timer: Callable[[], None] | None = None
    lease: Callable[[], None] | None = None
    revoke: Callable[[], None] | None = None
    crossing: datetime | None = None
    active_id: str | None = None
    active_state: str | None = None
    armed: bool = False

    def clear(self):
        if self.timer:
            self.timer()
            self.timer = None
        self.crossing = self.active_id = self.active_state = None


def _readable(user, entity_id):
    return (
        user is not None
        and user.is_active
        and user.permissions.check_entity(entity_id, POLICY_READ)
    )


class AlertRuleRuntime:
    """Store only observation parameters. Hombee owns rules and recipients."""

    def __init__(self, hass, runtime):
        self.hass = hass
        self.runtime = runtime
        self.store = Store(hass, 1, "hombee.alert_rule_observations")
        self.rules = {}
        self.observations = {}
        self.lock = asyncio.Lock()
        self.unsubscribers = []
        self.closed = False

    async def load(self):
        saved = await self.store.async_load() or []
        self.rules = {
            (rule["owner"], rule["ruleId"]): rule
            for rule in saved
            if datetime.fromisoformat(rule["expiresAt"]) > datetime.now(UTC)
        }
        self.unsubscribers = [
            self.hass.bus.async_listen(kind, self._access_changed)
            for kind in (
                EVENT_USER_REMOVED,
                EVENT_USER_UPDATED,
                er.EVENT_ENTITY_REGISTRY_UPDATED,
            )
        ]
        await self.refresh()

    def source(self, user, entity_id):
        if not _readable(user, entity_id):
            raise vol.Invalid("Entity is unavailable to this recipient")
        state = self.hass.states.get(entity_id)
        if state is None:
            raise vol.Invalid("Entity is unavailable to this recipient")
        return {
            "entityId": entity_id,
            "name": state.name[:200],
            "state": state.state if usable(state) else None,
            "unit": state.attributes.get("unit_of_measurement"),
        }

    def validate(self, user, definition):
        source = self.source(user, definition["entityId"])
        check_definition(definition, self.hass.states.get(definition["entityId"]))
        return source

    async def apply(self, user, definition, token_id):
        entity_id = definition["entityId"]
        key = (user.id, definition["ruleId"])
        entry = er.async_get(self.hass).async_get(entity_id)
        binding = (entry.domain, entry.platform, entry.unique_id) if entry else None
        token = self.hass.auth.async_get_refresh_token(token_id)
        if token is None or token.user.id != user.id:
            raise vol.Invalid("The observation credential is unavailable")
        lease = {
            "expiresAt": (
                datetime.now(UTC) + timedelta(seconds=LEASE_SECONDS)
            ).isoformat(),
            "tokenId": token_id,
        }
        async with self.lock:
            previous = self.rules.get(key)
            if previous and previous["revision"] > definition["revision"]:
                raise vol.Invalid("The observation revision has changed")
            if previous and previous["revision"] == definition["revision"]:
                if previous.get("removed") or any(
                    previous[field] != value for field, value in definition.items()
                ):
                    raise vol.Invalid("The observation revision has changed")
                resolved = self._resolve(previous)
                if resolved is None:
                    raise vol.Invalid("The source entity is unavailable")
                self.source(user, resolved)
                await self.store.async_save(
                    [
                        state | lease if item == key else state
                        for item, state in self.rules.items()
                    ]
                )
                previous.update(lease)
                if not _readable(user, resolved):
                    self._detach(key)
                elif key not in self.observations:
                    self._attach(key, previous, resolved)
                else:
                    self._extend_lease(key, previous, self.observations[key])
                return
            self.validate(user, definition)
            rule = {
                **definition,
                "binding": binding,
                "lastSent": previous.get("lastSent") if previous else None,
                "owner": user.id,
                **lease,
            }
            updated = self._retain_unexpired() | {key: rule}
            await self.store.async_save(list(updated.values()))
            self.rules = updated
            self._detach(key)
            self._attach(key, rule, entity_id)

    async def remove(self, user_id, rule_id, revision):
        key = (user_id, rule_id)
        async with self.lock:
            rule = self.rules.get(key)
            if rule is None or rule["revision"] <= revision:
                updated = self._retain_unexpired() | {
                    key: {
                        "expiresAt": (
                            datetime.now(UTC) + timedelta(seconds=TOMBSTONE_SECONDS)
                        ).isoformat(),
                        "owner": user_id,
                        "removed": True,
                        "revision": revision,
                        "ruleId": rule_id,
                    }
                }
                await self.store.async_save(list(updated.values()))
                self.rules = updated
                self._detach(key)

    def _retain_unexpired(self):
        now = datetime.now(UTC)
        return {
            key: rule
            for key, rule in self.rules.items()
            if datetime.fromisoformat(rule["expiresAt"]) > now
        }

    @callback
    def _access_changed(self, event):
        self.hass.async_create_task(self.refresh(), "hombee-refresh-alert-rules")

    async def refresh(self):
        if self.closed:
            return
        for key, rule in list(self.rules.items()):
            if rule.get("removed"):
                continue
            user = await self.hass.auth.async_get_user(key[0])
            if self.closed or self.rules.get(key) is not rule:
                continue
            entity_id = self._resolve(rule)
            if (
                entity_id is None
                or not self._leased(rule)
                or not _readable(user, entity_id)
            ):
                self._detach(key)
            elif key not in self.observations:
                self._attach(key, rule, entity_id)
            elif self.observations[key].entity_id != entity_id:
                self._detach(key)
                self._attach(key, rule, entity_id)

    def _resolve(self, rule):
        if binding := rule["binding"]:
            return er.async_get(self.hass).async_get_entity_id(*binding)
        return rule["entityId"]

    def _leased(self, rule):
        token = self.hass.auth.async_get_refresh_token(rule["tokenId"])
        return (
            datetime.fromisoformat(rule["expiresAt"]) > datetime.now(UTC)
            and token is not None
            and token.user.id == rule["owner"]
        )

    @callback
    def _attach(self, key, rule, entity_id):
        if self.closed:
            return
        observation = Observation(entity_id)
        self.observations[key] = observation

        @callback
        def receive(event):
            self._observe(key, rule, observation, event)

        observation.unsubscribe = async_track_state_change_event(
            self.hass, [entity_id], receive
        )
        self._extend_lease(key, rule, observation)

    @callback
    def _extend_lease(self, key, rule, observation):
        if observation.lease:
            observation.lease()
        if observation.revoke:
            observation.revoke()
        remaining = (
            datetime.fromisoformat(rule["expiresAt"]) - datetime.now(UTC)
        ).total_seconds()

        @callback
        def expire(_):
            observation.lease = None
            self._detach(key)

        observation.lease = async_call_later(self.hass, max(0, remaining), expire)

        @callback
        def revoked():
            observation.revoke = None
            self._detach(key)

        observation.revoke = self.hass.auth.async_register_revoke_token_callback(
            rule["tokenId"], revoked
        )

    def _detach(self, key):
        if observation := self.observations.pop(key, None):
            observation.clear()
            if observation.unsubscribe:
                observation.unsubscribe()
            if observation.lease:
                observation.lease()
            if observation.revoke:
                observation.revoke()

    def stop(self):
        self.closed = True
        for unsubscribe in self.unsubscribers:
            unsubscribe()
        for key in list(self.observations):
            self._detach(key)

    @callback
    def _observe(self, key, rule, observation, event):
        old, new = event.data.get("old_state"), event.data.get("new_state")
        age = (datetime.now(UTC) - event.time_fired).total_seconds()
        if new is not None and not (
            new is self.hass.states.get(observation.entity_id)
            and abs((event.time_fired - new.last_updated).total_seconds()) < 5
        ):
            return
        if not (
            0 <= age < ALERT_LIFETIME_SECONDS
            and usable(old)
            and usable(new)
            and live_transition(old, new)
        ):
            observation.clear()
            observation.armed = False
            return
        condition = rule["condition"]
        if condition["kind"] == "state":
            if old.state != new.state:
                observation.clear()
            if state_transition(condition, old, new):
                self._begin(key, rule, observation, event.time_fired, 0)
            return
        self._observe_numeric(key, rule, observation, event)

    @callback
    def _observe_numeric(self, key, rule, observation, event):
        condition = rule["condition"]
        old, new = event.data["old_state"], event.data["new_state"]
        previous, value = (
            measurement(state, condition["unit"]) for state in (old, new)
        )
        if previous is None or value is None:
            observation.clear()
            observation.armed = False
            return
        if reset_ready(condition, previous) or reset_ready(condition, value):
            observation.armed = True
        if not triggered(condition, value):
            observation.clear()
            return
        if observation.armed and not triggered(condition, previous):
            observation.armed = False
            self._begin(
                key, rule, observation, event.time_fired, condition["sustainedSeconds"]
            )

    @callback
    def _begin(self, key, rule, observation, occurred, duration):
        observation.crossing = occurred

        @callback
        def complete(_):
            observation.timer = None
            self.hass.async_create_task(
                self._publish(key, rule, observation, occurred), "hombee-personal-alert"
            )

        if duration:
            observation.timer = async_call_later(self.hass, duration, complete)
        else:
            complete(None)

    async def _publish(self, key, rule, observation, crossing):
        user = await self.hass.auth.async_get_user(key[0])
        async with self.lock:
            if (
                self.observations.get(key) is not observation
                or self.rules.get(key) is not rule
                or observation.crossing != crossing
            ):
                return
            if not self._leased(rule) or not _readable(user, observation.entity_id):
                self._detach(key)
                return
            source = self.hass.states.get(observation.entity_id)
            if not usable(source) or not self.runtime.data.get("pairing"):
                return
            now = datetime.now(UTC)
            condition = rule["condition"]
            last_sent = rule["lastSent"]
            if (
                last_sent
                and (now - datetime.fromisoformat(last_sent)).total_seconds()
                < condition["cooldownSeconds"]
            ):
                return
            if condition["kind"] == "numeric" and not triggered(
                condition, measurement(source, condition["unit"])
            ):
                return
            event_id = str(
                uuid5(
                    NAMESPACE_URL,
                    f"{self.runtime.instance_id}:{rule['ruleId']}:{rule['revision']}"
                    f":{key[0]}:{crossing.isoformat()}",
                )
            )
            persisted = {**rule, "lastSent": now.isoformat()}
            await self.store.async_save(
                [
                    persisted if item == key else value
                    for item, value in self.rules.items()
                ]
            )
            rule["lastSent"] = persisted["lastSent"]
            if observation.crossing != crossing:
                return
            observation.active_id = event_id
            observation.active_state = source.state
        await self.runtime.delivery.enqueue(
            {
                "version": 2,
                "kind": RULE_KIND,
                "eventId": event_id,
                "entityId": observation.entity_id,
                "occurredAt": now.isoformat(),
                "ruleId": rule["ruleId"],
                "revision": rule["revision"],
            },
            None,
        )

    def is_current(self, event, user_id=None):
        for key, observation in self.observations.items():
            if (
                (user_id is not None and key[0] != user_id)
                or key[1] != event["ruleId"]
                or observation.active_id != event["eventId"]
                or observation.entity_id != event["entityId"]
                or self.rules[key]["revision"] != event["revision"]
            ):
                continue
            if not self._leased(self.rules[key]):
                self._detach(key)
                return False
            source = self.hass.states.get(observation.entity_id)
            if not usable(source):
                return False
            condition = self.rules[key]["condition"]
            if condition["kind"] == "state":
                return source.state == observation.active_state
            return triggered(condition, measurement(source, condition["unit"]))
        return False
