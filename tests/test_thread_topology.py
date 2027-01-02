"""Exercise the authenticated HA command and the OTBR JSON:API boundary."""

import asyncio
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hombee import thread_api

IDS = count(1)
BASE = "http://otbr.local:8081"
ACTION = "54dc649d-c257-4f91-9071-a35a678b6249"
RESULT = "0a97ef16-1997-43dd-91c4-7fbcb1ec6713"
NODE = {
    "state": "router",
    "rloc16": "0x4800",
    "routerCount": 3,
    "leaderData": {"partitionId": 123, "leaderRouterId": 12},
    "networkName": "private",
    "extAddress": "private",
}


@pytest.fixture(autouse=True)
def unload_routers(hass):
    yield
    for router in hass.config_entries.async_loaded_entries("otbr"):
        router.mock_state(hass, ConfigEntryState.NOT_LOADED)


def entry(hass, entry_id="br"):
    config = MockConfigEntry(domain="otbr", entry_id=entry_id)
    config.add_to_hass(hass)
    config.mock_state(hass, ConfigEntryState.LOADED)
    config.runtime_data = SimpleNamespace(
        url=BASE,
        get_active_dataset=AsyncMock(
            return_value=SimpleNamespace(channel=25, network_key="private")
        ),
    )
    return config


@pytest.fixture
async def admin(hass, hass_ws_client):
    thread_api.register_thread_topology(hass)
    with patch.object(thread_api, "asyncio", wraps=thread_api.asyncio) as loop:
        loop.sleep = AsyncMock()
        yield await hass_ws_client(hass)


async def query(client, **params):
    await client.send_json(
        {"id": next(IDS), "type": "hombee/thread/topology", **params}
    )
    return await client.receive_json()


def replies(mock, raw):
    mock.get(f"{BASE}/node", json=NODE)
    mock.post(f"{BASE}/api/actions", json={"data": [{"id": ACTION}]})
    mock.get(
        f"{BASE}/api/actions/{ACTION}",
        json={
            "data": {
                "attributes": {"status": "completed"},
                "relationships": {"result": {"data": {"id": RESULT}}},
            }
        },
    )
    mock.get(f"{BASE}/api/diagnostics/{RESULT}", json={"data": {"attributes": raw}})


async def test_admin_only(
    hass, hass_ws_client, hass_read_only_access_token, aioclient_mock
):
    entry(hass)
    thread_api.register_thread_topology(hass)
    client = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    assert (await query(client))["error"]["code"] == "unauthorized"
    assert not aioclient_mock.mock_calls


@pytest.mark.parametrize(
    "params",
    [
        {"routerId": 63},
        {"routerId": True},
        {"routerId": -1},
        {"borderRouterEntryId": "../other"},
        {"url": BASE},
    ],
)
async def test_bad_target(hass, admin, aioclient_mock, params):
    entry(hass)
    assert (await query(admin, **params))["error"]["code"] == "invalid_format"
    assert not aioclient_mock.mock_calls


async def test_selection(hass, admin, aioclient_mock):
    assert (await query(admin))["error"]["code"] == "unknown_command"
    entry(hass)
    entry(hass, "second")
    result = (await query(admin))["result"]
    assert result == {
        "status": "select_border_router",
        "borderRouterEntryIds": ["br", "second"],
    }
    assert (await query(admin, borderRouterEntryId="missing"))["result"][
        "status"
    ] == "unavailable"
    assert not aioclient_mock.mock_calls


async def test_local_probe(hass, admin, aioclient_mock):
    entry(hass)
    replies(
        aioclient_mock,
        {
            "rloc16": "0x4800",
            "leaderData": {"partitionId": 123},
            "routerNeighbors": [
                {
                    "rloc16": "0x3000",
                    "linkAge": 332,
                    "lastRssi": -70,
                    "extAddress": "private",
                }
            ],
            "route": {
                "routeData": [
                    {
                        "routeId": 12,
                        "linkQualityIn": 2,
                        "linkQualityOut": 3,
                        "routeCost": 2,
                    }
                ]
            },
            "children": [
                {
                    "rloc16": "0x4806",
                    "averageRssi": -85,
                    "lastRssi": 127,
                    "linkMargin": 12,
                    "frameErrorRate": 0.1,
                }
            ],
            "childTable": [
                {"childId": 6, "linkQuality": 1},
                {"childId": 7, "linkQuality": 3},
            ],
            "macCounters": {"ifInErrors": 1, "ifOutErrors": 0, "ifInDiscards": 2},
            "mleCounters": {"partIdChangesCount": 3, "newParentCount": 1},
            "ipv6Addresses": ["private"],
        },
    )
    result = (await query(admin))["result"]
    assert result == {
        "status": "available",
        "borderRouterEntryIds": ["br"],
        "borderRouter": {
            "entryId": "br",
            "channel": 25,
            "role": "router",
            "rloc16": "0x4800",
            "routerCount": 3,
            "partitionId": 123,
            "leaderRouterId": 12,
        },
        "router": {
            "rloc16": "0x4800",
            "partitionId": 123,
            "routes": [
                {
                    "routerId": 12,
                    "linkQualityIn": 2,
                    "linkQualityOut": 3,
                    "routeCost": 2,
                }
            ],
            "neighbors": [{"rloc16": "0x3000", "linkAge": 332, "lastRssi": -70}],
            "children": [
                {
                    "rloc16": "0x4806",
                    "averageRssi": -85,
                    "linkMargin": 12,
                    "frameErrorRate": 0.1,
                    "linkQuality": 1,
                },
                {"rloc16": "0x4807", "linkQuality": 3},
            ],
            "counters": {
                "ifInErrors": 1,
                "ifOutErrors": 0,
                "ifInDiscards": 2,
                "partIdChangesCount": 3,
                "newParentCount": 1,
            },
        },
    }
    assert len(aioclient_mock.mock_calls) == 4
    method, _, body, headers = aioclient_mock.mock_calls[1]
    assert method == "POST"
    assert headers["Content-Type"] == "application/vnd.api+json"
    assert body["data"][0]["type"] == "getNetworkDiagnosticTask"
    assert body["data"][0]["attributes"]["destination"] == "0x4800"


async def test_remote_partial(hass, admin, aioclient_mock):
    entry(hass)
    entry(hass, "other")
    replies(aioclient_mock, {"rloc16": "0x0000", "childTable": []})
    result = (await query(admin, borderRouterEntryId="br", routerId=0))["result"]
    assert result["status"] == "partial"
    assert result["router"] == {"rloc16": "0x0000", "counters": {}, "children": []}
    assert (
        aioclient_mock.mock_calls[1][2]["data"][0]["attributes"]["destination"]
        == "0x0000"
    )


async def test_detached(hass, admin, aioclient_mock):
    entry(hass)
    aioclient_mock.get(f"{BASE}/node", json={**NODE, "state": "detached"})
    result = (await query(admin))["result"]
    assert result["status"] == "detached"
    assert result["borderRouter"] == {
        "role": "detached",
        "entryId": "br",
        "channel": 25,
    }
    assert len(aioclient_mock.mock_calls) == 1


async def test_reject_stale_result(hass, admin, aioclient_mock):
    entry(hass)
    replies(aioclient_mock, {"rloc16": "0x3000"})
    result = (await query(admin))["result"]
    assert result["status"] == "unavailable"
    assert "router" not in result


async def test_unsupported_keeps_border(hass, admin, aioclient_mock):
    entry(hass)
    aioclient_mock.get(f"{BASE}/node", json=NODE)
    aioclient_mock.post(f"{BASE}/api/actions", status=404)
    result = (await query(admin))["result"]
    assert result["status"] == "unsupported"
    assert result["borderRouter"]["channel"] == 25


async def test_busy_and_timeout_release_probe(hass, admin, aioclient_mock):
    entry(hass)
    aioclient_mock.get(f"{BASE}/node", json=NODE)
    started = asyncio.Event()
    release = asyncio.Event()

    async def stalled(*_args):
        started.set()
        await release.wait()
        raise TimeoutError

    with patch.object(thread_api, "_probe", side_effect=stalled):
        first = asyncio.create_task(thread_api._query(hass, {}))
        await asyncio.wait_for(started.wait(), 2)
        assert (await query(admin))["result"]["status"] == "busy"
        release.set()
        assert (await first)["status"] == "unavailable"
    aioclient_mock.post(f"{BASE}/api/actions", status=404)
    assert (await query(admin))["result"]["status"] == "unsupported"


async def test_untrusted_task_identifier(hass, admin, aioclient_mock):
    entry(hass)
    aioclient_mock.get(f"{BASE}/node", json=NODE)
    aioclient_mock.post(f"{BASE}/api/actions", json={"data": [{"id": "../../node"}]})
    assert (await query(admin))["result"]["status"] == "unavailable"
    assert len(aioclient_mock.mock_calls) == 2
