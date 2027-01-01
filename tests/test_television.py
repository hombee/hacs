"""Installation-level Music Assistant links over the actual HA socket."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hombee import television

_CAST = "11111111-2222-4333-8444-555555555555"
_DLNA = "uuid:22222222-3333-4444-8555-666666666666"


@pytest.fixture
async def television_client(hass, hass_ws_client):
    assert await async_setup_component(hass, "websocket_api", {})
    television.register(hass)
    yield await hass_ws_client(hass)
    for entry in hass.config_entries.async_entries():
        if entry.domain in {"music_assistant", "cast", "dlna_dmr"}:
            entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def _read(client, request_id=1):
    await client.send_json({"id": request_id, "type": "hombee/television/players"})
    response = await client.receive_json()
    assert response["success"]
    return response["result"]["links"]


def _entity(hass, platform, key, name):
    entry = MockConfigEntry(domain=platform, state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "media_player", platform, key, suggested_object_id=name, config_entry=entry
    )
    return entry


async def test_without_music_assistant(hass, television_client):
    _entity(hass, "cast", _CAST, "cast")
    _entity(hass, "dlna_dmr", _DLNA, "dlna")
    assert await _read(television_client) == []


class _Players(list):
    def get(self, key):
        return next((p for p in self if p.player_id == key), None)


@pytest.mark.parametrize("legacy", [False, True])
async def test_exact_protocol_membership(hass, television_client, legacy):
    _entity(hass, "cast", _CAST, "cast")
    _entity(hass, "dlna_dmr", _DLNA, "dlna")
    key = "opaque-player-id"
    entry = _entity(hass, "music_assistant", key, "music")
    player = SimpleNamespace(
        player_id=key, type="player", enabled=True, expose_to_ha=True
    )
    protocols = [
        ("chromecast", _CAST),
        ("dlna", _DLNA),
        ("chromecast", _DLNA),
        ("dlna", "uuid:other"),
    ]
    if legacy:
        player.output_protocols = [
            SimpleNamespace(protocol_domain=d, output_protocol_id=k, is_native=False)
            for d, k in protocols
        ]
    else:
        player.protocols = [
            SimpleNamespace(domain=d, protocol_id=k, role="audio") for d, k in protocols
        ]
    mass = SimpleNamespace(players=_Players([player]), subscribe=Mock())
    entry.runtime_data = SimpleNamespace(mass=mass)
    assert await _read(television_client) == [
        {"player": "media_player.music", "target": "media_player.cast"},
        {"player": "media_player.music", "target": "media_player.dlna"},
    ]
    changes = []
    hass.bus.async_listen("hombee_television_players_changed", changes.append)
    notify = mass.subscribe.call_args.args[0]
    notify(SimpleNamespace(object_id=key))
    await hass.async_block_till_done()
    assert changes == []
    player.type = "group"
    notify(SimpleNamespace(object_id=key))
    await hass.async_block_till_done()
    assert len(changes) == 1
    assert await _read(television_client, 2) == []
    mass.subscribe.assert_called_once()
    player.type = "player"
    er.async_get(hass).async_update_entity(
        "media_player.cast", hidden_by=er.RegistryEntryHider.USER
    )
    assert await _read(television_client, 3) == [
        {"player": "media_player.music", "target": "media_player.dlna"}
    ]


async def test_display_and_mismatched_player_id_are_not_links(hass, television_client):
    _entity(hass, "cast", _CAST, "cast")
    entry = _entity(hass, "music_assistant", "dashboard:chromecast_" + _CAST, "screen")
    players = _Players(
        SimpleNamespace(
            player_id=key,
            type=kind,
            enabled=True,
            expose_to_ha=True,
            protocols=[
                SimpleNamespace(domain="chromecast", protocol_id=_CAST, role="audio")
            ],
        )
        for key, kind in [
            ("dashboard:chromecast_" + _CAST, "display"),
            ("other-player", "player"),
        ]
    )
    entry.runtime_data = SimpleNamespace(
        mass=SimpleNamespace(players=players, subscribe=Mock())
    )
    assert await _read(television_client) == []


async def test_user_must_be_allowed_to_read_both_players(
    hass,
    television_client,
    hass_ws_client,
    hass_read_only_user,
    hass_read_only_access_token,
):
    _entity(hass, "cast", _CAST, "cast")
    entry = _entity(hass, "music_assistant", "opaque", "music")
    player = SimpleNamespace(
        player_id="opaque",
        type="player",
        enabled=True,
        expose_to_ha=True,
        protocols=[
            SimpleNamespace(domain="chromecast", protocol_id=_CAST, role="audio")
        ],
    )
    entry.runtime_data = SimpleNamespace(
        mass=SimpleNamespace(players=_Players([player]), subscribe=Mock())
    )
    reader = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    assert await _read(reader) == [
        {"player": "media_player.music", "target": "media_player.cast"}
    ]
    permissions = type(hass_read_only_user.permissions)
    check = permissions.check_entity

    def restricted(self, entity_id, key):
        return entity_id != _denied and check(self, entity_id, key)

    with patch.object(permissions, "check_entity", restricted):
        for index, _denied in enumerate(("media_player.music", "media_player.cast"), 2):
            assert await _read(reader, index) == []
