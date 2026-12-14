"""Capabilities from the same registered device, with HA's user context on writes."""

from __future__ import annotations

import asyncio
import math

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Context

from .cameras import (
    AccessDeniedError,
    UnavailableError,
    can_control,
    protect_errors,
    resolve,
)
from .ptz import center, move, zoom_range

# Explicit allow-list. A device can also expose ssh, reset and restart actions.
_KEYS = {
    "select": {
        "ptz_patrol",
        "recording_mode",
        "infrared_mode",
        "hdr_mode",
        "doorbell_text",
        "chime_type",
    },
    "number": {
        "zoom_level",
        "wide_dynamic_range",
        "microphone_level",
        "system_sounds_volume",
        "doorbell_ring_volume",
        "chime_duration",
        "infrared_custom_lux_trigger",
    },
    "switch": {
        "tracking_person",
        "privacy_mode",
        "motion",
        "status_light",
        "system_sounds",
        "hdr_mode",
        "high_fps",
        "color_night_vision",
        "overlay_show_date",
        "overlay_show_name",
        "overlay_show_logo",
        "overlay_show_nerd_mode",
        "detections_person",
        "detections_vehicle",
        "detections_animal",
        "detections_package",
        "detections_license_plate",
        "detections_smoke",
        "detections_co_alarm",
        "detections_siren",
        "detections_baby_cry",
        "detections_speak",
        "detections_bark",
        "detections_car_alarm",
        "detections_car_horn",
        "detections_glass_break",
    },
    "media_player": {"speaker"},
}


def _control(camera, user, entity, state):
    key = entity.translation_key
    if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    if key not in _KEYS.get(entity.domain, ()):
        return None
    attributes = state.attributes
    inherited = (
        camera.device
        and camera.device.use_global
        and (
            key in {"recording_mode", "tracking_person", "motion"}
            or key.startswith("detections_")
        )
    )
    result = {
        "entityId": entity.entity_id,
        "key": key,
        "name": state.name,
        "value": state.state,
        "options": list(attributes.get("options", [])),
        "enabled": camera.online
        and camera.writable
        and can_control(user, entity.entity_id)
        and not inherited,
    }
    if entity.domain == "number":
        result.update(
            min=attributes.get("min"),
            max=attributes.get("max"),
            step=attributes.get("step"),
            unit=attributes.get("unit_of_measurement"),
        )
    if key == "speaker":
        if (volume := attributes.get("volume_level")) is None:
            return None
        result.update(min=0, max=100, step=1, unit="%", value=str(round(volume * 100)))
    return result


_SIGNALS = {
    "object_detected": "object",
    "person_detected": "person",
    "vehicle_detected": "vehicle",
    "animal_detected": "animal",
    "audio_object_detected": "audio",
    "smoke_alarm_detected": "smoke",
    "co_alarm_detected": "co",
    "siren_detected": "siren",
    "baby_cry_detected": "cry",
    "speaking_detected": "speech",
    "barking_detected": "bark",
    "car_alarm_detected": "carAlarm",
    "car_horn_detected": "horn",
    "glass_break_detected": "glass",
    "doorbell": "ring",
}


def _signal(entity, state):
    if entity.domain != "binary_sensor" or state.state not in {"on", "off"}:
        return None
    key = _SIGNALS.get(entity.translation_key)
    if key is None and state.attributes.get("device_class") == "motion":
        key = "motion"
    if not key:
        return None
    return {"entityId": entity.entity_id, "key": key, "name": state.name}


async def detail(hass, user, entity_id):
    camera = resolve(hass, user, entity_id)
    presets = []
    failed = False
    if camera.ptz and camera.online and camera.writable:
        try:
            with protect_errors():
                async with asyncio.timeout(5):
                    presets = [
                        {"slot": p.slot, "name": p.name}
                        for p in await camera.device.get_ptz_presets()
                        if p.slot >= 0 and p.name
                    ]
        except UnavailableError:
            failed = True
        camera = camera.refresh(hass, user)
    zoom = None
    if camera.manual_ptz:
        try:
            with protect_errors():
                async with asyncio.timeout(5):
                    zoom = await zoom_range(camera)
        except UnavailableError:
            # Pan and tilt do not depend on optical zoom metadata.
            zoom = None
        camera = camera.refresh(hass, user)
    controls = []
    signals = []
    for entity, state in camera.siblings(hass, user):
        if item := _control(camera, user, entity, state):
            controls.append(item)
        elif signal := _signal(entity, state):
            signals.append(signal)
    return {
        "manualPtz": camera.manual_ptz,
        "ptzCenter": camera.manual_ptz,
        "manualZoom": camera.manual_ptz and zoom is not None,
        "controls": controls,
        "signals": signals,
        "presets": presets if camera.writable else [],
        "presetsUnavailable": failed,
    }


def _call(domain, control, value):
    if domain == "switch" and value in ("on", "off"):
        return f"turn_{value}", {}
    if domain == "select" and value in control["options"]:
        return "select_option", {"option": value}
    if domain in ("number", "media_player"):
        try:
            number = float(value)
        except ValueError as exc:
            raise AccessDeniedError from exc
        low, high, step = control["min"], control["max"], control["step"]
        if low is None or high is None or not low <= number <= high:
            raise AccessDeniedError
        if step and step > 0:
            units = (number - low) / step
            if not math.isclose(units, round(units), abs_tol=1e-6):
                raise AccessDeniedError
        if domain == "media_player":
            return "volume_set", {"volume_level": number / 100}
        return "set_value", {"value": number}
    raise AccessDeniedError


async def apply_control(hass, user, msg):
    """A closed set of live commands. Never accept a service name or raw payload."""
    camera = resolve(hass, user, msg["entityId"])
    if not camera.online or not camera.writable:
        raise AccessDeniedError
    if "centerX" in msg:
        await center(camera, msg["centerX"], msg["centerY"])
        return
    if "direction" in msg:
        await move(hass, user, camera, msg["direction"])
        return
    if "slot" in msg:
        slot = msg["slot"]
        if not camera.ptz:
            raise AccessDeniedError
        if slot != -1 and not any(
            p.slot == slot for p in await camera.device.get_ptz_presets()
        ):
            raise AccessDeniedError
        camera = camera.refresh(hass, user)
        if not (camera.online and camera.writable and camera.ptz):
            raise AccessDeniedError
        await camera.api.ptz_goto_preset_public(camera.device.id, slot=slot)
        return
    for entity, state in camera.siblings(hass, user):
        if entity.entity_id != msg["controlId"]:
            continue
        control = _control(camera, user, entity, state)
        if not control or not control["enabled"]:
            raise AccessDeniedError
        service, data = _call(entity.domain, control, msg["value"])
        await hass.services.async_call(
            entity.domain,
            service,
            {**data, "entity_id": entity.entity_id},
            blocking=True,
            context=Context(user_id=user.id),
        )
        return
    raise AccessDeniedError
