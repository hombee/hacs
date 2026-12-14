"""Resolve cameras against HA's existing UniFi Protect runtime on every request."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers import entity_registry as er

PROTECT = "unifiprotect"
CHANNEL_QUALITY = {"0": "high", "1": "medium", "2": "low", "3": "package"}
_OFFLINE = (STATE_UNAVAILABLE, STATE_UNKNOWN)


class AccessDeniedError(Exception):
    """Unknown and unauthorized devices deliberately return the same response."""


class UnavailableError(Exception):
    """Protect did not answer. Do not return or log upstream exceptions."""


@contextmanager
def protect_errors():
    """Keep optional library failures, URLs and media metadata off HA logs."""
    try:
        yield
    except AccessDeniedError:
        raise
    except Exception as exc:
        raise UnavailableError from exc


def can_read(user, entity_id):
    return user.permissions.check_entity(entity_id, POLICY_READ)


def can_control(user, entity_id):
    return user.permissions.check_entity(entity_id, POLICY_CONTROL)


def _millis(value):
    return int(value.timestamp() * 1000) if isinstance(value, datetime) else None


@dataclass(frozen=True, slots=True)
class Camera:
    entity: er.RegistryEntry
    api: Any
    device: Any
    online: bool
    writable: bool
    media: bool

    @property
    def entity_id(self):
        return self.entity.entity_id

    @property
    def entry_id(self):
        return self.entity.config_entry_id

    @property
    def quality(self):
        return CHANNEL_QUALITY.get(self.entity.unique_id.rpartition("_")[2], "default")

    @property
    def ptz(self):
        return bool(
            self.device
            and self.device.feature_flags.is_ptz
            and self.api.is_api_key_set()
        )

    @property
    def manual_ptz(self):
        return bool(
            self.online
            and self.writable
            and self.device
            and self.device.feature_flags.is_ptz
            and self.quality != "package"
        )

    def refresh(self, hass, user, *, media=False):
        """Recheck the binding and permissions after waiting on external I/O."""
        current = resolve(hass, user, self.entity_id, media=media)
        if (
            current.api is not self.api
            or current.entity.id != self.entity.id
            or current.entity.device_id != self.entity.device_id
            or getattr(current.device, "id", None) != getattr(self.device, "id", None)
        ):
            raise AccessDeniedError
        return current

    def siblings(self, hass, user):
        for entity in er.async_entries_for_device(
            er.async_get(hass), self.entity.device_id
        ):
            if (
                entity.platform == PROTECT
                and entity.config_entry_id == self.entry_id
                and entity.device_id == self.entity.device_id
                and not entity.disabled
                and can_read(user, entity.entity_id)
                and (state := hass.states.get(entity.entity_id))
            ):
                yield entity, state

    def speaker(self, hass, user):
        if not (
            self.device
            and self.device.feature_flags.has_speaker
            and self.api.is_api_key_set()
            and self.online
            and self.writable
        ):
            return None
        return next(
            (
                entity.entity_id
                for entity, state in self.siblings(hass, user)
                if entity.domain == "media_player"
                and entity.translation_key == "speaker"
                and state.state not in _OFFLINE
                and can_control(user, entity.entity_id)
            ),
            None,
        )


def resolve(hass, user, entity_id, *, media=False):
    """Resolve the same MAC and channel HA uses, never a client-provided NVR ID."""
    entity = er.async_get(hass).async_get(entity_id)
    if (
        entity is None
        or entity.domain != "camera"
        or entity.platform != PROTECT
        or not entity.device_id
        or not entity.config_entry_id
        or entity.disabled
        or not can_read(user, entity_id)
        or not (state := hass.states.get(entity_id))
    ):
        raise AccessDeniedError
    entry = hass.config_entries.async_get_entry(entity.config_entry_id)
    if (
        not entry
        or entry.domain != PROTECT
        or entry.state is not ConfigEntryState.LOADED
        or not (api := getattr(getattr(entry, "runtime_data", None), "api", None))
    ):
        raise AccessDeniedError
    device = None
    readable = False
    writable = can_control(user, entity_id)
    # API-key-only Protect connections have live streams and HA controls, but
    # no private bootstrap. Never touch that property in this mode.
    if not getattr(api, "is_public_only", False):
        mac = entity.unique_id.partition("_")[0]
        device = api.bootstrap.get_device_from_mac(mac)
        if not device or api.bootstrap.cameras.get(device.id) is not device:
            raise AccessDeniedError
        account = api.bootstrap.auth_user
        writable = writable and device.can_write(account)
        readable = not entity.unique_id.endswith("_3") and device.can_read_media(
            account
        )
    if media and not readable:
        raise AccessDeniedError
    online = state.state not in _OFFLINE and (device is None or device.is_connected)
    return Camera(entity, api, device, online, writable, readable)


def _recording(camera):
    device = camera.device
    if device is None:
        return {}
    settings = device.recording_settings
    if device.use_global and (
        global_settings := camera.api.bootstrap.nvr.global_camera_settings
    ):
        settings = global_settings.recording_settings
    fields = {
        "recordingEnabled": device.is_recording_enabled,
        "recording": device.is_recording,
        "recordingMode": settings.mode.value,
        "globalSettings": device.use_global,
        "doorbell": device.feature_flags.is_doorbell,
        "microphone": device.feature_flags.has_mic,
        "privacy": device.is_privacy_on,
    }
    if camera.media and (video := device.stats.video):
        fields["firstMs"] = _millis(video.earliest_recording_start)
        # Some Protect versions only report the start of each recording tier.
        ends = (
            getattr(video, key, None) for key in ("recording_end", "recording_end_lq")
        )
        if last := max((dt for dt in ends if isinstance(dt, datetime)), default=None):
            fields["lastMs"] = _millis(last)
    return fields


def _recorder(camera):
    nvr = camera.api.bootstrap.nvr
    storage = nvr.system_info.storage
    capacity = nvr.storage_stats.capacity
    return {
        "entryId": camera.entry_id,
        "name": nvr.display_name,
        "version": str(nvr.version),
        "sizeBytes": storage.size,
        "freeBytes": storage.available,
        "capacitySeconds": int(capacity.total_seconds()) if capacity else None,
        "drives": [
            {
                "model": disk.model,
                "sizeBytes": disk.size,
                "healthy": disk.healthy if isinstance(disk.healthy, bool) else None,
            }
            for disk in storage.devices
        ],
    }


def _channel(camera):
    return {
        "entityId": camera.entity_id,
        "quality": camera.quality,
        "online": camera.online,
    }


def _summary(hass, user, cameras):
    # The first available main lens is the representative. Package cameras
    # have a separate field of view and are never selected as auto quality.
    cameras.sort(
        key=lambda c: (
            c.quality == "package",
            not c.online,
            (
                list(CHANNEL_QUALITY.values()).index(c.quality)
                if c.quality in CHANNEL_QUALITY.values()
                else 4
            ),
        )
    )
    primary = cameras[0]
    return {
        "entryId": primary.entry_id,
        "entityId": primary.entity_id,
        "name": hass.states.get(primary.entity_id).name,
        "channels": [_channel(camera) for camera in cameras],
        "online": primary.online,
        "media": primary.media,
        "writable": primary.writable,
        "ptz": primary.ptz,
        "talk": bool(primary.speaker(hass, user)),
        **_recording(primary),
    }


def catalog(hass, user):
    """One bounded, in-memory pass. No NVR network requests or cached ACLs."""
    groups = {}
    recorders = {}
    for state in hass.states.async_all("camera"):
        try:
            with protect_errors():
                camera = resolve(hass, user, state.entity_id)
        except AccessDeniedError, UnavailableError:
            continue
        key = (camera.entry_id, camera.entity.device_id)
        groups.setdefault(key, []).append(camera)
    cameras = []
    for group in groups.values():
        try:
            with protect_errors():
                cameras.append(_summary(hass, user, group))
        except UnavailableError:
            continue
        camera = group[0]
        if user.is_admin and camera.device and camera.entry_id not in recorders:
            # Missing disk statistics must not hide an otherwise usable camera.
            try:
                with protect_errors():
                    recorders[camera.entry_id] = _recorder(camera)
            except UnavailableError:
                recorders[camera.entry_id] = None
    return {
        "cameras": cameras,
        "recorders": [item for item in recorders.values() if item is not None],
        "identities": user.is_admin,
    }
