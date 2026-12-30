"""Bounded, persisted outbound delivery; camera failure never suppresses a ring."""

from __future__ import annotations

import asyncio
import base64
import time
from datetime import datetime, timedelta

from aiohttp import ClientError
from homeassistant.components.camera import async_get_image
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .alert_rule_runtime import RULE_KIND
from .backend import DOORBELLS
from .home_alerts import ALERT_LIFETIME_SECONDS, EVENT_KINDS, is_current_alert

MAX_IMAGE_BYTES = 256_000
MAX_PENDING = 20


def _is_offline(job):
    return job["event"].get("kind") == "deviceOffline"


class DoorbellDelivery:
    """Own one serialized delivery lane and preserve retries over HA restarts."""

    def __init__(self, hass, runtime):
        self.hass = hass
        self.runtime = runtime
        self.store = Store(hass, 1, "hombee.doorbell_outbox")
        self.jobs = []
        self.lock = asyncio.Lock()
        self.unsubscribe = None
        self.diagnostic = None

    async def load(self):
        self.jobs = await self.store.async_load() or []
        self.unsubscribe = async_track_time_interval(
            self.hass, self.tick, timedelta(seconds=5)
        )

    @callback
    def tick(self, _now):
        self.hass.async_create_task(self.drain(), "hombee-doorbell-delivery")

    async def enqueue(self, event, camera):
        async with self.lock:
            if any(job["event"]["eventId"] == event["eventId"] for job in self.jobs):
                return
            now = time.time()
            self.jobs = [job for job in self.jobs if job["expires"] > now]
            if len(self.jobs) >= MAX_PENDING:
                # A mass outage must never evict a pending ring or alarm.
                offline = next((job for job in self.jobs if _is_offline(job)), None)
                if offline is None and event.get("kind") == "deviceOffline":
                    return
                self.jobs.remove(offline or self.jobs[0])
            expires = datetime.fromisoformat(event["occurredAt"]).timestamp()
            self.jobs.append(
                {
                    "event": event,
                    "camera": camera,
                    "expires": expires + ALERT_LIFETIME_SECONDS,
                    "attempts": 0,
                    "nextAttempt": now,
                    "captured": False,
                }
            )
            await self.store.async_save(self.jobs)
        await self.drain()

    async def drain(self):
        if self.lock.locked():
            return
        async with self.lock:
            pairing = self.runtime.data.get("pairing")
            if not pairing:
                return
            remaining = []
            # Preserve arrival order within each priority on retries.
            for job in sorted(self.jobs, key=_is_offline):
                now = time.time()
                event = job["event"]
                if (
                    job["expires"] <= now
                    or job["attempts"] >= 6
                    or (
                        event.get("kind") in EVENT_KINDS
                        and not is_current_alert(
                            self.hass, self.runtime.instance_id, event
                        )
                    )
                    or (
                        event.get("kind") == RULE_KIND
                        and not self.runtime.alert_rules.is_current(event)
                    )
                ):
                    continue
                if job["nextAttempt"] > now:
                    remaining.append(job)
                    continue
                job["attempts"] += 1
                job["nextAttempt"] = now + min(20, 2 ** job["attempts"])
                await self.store.async_save(self.jobs)
                if not job["captured"]:
                    job["captured"] = True
                    if job["camera"]:
                        try:
                            async with asyncio.timeout(2):
                                image = await async_get_image(
                                    self.hass, job["camera"], width=640
                                )
                            if (
                                image.content_type in ("image/jpeg", "image/png")
                                and len(image.content) <= MAX_IMAGE_BYTES
                            ):
                                job["event"]["image"] = {
                                    "cameraId": job["camera"],
                                    "contentType": image.content_type,
                                    "base64": base64.b64encode(image.content).decode(
                                        "ascii"
                                    ),
                                }
                        except TimeoutError, ClientError, OSError, HomeAssistantError:
                            pass
                    await self.store.async_save(self.jobs)
                try:
                    response = await DOORBELLS.request(
                        self.hass,
                        pairing["gatewayUrl"],
                        self.runtime.instance_id,
                        pairing["token"],
                        action="events",
                        payload=event,
                    )
                    status = response.status
                    if status in (200, 202, 204):
                        self.diagnostic = None
                        continue
                    self.diagnostic = f"Delivery returned {status}"
                    if status not in (408, 429) and status < 500:
                        continue
                except TimeoutError, ClientError, OSError:
                    self.diagnostic = "Doorbell delivery is waiting for a connection"
                remaining.append(job)
            self.jobs = remaining
            await self.store.async_save(self.jobs)

    def stop(self):
        if self.unsubscribe:
            self.unsubscribe()
