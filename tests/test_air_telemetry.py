"""Air history authorization, reboot/retry, cancellation and HA meter mapping."""

import asyncio
import hashlib
import json
from itertools import count
from unittest.mock import patch

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hombee.backend import Reply
from custom_components.hombee.intelligence import telemetry
from custom_components.hombee.intelligence.meters import read_meters

_IDS = count(1)
_EVENT = {
    "ts": 1797462859,
    "kind": "cycle",
    "sample": {
        "temperature": 21,
        "forecast": [{"temperature": 5}],
        "name": "Private house",
    },
    "readings": {"room_temperature": 210, "bad": float("nan")},
    "decision": {
        "temperature": 22,
        "reason": "predictive_control",
        "hold": False,
        "diagnostics": {"mode": "boost", "source": "autopilot"},
    },
    "outcome": {"status": "applied", "writes": {"manual_temperature_setpoint": 220}},
    "autopilot": {"expires_at": 1797463159, "token": "secret"},
    "meters": {"channels": [{"role": "shared", "powerW": 320, "energyKwh": 10}]},
}


@pytest.fixture
async def air(hass):
    entry = MockConfigEntry(domain="hombee", unique_id="unit")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("hombee", "unit")},
        name="Private name",
    )
    return entry, device


@pytest.fixture
async def reporter(hass, air):
    await async_setup_component(hass, "websocket_api", {})
    await telemetry.async_setup(hass)
    item = telemetry.Telemetry(hass, air[0], "unit")
    await item.async_load()
    yield item
    await item.async_close()


async def _request(client, kind="status", **data):
    await client.send_json({"id": next(_IDS), "type": "hombee/air/" + kind, **data})
    return await client.receive_json()


def _credentials(item, **updates):
    return {
        "publisherId": "a" * 64,
        "instanceId": item.publisher.instance,
        "token": "b" * 64,
        "gatewayUrl": "https://hombee.app",
        **updates,
    }


def _url(item):
    return (
        "wss://hombee.app/api/energy/local/instances/" + item.publisher.instance + "/ws"
    )


async def test_air_grant_and_unpaired_backfill(
    hass, reporter, hass_ws_client, hass_read_only_access_token, ws_gateway
):
    viewer = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    assert (await _request(viewer))["error"]["code"] == "unauthorized"
    client = await hass_ws_client(hass)
    status = (await _request(client))["result"]
    assert status == {
        "protocol": 1,
        "instanceId": reporter.publisher.instance,
        "configured": False,
        "enabled": False,
    }
    assert not (await _request(client, "configure", **_credentials(reporter)))[
        "success"
    ]
    await reporter.async_record(_EVENT)
    assert reporter.pending == 0
    await reporter.async_enable()
    await reporter.async_record(_EVENT)
    assert reporter.pending == 1 and len(ws_gateway.calls) == 0
    for changes in ({"instanceId": "wrong"}, {"gatewayUrl": "https://evil.example"}):
        assert not (
            await _request(client, "configure", **_credentials(reporter, **changes))
        )["success"]

    ws_gateway.reply(_url(reporter), "air-history", body={"accepted": 1})
    assert (await _request(client, "configure", **_credentials(reporter)))[
        "result"
    ] == {"configured": True}
    await hass.async_block_till_done()
    status = (await _request(client))["result"]
    assert (
        status["configured"] and status["enabled"] and status["publisherId"] == "a" * 64
    )
    assert status["tokenHash"] == hashlib.sha256(b"b" * 64).hexdigest()
    assert "tokenHash" not in reporter.status()
    assert "b" * 64 not in str((status, reporter.status()))
    assert reporter.pending == 0
    assert ws_gateway.headers[-1]["Authorization"] == "Bearer " + "b" * 64
    envelope = ws_gateway.calls[-1]["payload"]
    assert envelope["protocol"] == 1 and envelope["publisherId"] == "a" * 64
    (record,) = envelope["records"]
    assert record["deviceId"] == reporter.device_id
    assert record["observedAtMs"] == _EVENT["ts"] * 1000
    assert record["readings"] == {"room_temperature": 210}
    assert record["sample"] == {"temperature": 21, "forecast": [{"temperature": 5}]}
    assert record["outcome"] == _EVENT["outcome"]
    assert record["decision"] == _EVENT["decision"]
    assert record["meters"] == _EVENT["meters"]["channels"]
    assert record["autopilot"] == {"expires_at": 1797463159}
    assert "secret" not in str(record) and "Private" not in str(record)


async def test_reboot_retries_identical_records_and_checks_ack(
    hass, air, reporter, ws_gateway
):
    await reporter.async_enable()
    for i in range(3):
        await reporter.async_record({**_EVENT, "ts": _EVENT["ts"] + i})
    ws_gateway.reply(_url(reporter), "air-history", status=429, retry_after="120")
    await reporter.publisher.configure(_credentials(reporter))
    await hass.async_block_till_done()
    assert reporter.pending == 3 and reporter.diagnostic == "gateway_429"
    failed = ws_gateway.calls[-1]["payload"]
    assert len({record["id"] for record in failed["records"]}) == 3
    await reporter.async_close()
    ws_gateway.calls.clear()
    reboot = telemetry.Telemetry(hass, air[0], "unit")
    await reboot.async_load()
    assert reboot.pending == 3 and len(ws_gateway.calls) == 0
    ws_gateway.reply(_url(reboot), "air-history", body={"accepted": 2})
    await reboot.async_enable()
    await hass.async_block_till_done()
    assert reboot.pending == 3 and reboot.diagnostic == "invalid_ack"
    assert failed == ws_gateway.calls[-1]["payload"]
    ws_gateway.calls.clear()
    ws_gateway.reply(_url(reboot), "air-history", body={"accepted": 3})
    await reboot.publisher.configure(_credentials(reboot, token="d" * 64))
    await hass.async_block_till_done()
    assert failed == ws_gateway.calls[-1]["payload"]
    assert reboot.pending == 0 and reboot.diagnostic is None
    await reboot.async_close()


async def test_change_account_never_migrates_pending_records(
    hass, reporter, ws_gateway
):
    await reporter.async_enable()
    await reporter.async_record(_EVENT)
    ws_gateway.reply(_url(reporter), "air-history", status=401)
    await reporter.publisher.configure(_credentials(reporter))
    await hass.async_block_till_done()
    assert not reporter.status()["configured"]
    await reporter.async_record(_EVENT)
    assert reporter.pending == 2 and len(ws_gateway.calls) == 1
    ws_gateway.calls.clear()
    ws_gateway.reply(_url(reporter), "air-history", body={"accepted": 1})
    await reporter.publisher.configure(_credentials(reporter, publisherId="e" * 64))
    await hass.async_block_till_done()
    assert len(ws_gateway.calls) == 0
    await reporter.async_record({**_EVENT, "kind": "manual"})
    await hass.async_block_till_done()
    (record,) = ws_gateway.calls[-1]["payload"]["records"]
    assert record["kind"] == "manual" and reporter.pending == 2
    await reporter.async_disable()
    assert not reporter.history.path.exists()


async def test_disable_cancels_inflight_and_drops_backlog(hass, reporter):
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def stalled(*_args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    await reporter.async_enable()
    await reporter.publisher.configure(_credentials(reporter))
    with patch("custom_components.hombee.backend.Endpoint.request", new=stalled):
        await reporter.async_record(_EVENT)
        await asyncio.wait_for(entered.wait(), 2)
        await reporter.async_disable()
        assert cancelled.is_set()
        await reporter.async_record(_EVENT)
        assert not reporter.history.path.exists() and reporter.pending == 0


def _meter(hass, device, entity, value, metric, *, unit):
    registry = er.async_get(hass)
    sensor = registry.async_get_or_create(
        "sensor", "template", entity, suggested_object_id=entity, device_id=device.id
    )
    hass.states.async_set(
        sensor.entity_id, value, {"device_class": metric, "unit_of_measurement": unit}
    )
    return sensor.entity_id


async def test_external_template_sensors_attached_to_air(hass, air):
    entry, device = air
    energy = _meter(hass, device, "hombee_air_energia", "11500", "energy", unit="Wh")
    power = _meter(hass, device, "hombee_air_moc", "123", "power", unit="W")
    hass.states.async_set(
        "sensor.house", "8000", {"device_class": "power", "unit_of_measurement": "W"}
    )
    assert read_meters(hass, entry, "unit") == {
        "power_kw": 0.123,
        "energy_kwh": 11.5,
        "channels": [{"role": "shared", "powerW": 123, "energyKwh": 11.5}],
    }
    with patch(
        "custom_components.hombee.intelligence.meters.time.time",
        return_value=hass.states.get(power).last_reported.timestamp() + 301,
    ):
        stale = read_meters(hass, entry, "unit")
        assert stale["power_kw"] is None and stale["energy_kwh"] == 11.5
    _meter(hass, device, "ambiguous", "30", "energy", unit="kWh")
    assert read_meters(hass, entry, "unit")["energy_kwh"] is None
    hass.config_entries.async_update_entry(
        entry,
        options={
            "energy_entity": energy,
            "pump_energy_entity": energy,
            "power_entity": power,
            "pump_power_entity": power,
        },
    )
    totals = read_meters(hass, entry, "unit")
    assert totals["energy_kwh"] == 11.5 and totals["power_kw"] == 0.123
    assert len(totals["channels"]) == 1


async def test_split_circuits_missing_or_invalid_is_not_zero(hass, air):
    entry, device = air
    _meter(hass, device, "centrala_energia", "0.012", "energy", unit="MWh")
    pump = _meter(hass, device, "pompa_energia", "31", "energy", unit="kWh")
    main = _meter(hass, device, "indoor_power", "310", "power", unit="W")
    second = _meter(hass, device, "outdoor_power", "1.5", "power", unit="kW")
    totals = read_meters(hass, entry, "unit")
    assert totals["power_kw"] == 1.81 and totals["energy_kwh"] == 43
    assert {row["role"] for row in totals["channels"]} == {"indoor", "outdoor"}
    hass.config_entries.async_update_entry(
        entry,
        options={
            "power_entity": main,
            "pump_power_entity": second,
        },
    )
    for value, unit in (("nan", "W"), ("1", "V"), ("unavailable", "W"), ("-1", "W")):
        hass.states.async_set(second, value, {"unit_of_measurement": unit})
        assert read_meters(hass, entry, "unit")["power_kw"] is None
    hass.states.async_set(pump, "unknown", {"device_class": "energy"})
    totals = read_meters(hass, entry, "unit")
    assert totals["energy_kwh"] is None
    assert totals["channels"] == [{"role": "indoor", "powerW": 310, "energyKwh": 12}]


async def test_live_deltas_are_batched_and_decisions_flush(hass, reporter, ws_gateway):
    await reporter.async_enable()
    await reporter.publisher.configure(_credentials(reporter))
    for i in range(3):
        await reporter.async_record(
            {
                "ts": _EVENT["ts"] + i,
                "kind": "sample",
                "readings": {"panel.BIn[1].RealVal": i},
            }
        )
    await hass.async_block_till_done()
    assert reporter.pending == 3 and len(ws_gateway.calls) == 0
    ws_gateway.reply(_url(reporter), "air-history", body={"accepted": 4})
    await reporter.async_record(_EVENT)
    await hass.async_block_till_done()
    assert reporter.pending == 0 and len(ws_gateway.calls) == 1
    records = ws_gateway.calls[-1]["payload"]["records"]
    assert [record["kind"] for record in records] == ["sample"] * 3 + ["cycle"]
    assert [r["readings"]["panel.BIn[1].RealVal"] for r in records[:3]] == [0, 1, 2]


async def test_rotation_cancels_old_request_and_refuses_other_account(hass, reporter):
    entered = asyncio.Event()
    calls = []

    async def stalled(*_args, **kwargs):
        calls.append(("Bearer " + _args[-1], kwargs["payload"]))
        if len(calls) == 1:
            entered.set()
            await asyncio.Event().wait()
        return Reply(200, {"accepted": 1})

    await reporter.async_enable()
    await reporter.publisher.configure(_credentials(reporter))
    with patch("custom_components.hombee.backend.Endpoint.request", new=stalled):
        await reporter.async_record(_EVENT)
        await asyncio.wait_for(entered.wait(), 2)
        assert not await reporter.publisher.configure(
            _credentials(reporter, publisherId="e" * 64)
        )
        assert await reporter.publisher.configure(
            _credentials(reporter, token="d" * 64)
        )
        await hass.async_block_till_done()
    assert [auth for auth, _ in calls] == ["Bearer " + "b" * 64, "Bearer " + "d" * 64]
    assert calls[0][1] == calls[1][1]
    assert not reporter.pending


async def test_batch_size_and_replay_after_credential_reload(hass, air, reporter):
    """History outlives both controller and grant objects."""
    await reporter.async_enable()
    await reporter.publisher.configure(_credentials(reporter))
    await reporter.async_close()
    for i in range(65):
        await hass.async_add_executor_job(
            reporter.history.append,
            reporter.publisher.owner,
            telemetry._record({**_EVENT, "ts": i}, reporter.device_id),
        )
    await telemetry.async_setup(hass)
    restored = telemetry.Telemetry(hass, air[0], "unit")
    await restored.async_load()
    assert restored.publisher is not reporter.publisher
    assert restored.pending == 65 and restored.status()["configured"]
    calls = []

    async def submit(*_args, **kwargs):
        assert len(json.dumps(kwargs["payload"])) <= 512 * 1024
        records = kwargs["payload"]["records"]
        calls.append([row["observedAtMs"] for row in records])

        return Reply(200, {"accepted": len(records)})

    with patch("custom_components.hombee.backend.Endpoint.request", new=submit):
        await restored.async_enable()
        await hass.async_block_till_done()
    assert calls == [[t * 1000 for t in range(64)], [64000]]
    assert restored.pending == 0
    await restored.async_close()


async def test_air_device_lookup_cannot_cross_config_entries(hass, air):
    _, device = air
    _meter(hass, device, "shared_power", "435", "power", unit="W")
    other = MockConfigEntry(domain="hombee", unique_id="other")
    other.add_to_hass(hass)
    assert read_meters(hass, other, "unit")["channels"] == []
    await async_setup_component(hass, "websocket_api", {})
    await telemetry.async_setup(hass)
    item = telemetry.Telemetry(hass, other, "unit")
    await item.async_load()
    assert item.device_id is None
    await item.async_close()


async def test_automatic_pairing_rechecks_activation_and_drains(
    hass, reporter, hass_ws_client, hass_admin_user, ws_gateway
):
    client = await hass_ws_client(hass)
    reporter.pairing_user = hass_admin_user.id
    await reporter.async_enable()
    await reporter.async_record(_EVENT)
    status = (await _request(client))["result"]
    assert status["canAutoPair"] and "pairing_user" not in status
    grant = _credentials(reporter, automatic=True)
    reporter.pairing_user = "another-user"
    assert not hass_admin_user.is_owner
    assert not (await _request(client, "configure", **grant))["success"]
    assert reporter.pending == 1
    reporter.pairing_user = hass_admin_user.id
    ws_gateway.reply(_url(reporter), "air-history", body={"accepted": 1})
    assert (await _request(client, "configure", **grant))["success"]
    await hass.async_block_till_done()
    assert reporter.pending == 0
    await reporter.async_disable()
    assert not (await _request(client, "configure", **grant))["success"]


def test_reading_deltas_represent_panel_loss_and_recovery_on_the_wire():
    good = {"panel_UnitWorkPermit": 1, "panel_BIn[6].RealVal": 0}
    lost = {"panel_UnitWorkPermit": None}

    def delta(previous, current):
        event = {**_EVENT, "readings": telemetry.reading_delta(previous, current)}
        return telemetry._record(event, "device")["readings"]

    assert delta(good, lost) == {
        "panel_UnitWorkPermit.valid": False,
        "panel_BIn[6].RealVal.valid": False,
    }
    assert delta(lost, lost) == {}
    assert delta(lost, good) == {
        **good,
        "panel_UnitWorkPermit.valid": True,
        "panel_BIn[6].RealVal.valid": True,
    }


def test_full_cycle_marks_missing_known_panel_readings():
    event = {
        **_EVENT,
        "kind": "cycle",
        "readings": {"panel_UnitWorkPermit": None, "room_temperature": 0},
    }
    assert telemetry._record(event, "device")["readings"] == {
        "panel_UnitWorkPermit.valid": False,
        "room_temperature": 0,
    }
