"""Public group contract and real sensor platform lifecycle."""

from itertools import count

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component

from custom_components.hombee.const import DOMAIN

IDS = count(1)


async def request(client, **data):
    action = "hombee/energy/groups" + ("/change" if data else "")
    await client.send_json({"id": next(IDS), "type": action, **data})
    return await client.receive_json()


@pytest.fixture
async def home(hass, hass_ws_client):
    assert await async_setup_component(hass, DOMAIN, {})
    client = await hass_ws_client(hass)
    label = lr.async_get(hass).async_create("Kitchen")
    return client, label.label_id


def source(hass, label, name, kind, value, *, unit):
    registry = er.async_get(hass)
    item = registry.async_get_or_create(
        "sensor", "test", name, suggested_object_id=name, original_device_class=kind
    )
    registry.async_update_entity(item.entity_id, labels={label})
    hass.states.async_set(
        item.entity_id,
        value,
        {
            "device_class": kind,
            "unit_of_measurement": unit,
            "state_class": "measurement" if kind == "power" else "total_increasing",
        },
    )
    return item.entity_id


async def create(hass, client, label):
    before = (await request(client))["result"]
    change = {
        "name": "Lights",
        "labelId": label,
        "expectedRevision": before["revision"],
    }
    reply = await request(client, **change)
    assert reply["success"], reply
    await hass.async_block_till_done()
    return change, reply["result"]


def outputs(hass):
    return {
        s.attributes["device_class"]: s.entity_id
        for s in hass.states.async_all("sensor")
        if er.async_get(hass).async_get(s.entity_id).platform == DOMAIN
    }


async def test_edit_lifecycle(hass, home):
    client, label = home
    change, saved = await create(hass, client, label)
    assert saved["groups"] == [{"labelId": label, "name": "Lights"}]
    assert (await request(client, **change))["result"] == saved
    assert (await request(client, **{**change, "name": "Other"}))["error"][
        "code"
    ] == "group_conflict"
    ids = outputs(hass)
    assert set(ids) == {"power", "energy"}
    assert all(hass.states.get(i).state == "unavailable" for i in ids.values())
    edit = await request(
        client, labelId=label, name="Lighting", expectedRevision=saved["revision"]
    )
    await hass.async_block_till_done()
    assert outputs(hass) == ids
    assert edit["result"]["groups"][0]["name"] == "Lighting"
    removed = await request(
        client, labelId=label, name=None, expectedRevision=edit["result"]["revision"]
    )
    assert removed["result"]["groups"] == []
    await hass.async_block_till_done()
    assert not outputs(hass)


async def test_live_membership_reset_and_restore(hass, home):
    client, label = home
    source(hass, label, "watts", "power", "50", unit="W")
    source(hass, label, "kw", "power", "1.1", unit="kW")
    a = source(hass, label, "kwh", "energy", "102", unit="kWh")
    b = source(hass, label, "wh", "energy", "500", unit="Wh")
    _, snapshot = await create(hass, client, label)
    assert snapshot["labels"][0]["energyCount"] == 2
    ids = outputs(hass)

    def energy():
        return hass.states.get(ids["energy"]).state

    assert float(hass.states.get(ids["power"]).state) == 1150
    assert float(energy()) == 0

    async def set_reading(entity, value):
        hass.states.async_set(entity, value, dict(hass.states.get(entity).attributes))
        await hass.async_block_till_done()

    await set_reading(a, "104")
    await set_reading(b, "750")
    assert float(energy()) == 2.25
    await set_reading(a, "unavailable")
    assert energy() == "unavailable"
    await set_reading(b, "1000")
    await set_reading(a, "105")
    assert float(energy()) == 3.5
    await set_reading(a, "104.99")
    await set_reading(a, "105")
    assert float(energy()) == 3.5
    await set_reading(a, "0.5")
    assert float(energy()) == 4
    registry = er.async_get(hass)
    registry.async_update_entity(b, labels=set())
    registry.async_update_entity(ids["energy"], labels={label})
    await hass.async_block_till_done()
    await set_reading(b, "5000")
    registry.async_update_entity(b, labels={label})
    await hass.async_block_till_done()
    assert float(energy()) == 4
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await set_reading(b, "6000")
    assert float(energy()) == 5


async def test_group_requires_admin(
    hass, home, hass_ws_client, hass_read_only_access_token
):
    _, label = home
    client = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    for data in ({}, {"name": "Lights", "labelId": label, "expectedRevision": "stale"}):
        assert (await request(client, **data))["error"]["code"] == "unauthorized"
    assert not hass.config_entries.async_entries(DOMAIN)


async def test_removed_source_and_group_label(hass, home):
    client, label = home
    power = source(hass, label, "bulb", "power", "9", unit="W")
    _, saved = await create(hass, client, label)
    entity = outputs(hass)["power"]
    metadata = dict(hass.states.get(power).attributes)
    hass.states.async_set(power, "unknown", metadata)
    await hass.async_block_till_done()
    assert hass.states.get(entity).state == "unavailable"
    hass.states.async_set(power, "12", metadata)
    await hass.async_block_till_done()
    assert float(hass.states.get(entity).state) == 12
    er.async_get(hass).async_update_entity(
        power, disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity).state == "unavailable"
    lr.async_get(hass).async_delete(label)
    await hass.async_block_till_done()
    denied = await request(
        client, labelId=label, name="Missing", expectedRevision=saved["revision"]
    )
    assert denied["error"]["code"] == "invalid_group"
    reply = await request(
        client, labelId=label, name=None, expectedRevision=saved["revision"]
    )
    assert reply["result"]["groups"] == []
