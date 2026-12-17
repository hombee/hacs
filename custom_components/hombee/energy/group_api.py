"""Admin-only label group configuration shared by the app and MCP."""

import asyncio
import hashlib
import json

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import SOURCE_IMPORT
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import label_registry as lr

from ..const import CONF_ENTRY_KIND, DOMAIN, ENTRY_KIND_ENERGY_GROUP
from .group_sensor import ENERGY, POWER, kind_of, members
from .models import KEY


def register_groups(hass):
    hass.data[DOMAIN]["group_lock"] = asyncio.Lock()
    websocket_api.async_register_command(hass, list_groups)
    websocket_api.async_register_command(hass, change_group)


def entries(hass):
    return {
        entry.data["labelId"]: entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.data.get(CONF_ENTRY_KIND) == ENTRY_KIND_ENERGY_GROUP
    }


def snapshot(hass):
    groups = entries(hass)
    labels = []
    for label in lr.async_get(hass).labels.values():
        kinds = [
            kind_of(item, hass.states.get(item.entity_id))
            for item in members(hass, label.label_id).values()
        ]
        labels.append(
            {
                "labelId": label.label_id,
                "name": label.name,
                "powerCount": kinds.count(POWER),
                "energyCount": kinds.count(ENERGY),
            }
        )
    revision = sorted(
        (key, entry.entry_id, entry.title, entry.modified_at.isoformat())
        for key, entry in groups.items()
    )
    return {
        "revision": hashlib.sha256(json.dumps(revision).encode()).hexdigest(),
        "labels": labels,
        "groups": [
            {"labelId": key, "name": entry.title} for key, entry in groups.items()
        ],
    }


@websocket_api.websocket_command({vol.Required("type"): "hombee/energy/groups"})
@websocket_api.require_admin
def list_groups(hass, connection, msg):
    connection.send_result(msg["id"], snapshot(hass))


async def apply_change(hass, label_id, name):
    current = entries(hass).get(label_id)
    if name is None:
        if current:
            await hass.config_entries.async_remove(current.entry_id)
        return
    if not lr.async_get(hass).async_get_label(label_id):
        raise vol.Invalid("Unknown Home Assistant label")
    if current:
        if current.title != name:
            hass.config_entries.async_update_entry(current, title=name)
            await hass.config_entries.async_reload(current.entry_id)
        return
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_IMPORT},
        data={
            CONF_ENTRY_KIND: ENTRY_KIND_ENERGY_GROUP,
            "labelId": label_id,
            "name": name,
        },
    )
    if result["type"] != FlowResultType.CREATE_ENTRY:
        raise vol.Invalid("Could not create the group")


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/energy/groups/change",
        vol.Required("labelId"): KEY,
        vol.Required("name"): vol.Any(
            None, vol.All(str, str.strip, vol.Length(min=1, max=80))
        ),
        vol.Required("expectedRevision"): KEY,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def change_group(hass, connection, msg):
    async with hass.data[DOMAIN]["group_lock"]:
        label_id, name = msg["labelId"], msg["name"]
        before = snapshot(hass)
        current = entries(hass).get(label_id)
        if (current.title if current else None) == name:
            connection.send_result(msg["id"], before)
            return
        if msg["expectedRevision"] != before["revision"]:
            connection.send_error(msg["id"], "group_conflict", "Refresh energy groups")
            return
        try:
            await apply_change(hass, label_id, name)
        except vol.Invalid as error:
            connection.send_error(msg["id"], "invalid_group", str(error))
            return
        connection.send_result(msg["id"], snapshot(hass))
