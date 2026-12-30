"""Doorbell rings, persisted delivery and entrance permissions through HA."""

from datetime import UTC, datetime, timedelta
from itertools import count
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import CoreState, Event, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.hombee.alert_rule_runtime import AlertRuleRuntime
from custom_components.hombee.doorbell_api import async_setup_doorbells
from custom_components.hombee.doorbell_delivery import MAX_PENDING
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


@pytest.mark.parametrize("restored_side", ["previous", "current"])
async def test_restored_doorbell_transitions_do_not_enqueue(
    hass, doorbells, restored_side
):
    with patch.object(doorbells.delivery, "enqueue", new_callable=AsyncMock) as enqueue:
        if restored_side == "previous":
            hass.states.async_set("binary_sensor.gate", "off", {"restored": True})
            await hass.async_block_till_done()
        attributes = {"restored": True} if restored_side == "current" else {}
        hass.states.async_set("binary_sensor.gate", "on", attributes)
        await hass.async_block_till_done()
        enqueue.assert_not_awaited()


async def test_replayed_doorbell_transition_cannot_become_fresh(hass, doorbells):
    occurred = datetime.now(UTC) - timedelta(seconds=61)
    old = State("binary_sensor.gate", "off", last_changed=occurred)
    new = State("binary_sensor.gate", "on", last_changed=occurred)
    with patch.object(doorbells.delivery, "enqueue", new_callable=AsyncMock) as enqueue:
        doorbells.state_changed(
            Event(EVENT_STATE_CHANGED, {"old_state": old, "new_state": new})
        )
        await hass.async_block_till_done()
        enqueue.assert_not_awaited()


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
    hass, doorbells, ws_gateway, freezer
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"wss://hombee.app/api/doorbells/instances/{doorbells.instance_id}/ws"
    ws_gateway.reply(url, "events", status=503)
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
    ws_gateway.calls.clear()
    ws_gateway.reply(url, "events", status=202)
    freezer.tick(5)
    await restored.delivery.drain()
    assert restored.delivery.jobs == []
    assert ws_gateway.calls[-1]["payload"]["eventId"] == event["eventId"]


async def test_alerts_from_fresh_capable_transitions(
    hass,
    doorbells,
    ws_gateway,
    hass_ws_client,
    *,
    hass_read_only_user,
    hass_read_only_access_token,
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"wss://hombee.app/api/doorbells/instances/{doorbells.instance_id}/ws"
    ws_gateway.reply(url, "events", status=202)
    moisture = {"device_class": "moisture"}
    hass.states.async_set("binary_sensor.already_wet", "on", moisture)
    hass.states.async_set("binary_sensor.kitchen", "off", moisture)
    hass.states.async_set(
        "binary_sensor.restored", "off", {**moisture, "restored": True}
    )
    hass.states.async_set("binary_sensor.door", "off", {"device_class": "door"})
    hass.states.async_set("alarm_control_panel.home", "pending")
    await hass.async_block_till_done()
    assert not ws_gateway.calls

    hass.states.async_set("binary_sensor.kitchen", "on", moisture)
    await hass.async_block_till_done()
    hass.states.async_set("alarm_control_panel.home", "triggered")
    await hass.async_block_till_done()
    hass.states.async_set("binary_sensor.door", "on", {"device_class": "door"})
    hass.states.async_set("binary_sensor.already_wet", "unavailable", moisture)
    await hass.async_block_till_done()
    hass.states.async_set("binary_sensor.already_wet", "on", moisture)
    hass.states.async_set("binary_sensor.restored", "on", moisture)
    hass.states.async_set("binary_sensor.kitchen", "on", {**moisture, "noise": 2})
    await hass.async_block_till_done()

    alerts = [call["payload"] for call in ws_gateway.calls]
    assert [alert["kind"] for alert in alerts] == [
        "waterLeak",
        "alarmTriggered",
        "deviceOffline",
    ]
    assert alerts[-1]["entityId"] == "binary_sensor.already_wet"
    assert all(alert["version"] == 2 for alert in alerts)
    assert len({alert["eventId"] for alert in alerts}) == 3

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


async def test_v2_ring_rejection_is_terminal(hass, doorbells, ws_gateway):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"wss://hombee.app/api/doorbells/instances/{doorbells.instance_id}/ws"
    ws_gateway.reply(url, "events", status=400)
    hass.states.async_set("binary_sensor.gate", "on")
    await hass.async_block_till_done()
    (request_body,) = [call["payload"] for call in ws_gateway.calls]
    assert request_body["kind"] == "doorbell"
    assert request_body["version"] == 2
    assert doorbells.delivery.diagnostic == "Delivery returned 400"
    assert doorbells.delivery.jobs == []


async def test_resolved_alert_does_not_replay_after_outage(
    hass, doorbells, ws_gateway, freezer
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"wss://hombee.app/api/doorbells/instances/{doorbells.instance_id}/ws"
    ws_gateway.reply(url, "events", status=503)
    moisture = {"device_class": "moisture"}
    hass.states.async_set("binary_sensor.kitchen", "off", moisture)
    hass.states.async_set("binary_sensor.kitchen", "on", moisture)
    await hass.async_block_till_done()
    assert len(doorbells.delivery.jobs) == 1
    hass.states.async_set("binary_sensor.kitchen", "off", moisture)
    freezer.tick(5)
    ws_gateway.calls.clear()
    ws_gateway.reply(url, "events", status=202)
    await doorbells.delivery.drain()
    assert not ws_gateway.calls
    assert not doorbells.delivery.jobs


async def test_overlap_keeps_history_and_checks_current_state_on_reconnect(
    hass, doorbells, ws_gateway, hass_ws_client, freezer
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"wss://hombee.app/api/doorbells/instances/{doorbells.instance_id}/ws"
    # The gateway receives events independently of the phone's connection.
    ws_gateway.reply(url, "events", status=202)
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
    received = {call["payload"]["kind"]: call["payload"] for call in ws_gateway.calls}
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
    assert len(ws_gateway.calls) == 3


async def test_personal_temperature_rule_needs_new_crossing_after_restart(
    hass, hass_ws_client, doorbells, freezer, ws_gateway
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    path = f"wss://hombee.app/api/doorbells/instances/{doorbells.instance_id}/ws"
    ws_gateway.reply(path, "events", status=202)
    definition = {
        "ruleId": str(uuid4()),
        "revision": 1,
        "entityId": "sensor.boiler_temperature",
        "condition": {
            "kind": "numeric",
            "direction": "below",
            "threshold": 5,
            "unit": "°C",
            "sustainedSeconds": 600,
        },
    }

    async def measure(value):
        hass.states.async_set(
            definition["entityId"], value, {"unit_of_measurement": "°F"}
        )
        await hass.async_block_till_done()

    async def tick(seconds):
        freezer.tick(seconds)
        async_fire_time_changed(hass, datetime.now(UTC))
        await hass.async_block_till_done()

    async def renew():
        client = await hass_ws_client(hass)
        assert (
            await request(
                client,
                "apply_rule",
                instanceId=doorbells.instance_id,
                definition=definition,
            )
        )["success"]
        await client.close()

    await measure("45")
    await renew()
    # 41 °F equals 5 °C and is included at the threshold.
    await measure("41")
    await tick(5 * 60)
    await renew()
    await tick(3 * 60)
    doorbells.alert_rules.stop()
    previous = doorbells.alert_rules
    doorbells.alert_rules = AlertRuleRuntime(hass, doorbells)
    doorbells.alert_rules.store = previous.store
    await doorbells.alert_rules.load()
    await tick(2 * 60)
    assert not ws_gateway.calls
    await measure("unavailable")
    assert [call["payload"]["kind"] for call in ws_gateway.calls] == ["deviceOffline"]
    ws_gateway.calls.clear()
    await measure("40")
    for _ in range(2):
        await renew()
        await tick(5 * 60)
    assert not ws_gateway.calls
    await measure("44")
    await measure("41")
    await tick(5 * 60)
    await renew()
    await tick(4 * 60)
    assert not ws_gateway.calls
    await tick(60)
    assert [call["payload"]["kind"] for call in ws_gateway.calls] == ["personalRule"]


async def test_rule_validation_revision_and_disable(hass, hass_ws_client, doorbells):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    client = await hass_ws_client(hass)
    instance = {"instanceId": doorbells.instance_id}
    definition = {
        "ruleId": str(uuid4()),
        "revision": 1,
        "entityId": "sensor.boiler_temperature",
        "condition": {
            "kind": "numeric",
            "direction": "below",
            "threshold": 5,
            "unit": "kW",
        },
    }
    hass.states.async_set(definition["entityId"], "6", {"unit_of_measurement": "°C"})
    invalid = await request(client, "validate_rule", definition=definition, **instance)
    assert invalid["error"]["code"] == "invalid_alert_rule"
    definition["condition"] = {"kind": "state", "toState": "5"}
    assert (await request(client, "apply_rule", definition=definition, **instance))[
        "success"
    ]
    assert len(doorbells.alert_rules.observations) == 1
    assert (
        await request(
            client, "remove_rule", ruleId=definition["ruleId"], revision=2, **instance
        )
    )["success"]
    assert not doorbells.alert_rules.observations


async def test_personal_rule_user_scope_revocation_and_resolved_retry(
    *,
    hass,
    hass_ws_client,
    hass_read_only_access_token,
    hass_read_only_user,
    doorbells,
    freezer,
    ws_gateway,
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"wss://hombee.app/api/doorbells/instances/{doorbells.instance_id}/ws"
    ws_gateway.reply(url, "events", status=503)
    reader = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    other_user = await hass_ws_client(hass)
    instance = {"instanceId": doorbells.instance_id}
    entity = "input_boolean.boiler_running"
    hass.states.async_set(entity, "off")
    definition = {
        "ruleId": str(uuid4()),
        "revision": 1,
        "entityId": entity,
        "condition": {"kind": "state", "fromState": "off", "toState": "on"},
    }

    assert (await request(reader, "apply_rule", definition=definition, **instance))[
        "success"
    ]
    hass.states.async_set(entity, "on")
    await hass.async_block_till_done()
    [event] = [call["payload"] for call in ws_gateway.calls]
    auth = {
        **instance,
        **{
            field: event[field]
            for field in ("ruleId", "revision", "eventId", "entityId")
        },
    }
    assert (await request(reader, "authorize_rule", **auth))["result"]["active"]
    assert not (await request(other_user, "authorize_rule", **auth))["result"]["active"]

    hass.states.async_set(entity, "off")
    freezer.tick(5)
    await hass.async_block_till_done()
    ws_gateway.calls.clear()
    await doorbells.delivery.drain()
    assert not ws_gateway.calls
    assert not doorbells.delivery.jobs

    permissions = type(hass_read_only_user.permissions)
    check = permissions.check_entity

    def without_boiler(self, entity_id, key):
        return entity_id != entity and check(self, entity_id, key)

    with patch.object(permissions, "check_entity", without_boiler):
        await doorbells.alert_rules.refresh()
        assert not doorbells.alert_rules.observations
        visible = (await request(reader, "rule_sources", query="boiler", **instance))[
            "result"
        ]["sources"]
        assert not visible
        validation = await request(
            reader, "validate_rule", definition=definition, **instance
        )
        assert not validation["success"]
        hass.states.async_set(entity, "on")
        await hass.async_block_till_done()
        assert not ws_gateway.calls

    key = {"ruleId": definition["ruleId"], "revision": 2}
    assert (await request(reader, "remove_rule", **key, **instance))["success"]
    delayed = await request(reader, "apply_rule", definition=definition, **instance)
    assert not delayed["success"]
    assert not doorbells.alert_rules.observations


async def test_personal_rule_refresh_token_revocation_detaches_listener(
    hass, hass_ws_client, hass_read_only_access_token, hass_read_only_user, doorbells
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    reader = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    definition = {
        "ruleId": str(uuid4()),
        "revision": 1,
        "entityId": "input_boolean.boiler",
        "condition": {"kind": "state", "toState": "on"},
    }
    hass.states.async_set(definition["entityId"], "off")
    assert (
        await request(
            reader,
            "apply_rule",
            instanceId=doorbells.instance_id,
            definition=definition,
        )
    )["success"]
    assert doorbells.alert_rules.observations
    await reader.close()
    [token] = hass_read_only_user.refresh_tokens.values()
    hass.auth.async_remove_refresh_token(token)
    await hass.async_block_till_done()
    assert not doorbells.alert_rules.observations
    await doorbells.alert_rules.refresh()
    assert not doorbells.alert_rules.observations


async def test_numeric_hysteresis_cooldown_and_duplicates(
    hass, hass_ws_client, doorbells, freezer, ws_gateway
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    path = f"wss://hombee.app/api/doorbells/instances/{doorbells.instance_id}/ws"
    ws_gateway.reply(path, "events", status=202)
    client = await hass_ws_client(hass)
    definition = {
        "ruleId": str(uuid4()),
        "revision": 1,
        "entityId": "sensor.boiler",
        "condition": {
            "kind": "numeric",
            "direction": "above",
            "threshold": 70,
            "resetThreshold": 65,
            "unit": "%",
            "cooldownSeconds": 30,
        },
    }

    async def set_value(value):
        hass.states.async_set(
            definition["entityId"], value, {"unit_of_measurement": "%"}
        )
        await hass.async_block_till_done()

    await set_value("60")
    assert (
        await request(
            client,
            "apply_rule",
            instanceId=doorbells.instance_id,
            definition=definition,
        )
    )["success"]
    for value in ("70", "70", "67", "72"):
        await set_value(value)
    assert len(ws_gateway.calls) == 1
    freezer.tick(10)
    await set_value("60")
    await set_value("71")
    assert len(ws_gateway.calls) == 1
    freezer.tick(21)
    await set_value("60")
    await set_value("71")
    [first, second] = [call["payload"]["eventId"] for call in ws_gateway.calls]
    assert first != second


async def test_offline_transition_is_live_scoped_and_rechecked(
    hass, doorbells, ws_gateway, hass_ws_client
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"wss://hombee.app/api/doorbells/instances/{doorbells.instance_id}/ws"
    ws_gateway.reply(url, "events", status=202)
    entity = "sensor.boiler"
    hass.states.async_set(entity, "unavailable")
    hass.states.async_set(entity, "unknown")
    hass.states.async_set(entity, "unavailable")
    hass.states.async_set(entity, "7", {"restored": True})
    hass.states.async_set(entity, "unavailable")
    with patch.object(hass, "state", CoreState.starting):
        hass.states.async_set(entity, "7")
        hass.states.async_set(entity, "unavailable")
        await hass.async_block_till_done()
    assert not ws_gateway.calls

    hass.states.async_set(entity, "7", {"friendly_name": "  Boiler room  "})
    hass.states.async_set(entity, "unavailable")
    hass.states.async_set(entity, "unavailable", {"noise": True})
    await hass.async_block_till_done()
    (call,) = ws_gateway.calls
    event = call["payload"]
    assert call["action"] == "events"
    assert event["kind"] == "deviceOffline"
    assert event["deviceName"] == "Boiler room"
    assert event["entityId"] == entity
    client = await hass_ws_client(hass)
    query = {key: event[key] for key in ("kind", "eventId", "entityId")}
    assert (await request(client, "authorize_alert", **query))["result"]["active"]
    hass.states.async_set(entity, "7")
    assert not (await request(client, "authorize_alert", **query))["result"]["active"]
    hass.states.async_set(entity, "unavailable")
    await hass.async_block_till_done()
    # The backend owns the cooldown, so a separate outage has its own ID.
    assert len(ws_gateway.calls) == 2
    latest = ws_gateway.calls[-1]["payload"]
    assert latest["deviceName"] == entity
    assert latest["eventId"] != event["eventId"]
    assert not (await request(client, "authorize_alert", **query))["result"]["active"]


@pytest.mark.parametrize(
    ("other", "restored", "expected"),
    [
        ("not_home", False, 2),
        ("home", False, 1),
        ("work", False, 1),
        ("unknown", False, 1),
        ("unavailable", False, 1),
        ("not_home", True, 1),
    ],
)
async def test_disarm_only_publishes_aggregate_presence(
    hass, doorbells, ws_gateway, *, other, restored, expected
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"wss://hombee.app/api/doorbells/instances/{doorbells.instance_id}/ws"
    ws_gateway.reply(url, "events", status=202)
    hass.states.async_set("person.alex", "not_home")
    hass.states.async_set("person.jo", other, {"restored": restored})
    panel = "alarm_control_panel.house"
    hass.states.async_set(panel, "pending")
    hass.states.async_set(panel, "disarmed")
    hass.states.async_set(panel, "armed_night")
    hass.states.async_set(panel, "disarmed")
    await hass.async_block_till_done()
    (call,) = ws_gateway.calls
    event = call["payload"]
    assert event == {
        "kind": "alarmDisarmedWhileAway",
        "eventId": event["eventId"],
        "entityId": panel,
        "version": 2,
        "previousState": "armed_night",
        "occurredAt": hass.states.get(panel).last_changed.isoformat(),
        "personCount": 2,
        "awayCount": expected,
    }


async def test_disarm_access_requires_all_people_and_same_event(
    hass,
    doorbells,
    ws_gateway,
    hass_ws_client,
    *,
    hass_read_only_user,
    hass_read_only_access_token,
    freezer,
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"wss://hombee.app/api/doorbells/instances/{doorbells.instance_id}/ws"
    ws_gateway.reply(url, "events", status=503)
    panel = "alarm_control_panel.house"
    hass.states.async_set("person.alex", "not_home")
    hass.states.async_set("person.jo", "not_home")
    hass.states.async_set(panel, "armed_away")
    hass.states.async_set(panel, "disarmed")
    await hass.async_block_till_done()
    (call,) = ws_gateway.calls
    event = call["payload"]
    query = {key: event[key] for key in ("kind", "eventId", "entityId")}
    reader = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    assert (await request(reader, "authorize_alert", **query))["result"]["active"]
    permissions = type(hass_read_only_user.permissions)
    check = permissions.check_entity

    def without_jo(self, entity_id, key):
        return entity_id != "person.jo" and check(self, entity_id, key)

    with patch.object(permissions, "check_entity", without_jo):
        denied = await request(reader, "authorize_alert", **query)
    assert not denied["result"]["authorized"]
    assert not denied["result"]["active"]
    subscription = await request(reader, "authorize_alert", kind=event["kind"])
    assert not subscription["result"]["authorized"]

    hass.states.async_set("person.jo", "home")
    changed = await request(reader, "authorize_alert", **query)
    assert changed["result"]["authorized"]
    assert not changed["result"]["active"]
    freezer.tick(5)
    await doorbells.delivery.drain()
    assert len(ws_gateway.calls) == 1
    assert not doorbells.delivery.jobs


async def test_device_outage_preserves_pending_rings_and_alarms(
    hass, doorbells, ws_gateway, freezer
):
    await doorbells.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"wss://hombee.app/api/doorbells/instances/{doorbells.instance_id}/ws"
    ws_gateway.reply(url, "events", status=503)
    hass.states.async_set("binary_sensor.gate", "on")
    await hass.async_block_till_done()
    for index in range(MAX_PENDING + 1):
        entity = f"sensor.boiler_{index}"
        hass.states.async_set(entity, "7")
        hass.states.async_set(entity, "unavailable")
    await hass.async_block_till_done()
    assert len(doorbells.delivery.jobs) == MAX_PENDING
    hass.states.async_set("alarm_control_panel.home", "armed_away")
    hass.states.async_set("alarm_control_panel.home", "triggered")
    await hass.async_block_till_done()
    assert len(doorbells.delivery.jobs) == MAX_PENDING

    freezer.tick(5)
    ws_gateway.calls.clear()
    ws_gateway.reply(url, "events", status=202)
    await doorbells.delivery.drain()
    kinds = [call["payload"]["kind"] for call in ws_gateway.calls]
    assert kinds[:2] == ["doorbell", "alarmTriggered"]
    assert kinds[2:] == ["deviceOffline"] * (MAX_PENDING - 2)
    assert not doorbells.delivery.jobs


async def test_paired_home_needs_no_configured_doorbells_for_live_events(
    hass, ws_gateway
):
    await async_setup_component(hass, "websocket_api", {})
    await async_setup_doorbells(hass)
    runtime = hass.data["hombee"]["doorbells"]
    assert not runtime.doorbells()
    hass.states.async_set("sensor.boiler", "7")
    hass.states.async_set("sensor.boiler", "unavailable")
    await hass.async_block_till_done()
    assert not runtime.delivery.jobs

    await runtime.configure({"gatewayUrl": "https://hombee.app", "token": "x" * 72})
    url = f"wss://hombee.app/api/doorbells/instances/{runtime.instance_id}/ws"
    ws_gateway.reply(url, "events", status=202)
    hass.states.async_set("sensor.boiler", "7")
    hass.states.async_set("sensor.boiler", "unavailable")
    hass.states.async_set("alarm_control_panel.home", "armed_home")
    hass.states.async_set("alarm_control_panel.home", "disarmed")
    await hass.async_block_till_done()
    alerts = {call["payload"]["kind"]: call["payload"] for call in ws_gateway.calls}
    assert set(alerts) == {"deviceOffline", "alarmDisarmedWhileAway"}
    assert alerts["alarmDisarmedWhileAway"]["personCount"] == 0
    assert alerts["alarmDisarmedWhileAway"]["awayCount"] == 0
