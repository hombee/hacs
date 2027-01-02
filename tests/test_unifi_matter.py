"""HA registry and lifecycle with local Matter and Network client doubles."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from aiounifi.errors import EndpointNotFound
from homeassistant.components.matter.helpers import get_node_device_identifier
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.loader import async_get_integration
from matter_server.common.errors import NodeNotReady
from matter_server.common.models import EventType
from pytest_homeassistant.common import MockConfigEntry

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
        api=api, available=True, is_admin=True, signal_reachable="unifi-test"
    )
    matter.runtime_data = SimpleNamespace(adapter=SimpleNamespace(matter_client=client))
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
