"""Resolve Music Assistant transports using the connected HA client's player state."""

from __future__ import annotations

from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntryState
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect

_DOMAIN = "music_assistant"
_PLATFORMS = {"chromecast": "cast", "dlna": "dlna_dmr"}
_CHANGED = "hombee_television_players_changed"


def _transports(player):
    """Use explicit membership only. A dashboard or group is not a player."""
    if player.type != "player" or not player.enabled or not player.expose_to_ha:
        return frozenset()
    protocols = getattr(player, "protocols", None)
    if protocols:
        pairs = (
            (p.domain, p.protocol_id)
            for p in protocols
            if p.role in ("audio", "native")
        )
    else:
        # Older servers publish output_protocols without the protocols field.
        pairs = (
            (p.protocol_domain, p.output_protocol_id)
            for p in getattr(player, "output_protocols", ())
            if not p.is_native and not getattr(p, "derived_from", None)
        )
    return frozenset(
        (_PLATFORMS[domain], key)
        for domain, key in pairs
        if domain in _PLATFORMS and key and key != "native"
    )


def _watch(hass, entry, mass):
    """Invalidate the registry projection only for changes in protocol membership."""
    watching = hass.data.setdefault(_CHANGED, set())
    if entry.entry_id in watching:
        return
    previous = {p.player_id: _transports(p) for p in mass.players}

    @callback
    def changed(event):
        key = event.object_id
        if not key:
            return
        player = mass.players.get(key)
        current = _transports(player) if player else frozenset()
        old = previous.pop(key, frozenset())
        if current:
            previous[key] = current
        if old != current:
            hass.bus.async_fire(_CHANGED)

    unsubscribe = mass.subscribe(
        changed, ("player_added", "player_removed", "player_updated")
    )
    watching.add(entry.entry_id)

    @callback
    def remove():
        unsubscribe()
        watching.discard(entry.entry_id)
        hass.bus.async_fire(_CHANGED)

    entry.async_on_unload(remove)


def _visible(registry, user, platform, unique_id):
    entity_id = registry.async_get_entity_id("media_player", platform, unique_id)
    if not entity_id or not user.permissions.check_entity(entity_id, POLICY_READ):
        return None
    entity = registry.async_get(entity_id)
    if entity and not entity.disabled_by and not entity.hidden_by:
        return entity
    return None


@websocket_api.websocket_command({"type": "hombee/television/players"})
@callback
def _players(hass, connection, msg):
    """Expose HA entity pairs only, never raw hardware IDs or server credentials."""
    registry = er.async_get(hass)
    links = set()
    for entry in hass.config_entries.async_entries(_DOMAIN):
        if entry.state != ConfigEntryState.LOADED:
            continue
        mass = getattr(getattr(entry, "runtime_data", None), "mass", None)
        if mass is None:
            continue
        _watch(hass, entry, mass)
        for player in mass.players:
            source = _visible(registry, connection.user, _DOMAIN, player.player_id)
            if not source or source.config_entry_id != entry.entry_id:
                continue
            for platform, key in _transports(player):
                target = _visible(registry, connection.user, platform, key)
                if target:
                    links.add((source.entity_id, target.entity_id))
    connection.send_result(
        msg["id"],
        {"links": [{"player": p, "target": t} for p, t in sorted(links)]},
    )


@callback
def register(hass):
    """Register even if Music Assistant is absent or starts later."""
    websocket_api.async_register_command(hass, _players)

    @callback
    def loaded(_change, entry):
        # A reload can reuse every HA entity and produce no registry update.
        if entry.domain == _DOMAIN and entry.state == ConfigEntryState.LOADED:
            hass.bus.async_fire(_CHANGED)

    async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, loaded)
