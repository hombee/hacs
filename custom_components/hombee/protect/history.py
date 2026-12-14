"""Small pages of camera events, never the raw Protect response."""

from __future__ import annotations

import re

from .cameras import AccessDeniedError, resolve

EVENT_ID = re.compile(r"[a-zA-Z0-9_-]{1,96}")
MAX_RANGE_MS = 31 * 24 * 60 * 60 * 1000
_DETECTIONS = ("smartDetectZone", "smartDetectLine", "smartDetectLoiterZone")
_TYPES = {
    "motion": ("motion",),
    "ring": ("ring",),
    "line": ("smartDetectLine",),
    "loiter": ("smartDetectLoiterZone",),
    "audio": ("smartAudioDetect",),
    "face": (*_DETECTIONS, "faceGroupDetected"),
    "person": (*_DETECTIONS, "faceGroupDetected"),
    "vehicle": _DETECTIONS,
    "licensePlate": _DETECTIONS,
    "package": _DETECTIONS,
    "animal": _DETECTIONS,
}
_ALL = (*_DETECTIONS, "motion", "ring", "smartAudioDetect", "faceGroupDetected")
FILTERS = ("all", *_TYPES)
_CATEGORIES = {
    "smartDetectLine": "line",
    "smartDetectLoiterZone": "loiter",
    "smartAudioDetect": "audio",
    "ring": "ring",
    "motion": "motion",
    "faceGroupDetected": "face",
}
_LABELS = {
    "face",
    "person",
    "vehicle",
    "licensePlate",
    "animal",
    "package",
    "alrmSmoke",
    "alrmCmonx",
    "alrmSiren",
    "alrmBabyCry",
    "alrmSpeak",
    "alrmBark",
    "alrmBurglar",
    "alrmCarHorn",
    "alrmGlassBreak",
}


def _text(value):
    return value.strip()[:96] if isinstance(value, str) else ""


def _match(thumbnail, raw):
    """Use only matches already supplied by Protect. Never infer identities."""
    kind = thumbnail.get("type")
    if kind not in ("face", "person", "vehicle", "licensePlate"):
        return None
    group = thumbnail.get("group")
    group = group if isinstance(group, dict) else {}
    name = _text(group.get("matchedName"))
    label = _text(thumbnail.get("name"))
    if kind in ("face", "person"):
        label = _text(group.get("name")) or label
        kind = "face"
    else:
        # Match HA's precedence for UFP 6+ plates, retaining the alternate label.
        kind = "licensePlate"
    if not (name or label):
        return None
    confidence = group.get("confidence")
    match = {
        "type": kind,
        "name": name or label,
        "confidence": (
            confidence if type(confidence) is int and 0 <= confidence <= 100 else None
        ),
    }
    if name and label and name.casefold() != label.casefold():
        match["alias"] = label
    at = thumbnail.get("clockBestWall")
    end = raw.get("end")
    if type(at) is int and type(end) is int and raw["start"] <= at < end:
        match["atMs"] = at
    return match


def _labels(raw, identities):
    labels = []
    matches = []
    if category := _CATEGORIES.get(raw["type"]):
        labels.append(category)
    types = raw.get("smartDetectTypes")
    if isinstance(types, list):
        labels.extend(
            label for label in types if isinstance(label, str) and label in _LABELS
        )
    metadata = raw.get("metadata")
    thumbnails = (
        metadata.get("detectedThumbnails") if isinstance(metadata, dict) else None
    )
    if isinstance(thumbnails, list):
        for item in thumbnails[:32]:
            if not isinstance(item, dict):
                continue
            if (label := item.get("type")) in (
                "face",
                "person",
                "vehicle",
                "licensePlate",
            ):
                labels.append(label)
            if identities and (match := _match(item, raw)) and match not in matches:
                labels.append(match["type"])
                matches.append(match)
    if "face" in labels:
        labels.append("person")
    if "licensePlate" in labels:
        labels.append("vehicle")
    return list(dict.fromkeys(labels)), matches


def _event(raw, cameras, msg, identities):
    if (
        not isinstance(raw, dict)
        or not isinstance(raw.get("type"), str)
        or raw["type"] not in _ALL
        or not isinstance(raw.get("camera"), str)
        or not (camera := cameras.get(raw["camera"]))
        or not isinstance(raw.get("id"), str)
        or not EVENT_ID.fullmatch(raw["id"])
        or type(start := raw.get("start")) is not int
        or not msg["startMs"] <= start < msg["endMs"]
    ):
        return None
    labels, matches = _labels(raw, identities)
    if msg["filter"] != "all" and msg["filter"] not in labels:
        return None
    end = raw.get("end")
    return {
        "id": raw["id"],
        "entityId": camera.entity_id,
        "type": raw["type"],
        "startMs": start,
        "endMs": end if type(end) is int and end >= start else None,
        "labels": labels,
        "matches": matches,
        "thumbnail": bool(raw.get("thumbnail")),
    }


async def history(hass, user, msg):
    """Offsets count *raw* records, even if an NVR ignores camera filters."""
    cameras = {}
    api = None
    for entity_id in msg["entityIds"]:
        camera = resolve(hass, user, entity_id, media=True)
        if api is not None and camera.api is not api:
            raise AccessDeniedError
        api = camera.api
        cameras[camera.device.id] = camera

    offset, limit = msg["offset"], msg["limit"]
    # Equivalent to get_events_raw with an explicit types list (without it,
    # uiprotect fetches the whole interval) plus the console's cameras filter.
    params = {
        "orderDirection": "DESC",
        "withoutDescriptions": "true",
        "types": list(_TYPES.get(msg["filter"], _ALL)),
        "cameras": list(cameras),
        "start": msg["startMs"],
        "end": msg["endMs"] - 1,
        "offset": offset,
        "limit": limit,
    }
    # Keep vehicle/face metadata on older firmware that doesn't flag
    # license plates or faces as separate smart detection types.
    if msg["filter"] in ("animal", "package"):
        params["smartDetectTypes"] = [msg["filter"]]
    records = await api.api_request_list("events", params=params)
    for camera in cameras.values():
        camera.refresh(hass, user, media=True)
    events = [
        item
        for raw in records[:limit]
        if (item := _event(raw, cameras, msg, user.is_admin))
    ]
    return {
        "events": events,
        "nextOffset": offset + limit if len(records) >= limit else None,
    }
