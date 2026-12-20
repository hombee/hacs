"""Air Intelligence telemetry, independent of Energy subscriptions and control."""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import sqlite3
import time
import zlib
from contextlib import suppress
from uuid import uuid4

import voluptuous as vol
from aiohttp import ClientError
from homeassistant.components import websocket_api
from homeassistant.helpers import instance_id
from homeassistant.helpers.storage import Store

from ..autopilot import linked
from ..backend import ENERGY
from ..const import DOMAIN
from ..energy.delivery import EnergyDelivery
from .history import History
from .meters import air_device

_ORIGIN = "https://hombee.app"
_KEY = "air_publisher"
_HEX = vol.All(str, vol.Match(r"^[a-f0-9]{64}\Z"))
_CODE = re.compile(r"[a-zA-Z0-9_:-]{1,256}")
_STORAGE_ERRORS = (OSError, sqlite3.Error, zlib.error, ValueError, TypeError)


def _values(data):
    """Project numeric model inputs and internal codes, never free-form strings."""
    result = {}
    for key, value in (data or {}).items():
        if (isinstance(value, (float, int)) and math.isfinite(value)) or (
            key in ("status", "reason", "mode", "source", "ventilation")
            and isinstance(value, str)
            and _CODE.fullmatch(value)
        ):
            result[key] = value
        elif key in ("autopilot", "diagnostics", "writes") and isinstance(value, dict):
            result[key] = _values(value)
        elif key == "forecast" and isinstance(value, (tuple, list)):
            result[key] = [_values(point) for point in value if isinstance(point, dict)]
    return result


def reading_delta(previous, current):
    """Emit transitions explicitly because the numeric wire format omits nulls."""
    changes = {k: v for k, v in current.items() if previous.get(k) != v}
    for key in previous.keys() | current.keys():
        if key.startswith("panel_") and (previous.get(key) is None) != (
            current.get(key) is None
        ):
            changes[f"{key}.valid"] = current.get(key) is not None
    return changes


def _record(event, device_id):
    """Capture the original observation and assign an immutable retry identity."""
    channels = event.get("meters", {}).get("channels", [])
    readings = event.get("readings") or {}
    invalid = {
        f"{key}.valid": False
        for key, value in readings.items()
        if key.startswith("panel_") and value is None
    }
    return {
        "readings": {**_values(readings), **invalid},
        "id": str(uuid4()),
        "deviceId": device_id,
        "observedAtMs": round(event["ts"] * 1000),
        "kind": event["kind"] if _CODE.fullmatch(event["kind"]) else "cycle",
        **{
            key: _values(event.get(key))
            for key in ("sample", "decision", "outcome", "autopilot")
        },
        "meters": [
            {
                "role": channel["role"],
                **{k: channel[k] for k in ("powerW", "energyKwh") if k in channel},
            }
            for channel in channels
        ],
    }


class _Publisher:
    """One installation grant, provisioned separately from per-device consent."""

    def __init__(self, hass):
        self.store = Store(
            hass, 1, "hombee.air.publisher", private=True, atomic_writes=True
        )
        self.lock = asyncio.Lock()
        self.devices = set()
        self.instance = None
        self.grant = {}
        self.revoked = False

    @property
    def enabled(self):
        return any(device.enabled for device in self.devices)

    @property
    def configured(self):
        return bool(self.grant) and not self.revoked

    @property
    def owner(self):
        return self.instance + ":" + self.grant.get("publisherId", "")

    @property
    def initial(self):
        # Unpaired observations may only be claimed by the very first account.
        if self.grant["publisherId"] == self.grant["firstPublisherId"]:
            return self.instance + ":"
        return self.owner

    def can_pair(self, user):
        """Only the HA owner or the enabling admin may authorize background pairing."""
        return self.enabled and (
            user.is_owner
            or all(
                device.pairing_user == user.id
                for device in self.devices
                if device.enabled
            )
        )

    async def configure(self, msg, user=None):
        async with self.lock:
            if msg.get("automatic") and (
                not user
                or not self.can_pair(user)
                or (self.grant and msg["publisherId"] != self.grant["publisherId"])
            ):
                return False
            # Concurrent discoveries may have observed the same unpaired status.
            if not self.enabled or (
                self.configured and msg["publisherId"] != self.grant["publisherId"]
            ):
                return False
            grant = {
                "instanceId": self.instance,
                "publisherId": msg["publisherId"],
                "firstPublisherId": self.grant.get(
                    "firstPublisherId", msg["publisherId"]
                ),
                "token": msg["token"],
            }
            await self.store.async_save(grant)
            self.grant = grant
            self.revoked = False
            for device in tuple(self.devices):
                await device.restart()
            return True


async def async_setup(hass):
    """Register authenticated discovery before Air config entries are loaded."""
    publisher = _Publisher(hass)
    publisher.instance = await instance_id.async_get(hass)
    grant = await publisher.store.async_load()
    if grant and grant.get("instanceId") == publisher.instance:
        with suppress(vol.Invalid):
            publisher.grant = vol.Schema(
                {
                    vol.Required("instanceId"): str,
                    vol.Required("publisherId"): _HEX,
                    vol.Required("firstPublisherId"): _HEX,
                    vol.Required("token"): _HEX,
                }
            )(grant)
    hass.data.setdefault(DOMAIN, {})[_KEY] = publisher
    for command in (_status, _configure):
        websocket_api.async_register_command(hass, command)


@websocket_api.websocket_command({vol.Required("type"): "hombee/air/status"})
@websocket_api.require_admin
@websocket_api.async_response
async def _status(hass, connection, msg):
    publisher = hass.data[DOMAIN][_KEY]
    connection.send_result(
        msg["id"],
        {
            "protocol": 1,
            **linked.discovery(hass),
            "instanceId": publisher.instance,
            "configured": publisher.configured,
            "enabled": publisher.enabled,
            **(
                {"canAutoPair": publisher.can_pair(connection.user)}
                if publisher.enabled
                else {}
            ),
            **(
                {
                    "publisherId": publisher.grant["publisherId"],
                    "tokenHash": hashlib.sha256(
                        publisher.grant["token"].encode()
                    ).hexdigest(),
                }
                if publisher.grant
                else {}
            ),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/air/configure",
        vol.Required("instanceId"): str,
        vol.Required("gatewayUrl"): vol.In([_ORIGIN]),
        vol.Required("token"): _HEX,
        vol.Required("publisherId"): _HEX,
        vol.Optional("automatic"): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _configure(hass, connection, msg):
    publisher = hass.data[DOMAIN][_KEY]
    if msg["instanceId"] != publisher.instance:
        connection.send_error(
            msg["id"], "wrong_instance", "Home Assistant identity changed."
        )
        return
    if not await publisher.configure(msg, connection.user):
        connection.send_error(
            msg["id"],
            "pairing_unavailable",
            "Air Intelligence is off or paired with another publisher.",
        )
        return
    connection.send_result(msg["id"], {"configured": True})


async def async_remove_telemetry(hass, entry):
    """Forget local history when removing an Air device."""
    await hass.async_add_executor_job(History(hass, entry).remove)


class Telemetry:
    """One local journal and at most one WebSocket request per enabled Air device."""

    def __init__(self, hass, entry, slug):
        self.hass = hass
        self.slug = slug
        self.entry_id = entry.entry_id
        self.history = History(hass, entry)
        self.publisher = hass.data[DOMAIN][_KEY]
        self.enabled = False
        self.pairing_user = None
        self.device_id = None
        self.pending = 0
        self.diagnostic = None
        self.attempts = 0
        self._task = None
        self._timer = None
        self._collecting_batch = False
        self._lock = asyncio.Lock()

    async def async_load(self):
        """Loading alone never enables reporting or replays queued data."""
        self.publisher.devices.add(self)
        device = air_device(self.hass, self.entry_id, self.slug)
        self.device_id = device.id if device else None
        try:
            self.pending = await self.hass.async_add_executor_job(self.history.count)
        except _STORAGE_ERRORS:
            self.diagnostic = "storage_error"

    async def async_enable(self):
        if self.diagnostic == "purge_error":
            await self.async_disable()
            if self.diagnostic:
                return
        self.enabled = True
        self._schedule()

    async def async_disable(self):
        """An explicit opt-out stops transmission and purges unsent records."""
        self.enabled = False
        async with self._lock:
            await self._stop()
            try:
                await self.hass.async_add_executor_job(self.history.remove)
            except OSError:
                # A storage fault must never prevent equipment handback.
                self.diagnostic = "purge_error"
                return
            self.pending = 0
            self.diagnostic = None

    async def async_close(self):
        """Unload without discarding history needed on restart."""
        self.enabled = False
        self.publisher.devices.discard(self)
        async with self._lock:
            await self._stop()

    async def restart(self):
        """Cancel work authorized by a previous credential."""
        async with self._lock:
            await self._stop()
            # Acknowledging a previous request may have finished in the executor
            # even if the coroutine awaiting it was cancelled by this rotation.
            try:
                self.pending = await self.hass.async_add_executor_job(
                    self.history.count
                )
            except _STORAGE_ERRORS:
                self.diagnostic = "storage_error"
            self._schedule()

    async def _stop(self):
        self.attempts = 0
        if self._timer:
            self._timer.cancel()
            self._timer = None
            self._collecting_batch = False
        if self._task:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    def status(self):
        """Safe to expose in HA state attributes."""
        return {
            "enabled": self.enabled,
            "configured": self.publisher.configured,
            "pending": self.pending,
            "diagnostic": self.diagnostic,
        }

    async def async_record(self, event):
        """Commit before dispatch. Network availability never gates local control."""
        async with self._lock:
            if not self.enabled:
                return
            if not self.device_id:
                self.diagnostic = "missing_device"
                return
            try:
                await self.hass.async_add_executor_job(
                    self.history.append,
                    self.publisher.owner,
                    _record(event, self.device_id),
                )
            except _STORAGE_ERRORS:
                self.diagnostic = "storage_error"
                return
            self.pending += 1
            self._schedule(sample=event["kind"] == "sample")

    def _schedule(self, *, sample=False):
        if not sample and self._collecting_batch:
            # Decision events can flush samples early, never bypass backoff.
            self._timer.cancel()
            self._timer = None
            self._collecting_batch = False
        if (
            self.enabled
            and self.pending
            and self.publisher.configured
            and not self._task
            and not self._timer
        ):
            if sample:
                self._collecting_batch = True
                self._timer = self.hass.loop.call_later(60, self._retry)
                return
            # Store the task before _drain can clear it on an empty account queue.
            self._task = self.hass.async_create_task(
                self._drain(), "Hombee Air history", eager_start=False
            )

    def _retry(self):
        self._timer = None
        self._collecting_batch = False
        self._schedule()

    async def _drain(self):
        publisher = self.publisher
        grant = publisher.grant
        delay = 0
        try:
            while self.enabled and not publisher.revoked and grant is publisher.grant:
                pending = self.pending
                if not pending:
                    return
                batch = await self.hass.async_add_executor_job(
                    self.history.batch, publisher.owner, publisher.initial
                )
                if not batch:
                    if self.pending > pending:
                        continue
                    self.diagnostic = "account_changed" if self.pending else None
                    return
                if (
                    grant is not publisher.grant
                    or not self.enabled
                    or publisher.revoked
                ):
                    return
                delay = await self._send(grant, batch)
                if grant is not publisher.grant:
                    return
                if delay is not None:
                    break
                await self.hass.async_add_executor_job(
                    self.history.acknowledge, [seq for seq, _ in batch]
                )
                self.pending -= len(batch)
                self.attempts = 0
                self.diagnostic = None
        except ClientError, TimeoutError:
            self.diagnostic = "connection_error"
        except _STORAGE_ERRORS:
            self.diagnostic = "storage_error"
        finally:
            self._task = None

        if self.enabled and not publisher.revoked and grant is publisher.grant:
            self.attempts = min(10, self.attempts + 1)
            delay = max(delay or 0, min(600, 5 * 2**self.attempts))
            self._timer = self.hass.loop.call_later(delay, self._retry)

    async def _send(self, grant, batch):
        """Only an explicit acknowledgement of the entire batch allows deletion."""
        publisher = self.publisher
        response = await ENERGY.request(
            self.hass,
            _ORIGIN,
            publisher.instance,
            grant["token"],
            action="air-history",
            payload={
                "protocol": 1,
                "publisherId": grant["publisherId"],
                "records": [record for _, record in batch],
            },
            deadline_seconds=12,
        )
        if response.status == 200:
            result = response.body
            if (
                isinstance(result, dict)
                and type(result.get("accepted")) is int
                and result["accepted"] == len(batch)
            ):
                return None
            self.diagnostic = "invalid_ack"
            return 0
        if response.status in (401, 403) and grant is publisher.grant:
            publisher.revoked = True
        self.diagnostic = f"gateway_{response.status}"
        return EnergyDelivery.retry_after(response.retry_after, time.time())
