"""Administrator-controlled Supervisor installation and local media signaling."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from datetime import timedelta
from importlib import import_module

import voluptuous as vol
from aiohttp import ClientError
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from homeassistant.components import websocket_api
from homeassistant.components.camera import async_get_stream_source
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from ..const import DOMAIN
from .cameras import AccessDeniedError, UnavailableError, protect_errors, resolve
from .profiles import enable_profiles

_LOGGER = logging.getLogger(__name__)
_REPOSITORY = "https://github.com/hombee/hacs"
_ENDPOINT = "http://127.0.0.1:19846/"


_STAGES = frozenset(
    {
        "nvr_address",
        "nvr_connect",
        "tls_pin",
        "rtsp_describe",
        "rtsp_setup",
        "rtsp_play",
        "codec",
        "audio",
        "webrtc",
        "sfu_publish",
        "sfu_audio",
        "sfu_subscribe",
        "sfu_answer",
        "session",
    }
)


class _MediaError(UnavailableError):
    """Only fixed stage names may cross the HA websocket."""


def _supervisor(hass):
    # Container installations do not install the Supervisor client library.
    handler = import_module("homeassistant.components.hassio.handler")
    return handler.get_supervisor_client(hass)


async def _slug(client):
    for repo in await client.store.repositories_list():
        if repo.source.rstrip("/").removesuffix(".git") == _REPOSITORY:
            return f"{repo.slug}_hombee_media"
    return None


async def _install(client):
    models = import_module("aiohasupervisor.models")

    slug = await _slug(client)
    if not slug:
        await client.store.add_repository(
            models.StoreAddRepository(repository=_REPOSITORY)
        )
        slug = await _slug(client)
    if not slug:
        raise UnavailableError
    if not (await client.store.addon_info(slug)).installed:
        await client.store.install_addon(slug)
    info = await client.addons.addon_info(slug)
    options = dict(info.options)
    rotate = len(options.get("token", "")) < 32
    if rotate:
        options["token"] = secrets.token_urlsafe(36)
    await client.addons.set_addon_options(
        slug, models.AddonsOptions(config=options, boot=models.AddonBoot.AUTO)
    )
    if info.state != "started":
        await client.addons.start_addon(slug)
    elif rotate:
        await client.addons.restart_addon(slug)


async def _sync_profiles(hass, *, installed=False):
    if not hass.config_entries.async_entries("unifiprotect"):
        return
    lock = hass.data.setdefault(DOMAIN, {}).setdefault("media_sync", asyncio.Lock())
    async with lock:
        try:
            with protect_errors():
                if not installed:
                    if "hassio" not in hass.config.components:
                        return
                    client = _supervisor(hass)
                    slug = await _slug(client)
                    if not slug or not (await client.store.addon_info(slug)).installed:
                        return
                await enable_profiles(hass)
        except UnavailableError:
            _LOGGER.warning("Media profile discovery failed, will retry")


def watch_media(hass):
    """Cover existing installations, Supervisor installs and camera adoption."""
    pending = None

    @callback
    def schedule(_event=None):
        nonlocal pending
        if pending is None and "hassio" in hass.config.components:
            pending = async_call_later(hass, 1, sync)

    async def sync(_now):
        nonlocal pending
        pending = None
        await _sync_profiles(hass)

    @callback
    def created(event):
        if event.data["action"] != "create":
            return
        entity = er.async_get(hass).async_get(event.data["entity_id"])
        if entity and (
            (entity.platform == "unifiprotect" and entity.domain == "camera")
            or (entity.platform == "hassio" and "_hombee_media_" in entity.unique_id)
        ):
            schedule()

    unsubscribe = hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, created)
    cancel = async_track_time_interval(hass, schedule, timedelta(minutes=10))

    @callback
    def stop(_event):
        unsubscribe()
        cancel()
        if pending:
            pending()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop)
    if hass.is_running:
        schedule()
    else:
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, schedule)


async def _configure(hass):
    try:
        with protect_errors():
            await _install(_supervisor(hass))
    except UnavailableError:
        return False
    await _sync_profiles(hass, installed=True)
    return True


async def _credentials(hass):
    data = hass.data[DOMAIN]
    if "media_token" not in data:
        if "hassio" not in hass.config.components:
            return None
        client = _supervisor(hass)
        slug = await _slug(client)
        if not slug or not (await client.store.addon_info(slug)).installed:
            return None
        info = await client.addons.addon_info(slug)
        token = info.options.get("token")
        if info.state != "started" or not token or len(token) < 32:
            return None
        data["media_token"] = token
    return data["media_token"]


async def _status(hass, install):
    if "hassio" not in hass.config.components or not hass.config_entries.async_entries(
        "unifiprotect"
    ):
        return {"status": "unsupported"}
    data = hass.data[DOMAIN]
    runtime = data["doorbells"]
    task = data.get("media_install")
    if task and not task.done():
        return {"status": "installing"}
    if task and not task.result() and not install:
        data.pop("media_install")
        raise UnavailableError
    data.pop("media_token", None)
    if await _credentials(hass) and runtime.data.get("pairing"):
        return {"status": "ready"}
    if not runtime.data.get("pairing"):
        return {"status": "pair", "instanceId": runtime.instance_id}
    if not install:
        return {"status": "install"}
    task = data.get("media_install")
    if not task or task.done():
        data["media_install"] = hass.async_create_background_task(
            _configure(hass), "Install Hombee Media"
        )
    return {"status": "installing"}


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/protect/gateway",
        vol.Optional("install", default=False): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def gateway(hass, connection, msg):
    try:
        with protect_errors():
            result = await _status(hass, msg["install"])
    except UnavailableError:
        connection.send_error(msg["id"], "unavailable", "Supervisor unavailable")
    else:
        connection.send_result(msg["id"], result)


def _check(camera):
    if not camera.online or (
        camera.device and (camera.device.is_privacy_on or not camera.media)
    ):
        raise AccessDeniedError


async def _signal(hass, user, msg):
    entity = msg["entityId"]
    camera = resolve(hass, user, entity)
    action = msg["action"]
    if action != "close":
        _check(camera)
    try:
        with protect_errors():
            token = await _credentials(hass)
    except UnavailableError as exc:
        raise _MediaError("supervisor") from exc
    if not token:
        return {"available": False}
    payload = {
        "owner": f"{user.id}/{camera.entity.id}/{entity}",
        "action": action,
        "lease": msg.get("lease", ""),
        "audio": msg["audio"],
        "sdp": msg.get("sdp", ""),
    }
    if action in ("local", "remote"):
        try:
            with protect_errors():
                source = await async_get_stream_source(hass, entity)
        except UnavailableError as exc:
            raise _MediaError("stream_source") from exc
        if not source or not source.startswith("rtsps://"):
            _LOGGER.warning("Media unavailable (rtsps_source)")
            return {"available": False}
        payload["source"] = source
    if action in ("remote", "answer"):
        runtime = hass.data[DOMAIN]["doorbells"]
        if not (pairing := runtime.data.get("pairing")):
            return {"available": False}
        payload.update(instance=runtime.instance_id, token=pairing["token"])
    if action != "close":
        _check(camera.refresh(hass, user))
    # A different process could bind the loopback port while the app is stopped.
    # Never give that process the NVR URL, pairing secret or Supervisor option.
    cipher = AESGCM(hashlib.sha256(token.encode()).digest())
    nonce = secrets.token_bytes(12)
    body = nonce + cipher.encrypt(nonce, json.dumps(payload).encode(), b"request")
    async with async_get_clientsession(hass).post(
        _ENDPOINT,
        data=body,
        allow_redirects=False,
    ) as response:
        if response.status != 200:
            if response.status == 403:
                hass.data[DOMAIN].pop("media_token", None)
                raise _MediaError("gateway_auth")
            stage = response.headers.get("X-Hombee-Media-Error")
            raise _MediaError(stage if stage in _STAGES else "gateway")
        reply = await response.read()
        data = json.loads(cipher.decrypt(reply[:12], reply[12:], b"response" + nonce))
    if action != "close":
        _check(camera.refresh(hass, user))
    return {"available": True, **{k: data[k] for k in ("lease", "sdp") if k in data}}


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/protect/live",
        vol.Required("entityId"): cv.entity_id,
        vol.Required("action"): vol.In(("local", "remote", "answer", "renew", "close")),
        vol.Optional("lease"): vol.All(str, vol.Length(min=1, max=128)),
        vol.Optional("audio", default=False): bool,
        vol.Optional("sdp"): vol.All(str, vol.Length(min=1, max=65536)),
    }
)
@websocket_api.async_response
async def live(hass, connection, msg):
    try:
        with protect_errors():
            async with asyncio.timeout(14):
                result = await _signal(hass, connection.user, msg)
    except AccessDeniedError:
        connection.send_error(msg["id"], "not_found", "Camera unavailable")
    except UnavailableError as exc:
        cause = exc.__cause__
        if isinstance(cause, _MediaError):
            stage = str(cause)
        elif isinstance(cause, TimeoutError):
            stage = "timeout"
        elif isinstance(cause, ClientError):
            stage = "gateway_connect"
        else:
            stage = "gateway_response"
        _LOGGER.warning("Media unavailable (%s)", stage)
        connection.send_error(msg["id"], "unavailable", f"Media unavailable ({stage})")
    else:
        connection.send_result(msg["id"], result)
