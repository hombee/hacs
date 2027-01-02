"""Bounded log decoding and stateless pagination. Run in HA's executor."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

MAX_LINES = 1000
PAGE_BYTES = 192 * 1024
MAX_BYTES = 2 * 1024 * 1024
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_TIMESTAMP = re.compile(
    r"^(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?)\s+"
)
_LEVEL = re.compile(r"\b(DEBUG|INFO|WARN(?:ING)?|ERROR|CRITICAL)\b", re.I)
_LOGGER = re.compile(r"\[([a-zA-Z_][\w.-]{0,199})\]")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
# Withhold the entire entry, including URL userinfo, setup payloads and
# unlabelled token material. Never match filters against the original text.
_SECRET = re.compile(
    r"password|passwd|passphrase|authorization|cookie|secret|token|bearer|"
    r"webhook|session[_ -]?id|client[_ -]?key|passcode|-----BEGIN |"
    r"(?:api|private|access|network|encryption|link)[_ -]?key|"
    r"credential|setup[_ -]?(?:code|pin|payload)|pairing[_ -]?code|"
    r"\b(?:pin|psk|pwd|key|auth|signature|sig|code)\b[\"']?\s*[:=]|"
    r"://[^\s/]*@|\bMT:|(?:\d[ -]?){11}|[a-z0-9_+/=-]{32,}",
    re.I,
)


@dataclass
class Batch:
    """A bounded portion of a single source."""

    lines: list[str]
    incomplete: bool = False


def redact(text: str) -> str:
    """Clean before truncation, including app display names."""
    clean = _ANSI.sub("", text)
    return "[redacted]" if _SECRET.search(clean) else clean


def bounds(msg: dict) -> tuple[datetime, datetime]:
    """Require explicit UTC offsets, including when crossing DST boundaries."""
    start, end = (datetime.fromisoformat(msg[k]) for k in ("startTime", "endTime"))
    if (
        not start.tzinfo
        or not end.tzinfo
        or not (timedelta(0) < end - start <= timedelta(days=1))
    ):
        raise ValueError
    return start.astimezone(UTC), end.astimezone(UTC)


def read_core(path: str) -> Batch:
    """Read only HA's configured log, never a caller-supplied path."""
    with Path(path).open("rb") as log:
        size = log.seek(0, 2)
        log.seek(max(0, size - MAX_BYTES))
        lines = log.read(MAX_BYTES).decode(errors="replace").splitlines()
    if size > MAX_BYTES:
        lines = lines[1:]
    return Batch(lines[-MAX_LINES:], size > MAX_BYTES or len(lines) > MAX_LINES)


def _entries(batch: Batch):
    """Keep multiline tracebacks with their timestamp, redacting as one unit."""
    timestamp = None
    parts = []
    private = False
    for raw in batch.lines:
        line = _ANSI.sub("", raw)
        match = _TIMESTAMP.match(line)
        if match:
            if timestamp:
                yield timestamp, "\n".join(parts)
            timestamp = match[1]
            parts = []
            line = line[match.end() :]
        elif not timestamp:
            batch.incomplete = True
        private = private or "-----BEGIN " in line
        parts.append("[redacted]" if private else line)
        if "-----END " in line:
            private = False
    if timestamp:
        yield timestamp, "\n".join(parts)


def _records(source: str, batch: Batch, msg: dict):
    start, end = bounds(msg)
    query = msg.get("query", "").casefold()
    logger_filter = msg.get("logger", "").casefold()
    for timestamp, text in _entries(batch):
        try:
            # File logs use the same local time zone as this HA process.
            stamp = datetime.fromisoformat(timestamp).astimezone(UTC)
        except ValueError, OverflowError, OSError:
            batch.incomplete = True
            continue
        if not start <= stamp < end:
            continue
        message = redact(text)
        level_match = _LEVEL.search(message[:120])
        level = level_match[1].upper() if level_match else None
        if level == "WARN":
            level = "WARNING"
        tag = _LOGGER.search(message[:300])
        logger = tag[1] if tag else None
        if (
            ("levels" in msg and level not in msg["levels"])
            or query not in message.casefold()
            or logger_filter not in (logger or "").casefold()
        ):
            continue
        if len(message) > 2048:
            batch.incomplete = True
        yield {
            "source": source,
            "timestamp": stamp.isoformat(timespec="microseconds"),
            "level": level,
            "logger": logger,
            "message": message[:2048],
        }


def _cursor(msg: dict, records: list, offset: int) -> str:
    # Detect rotation or a different query without retaining log data in HA.
    filters = {k: v for k, v in msg.items() if k not in ("id", "cursor", "limit")}
    digest = hashlib.sha256(
        json.dumps([filters, records[:offset]], sort_keys=True).encode()
    ).hexdigest()
    return f"{offset}:{digest}"


def page(msg: dict, batches: dict[str, Batch | None]) -> dict:
    """Stable merge, preserving source and line order for identical timestamps."""
    records = sorted(
        (
            record
            for source, batch in batches.items()
            if batch
            for record in _records(source, batch, msg)
        ),
        key=lambda record: record["timestamp"],
    )
    offset = 0
    if cursor := msg.get("cursor"):
        offset = int(cursor.partition(":")[0])
        if not 0 < offset <= len(records) or cursor != _cursor(msg, records, offset):
            raise ValueError
    stop = offset
    size = 0
    for record in records[offset : offset + msg["limit"]]:
        size += len(json.dumps(record))
        if size > PAGE_BYTES:
            break
        stop += 1
    return {
        "records": records[offset:stop],
        "nextCursor": _cursor(msg, records, stop) if stop < len(records) else None,
        "incompleteSources": [s for s, b in batches.items() if b and b.incomplete],
        "unavailableSources": [s for s, b in batches.items() if b is None],
    }
