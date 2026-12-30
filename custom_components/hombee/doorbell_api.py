"""Authenticated, versioned doorbell configuration API."""

from __future__ import annotations

from uuid import uuid4

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .alert_rule_api import RULE_COMMANDS
from .const import DOMAIN
from .doorbell_models import KEY, visible
from .doorbell_runtime import DoorbellRuntime
from .home_alerts import (
    ALERT_KINDS,
    EVENT_KINDS,
    can_read_alert_source,
    can_subscribe_to_alert,
    is_current_alert,
)


async def async_setup_doorbells(hass):
    runtime = DoorbellRuntime(hass)
    await runtime.load()
    hass.data.setdefault(DOMAIN, {})["doorbells"] = runtime
    for command in (
        status,
        configure,
        save,
        authorize_alert,
        alert_capabilities,
        *RULE_COMMANDS,
    ):
        websocket_api.async_register_command(hass, command)

    async def report(call):
        doorbell = next(
            (
                item
                for item in runtime.doorbells()
                if item["id"] == call.data["doorbellId"]
            ),
            None,
        )
        if doorbell is None or doorbell["source"]["kind"] != "manual":
            raise HomeAssistantError("Choose a doorbell with an automation ring source")
        if call.context.user_id:
            user = await hass.auth.async_get_user(call.context.user_id)
            if user is None or not visible(user, doorbell):
                raise HomeAssistantError("Doorbell access denied")
        await runtime.ring(doorbell["id"], call.data.get("eventId", str(uuid4())))

    hass.services.async_register(
        DOMAIN,
        "report_doorbell_ring",
        report,
        schema=vol.Schema(
            {vol.Required("doorbellId"): KEY, vol.Optional("eventId"): KEY}
        ),
    )


def _runtime(hass):
    return hass.data[DOMAIN]["doorbells"]


@websocket_api.websocket_command({vol.Required("type"): "hombee/doorbells/status"})
@websocket_api.async_response
async def status(hass, connection, msg):
    connection.send_result(msg["id"], _runtime(hass).snapshot(connection.user))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/doorbells/authorize_alert",
        vol.Required("kind"): vol.In(EVENT_KINDS),
        vol.Inclusive("entityId", "event"): cv.entity_id,
        vol.Inclusive("eventId", "event"): KEY,
    }
)
@websocket_api.async_response
async def authorize_alert(hass, connection, msg):
    runtime = _runtime(hass)
    authorized = active = False
    if runtime.data.get("pairing"):
        if "eventId" in msg:
            authorized = can_read_alert_source(
                hass, connection.user, msg["kind"], msg["entityId"]
            )
            active = authorized and is_current_alert(hass, runtime.instance_id, msg)
        elif msg["kind"] in ALERT_KINDS:
            authorized = can_subscribe_to_alert(hass, connection.user, msg["kind"])
    connection.send_result(
        msg["id"],
        {"instanceId": runtime.instance_id, "authorized": authorized, "active": active},
    )


@websocket_api.websocket_command(
    {vol.Required("type"): "hombee/doorbells/alert_capabilities"}
)
@websocket_api.async_response
async def alert_capabilities(hass, connection, msg):
    runtime = _runtime(hass)
    kinds = []
    if runtime.data.get("pairing"):
        user = connection.user
        kinds.extend(
            kind for kind in ALERT_KINDS if can_subscribe_to_alert(hass, user, kind)
        )
        if any(
            doorbell["enabled"]
            and doorbell["source"]["kind"] != "manual"
            and visible(user, doorbell)
            for doorbell in runtime.doorbells()
        ):
            kinds.append("doorbell")
    connection.send_result(
        msg["id"], {"instanceId": runtime.instance_id, "kinds": kinds}
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/doorbells/configure",
        vol.Required("instanceId"): KEY,
        vol.Required("token"): vol.All(str, vol.Length(min=64, max=128)),
        vol.Required("gatewayUrl"): vol.In(["https://hombee.app"]),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def configure(hass, connection, msg):
    runtime = _runtime(hass)
    if runtime.instance_id != msg["instanceId"]:
        connection.send_error(
            msg["id"], "wrong_instance", "Home Assistant identity changed"
        )
        return
    await runtime.configure({key: msg[key] for key in ("token", "gatewayUrl")})
    connection.send_result(msg["id"], {"configured": True})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/doorbells/save",
        vol.Required("instanceId"): KEY,
        vol.Required("expectedRevision"): int,
        vol.Required("requestId"): KEY,
        vol.Required("doorbells"): list,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def save(hass, connection, msg):
    runtime = _runtime(hass)
    try:
        if runtime.instance_id != msg["instanceId"]:
            raise vol.Invalid("Home Assistant identity changed")
        await runtime.save(msg["expectedRevision"], msg["requestId"], msg["doorbells"])
        connection.send_result(msg["id"], runtime.snapshot(connection.user))
    except (vol.Invalid, HomeAssistantError) as error:
        connection.send_error(msg["id"], "invalid_doorbell_configuration", str(error))
