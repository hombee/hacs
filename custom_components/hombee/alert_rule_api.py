"""Authenticated alert rule operations on the existing Hombee HA connection."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.helpers import config_validation as cv

from .alert_rule_conditions import DEFINITION
from .const import DOMAIN
from .doorbell_models import KEY


def _instance(hass, msg):
    runtime = hass.data[DOMAIN]["doorbells"]
    if runtime.instance_id != msg["instanceId"] or not runtime.data.get("pairing"):
        raise vol.Invalid("Home Assistant pairing is unavailable")
    return runtime.alert_rules


def _reply(connection, msg, **result):
    connection.send_result(msg["id"], {"instanceId": msg["instanceId"], **result})


def _invalid(connection, msg, error):
    connection.send_error(msg["id"], "invalid_alert_rule", str(error))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/doorbells/rule_sources",
        vol.Required("instanceId"): KEY,
        vol.Optional("query", default=""): vol.All(str, vol.Length(max=100)),
        vol.Optional("after"): cv.entity_id,
    }
)
@websocket_api.async_response
async def sources(hass, connection, msg):
    try:
        runtime = _instance(hass, msg)
        after = msg.get("after", "")
        query = msg["query"].casefold()
        matches = []
        for state in sorted(hass.states.async_all(), key=lambda state: state.entity_id):
            if state.entity_id <= after or (
                query not in state.entity_id and query not in state.name.casefold()
            ):
                continue
            try:
                source = runtime.source(connection.user, state.entity_id)
            except vol.Invalid:
                continue
            matches.append(source)
            if len(matches) > 100:
                break
        cursor = matches[99]["entityId"] if len(matches) > 100 else None
        _reply(connection, msg, sources=matches[:100], next=cursor)
    except vol.Invalid as error:
        _invalid(connection, msg, error)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/doorbells/validate_rule",
        vol.Required("instanceId"): KEY,
        vol.Required("definition"): DEFINITION,
    }
)
@websocket_api.async_response
async def validate(hass, connection, msg):
    try:
        source = _instance(hass, msg).validate(connection.user, msg["definition"])
        _reply(connection, msg, source=source)
    except vol.Invalid as error:
        _invalid(connection, msg, error)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/doorbells/apply_rule",
        vol.Required("instanceId"): KEY,
        vol.Required("definition"): DEFINITION,
    }
)
@websocket_api.async_response
async def apply(hass, connection, msg):
    try:
        await _instance(hass, msg).apply(
            connection.user, msg["definition"], connection.refresh_token_id
        )
        _reply(connection, msg)
    except vol.Invalid as error:
        _invalid(connection, msg, error)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/doorbells/remove_rule",
        vol.Required("instanceId"): KEY,
        vol.Required("ruleId"): KEY,
        vol.Required("revision"): vol.All(int, vol.Range(min=1)),
    }
)
@websocket_api.async_response
async def remove(hass, connection, msg):
    try:
        await _instance(hass, msg).remove(
            connection.user.id, msg["ruleId"], msg["revision"]
        )
        _reply(connection, msg)
    except vol.Invalid as error:
        _invalid(connection, msg, error)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/doorbells/authorize_rule",
        vol.Required("instanceId"): KEY,
        vol.Required("ruleId"): KEY,
        vol.Required("revision"): vol.All(int, vol.Range(min=1)),
        vol.Required("eventId"): KEY,
        vol.Required("entityId"): cv.entity_id,
    }
)
@websocket_api.async_response
async def authorize(hass, connection, msg):
    try:
        runtime = _instance(hass, msg)
        runtime.source(connection.user, msg["entityId"])
        _reply(connection, msg, active=runtime.is_current(msg, connection.user.id))
    except vol.Invalid as error:
        _invalid(connection, msg, error)


RULE_COMMANDS = (sources, validate, apply, remove, authorize)
