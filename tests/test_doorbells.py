"""Doorbell rings, persisted delivery and entrance permissions through HA."""

from datetime import UTC, datetime
from itertools import count
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.hombee.doorbell_api import async_setup_doorbells
from custom_components.hombee.doorbell_runtime import DoorbellRuntime

IDS = count(1)


@pytest.fixture
async def doorbells(hass):
    await async_setup_component(hass, "websocket_api", {})
    for entity, state in (
        ("event.front", "2026-01-01T00:00:00+00:00"),
        ("binary_sensor.gate", "off"),
        ("camera.front", "idle"),
        ("camera.driveway", "idle"),
        ("lock.front", "locked"),
    ):
        hass.states.async_set(entity, state)
    await async_setup_doorbells(hass)
    runtime = hass.data["hombee"]["doorbells"]
    definitions = [
        {
            "id": "front",
            "name": "Front door",
            "enabled": True,
            "source": {"kind": "event", "entityId": "event.front", "eventType": "ring"},
            "cameras": ["camera.front", "camera.driveway"],
            "action": {"kind": "unlock", "entityId": "lock.front", "label": "Unlock"},
        },
        {
            "id": "gate",
            "name": "Gate",
            "enabled": True,
            "source": {
                "kind": "state",
                "entityId": "binary_sensor.gate",
                "fromState": "off",
                "toState": "on",
            },
            "cameras": ["camera.driveway"],
            "action": None,
        },
    ]
    await runtime.save(0, str(uuid4()), definitions)
    return runtime


async def request(client, command, **data):
    await client.send_json(
        {"id": next(IDS), "type": f"hombee/doorbells/{command}", **data}
    )
    return await client.receive_json()


async def test_ring_sources_and_camera_associations(hass, doorbells):
    with patch.object(doorbells.delivery, "enqueue", new_callable=AsyncMock) as enqueue:
        hass.states.async_set(
            "event.front", datetime.now(UTC).isoformat(), {"event_type": "ring"}
        )
        hass.states.async_set("binary_sensor.gate", "on")
        await hass.async_block_till_done()
        calls = {
            call.args[0]["doorbellId"]: call.args for call in enqueue.call_args_list
        }
        assert set(calls) == {"front", "gate"}
        assert calls["front"][1] == "camera.front"
        assert calls["gate"][1] == "camera.driveway"
        assert calls["front"][0]["eventId"] != calls["gate"][0]["eventId"]
        enqueue.reset_mock()
        hass.states.async_set(
            "event.front", "2020-01-01T00:00:00+00:00", {"event_type": "ring"}
        )
        hass.states.async_set("binary_sensor.gate", "unavailable")
        hass.states.async_set("binary_sensor.gate", "on")
        await hass.async_block_till_done()
        enqueue.assert_not_called()


async def test_api_permissions(
    hass, hass_ws_client, hass_read_only_access_token, doorbells
):
    reader = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    snapshot = (await request(reader, "status"))["result"]
    assert not snapshot["canManage"]
    assert snapshot["doorbells"][0]["action"] is None
    assert snapshot["doorbells"][0]["cameras"] == ["camera.front", "camera.driveway"]
    rejected = await request(
        reader,
        "save",
        instanceId=doorbells.instance_id,
        expectedRevision=1,
        requestId=str(uuid4()),
        doorbells=[],
    )
    assert rejected["error"]["code"] == "unauthorized"


async def test_registry_rename_and_replacement_fail_closed(hass, doorbells):
    registry = er.async_get(hass)
    hass.states.async_remove("lock.front")
    registry.async_get_or_create(
        "lock", "test", "stable-lock", suggested_object_id="front"
    )
    hass.states.async_set("lock.front", "locked")
    await doorbells.save(1, str(uuid4()), doorbells.data["doorbells"])
    registry.async_update_entity("lock.front", new_entity_id="lock.renamed")
    assert doorbells.doorbells()[0]["action"]["entityId"] == "lock.renamed"
    registry.async_remove("lock.renamed")
    registry.async_get_or_create(
        "lock", "test", "replacement", suggested_object_id="front"
    )
    assert doorbells.doorbells()[0]["action"] is None
    before = doorbells.data
    with (
        patch.object(doorbells.store, "async_save", AsyncMock(side_effect=OSError)),
        pytest.raises(OSError),
    ):
        await doorbells.save(2, str(uuid4()), [])
    assert doorbells.data == before


async def test_camera_failure_retries_after_restart(
    hass, doorbells, aioclient_mock, freezer
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"https://hombee.app/api/doorbells/instances/{doorbells.instance_id}/events"
    aioclient_mock.post(url, status=503)
    with patch(
        "custom_components.hombee.doorbell_delivery.async_get_image",
        AsyncMock(side_effect=HomeAssistantError),
    ):
        await doorbells.ring("front", "physical-event")
    assert len(doorbells.delivery.jobs) == 1
    event = doorbells.delivery.jobs[0]["event"]
    assert event["image"] is None
    doorbells.delivery.stop()
    restored = DoorbellRuntime(hass)
    await restored.load()
    aioclient_mock.clear_requests()
    aioclient_mock.post(url, status=202)
    freezer.tick(5)
    await restored.delivery.drain()
    assert restored.delivery.jobs == []
    assert aioclient_mock.mock_calls[-1][2]["eventId"] == event["eventId"]


async def test_alerts_from_fresh_capable_transitions(
    hass,
    doorbells,
    aioclient_mock,
    hass_ws_client,
    *,
    hass_read_only_user,
    hass_read_only_access_token,
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"https://hombee.app/api/doorbells/instances/{doorbells.instance_id}/events"
    aioclient_mock.post(url, status=202)
    moisture = {"device_class": "moisture"}
    hass.states.async_set("binary_sensor.already_wet", "on", moisture)
    hass.states.async_set("binary_sensor.kitchen", "off", moisture)
    hass.states.async_set(
        "binary_sensor.restored", "off", {**moisture, "restored": True}
    )
    hass.states.async_set("binary_sensor.door", "off", {"device_class": "door"})
    hass.states.async_set("alarm_control_panel.home", "pending")
    await hass.async_block_till_done()
    assert not aioclient_mock.mock_calls

    hass.states.async_set("binary_sensor.kitchen", "on", moisture)
    await hass.async_block_till_done()
    hass.states.async_set("alarm_control_panel.home", "triggered")
    await hass.async_block_till_done()
    hass.states.async_set("binary_sensor.door", "on", {"device_class": "door"})
    hass.states.async_set("binary_sensor.already_wet", "unavailable", moisture)
    hass.states.async_set("binary_sensor.already_wet", "on", moisture)
    hass.states.async_set("binary_sensor.restored", "on", moisture)
    hass.states.async_set("binary_sensor.kitchen", "on", {**moisture, "noise": 2})
    await hass.async_block_till_done()

    alerts = [call[2] for call in aioclient_mock.mock_calls]
    assert [alert["kind"] for alert in alerts] == ["waterLeak", "alarmTriggered"]
    assert all(alert["version"] == 2 for alert in alerts)
    assert len({alert["eventId"] for alert in alerts}) == 2

    client = await hass_ws_client(hass)
    leak = alerts[0]
    query = {key: leak[key] for key in ("kind", "eventId", "entityId")}
    active = await request(client, "authorize_alert", **query)
    assert active["result"] == {
        "instanceId": doorbells.instance_id,
        "authorized": True,
        "active": True,
    }
    forged = await request(
        client, "authorize_alert", **{**query, "eventId": str(uuid4())}
    )
    assert not forged["result"]["active"]

    reader = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    permissions = type(hass_read_only_user.permissions)
    check = permissions.check_entity

    def check_without_kitchen(self, entity_id, key):
        return entity_id != "binary_sensor.kitchen" and check(self, entity_id, key)

    with patch.object(permissions, "check_entity", check_without_kitchen):
        denied = await request(reader, "authorize_alert", **query)
    assert not denied["result"]["authorized"]
    assert not denied["result"]["active"]

    hass.states.async_set("binary_sensor.kitchen", "off", moisture)
    resolved = await request(client, "authorize_alert", **query)
    assert resolved["result"]["authorized"]
    assert not resolved["result"]["active"]


async def test_strong_ring_falls_back_to_legacy_gateway(
    hass, doorbells, aioclient_mock
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"https://hombee.app/api/doorbells/instances/{doorbells.instance_id}/events"
    aioclient_mock.post(url, status=400)
    hass.states.async_set("binary_sensor.gate", "on")
    await hass.async_block_till_done()
    first, second = [call[2] for call in aioclient_mock.mock_calls]
    assert first["kind"] == "doorbell"
    assert first["version"] == 2
    assert second["version"] == 1
    assert "kind" not in second
    assert first["eventId"] == second["eventId"]
    assert first["occurredAt"] == second["occurredAt"]


async def test_resolved_alert_does_not_replay_after_outage(
    hass, doorbells, aioclient_mock, freezer
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"https://hombee.app/api/doorbells/instances/{doorbells.instance_id}/events"
    aioclient_mock.post(url, status=503)
    moisture = {"device_class": "moisture"}
    hass.states.async_set("binary_sensor.kitchen", "off", moisture)
    hass.states.async_set("binary_sensor.kitchen", "on", moisture)
    await hass.async_block_till_done()
    assert len(doorbells.delivery.jobs) == 1
    hass.states.async_set("binary_sensor.kitchen", "off", moisture)
    freezer.tick(5)
    aioclient_mock.clear_requests()
    aioclient_mock.post(url, status=202)
    await doorbells.delivery.drain()
    assert not aioclient_mock.mock_calls
    assert not doorbells.delivery.jobs


async def test_overlap_keeps_history_and_checks_current_state_on_reconnect(
    hass, doorbells, aioclient_mock, hass_ws_client, freezer
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"https://hombee.app/api/doorbells/instances/{doorbells.instance_id}/events"
    # The gateway receives events independently of the phone's connection.
    aioclient_mock.post(url, status=202)
    moisture = {"device_class": "moisture"}
    hass.states.async_set("alarm_control_panel.home", "armed_away")
    hass.states.async_set("binary_sensor.kitchen", "off", moisture)
    await hass.async_block_till_done()
    hass.states.async_set("binary_sensor.gate", "on")
    await hass.async_block_till_done()
    hass.states.async_set("alarm_control_panel.home", "triggered")
    await hass.async_block_till_done()
    hass.states.async_set("binary_sensor.kitchen", "on", moisture)
    await hass.async_block_till_done()
    received = {call[2]["kind"]: call[2] for call in aioclient_mock.mock_calls}
    assert set(received) == {"doorbell", "alarmTriggered", "waterLeak"}

    hass.states.async_set("binary_sensor.kitchen", "off", moisture)
    freezer.tick(61)
    await hass.async_block_till_done()
    client = await hass_ws_client(hass)
    for kind, active in (("alarmTriggered", True), ("waterLeak", False)):
        event = received[kind]
        result = (
            await request(
                client,
                "authorize_alert",
                kind=kind,
                entityId=event["entityId"],
                eventId=event["eventId"],
            )
        )["result"]
        assert result["authorized"] and result["active"] is active
    assert (
        datetime.now(UTC) - datetime.fromisoformat(received["doorbell"]["occurredAt"])
    ).total_seconds() > 60
    # Reconnect and repeated identical states cannot start a new delivery.
    assert len(aioclient_mock.mock_calls) == 3
