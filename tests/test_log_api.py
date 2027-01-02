"""Authenticated, read-only log queries against HA's WebSocket API."""

from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohasupervisor import SupervisorError
from aiohasupervisor.models import LogFormat, Plugin
from homeassistant.const import KEY_DATA_LOGGING

from custom_components.hombee.log_api import register_logs
from custom_components.hombee.log_records import MAX_LINES, redact

IDS = count(1)
BOOT = "a" * 32
APP = "app:core_matter_server"
WINDOW = {
    "sources": ["core"],
    "startTime": "2027-01-02T05:00:00+01:00",
    "endTime": "2027-01-02T05:30:00+01:00",
}
STAMP = "2027-01-02 04:10:01.123+00:00 "
ENTRY = (
    STAMP
    + "2027-01-02 05:10:01.120 WARNING (MainThread) [homeassistant.matter] Node 2 lost"
)


async def stream(*lines):
    for line in lines:
        yield line


@pytest.fixture
def supervisor(hass):
    hass.config.components.add("hassio")
    client = MagicMock()
    client.addons.list = AsyncMock(
        return_value=[
            SimpleNamespace(slug="core_matter_server", name="Matter Server"),
            SimpleNamespace(slug="../other", name="Other"),
        ]
    )
    client.host.log_boots = AsyncMock(return_value={-1: BOOT})
    client.homeassistant.logs = AsyncMock()
    client.addons.addon_logs = AsyncMock()
    with patch(
        "custom_components.hombee.log_supervisor.get_supervisor_client",
        return_value=client,
    ):
        yield client


@pytest.fixture
async def admin(hass, hass_ws_client):
    register_logs(hass)
    return await hass_ws_client(hass)


async def request(client, kind, **args):
    await client.send_json({"id": next(IDS), "type": f"hombee/logs/{kind}", **args})
    return await client.receive_json()


@pytest.mark.parametrize("kind", ["sources", "boots", "read"])
async def test_requires_admin(
    hass, hass_ws_client, hass_read_only_access_token, supervisor, kind
):
    register_logs(hass)
    client = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    reply = await request(client, kind, **(WINDOW if kind == "read" else {}))
    assert reply["error"]["code"] == "unauthorized"
    supervisor.addons.list.assert_not_called()
    supervisor.host.log_boots.assert_not_called()


async def test_discovery(admin, supervisor):
    result = (await request(admin, "sources"))["result"]
    assert result["supportsBoots"]
    sources = {s["id"]: s["name"] for s in result["sources"]}
    assert sources[APP] == "Matter Server"
    assert {"core", "host", "supervisor", "dns"} <= sources.keys()
    assert "app:../other" not in sources
    assert (await request(admin, "boots"))["result"] == {
        "boots": [{"id": BOOT, "offset": -1}]
    }
    supervisor.homeassistant.logs.assert_not_called()


async def test_order_and_cursor(admin, supervisor):
    supervisor.homeassistant.logs.side_effect = lambda *a, **kw: stream(
        ENTRY, "2027-01-02 04:30:00.000+00:00 excluded"
    )
    supervisor.addons.addon_logs.side_effect = lambda *a, **kw: stream(
        "2027-01-02 04:00:00.000+00:00 start", STAMP + "another"
    )
    args = {**WINDOW, "sources": ["core", APP], "bootId": BOOT, "limit": 2}
    first = (await request(admin, "read", **args))["result"]
    assert [r["source"] for r in first["records"]] == [APP, "core"]
    assert first["records"][1]["logger"] == "homeassistant.matter"
    cursor = first["nextCursor"]
    second = (await request(admin, "read", **args, cursor=cursor))["result"]
    assert [r["message"] for r in second["records"]] == ["another"]
    assert second["nextCursor"] is None
    changed = await request(admin, "read", **args, cursor=cursor, query="lost")
    assert changed["error"]["code"] == "invalid_format"
    slug, options = supervisor.addons.addon_logs.call_args.args
    assert slug == "core_matter_server"
    assert options.format == LogFormat.TIMESTAMP
    assert options.no_colors and options.range.endswith(f":{MAX_LINES+1}")
    assert supervisor.addons.addon_logs.call_args.kwargs == {"boot": BOOT}


@pytest.mark.parametrize(
    "extra",
    [
        {"sources": ["app:other"]},
        {"sources": ["app:../other"]},
        {"sources": ["core", "core"]},
        {"sources": []},
        {"bootId": "b" * 32},
        {"endTime": WINDOW["startTime"]},
        {"startTime": "2027-01-02T04:00:00"},
        {"endTime": "2027-01-05T05:00:00Z"},
        {"limit": 101},
        {"path": "arbitrary"},
    ],
)
async def test_rejects_bad_requests(admin, supervisor, extra):
    assert not (await request(admin, "read", **{**WINDOW, **extra}))["success"]
    supervisor.homeassistant.logs.assert_not_called()
    supervisor.addons.addon_logs.assert_not_called()


async def test_partial_sources_filters_and_redaction(admin, supervisor):
    supervisor.homeassistant.logs.return_value = stream(
        "invalid", ENTRY, ENTRY + " secret=hidden", ENTRY.replace("WARNING", "DEBUG")
    )
    supervisor.plugins.logs = AsyncMock(side_effect=SupervisorError("sensitive"))
    args = {
        **WINDOW,
        "sources": ["core", "dns"],
        "logger": "Matter",
        "query": "LOST",
        "levels": ["WARNING"],
    }
    result = (await request(admin, "read", **args))["result"]
    assert result["incompleteSources"] == ["core"]
    assert result["unavailableSources"] == ["dns"]
    assert len(result["records"]) == 1
    assert "sensitive" not in str(result)
    assert supervisor.plugins.logs.call_args.args[0] == Plugin.DNS
    supervisor.homeassistant.logs.return_value = stream(STAMP + "password=hidden")
    assert not (await request(admin, "read", **WINDOW, query="hidden"))["result"][
        "records"
    ]


@pytest.mark.parametrize(
    "value",
    [
        "Authorization: Bearer abc",
        "Cookie: xyz",
        "https://user:pass@example.org",
        "eyJ" + "x" * 40,
        "MT:EXAMPLE",
        "1234-567-8901",
        "123456789012345678901",
        "X" * 2200 + " password=p",
    ],
)
def test_redaction(value):
    assert redact(value) == "[redacted]"


async def test_limit_closes_stream(admin, supervisor):
    lines = stream(*([ENTRY] * (MAX_LINES + 2)))
    supervisor.homeassistant.logs.return_value = lines
    result = (await request(admin, "read", **WINDOW))["result"]
    assert result["incompleteSources"] == ["core"]
    assert len(result["records"]) == 50
    assert await anext(lines, None) is None


async def test_file_only(admin, hass, tmp_path):
    hass.data.pop(KEY_DATA_LOGGING, None)
    assert (await request(admin, "sources"))["error"]["code"] == "unknown_command"
    path = tmp_path / "local.log"
    path.write_text(ENTRY + "\n" + STAMP + "password=private\n")
    hass.data[KEY_DATA_LOGGING] = str(path)
    sources = (await request(admin, "sources"))["result"]
    assert sources == {
        "sources": [{"id": "core", "name": "Home Assistant"}],
        "supportsBoots": False,
    }
    assert (await request(admin, "boots"))["error"]["code"] == "unknown_command"
    records = (await request(admin, "read", **WINDOW))["result"]["records"]
    assert records[1]["message"] == "[redacted]"


async def test_tracebacks_and_multiline_credentials(admin, supervisor):
    supervisor.homeassistant.logs.return_value = stream(
        ENTRY,
        "  Traceback",
        "TimeoutError: node offline",
        STAMP + "configuration",
        "  api_key: hidden",
        STAMP + "-----BEGIN PRIVATE KEY-----",
        STAMP + "hidden",
        STAMP + "-----END PRIVATE KEY-----",
    )
    data = (await request(admin, "read", **WINDOW))["result"]
    assert "TimeoutError: node offline" in data["records"][0]["message"]
    assert "hidden" not in str(data)
    assert not data["incompleteSources"]


async def test_byte_budget_still_allows_paging(admin, supervisor):
    supervisor.homeassistant.logs.return_value = stream(*[STAMP + "ź" * 2048] * 100)
    data = (await request(admin, "read", **WINDOW, limit=100))["result"]
    assert 0 < len(data["records"]) < 100
    assert data["nextCursor"]


async def test_supervisor_failure_hides_details(admin, supervisor):
    supervisor.addons.list.side_effect = SupervisorError("hidden")
    response = await request(admin, "sources")
    assert response["error"]["code"] == "logs_unavailable"
    assert "hidden" not in str(response)


async def test_older_supervisor_client_is_unsupported(hass, admin):
    hass.config.components.add("hassio")
    with patch(
        "custom_components.hombee.log_api.import_module",
        side_effect=ImportError("LogsOptions"),
    ):
        result = await request(admin, "sources")
    assert result["error"]["code"] == "unknown_command"
