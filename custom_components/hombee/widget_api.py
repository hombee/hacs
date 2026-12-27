"""Installation-local registration and batch reads for native Hombee widgets."""

from __future__ import annotations

import hashlib
import re
from uuid import UUID

import voluptuous as vol
from aiohttp import web
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components.http import KEY_HASS_USER, HomeAssistantView
from homeassistant.util.json import json_loads_object

from .widget_stream import WidgetStream, projected_attributes

_PATH = "/api/hombee/widgets/subscriptions"
_ENTITY = vol.All(str, vol.Length(max=255), vol.Match(r"^[a-z_]+\.[a-z0-9_]+\Z"))
_TARGET = {
    vol.Required("kind"): vol.In(("android", "widget", "control")),
    vol.Required("token"): vol.All(str, vol.Match(r"^[!-~]{1,4096}\Z")),
    vol.Optional("sandbox"): bool,
    vol.Optional("controlOnly"): bool,
    vol.Optional("entityId"): _ENTITY,
}
_REGISTER = vol.Schema(
    {
        vol.Required("deviceId"): str,
        vol.Required("entityIds"): vol.All([_ENTITY], vol.Length(max=256)),
        vol.Required("targets"): vol.All([_TARGET], vol.Length(max=33)),
    }
)


def _key(user, device_id):
    try:
        device = UUID(device_id)
    except ValueError:
        raise web.HTTPBadRequest from None
    return hashlib.sha256(f"{user.id}:{device}".encode()).hexdigest()


def _validate(body, user):
    try:
        data = _REGISTER(json_loads_object(body))
    except ValueError, RecursionError, vol.Invalid:
        raise web.HTTPBadRequest from None
    targets = data["targets"]
    for target in targets:
        if target["kind"] != "android":
            target["token"] = target["token"].lower()
    kinds = [target["kind"] for target in targets]
    if (
        len({(t["kind"], t["token"]) for t in targets}) != len(targets)
        or ("android" in kinds and (len(kinds) != 1 or targets[0].get("sandbox")))
        or any(t.get("controlOnly") and "entityId" not in t for t in targets)
        or kinds.count("control") > 32
        or kinds.count("widget") > 1
        or any(
            "entityId" in t
            and (t["kind"] != "control" or t["entityId"] not in data["entityIds"])
            for t in targets
        )
        or any(
            target["kind"] != "android"
            and not re.fullmatch(r"(?:[a-fA-F0-9]{2}){1,256}", target["token"])
            for target in targets
        )
    ):
        raise web.HTTPBadRequest
    ids = sorted(set(data["entityIds"])) if targets else []
    if not all(user.permissions.check_entity(key, POLICY_READ) for key in ids):
        raise web.HTTPForbidden
    return _key(user, data["deviceId"]), ids, targets if ids else []


def _snapshot(state):
    return {
        "entity_id": state.entity_id,
        "state": state.state,
        "attributes": projected_attributes(state),
        "last_changed": state.last_changed.isoformat(),
        "last_updated": state.last_updated.isoformat(),
    }


class Registration(HomeAssistantView):
    """The HA user and its permission policy own each subscription."""

    url = _PATH
    name = "api:hombee:widget_subscriptions"
    requires_auth = True

    def __init__(self, stream):
        self.stream = stream

    async def post(self, request):
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType
        limit = 96 * 1024
        if request.content_length is not None and request.content_length > limit:
            raise web.HTTPRequestEntityTooLarge(
                max_size=limit, actual_size=request.content_length
            )
        body = bytearray()
        async for part in request.content.iter_chunked(8192):
            body.extend(part)
            if len(body) > limit:
                raise web.HTTPRequestEntityTooLarge(
                    max_size=limit, actual_size=len(body)
                )
        user = request[KEY_HASS_USER]
        key, ids, targets = _validate(bytes(body), user)
        if not self.stream.publisher.data.get("pairing"):
            raise web.HTTPConflict(reason="Connect home notifications first")
        if not await self.stream.register(key, user.id, ids, targets):
            raise web.HTTPServiceUnavailable
        return self.json({"registered": bool(ids)})


class Snapshots(HomeAssistantView):
    url = _PATH + "/{device_id}"
    name = "api:hombee:widget_states"
    requires_auth = True

    def __init__(self, stream):
        self.stream = stream

    async def get(self, request, device_id):
        user = request[KEY_HASS_USER]
        ids = self.stream.entities(_key(user, device_id))
        if not ids:
            raise web.HTTPNotFound
        if not all(user.permissions.check_entity(key, POLICY_READ) for key in ids):
            raise web.HTTPForbidden
        response = self.json(
            [
                (
                    _snapshot(state)
                    if (state := self.stream.hass.states.get(key)) is not None
                    else {"entity_id": key, "state": "unavailable", "attributes": {}}
                )
                for key in ids
            ]
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response


async def async_setup_widgets(hass, publisher):
    stream = WidgetStream(hass, publisher)
    await stream.start()
    hass.http.register_view(Registration(stream))
    hass.http.register_view(Snapshots(stream))
