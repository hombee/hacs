"""Bounded, read-only transport and sample quality for Smart Controls."""

from __future__ import annotations

import asyncio
import csv
from dataclasses import dataclass, field
from datetime import datetime
from io import StringIO
from math import isfinite
from time import monotonic

from aiohttp import ClientError, ClientSession
from homeassistant.util import dt as dt_util
from yarl import URL


@dataclass(slots=True)
class PanelGroupStatus:
    """One batch. A partial reply replaces, never patches, its predecessor."""

    names: frozenset[str]
    ttl: int
    known: frozenset[str] = frozenset()
    attempted_at: datetime | None = None
    updated_at: datetime | None = None
    readings: dict[str, float] = field(default_factory=dict)
    invalid: frozenset[str] = frozenset()
    error: str | None = None
    expires: float = 0.0

    @property
    def age(self) -> float | None:
        """Seconds since acquisition began, including transfer time."""
        if self.updated_at is None:
            return None
        return (dt_util.utcnow() - self.updated_at).total_seconds()

    @property
    def fresh(self) -> bool:
        return (
            bool(self.readings)
            and (age := self.age) is not None
            and 0 <= age < self.ttl
            and monotonic() < self.expires
        )

    @property
    def missing(self) -> frozenset[str]:
        return self.names.difference(self.readings) if self.fresh else self.names

    @property
    def status(self) -> str:
        if self.error:
            return "error"
        if not self.attempted_at:
            return "pending"
        if not self.readings:
            return "invalid" if self.invalid else "unsupported"
        if not self.fresh:
            return "stale"
        return "partial" if self.missing else "ok"

    def update(
        self,
        attempted: datetime,
        readings: dict[str, float],
        seen: frozenset[str],
        error: str | None = None,
    ) -> None:
        self.attempted_at = attempted
        self.readings = {
            k: v for k, v in readings.items() if k in self.names and _valid(k, v)
        }
        self.error = error
        self.known |= seen
        self.invalid = seen.difference(self.readings)
        if self.readings:
            self.updated_at = attempted
            self.expires = (
                monotonic()
                + self.ttl
                - max(0, (dt_util.utcnow() - attempted).total_seconds())
            )


def _valid(name: str, value: float) -> bool:
    """Validate the PLC's numeric domain before publishing any value."""
    if not isfinite(value):
        return False
    if name.endswith(".Index"):
        return value.is_integer() and 0 <= value <= 15
    if name.startswith("FreeSensorUnit["):
        return value.is_integer() and 0 <= value <= 255
    if name.endswith(".RealVal"):
        return value not in (-32768, -3276.8, -999.9)
    if name.startswith("AO_") and name.endswith(".Val"):
        return 0 <= value <= 100
    return value in (0, 1)


def _parse(
    content: bytearray, requested: frozenset[str], seen: set[str]
) -> dict[str, float]:
    """Read ASCII keys and numbers. Descriptions may use a legacy encoding."""
    rows = csv.DictReader(StringIO(content.decode("utf-8-sig", "replace")), strict=True)
    fields = rows.fieldnames or []
    if fields.count("name") != 1 or fields.count("val") != 1:
        raise csv.Error("Missing or ambiguous panel columns")
    readings: dict[str, float] = {}
    for row in rows:
        name = row.get("name")
        if name not in requested:
            continue
        if name in seen:
            # Even a repeated alarm with one clear row is ambiguous.
            readings.pop(name, None)
            continue
        seen.add(name)
        if None in row or not row.get("val"):
            continue
        try:
            value = float(row["val"])
        except ValueError:
            continue
        readings[name] = value
    return readings


async def read_group(session: ClientSession, url: URL, group: PanelGroupStatus) -> None:
    """Fetch one fixed batch. An unfiltered GET would return the entire PLC."""
    if not 1 <= len(group.names) <= 12:
        raise ValueError("Invalid Smart Controls batch size")
    attempted = dt_util.utcnow()
    params = [("name", name) for name in sorted(group.names)]
    seen: set[str] = set()
    try:
        async with (
            asyncio.timeout(1.25),
            session.get(url, params=params, allow_redirects=False) as response,
        ):
            if response.status != 200:
                group.update(attempted, {}, frozenset(), f"http_{response.status}")
                return
            content = bytearray()
            async for chunk in response.content.iter_chunked(4096):
                if len(content) + len(chunk) > 32768:
                    group.update(attempted, {}, frozenset(), "oversized")
                    return
                content.extend(chunk)
        readings = _parse(content, group.names, seen)
        group.update(attempted, readings, frozenset(seen))
    except (ClientError, TimeoutError, csv.Error) as err:
        # A truncated tail must not erase the existence of an earlier alarm.
        group.update(attempted, {}, frozenset(seen), type(err).__name__)
