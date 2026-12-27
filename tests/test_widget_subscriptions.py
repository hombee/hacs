"""Native widget HTTP registration through a mock hibernating gateway."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from aiohttp import WSMsgType
from homeassistant.setup import async_setup_component

from custom_components.hombee.widget_api import Registration, Snapshots
from custom_components.hombee.widget_stream import WidgetStream

_PATH = "/api/hombee/widgets/subscriptions"
_ID = str(uuid4())
_REQUEST = {
    "deviceId": _ID,
    "targets": [{"kind": "android", "token": "firebase-id"}],
    "entityIds": ["light.kitchen"],
}


class Gateway:
    def __init__(self):
        self.sent = asyncio.Queue()
        self.frames = asyncio.Queue()
        self.handshakes = []

    @asynccontextmanager
    async def ws_connect(self, url, **options):
        self.handshakes.append((url, options))
        self.config([])
        yield self

    def detach(self):
        pass

    def config(self, ids):
        self.frames.put_nowait({"type": "subscriptions", "entityIds": ids})

    async def send_json(self, frame):
        await self.sent.put(frame)
        if frame["type"] == "subscribe":
            self.config(frame["entityIds"])
            await self.frames.put({"type": "registered", "deviceId": frame["deviceId"]})

    async def close(self):
        await self.frames.put(None)

    async def __aiter__(self):
        while frame := await self.frames.get():
            yield SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps(frame))


@pytest.fixture
async def widgets(hass):
    assert await async_setup_component(hass, "http", {})
    publisher = SimpleNamespace(
        data={"pairing": {"gatewayUrl": "https://hombee.app", "token": "publisher"}},
        instance_id="installation",
    )
    stream = WidgetStream(hass, publisher)
    await stream.start()
    hass.http.register_view(Registration(stream))
    hass.http.register_view(Snapshots(stream))
    gateway = Gateway()
    with patch(
        "custom_components.hombee.widget_stream.gateway_session", return_value=gateway
    ):
        yield stream, gateway
        stream.stop(None)
        if stream.task:
            await asyncio.gather(stream.task, return_exceptions=True)


async def test_register_invalidate_and_batch_read(hass, widgets, hass_client):
    stream, gateway = widgets
    client = await hass_client()
    assert not gateway.handshakes
    assert (await client.post(_PATH, json=_REQUEST)).status == 200
    assert len(gateway.handshakes) == 1
    url, options = gateway.handshakes[0]
    assert url == "wss://hombee.app/api/doorbells/instances/installation/widgets/ws"
    assert options["headers"]["Authorization"] == "Bearer publisher"
    frame = gateway.sent.get_nowait()
    assert len(frame["deviceId"]) == 64
    assert frame["targets"] == _REQUEST["targets"]
    assert "firebase-id" not in json.dumps(await stream.store.async_load())
    hass.states.async_set("light.other", "unavailable")
    hass.states.async_set("light.kitchen", "off")
    hass.states.async_set(
        "light.kitchen", "on", {"brightness": 170, "secret": "private"}
    )
    async with asyncio.timeout(3):
        assert await gateway.sent.get() == {
            "type": "changed",
            "entityIds": ["light.kitchen"],
        }
    response = await client.get(f"{_PATH}/{_ID.upper()}")
    assert response.status == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    (state,) = await response.json()
    assert state["entity_id"] == "light.kitchen"
    assert state["state"] == "on"
    assert state["attributes"] == {"brightness": 170}
    assert (await client.get(f"{_PATH}/{uuid4()}")).status == 404
    hass.states.async_set(
        "light.kitchen", "on", {"brightness": 170, "secret": "changed"}
    )
    await hass.async_block_till_done()
    assert not stream.dirty
    gateway.config(["light.other"])
    await hass.async_block_till_done()
    hass.states.async_set("light.kitchen", "off")
    hass.states.async_set("light.other", "on")
    async with asyncio.timeout(3):
        assert await gateway.sent.get() == {
            "type": "changed",
            "entityIds": ["light.other"],
        }
    assert (await client.post(_PATH, json={**_REQUEST, "targets": []})).status == 200
    assert not stream.selected
    assert not stream.clients
    assert (await client.get(f"{_PATH}/{_ID}")).status == 404


async def test_recheck_ha_access(widgets, hass_client, hass_read_only_user):
    stream, gateway = widgets
    client = await hass_client()
    assert (await client.post(_PATH, json=_REQUEST)).status == 200
    with patch.object(
        type(hass_read_only_user.permissions), "check_entity", return_value=False
    ):
        assert (await client.get(f"{_PATH}/{_ID}")).status == 403
        assert (await client.post(_PATH, json=_REQUEST)).status == 403
    assert len(stream.clients) == 1
    assert gateway.sent.qsize() == 1


async def test_control_tokens_and_filter(widgets, hass_client):
    _, gateway = widgets
    client = await hass_client()
    targets = [
        {"kind": "widget", "token": "ab12"},
        {
            "kind": "control",
            "token": "aa",
            "entityId": "light.kitchen",
            "controlOnly": True,
        },
        {"kind": "control", "token": "bc", "entityId": "light.kitchen"},
    ]
    assert (
        await client.post(_PATH, json={**_REQUEST, "targets": targets})
    ).status == 200
    assert gateway.sent.get_nowait()["targets"] == targets


@pytest.mark.parametrize(
    "changes",
    [
        {"deviceId": "bad-id"},
        {
            "targets": [
                {"kind": "control", "token": "ab"},
                {"kind": "control", "token": "AB"},
            ]
        },
        {"entityIds": ["../../other"]},
        {"entityIds": ["light.kitchen"] * 257},
        {"targets": [{"kind": "widget", "token": "?!?"}]},
        {"targets": [{"kind": "control", "token": "aa", "entityId": "light.other"}]},
        {"targets": [{"kind": "android", "token": "abc"}] * 2},
    ],
)
async def test_invalid_registration_never_connects(widgets, hass_client, changes):
    _, gateway = widgets
    client = await hass_client()
    assert (await client.post(_PATH, json={**_REQUEST, **changes})).status == 400
    assert not gateway.handshakes


async def test_missing_pairing_and_immediate_resubscription(widgets, hass_client):
    stream, gateway = widgets
    client = await hass_client()
    pair = stream.publisher.data.pop("pairing")
    assert (await client.post(_PATH, json=_REQUEST)).status == 409
    assert not gateway.handshakes
    stream.publisher.data["pairing"] = pair
    for targets in [_REQUEST["targets"], [], _REQUEST["targets"]]:
        assert (
            await client.post(_PATH, json={**_REQUEST, "targets": targets})
        ).status == 200
    assert len(gateway.handshakes) == 2
    assert stream.selected == {"light.kitchen"}


async def test_noisy_entity_retains_one_trailing_update(hass, widgets, hass_client):
    stream, gateway = widgets
    client = await hass_client()
    assert (await client.post(_PATH, json=_REQUEST)).status == 200
    gateway.sent.get_nowait()
    key = "light.kitchen"
    stream.next_send[key] = asyncio.get_running_loop().time() + 0.8
    for value in range(20):
        hass.states.async_set(key, "on", {"brightness": value})
    await hass.async_block_till_done()
    assert stream.dirty == {key}
    async with asyncio.timeout(3):
        assert await gateway.sent.get() == {"type": "changed", "entityIds": [key]}
    assert not stream.dirty
    assert gateway.sent.empty()


async def test_removed_entity_does_not_leave_actionable_state(
    hass, widgets, hass_client
):
    client = await hass_client()
    request = {**_REQUEST, "entityIds": ["light.kitchen", "light.other"]}
    hass.states.async_set("light.kitchen", "on")
    hass.states.async_set("light.other", "off")
    assert (await client.post(_PATH, json=request)).status == 200
    hass.states.async_remove("light.kitchen")

    async def states():
        return [s["state"] for s in await (await client.get(f"{_PATH}/{_ID}")).json()]

    assert await states() == ["unavailable", "off"]
    hass.states.async_set("light.kitchen", "on")
    assert await states() == ["on", "off"]
