"""Administrator-controlled Supervisor installation and local media signaling."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from importlib import import_module

import voluptuous as vol
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from homeassistant.components import websocket_api
from homeassistant.components.camera import async_get_stream_source
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from ..const import DOMAIN
from .cameras import AccessDeniedError, UnavailableError, protect_errors, resolve

_REPOSITORY = "https://github.com/hombee/hacs"
_ENDPOINT = "http://127.0.0.1:19846/"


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


async def _configure(hass):
    try:
        with protect_errors():
            await _install(_supervisor(hass))
    except UnavailableError:
        return False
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
    token = await _credentials(hass)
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
        source = await async_get_stream_source(hass, entity)
        if not source or not source.startswith("rtsps://"):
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
            raise UnavailableError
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
    except UnavailableError:
        connection.send_error(msg["id"], "unavailable", "Media unavailable")
    else:
        connection.send_result(msg["id"], result)
