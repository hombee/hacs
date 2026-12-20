"""One advisory, memory-only energy exchange for the whole HA installation."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import time

import voluptuous as vol
from aiohttp import ClientError
from homeassistant.components import websocket_api
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
from homeassistant.helpers import instance_id
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval

from ..backend import ENERGY
from .weather import WeatherCache

_KEY = "hombee_linked_autopilot"
SIGNAL = "hombee_linked_autopilot_changed"
_INTERVAL = timedelta(seconds=20)
_SLOT_MS = 900_000
_TOLERANCE = {
    "buyPrice": 0.005,
    "sellPrice": 0.005,
    "marginalPrice": 0.005,
    "socPercent": 1,
    "outdoorTemperatureC": 0.3,
    "outdoorHumidity": 2,
    "solarEstimateWm2": 25,
    "windSpeedMps": 0.5,
}


@dataclass(frozen=True, slots=True)
class Forecast:
    """An advisory forecast, independent of Household actuator leases."""

    site: int
    plan: int
    expires: float
    rows: tuple[dict, ...]

    def advice(self):
        return {
            "site_id": self.site,
            "plan_id": self.plan,
            "forecast_expires_at": self.expires,
        }


def _positive(value):
    if type(value) is not int or value <= 0:
        raise ValueError("Invalid identifier")
    return value


def _row(slot, expected):
    if type(slot) is not dict or slot["startMs"] != expected:
        raise ValueError("Invalid slot")
    row = {
        "start": datetime.fromtimestamp(expected / 1000, UTC)
        .isoformat()
        .replace("+00:00", "Z")
    }
    for key in (
        "buyPrice",
        "sellPrice",
        "baseLoadKw",
        "pvKw",
        "solarChargeKw",
        "gridChargeKw",
        "dischargeKw",
        "socPercent",
    ):
        value = slot[key]
        lower = -100 if key in ("buyPrice", "sellPrice") else 0
        upper = 100 if lower < 0 or key == "socPercent" else 1_000_000
        if type(value) not in (int, float) or not lower <= value <= upper:
            raise ValueError("Invalid energy forecast")
        row[key] = value
    for key in ("marginalPrice", "storageKw", "headroomKw", "surplusKw", "curtailedKw"):
        if key in slot:
            value = slot[key]
            low, high = (-100, 100) if key == "marginalPrice" else (0, 1e6)
            if type(value) not in (int, float) or not low <= value <= high:
                raise ValueError("Invalid dispatch advice")
            row[key] = value
    return row


def decode(body, now):
    if not isinstance(body, dict) or type(body.get("protocol")) is not int:
        return None
    if body["protocol"] != 1 or body.get("plan") is None:
        return None
    plan = body["plan"]
    expiry = _positive(plan["expiresAtMs"]) / 1000
    slots = plan["slots"]
    if not now < expiry <= now + 75 or not isinstance(slots, list):
        return None
    if not 1 <= len(slots) <= 96:
        return None
    start = int(now * 1000) // _SLOT_MS * _SLOT_MS
    return Forecast(
        _positive(body["siteId"]),
        _positive(plan["planId"]),
        expiry,
        tuple(_row(slot, start + i * _SLOT_MS) for i, slot in enumerate(slots)),
    )


def current(hass):
    """Return only unexpired advice, even if a refresh is in flight."""
    runtime = getattr(hass, "data", {}).get(_KEY)
    plan = runtime.plan if runtime else None
    return plan if plan and time() < plan.expires else None


def changed(previous, plan):
    """Compare with the last solve so small changes can accumulate across renewals."""
    if not previous or not plan:
        return previous is not plan
    if previous.site != plan.site or len(previous.rows) != len(plan.rows):
        return True
    for old, new in zip(previous.rows, plan.rows, strict=True):
        if old.keys() != new.keys() or old["start"] != new["start"]:
            return True
        for key in new.keys() - {"start"}:
            limit = _TOLERANCE.get(key, 0.1)
            if abs(old[key] - new[key]) >= limit:
                return True
    return False


def publish(hass, device, plan, slots):
    """Only queue advice for an authenticated live site. Never wait for the WS here."""
    runtime = getattr(hass, "data", {}).get(_KEY)
    if runtime:
        runtime.offers.pop(device, None)
        if slots and plan and not changed(plan, current(hass)):
            runtime.offers[device] = (time(), slots)


def allocate(hass, device, slots):
    """Split shared kW once, reserving each unit's comfort floor first."""
    runtime = getattr(hass, "data", {}).get(_KEY)
    if not runtime:
        return slots
    now = time()
    offers = {
        key: {point["startMs"]: point for point in rows}
        for key, (at, rows) in runtime.offers.items()
        if 0 <= now - at < 360
    }
    if len(offers) < 2 or device not in offers:
        return slots
    for slot in slots:
        at = slot["start"] * 1000
        points = {k: rows[at] for k, rows in offers.items() if at in rows}
        if device not in points or len(points) < 2:
            continue
        own = points[device]
        floor = sum(point["minKw"] for point in points.values())
        weights = {
            k: (r["maxKw"] - r["minKw"]) * max(1, r["cop"]) / r["comfortBandC"]
            for k, r in points.items()
        }
        total = sum(weights.values())
        share = weights[device] / total if total else 1 / len(points)
        for key in ("solar_kw", "storage_kw", "curtailed_kw", "headroom_kw"):
            if key in slot:
                budget = slot[key]
                slot[key] = (
                    own["minKw"] * min(1, budget / floor) if floor else 0
                ) + max(0, budget - floor) * share
    return slots


def local_weather(hass, now):
    runtime = getattr(hass, "data", {}).get(_KEY)
    return runtime.weather.local(now) if runtime and not runtime.closed else []


def household_rows(hass, rows):
    """Keep measured uncontrolled load and local weather for the household solver."""
    plan = current(hass)
    if not plan:
        return rows
    by_start = {row["start"]: row for row in plan.rows}
    return [
        (
            {
                **row,
                **{key: slot[key] for key in ("buyPrice", "sellPrice", "pvKw")},
            }
            if (slot := by_start.get(row["start"]))
            else row
        )
        for row in rows
    ]


def discovery(hass):
    runtime = hass.data.get(_KEY)
    return {"autopilotHash": runtime.fingerprint} if runtime else {}


class LinkedAutopilot:
    def __init__(self, hass, instance):
        self.hass = hass
        self.instance = instance
        self.token = secrets.token_hex(32)
        self.fingerprint = hashlib.sha256(
            f"linked-autopilot:{instance}:{self.token}".encode()
        ).hexdigest()
        self.plan = None
        self.cancel = None
        self.lock = asyncio.Lock()
        self.closed = False
        self.offers = {}
        self.weather = WeatherCache(hass)

    def payload(self):
        plan = current(self.hass)
        if not plan:
            return {}
        now = time()
        offers = [slots for at, slots in self.offers.values() if 0 <= now - at < 360]
        return {"siteId": plan.site, "offers": offers} if offers else {}

    async def with_weather(self, plan):
        await self.weather.refresh()
        rows = []
        for slot in plan.rows:
            at = datetime.fromisoformat(slot["start"]).timestamp()
            rows.append({**slot, **self.weather.rows.get(at, {})})
        return Forecast(plan.site, plan.plan, plan.expires, tuple(rows))

    @callback
    def pause(self):
        if self.cancel:
            self.cancel()
            self.cancel = None

    @callback
    def stop(self, _event):
        self.closed = True
        self.pause()
        self.plan = None

    async def refresh(self, _now=None):
        if self.closed or self.lock.locked():
            return
        async with self.lock:
            if not self.cancel:
                self.cancel = async_track_time_interval(
                    self.hass, self.refresh, _INTERVAL
                )
            plan = None
            try:
                reply = await ENERGY.request(
                    self.hass,
                    "https://hombee.app",
                    self.instance,
                    self.token,
                    action="linked-autopilot",
                    payload=self.payload(),
                )
                if reply.status in (401, 403):
                    self.pause()
                elif reply.status == 200:
                    plan = decode(reply.body, time())
                    if plan:
                        plan = await self.with_weather(plan)
                        if plan.expires <= time():
                            plan = None
            except (
                ClientError,
                TimeoutError,
                ValueError,
                TypeError,
                KeyError,
                OverflowError,
            ):
                plan = None
            if not self.closed and self.plan != plan:
                if not plan or not self.plan or self.plan.site != plan.site:
                    self.offers.clear()
                self.plan = plan
                async_dispatcher_send(self.hass, SIGNAL)


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/autopilot/refresh",
        vol.Required("instanceId"): str,
        vol.Required("hash"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _refresh(hass, connection, msg):
    runtime = hass.data[_KEY]
    if msg["instanceId"] != runtime.instance or msg["hash"] != runtime.fingerprint:
        connection.send_error(msg["id"], "wrong_instance", "Discovery expired.")
        return
    await runtime.refresh()
    connection.send_result(msg["id"], {"active": current(hass) is not None})


async def async_setup(hass):
    runtime = LinkedAutopilot(hass, await instance_id.async_get(hass))
    hass.data[_KEY] = runtime
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, runtime.stop)
    websocket_api.async_register_command(hass, _refresh)
