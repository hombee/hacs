"""HA registry and lifecycle with local Matter and Network client doubles."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from aiounifi.errors import (
    AiounifiException,
    EndpointNotFound,
    Forbidden,
    ResponseError,
)
from homeassistant.components.matter.helpers import get_node_device_identifier
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_integration
from homeassistant.setup import async_setup_component
from matter_server.common.errors import NodeNotReady
from matter_server.common.models import EventType
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.hombee.diagnostics import async_get_config_entry_diagnostics
from custom_components.hombee.unifi_matter import async_setup_unifi_matter

_CODE = "01234567890"
_HA = SimpleNamespace(vendor_id=1, vendor_name="Home Assistant", fabric_label=None)


@pytest.fixture
async def home(hass, caplog):
    caplog.set_level(logging.INFO, "aiounifi.interfaces.connectivity")
    for domain in ("matter", "unifi"):
        await async_get_integration(hass, domain)
    matter = MockConfigEntry(domain="matter", state=ConfigEntryState.LOADED)
    site = MockConfigEntry(
        domain="unifi", unique_id="site-a", state=ConfigEntryState.LOADED
    )
    nodes = {}
    callbacks = {}

    def subscribe(callback, event_filter):
        callbacks[event_filter] = callback
        return lambda: callbacks.pop(event_filter)

    client = SimpleNamespace(
        server_info=SimpleNamespace(compressed_fabric_id=42),
        get_nodes=lambda: list(nodes.values()),
        get_node=nodes.__getitem__,
        get_matter_fabrics=AsyncMock(return_value=[_HA]),
        open_commissioning_window=AsyncMock(
            return_value=SimpleNamespace(setup_manual_code=_CODE)
        ),
        subscribe_events=subscribe,
        disconnect=AsyncMock(),
    )

    async def request(req):
        assert req.full_path("default", True) == (
            "/proxy/network/v2/api/site/default/matter/nodes"
        )
        if req.method == "get":
            return req.decode(b"[]")
        assert req.method == "post"
        assert req.data == {"setup_code": _CODE}
        return req.decode(b'{"status":"QUEUED"}')

    api = SimpleNamespace(request=AsyncMock(side_effect=request))
    hub = SimpleNamespace(
        api=api,
        available=True,
        is_admin=True,
        signal_reachable="unifi-test",
        async_reset=AsyncMock(return_value=True),
    )
    matter.runtime_data = SimpleNamespace(
        adapter=SimpleNamespace(matter_client=client),
        ble_proxy=None,
        listen_task=asyncio.Future(),
    )
    site.runtime_data = hub
    matter.add_to_hass(hass)
    site.add_to_hass(hass)

    def add(number, *, available=True, disabled=False, child=False):
        nodes[number] = SimpleNamespace(node_id=number, available=available)
        identifier = get_node_device_identifier(client.server_info, number)
        if child:
            identifier = ("matter", identifier[1].replace("MatterNodeDevice", "2"))
        return dr.async_get(hass).async_get_or_create(
            config_entry_id=matter.entry_id,
            identifiers={identifier},
            disabled_by=dr.DeviceEntryDisabler.USER if disabled else None,
        )

    return SimpleNamespace(
        client=client,
        add=add,
        hub=hub,
        site=site,
        nodes=nodes,
        window=client.open_commissioning_window,
        request=api.request,
        callbacks=callbacks,
    )


async def drain(hass, sync):
    await hass.async_block_till_done()
    if sync.worker:
        await sync.worker
    await hass.async_block_till_done()


async def test_existing_new_and_restart(hass, home, caplog):
    home.add(1)
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    home.window.assert_awaited_once_with(node_id=1)
    assert [c.args[0].method for c in home.request.await_args_list] == ["get", "post"]
    home.add(2)
    home.add(3, disabled=True)
    home.add(4, child=True)
    await drain(hass, sync)
    assert home.window.await_args_list == [call(node_id=1), call(node_id=2)]
    assert _CODE not in str(await sync.store.async_load())
    assert _CODE not in caplog.text
    sync.stop(None)
    assert not home.callbacks
    restarted = async_setup_unifi_matter(hass)
    await drain(hass, restarted)
    assert home.window.await_count == 2


async def test_waits_for_available_and_enabled_devices(hass, home):
    home.add(1, available=False)
    disabled = home.add(2, disabled=True)
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    home.request.assert_not_awaited()
    home.nodes[1].available = True
    home.callbacks[EventType.NODE_UPDATED](EventType.NODE_UPDATED, home.nodes[1])
    await drain(hass, sync)
    home.window.assert_awaited_once_with(node_id=1)
    dr.async_get(hass).async_update_device(disabled.id, disabled_by=None)
    await drain(hass, sync)
    assert home.window.await_args_list == [call(node_id=1), call(node_id=2)]


async def test_no_duplicate_fabric_and_broken_node_does_not_block_others(hass, home):
    for number in range(1, 7):
        home.add(number)
    home.client.get_matter_fabrics.side_effect = [
        [
            _HA,
            SimpleNamespace(
                vendor_id=1, vendor_name="Ubiquiti Inc.", fabric_label=None
            ),
        ],
        [
            _HA,
            SimpleNamespace(
                vendor_id=1, vendor_name=None, fabric_label="UniFi Network"
            ),
        ],
        [_HA, SimpleNamespace(vendor_id=0x15D3)],
        [],
        NodeNotReady(),
        [_HA],
    ]
    await drain(hass, async_setup_unifi_matter(hass))
    home.window.assert_awaited_once_with(node_id=6)


@pytest.mark.parametrize("reply", [EndpointNotFound(), {}, {"data": [{}]}])
async def test_requires_matter_inventory(hass, home, reply):
    home.add(1)
    home.request.side_effect = [reply]
    await drain(hass, async_setup_unifi_matter(hass))
    home.window.assert_not_awaited()


async def test_ambiguous_request_is_not_replayed(hass, home, caplog):
    home.add(1)
    home.request.side_effect = [{"data": []}, TimeoutError(_CODE)]
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    async_dispatcher_send(hass, home.hub.signal_reachable)
    await drain(hass, sync)
    assert home.request.await_count == 2
    assert _CODE not in caplog.text


async def test_never_selects_between_sites(hass, home):
    home.add(1)
    MockConfigEntry(domain="unifi", unique_id="site-b").add_to_hass(hass)
    await drain(hass, async_setup_unifi_matter(hass))
    home.request.assert_not_awaited()


async def test_delayed_setup_and_disconnect_during_window(hass, home):
    home.add(1)
    home.site.mock_state(hass, ConfigEntryState.NOT_LOADED)
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    home.request.assert_not_awaited()

    async def disconnect(node_id):
        home.site.mock_state(hass, ConfigEntryState.NOT_LOADED)
        return SimpleNamespace(setup_manual_code=_CODE)

    home.window.side_effect = disconnect
    home.site.mock_state(hass, ConfigEntryState.LOADED)
    await drain(hass, sync)
    home.window.assert_awaited_once()
    assert home.request.await_count == 1
    assert not home.callbacks


async def test_burst_during_window_is_serialized(hass, home):
    home.add(1)
    entered, finish = asyncio.Event(), asyncio.Event()

    async def block(node_id):
        entered.set()
        await finish.wait()
        return SimpleNamespace(setup_manual_code=_CODE)

    home.window.side_effect = block
    sync = async_setup_unifi_matter(hass)
    async with asyncio.timeout(5):
        await entered.wait()
    home.add(2)
    async_dispatcher_send(hass, home.hub.signal_reachable)
    await hass.async_block_till_done()
    assert home.window.await_count == 1
    finish.set()
    await drain(hass, sync)
    assert home.window.await_args_list == [call(node_id=1), call(node_id=2)]


async def test_read_only_site_and_traffic_logging_do_not_open_windows(
    hass, home, caplog
):
    home.add(1)
    home.hub.is_admin = False
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    home.hub.is_admin = True
    caplog.set_level(logging.DEBUG, "aiounifi.interfaces.connectivity")
    async_dispatcher_send(hass, home.hub.signal_reachable)
    await drain(hass, sync)
    home.request.assert_not_awaited()
    home.window.assert_not_awaited()


async def test_bad_window_and_timeout_are_local_to_one_node(hass, home):
    home.add(1)
    home.add(2)
    home.add(3)
    home.window.side_effect = [
        TimeoutError(),
        SimpleNamespace(setup_manual_code=""),
        SimpleNamespace(setup_manual_code=_CODE),
    ]
    await drain(hass, async_setup_unifi_matter(hass))
    assert home.window.await_count == 3
    assert [c.args[0].method for c in home.request.await_args_list] == ["get", "post"]


async def test_reconnect_after_initially_unreachable_site(hass, home):
    home.add(1)
    home.hub.available = False
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    home.request.assert_not_awaited()
    home.hub.available = True
    async_dispatcher_send(hass, home.hub.signal_reachable)
    await drain(hass, sync)
    home.window.assert_awaited_once_with(node_id=1)


async def test_never_posts_without_durable_state(hass, home):
    home.add(1)
    sync = async_setup_unifi_matter(hass)
    sync.store.make_read_only()
    await drain(hass, sync)
    assert [c.args[0].method for c in home.request.await_args_list] == ["get"]


async def test_site_loss_while_checking_inventory(hass, home):
    home.add(1)

    async def disconnect(_req):
        home.site.mock_state(hass, ConfigEntryState.NOT_LOADED)
        return {"data": []}

    home.request.side_effect = disconnect
    await drain(hass, async_setup_unifi_matter(hass))
    home.window.assert_not_awaited()
    home.client.get_matter_fabrics.assert_not_awaited()


async def report(hass):
    result = await async_get_config_entry_diagnostics(hass, None)
    return result["unifi_matter"]


async def test_empty_success_reads_queue_by_code_without_claiming_other_node(
    hass, home, caplog
):
    home.add(1)
    home.add(2)
    home.request.side_effect = [
        {"data": []},
        {},
        {
            "data": [
                {"node_id": 1, "setup_code": "*****", "status": "COMMISSIONED"},
                {"node_id": 123, "setup_code": _CODE, "status": "UNVERIFIED"},
            ]
        },
        {"data": [{"status": "QUEUED"}]},
    ]
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    assert [c.args[0].method for c in home.request.await_args_list] == [
        "get",
        "post",
        "get",
        "post",
    ]
    snapshot = await report(hass)
    assert snapshot["nodes"] == {1: "unverified", 2: "queued"}
    assert _CODE not in str(snapshot) + caplog.text + str(await sync.store.async_load())


@pytest.mark.parametrize(
    "reply,expected",
    [
        ({}, "unconfirmed"),
        ({"data": [{"node_id": 777}]}, "commissioned"),
    ],
)
async def test_readback_requires_a_unique_unifi_identity(hass, home, reply, expected):
    home.add(1)
    home.request.side_effect = [
        {"data": []},
        reply,
        {"data": [{"node_id": 777, "status": "COMMISSIONED", "setup_code": "****"}]},
    ]
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    assert (await report(hass))["nodes"] == {1: expected}
    async_dispatcher_send(hass, home.hub.signal_reachable)
    await drain(hass, sync)
    home.window.assert_awaited_once()


@pytest.mark.parametrize(
    "error,reason",
    [
        (
            AiounifiException(
                {
                    "errorCode": 400,
                    "message": "api.err.MatterSetupCodeInvalid",
                    "detail": _CODE,
                }
            ),
            "api.err.MatterSetupCodeInvalid",
        ),
        (
            ResponseError(f"Call https://private.test/network received 422: {_CODE}"),
            "ResponseError HTTP 422",
        ),
        (
            {"data": [{"status": "FAILED", "error_code": "COMMISSIONING_REJECTED"}]},
            "COMMISSIONING_REJECTED",
        ),
    ],
)
async def test_rejection_does_not_block_other_nodes_or_poison_the_ledger(
    hass, home, caplog, error, reason
):
    home.add(1)
    home.add(2)
    home.request.side_effect = [
        {"data": []},
        error,
        {"data": [{"status": "QUEUED"}]},
        {"data": []},
        {"data": [{"status": "COMMISSIONED"}]},
    ]
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    snapshot = await report(hass)
    assert snapshot["nodes"] == {1: "rejected", 2: "queued"}
    assert snapshot["last_error"] == {"stage": "submit", "node_id": 1, "reason": reason}
    assert reason in caplog.text
    assert _CODE not in caplog.text + str(snapshot)
    assert "private.test" not in caplog.text
    sync.stop(None)
    await drain(hass, async_setup_unifi_matter(hass))
    assert home.window.await_args_list == [
        call(node_id=1),
        call(node_id=2),
        call(node_id=1),
    ]


async def test_permission_denial_stops_windows_but_can_recover(hass, home, caplog):
    home.add(1)
    home.add(2)
    home.request.side_effect = [
        {"data": []},
        Forbidden(f"Call https://private.test received 403 {_CODE}"),
        {"data": []},
        {"data": [{"status": "QUEUED"}]},
        {"data": [{"status": "QUEUED"}]},
    ]
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    home.window.assert_awaited_once()
    assert "stage=submit node=1 reason=Forbidden HTTP 403" in caplog.text
    assert _CODE not in caplog.text
    async_dispatcher_send(hass, home.hub.signal_reachable)
    await drain(hass, sync)
    assert (await report(hass))["counts"] == {"queued": 2}


async def test_ambiguous_after_post_is_verified_without_replaying(hass, home, caplog):
    home.add(105)
    home.add(106)
    home.add(107)
    home.client.get_matter_fabrics.side_effect = [
        NodeNotReady(_CODE),
        [_HA],
        [_HA],
        [_HA, SimpleNamespace(vendor_id=0x15D3)],
        [_HA],
    ]
    home.request.side_effect = [
        {"data": []},
        TimeoutError(_CODE),
        {"data": []},
        {"data": [{"status": "QUEUED"}]},
        {"data": [{"status": "QUEUED"}]},
    ]
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    assert "stage=read_fabrics node=105 reason=NodeNotReady" in caplog.text
    assert "stage=submit node=106 reason=TimeoutError" in caplog.text
    assert _CODE not in caplog.text
    assert (await report(hass))["retry_scheduled"]
    async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=320))
    await drain(hass, sync)
    assert (await report(hass))["nodes"] == {
        105: "queued",
        106: "confirmed",
        107: "queued",
    }
    assert home.window.await_args_list == [
        call(node_id=106),
        call(node_id=105),
        call(node_id=107),
    ]


async def test_unavailable_controller_backoff_stops_after_three_retries(hass, home):
    home.add(1)
    home.request.side_effect = AiounifiException(
        {"message": "api.err.MatterControllerUnavailable"}
    )
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    for seconds in (320, 920, 3620, 7200):
        async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=seconds))
        await drain(hass, sync)
    assert home.request.await_count == 4
    home.window.assert_not_awaited()
    snapshot = await report(hass)
    assert not snapshot["retry_scheduled"]
    assert snapshot["last_error"]["stage"] == "inventory"


async def test_duplicate_queue_reply_and_unknown_error_are_not_replayed(
    hass, home, caplog
):
    home.add(1)
    home.add(2)
    home.request.side_effect = [
        {"data": []},
        AiounifiException({"message": "api.err.MatterNodeAlreadyQueued"}),
        AiounifiException({"message": f"api.err.Matter{_CODE}", "setup_code": _CODE}),
    ]
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    assert (await report(hass))["nodes"] == {1: "already_submitted", 2: "uncertain"}
    assert _CODE not in caplog.text + str(await report(hass))
    sync.stop(None)
    await drain(hass, async_setup_unifi_matter(hass))
    assert home.window.await_count == 2


async def test_legacy_attempt_is_checked_without_resubmitting(hass, home):
    home.add(1)
    home.add(2)
    identifiers = [
        get_node_device_identifier(home.client.server_info, n)[1] for n in (1, 2)
    ]
    await Store(hass, 1, "hombee.unifi_matter").async_save({"site-a": identifiers})
    sync = async_setup_unifi_matter(hass)
    home.client.get_matter_fabrics.side_effect = [
        [_HA],
        [_HA, SimpleNamespace(vendor_id=0x15D3)],
    ]
    await drain(hass, sync)
    home.request.assert_not_awaited()
    home.window.assert_not_awaited()
    assert (await report(hass))["nodes"] == {1: "previous_unconfirmed", 2: "confirmed"}


async def test_readback_access_failure_is_not_a_post_rejection(hass, home, caplog):
    home.add(1)
    home.request.side_effect = [{"data": []}, {}, Forbidden(_CODE)]
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    assert (await report(hass))["last_error"]["reason"] == "readback Forbidden"
    sync.stop(None)
    await drain(hass, async_setup_unifi_matter(hass))
    home.window.assert_awaited_once()
    assert _CODE not in caplog.text


async def test_rate_limit_defers_burst_then_uses_fresh_window(hass, home):
    home.add(1)
    home.request.side_effect = [
        {"data": []},
        AiounifiException({"statusCode": 429, "message": _CODE}),
        {"data": []},
        {"data": [{"status": "COMMISSIONED"}]},
        {"data": [{"status": "QUEUED"}]},
    ]
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    home.add(2)
    async_dispatcher_send(hass, home.hub.signal_reachable)
    await drain(hass, sync)
    home.window.assert_awaited_once()
    assert (await report(hass))["last_error"]["reason"] == "AiounifiException HTTP 429"
    async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=320))
    await drain(hass, sync)
    assert home.window.await_args_list == [
        call(node_id=1),
        call(node_id=1),
        call(node_id=2),
    ]


async def test_queued_node_gets_one_fabric_check_and_shutdown_cancels_retry(hass, home):
    home.add(1)
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    assert (await report(hass))["retry_scheduled"]
    home.client.get_matter_fabrics.return_value = [
        _HA,
        SimpleNamespace(vendor_id=0x15D3),
    ]
    async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=320))
    await drain(hass, sync)
    assert (await report(hass))["nodes"] == {1: "confirmed"}
    assert not (await report(hass))["retry_scheduled"]
    home.window.assert_awaited_once()
    home.client.get_matter_fabrics.return_value = [_HA]
    home.add(2)
    await drain(hass, sync)
    assert (await report(hass))["retry_scheduled"]
    sync.stop(None)
    assert not (await report(hass))["retry_scheduled"]


async def advance(hass, sync, seconds):
    async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=seconds))
    await drain(hass, sync)


async def test_per_node_backoff_survives_three_failures_without_blocking_new_nodes(
    hass, home
):
    home.add(1)
    reads = home.client.get_matter_fabrics
    paired = [_HA, SimpleNamespace(vendor_id=0x15D3)]
    reads.side_effect = [
        TimeoutError(),
        NodeNotReady(),
        TimeoutError(),
        paired,
        TimeoutError(),
        TimeoutError(),
        paired,
    ]
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    await advance(hass, sync, 320)
    home.add(2)
    await drain(hass, sync)
    assert reads.await_args_list == [call(1), call(1), call(2)]
    await advance(hass, sync, 320)
    assert reads.await_args_list[-1] == call(2)
    assert (await report(hass))["retry_nodes"] == [1]
    await advance(hass, sync, 920)
    await advance(hass, sync, 3620)
    await advance(hass, sync, 3620)
    assert reads.await_args_list[4:] == [call(1)] * 3
    assert (await report(hass))["counts"] == {"confirmed": 2}
    assert not (await report(hass))["retry_scheduled"]
    home.window.assert_not_awaited()


async def test_lost_reply_is_verified_after_restart_and_late_fabric(hass, home):
    home.add(1)
    home.request.side_effect = [{"data": []}, TimeoutError(_CODE)]
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    assert (await report(hass))["nodes"] == {1: "uncertain"}
    await advance(hass, sync, 320)
    assert (await report(hass))["retry_nodes"] == [1]
    sync.stop(None)
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    assert (await report(hass))["nodes"] == {1: "previous_unconfirmed"}
    await advance(hass, sync, 320)
    home.client.get_matter_fabrics.return_value = [
        _HA,
        SimpleNamespace(vendor_id=0x15D3),
    ]
    await advance(hass, sync, 920)
    assert (await report(hass))["nodes"] == {1: "confirmed"}
    assert (await report(hass))["retry_nodes"] == []
    home.window.assert_awaited_once()
    assert home.request.await_count == 2


async def test_sensor_platform_tracks_outcomes_and_rebind(hass, home):
    home.add(1)
    home.add(2)
    home.add(3)
    home.add(4, available=False)
    home.add(5, disabled=True)
    paired = [_HA, SimpleNamespace(vendor_id=0x15D3)]
    home.client.get_matter_fabrics.side_effect = [
        paired,
        TimeoutError(),
        [_HA],
        paired,
        paired,
    ]
    assert await async_setup_component(hass, "hombee", {})
    sync = hass.data["hombee"]["unifi_matter"]
    await drain(hass, sync)

    def state(key):
        entity_id = er.async_get(hass).async_get_entity_id(
            "sensor", "hombee", f"hombee_unifi_matter_{key}"
        )
        assert entity_id
        return hass.states.get(entity_id).state

    assert state("paired") == "1"
    assert state("pending") == "2"
    assert state("errors") == "1"
    assert datetime.fromisoformat(state("last_sync")) == sync.last_completed.replace(
        microsecond=0
    )
    await advance(hass, sync, 320)
    assert state("paired") == "3"
    assert state("errors") == "0"
    assert state("pending") == "1"
    home.site.mock_state(hass, ConfigEntryState.NOT_LOADED)
    await drain(hass, sync)
    assert state("paired") == "unavailable"
    home.client.get_matter_fabrics.side_effect = None
    home.client.get_matter_fabrics.return_value = paired
    home.site.mock_state(hass, ConfigEntryState.LOADED)
    await drain(hass, sync)
    assert state("paired") == "3"
    assert len(hass.states.async_entity_ids("sensor")) == 4


async def test_cancel_retries_on_disable_removal_and_offline(hass, home):
    device = home.add(1)
    home.add(2)
    home.add(3)
    home.client.get_matter_fabrics.side_effect = TimeoutError()
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    assert (await report(hass))["retry_nodes"] == [1, 2, 3]
    dr.async_get(hass).async_update_device(
        device.id, disabled_by=dr.DeviceEntryDisabler.USER
    )
    home.callbacks[EventType.NODE_REMOVED](EventType.NODE_REMOVED, 2)
    del home.nodes[2]
    home.nodes[3].available = False
    home.callbacks[EventType.NODE_UPDATED](EventType.NODE_UPDATED, home.nodes[3])
    await drain(hass, sync)
    assert (await report(hass))["nodes"] == {3: "offline"}
    assert (await report(hass))["retry_nodes"] == []
    await advance(hass, sync, 320)
    assert home.client.get_matter_fabrics.await_count == 3


async def test_node_timer_does_not_repeat_an_unrelated_rejection(hass, home):
    home.add(1)
    home.add(2)
    home.request.side_effect = [
        {"data": []},
        {"data": [{"status": "FAILED", "error_code": "COMMISSIONING_REJECTED"}]},
        {"data": [{"status": "QUEUED"}]},
    ]
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    home.client.get_matter_fabrics.return_value = [
        _HA,
        SimpleNamespace(vendor_id=0x15D3),
    ]
    await advance(hass, sync, 320)
    assert (await report(hass))["nodes"] == {1: "rejected", 2: "confirmed"}
    assert home.request.await_count == 3
    assert home.client.get_matter_fabrics.await_args_list == [call(1), call(2), call(2)]


async def test_existing_attempt_verified_even_when_inventory_fails(hass, home):
    home.add(1)
    home.add(2)
    identifier = get_node_device_identifier(home.client.server_info, 2)[1]
    await Store(hass, 1, "hombee.unifi_matter").async_save({"site-a": [identifier]})
    home.request.side_effect = Forbidden()
    home.client.get_matter_fabrics.return_value = [
        _HA,
        SimpleNamespace(vendor_id=0x15D3),
    ]
    sync = async_setup_unifi_matter(hass)
    await drain(hass, sync)
    home.client.get_matter_fabrics.assert_awaited_once_with(2)
    home.window.assert_not_awaited()
    snapshot = await report(hass)
    assert snapshot["nodes"] == {1: "waiting", 2: "confirmed"}
    assert snapshot["last_completed"] is None
