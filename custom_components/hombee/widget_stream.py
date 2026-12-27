"""One outbound HA connection, hibernatable on the receiving installation DO."""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from itertools import batched
from urllib.parse import quote

from aiohttp import ClientError, ClientWSTimeout, WSMsgType
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.util.json import json_loads_object

from .backend import DOORBELLS, gateway_session, websocket_url

_LEASE = 7 * 86400
_ENTITY = re.compile(r"[a-z_]+\.[a-z0-9_]+")


# Never return entity pictures, media URLs, location, user context or arbitrary
# integration data. Only the authenticated HA client sees this projection.
_FIELDS = frozenset(
    [
        "current_position",
        "brightness",
        "rgb_color",
        "temperature",
        "current_temperature",
        "percentage",
        "progress",
        "cleaning_progress",
        "end_time",
        "finishes_at",
        "remaining",
        "hvac_action",
        "state_of_charge",
        "battery_level",
        "humidity",
        "current_humidity",
        "volume_level",
        "unit_of_measurement",
        "device_class",
        "friendly_name",
        "stop_position",
        "options",
        "preset_mode",
        "fan_mode",
        "media_position",
        "media_duration",
        "supported_features",
    ]
)


def projected_attributes(state):
    return {name: value for name, value in state.attributes.items() if name in _FIELDS}


def _config(message):
    ids = message.get("entityIds")
    if (
        message.get("type") != "subscriptions"
        or not isinstance(ids, list)
        or len(ids) > 2048
        or not all(
            isinstance(key, str) and len(key) <= 255 and _ENTITY.fullmatch(key)
            for key in ids
        )
    ):
        raise ClientError("Invalid widget subscription configuration")
    return frozenset(ids)


class WidgetStream:
    """HA persists only the owner and entity selection, never push tokens."""

    def __init__(self, hass, publisher):
        self.hass = hass
        self.publisher = publisher
        self.store = Store(hass, 1, "hombee.widget_subscriptions")
        self.clients = {}
        self.lock = asyncio.Lock()
        self.connection_lock = asyncio.Lock()
        self.connected = asyncio.Event()
        self.socket = None
        self.task = None
        self.pending = {}
        self.selected = frozenset()
        self.unsubscribe = None
        self.dirty = set()
        self.next_send = {}
        self.wake = asyncio.Event()
        self.stopped = False

    async def start(self):
        self.clients = await self.store.async_load() or {}
        self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self.stop)
        self.publisher.on_pairing_changed = self.reconnect
        self.reconnect()

    @callback
    def stop(self, _event):
        self.stopped = True
        self._listen(frozenset())
        if self.task:
            self.task.cancel()

    def reconnect(self):
        self.connected.clear()
        if self.task:
            self.task.cancel()
            self.task = None
        if self.clients:
            self._ensure_connection()

    def _ensure_connection(self):
        if not self.stopped and (not self.task or self.task.done()):
            self.task = self.hass.async_create_background_task(
                self._run(), "Hombee widget subscriptions"
            )

    def entities(self, key):
        current = self.clients.get(key)
        if current and current["until"] > time.time():
            return current["entities"]
        return []

    async def register(self, key, owner, ids, targets):
        """Respond only after the backend commits the exact replacement."""
        if not self.publisher.data.get("pairing") or self.stopped:
            return False
        try:
            async with asyncio.timeout(7), self.lock:
                for previous in list(self.clients):
                    if not self.entities(previous):
                        del self.clients[previous]
                if ids and key not in self.clients and len(self.clients) >= 32:
                    return False
                if not self.clients and self.task:
                    self.reconnect()
                self._ensure_connection()
                try:
                    await self.connected.wait()
                    await self._replace(key, owner, ids, targets)
                finally:
                    if not self.clients and self.task:
                        self.task.cancel()
        except TimeoutError, ClientError, OSError:
            return False
        return True

    async def _replace(self, key, owner, ids, targets):
        socket = self.socket
        if socket is None:
            raise ClientError("Disconnected")
        result = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            await socket.send_json(
                {
                    "type": "subscribe",
                    "deviceId": key,
                    "entityIds": ids,
                    "targets": targets,
                }
            )
            if not await result:
                raise ClientError("Registration interrupted")
        finally:
            self.pending.pop(key, None)
            # Do not let a delayed acknowledgement satisfy a later request.
            if not result.done() or result.cancelled():
                await socket.close()
        if ids:
            self.clients[key] = {
                "user": owner,
                "entities": ids,
                "until": time.time() + _LEASE,
            }
        else:
            self.clients.pop(key, None)
        await self.store.async_save(self.clients)
        if not self.clients:
            self._listen(frozenset())
            await socket.close()

    def _listen(self, ids):
        if ids == self.selected:
            return
        if self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe = None
        for key in self.selected - ids:
            self.next_send.pop(key, None)
        self.selected = ids
        self.dirty.intersection_update(ids)
        if ids:
            self.unsubscribe = async_track_state_change_event(
                self.hass, list(ids), self._changed
            )

    @callback
    def _changed(self, event):
        key = event.data["entity_id"]
        if key not in self.selected or key in self.dirty:
            return
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if (
            old is not None
            and new is not None
            and old.state == new.state
            and projected_attributes(old) == projected_attributes(new)
        ):
            return
        self.dirty.add(key)
        self.wake.set()

    async def _send_changes(self, socket):
        # Keep one trailing invalidation per entity. A fast sensor cannot
        # delay a newly changed switch or wake the DO for every sample.
        while True:
            if not self.dirty:
                self.wake.clear()
                await self.wake.wait()
            await asyncio.sleep(0.35)
            while self.dirty:
                now = time.monotonic()
                ready = [key for key in self.dirty if self.next_send.get(key, 0) <= now]
                if not ready:
                    wait = min(self.next_send[key] for key in self.dirty) - now
                    self.wake.clear()
                    try:
                        async with asyncio.timeout(wait):
                            await self.wake.wait()
                    except TimeoutError:
                        continue
                    break
                for batch in batched(sorted(ready), 256, strict=False):
                    ids = self.dirty.intersection(batch)
                    if not ids:
                        continue
                    self.dirty.difference_update(ids)
                    try:
                        await socket.send_json(
                            {"type": "changed", "entityIds": sorted(ids)}
                        )
                    except ClientError, OSError, asyncio.CancelledError:
                        self.dirty.update(ids & self.selected)
                        raise
                    for key in ids & self.selected:
                        delay = 30 if key.startswith("sensor.") else 3
                        self.next_send[key] = now + delay

    async def _check_permissions(self):
        while True:
            async with self.lock:
                for key, client in list(self.clients.items()):
                    user = await self.hass.auth.async_get_user(client["user"])
                    if (
                        not user
                        or not user.is_active
                        or not self.entities(key)
                        or not all(
                            user.permissions.check_entity(entity, POLICY_READ)
                            for entity in client["entities"]
                        )
                    ):
                        async with asyncio.timeout(7):
                            await self._replace(key, client["user"], [], [])
            await asyncio.sleep(300)

    async def _receive(self, socket):
        async for message in socket:
            if message.type != WSMsgType.TEXT:
                raise ClientError("Invalid widget frame")
            data = json_loads_object(message.data)
            if data.get("type") == "registered":
                key = data.get("deviceId")
                if (
                    isinstance(key, str)
                    and (result := self.pending.get(key))
                    and not result.done()
                ):
                    result.set_result(True)
            else:
                self._listen(_config(data))
                self.connected.set()

    async def _serve(self, socket):
        self.socket = socket
        if self.dirty:
            self.wake.set()
        tasks = [
            asyncio.create_task(task)
            for task in (
                self._receive(socket),
                self._check_permissions(),
                self._send_changes(socket),
            )
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            self.connected.clear()
            self.socket = None
            for result in self.pending.values():
                if not result.done():
                    result.set_result(False)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self):
        # Rotation can start a new task while the old socket is closing.
        # Let cleanup release the shared pending acknowledgements first.
        async with self.connection_lock:
            await self._connect()

    async def _connect(self):
        delay = 1
        session = gateway_session(self.hass)
        try:
            while not self.stopped and (pair := self.publisher.data.get("pairing")):
                instance = quote(self.publisher.instance_id, safe="")
                url = websocket_url(
                    pair["gatewayUrl"], f"{DOORBELLS.path}/{instance}/widgets/ws"
                )
                opened = time.monotonic()
                try:
                    async with session.ws_connect(
                        url,
                        headers={"Authorization": f"Bearer {pair['token']}"},
                        timeout=ClientWSTimeout(ws_close=1),
                        heartbeat=45,
                        max_msg_size=600_000,
                    ) as socket:
                        await self._serve(socket)
                except ClientError, OSError, TimeoutError, ValueError, RecursionError:
                    pass
                if not self.clients:
                    break
                if time.monotonic() - opened > 60:
                    delay = 1
                await asyncio.sleep(delay + secrets.randbelow(1000) / 1000)
                delay = min(delay * 2, 120)
        finally:
            session.detach()
            if not self.clients:
                self._listen(frozenset())
