"""Authenticated same-origin media. Never forward HA credentials or console URLs."""

from __future__ import annotations

import asyncio
import wave
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from aiohttp import web
from homeassistant.components.http import KEY_HASS_USER, HomeAssistantView

from .cameras import AccessDeniedError, UnavailableError, protect_errors, resolve
from .history import EVENT_ID

_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
_MAX_VIDEO_MS = 300_000
_CHUNK = 64 * 1024
_MAX_SEEK_BYTES = 256 * 1024 * 1024
_MAX_TIMESTAMP = 4_102_444_800_000
_SAMPLE_RATE = 16_000
_MAX_VOICE_BYTES = 2 * _SAMPLE_RATE * 12


def _timestamp(value):
    if not value.isascii() or not value.isdigit() or len(value) > 13:
        raise web.HTTPBadRequest
    result = int(value)
    if not 0 < result <= _MAX_TIMESTAMP:
        raise web.HTTPBadRequest
    return result


class _View(HomeAssistantView):
    requires_auth = True

    def __init__(self, hass):
        self.hass = hass

    def camera(self, request, entity_id, *, media=True):
        if not (user := request.get(KEY_HASS_USER)):
            raise web.HTTPUnauthorized
        try:
            with protect_errors():
                return resolve(self.hass, user, entity_id, media=media)
        except AccessDeniedError, UnavailableError:
            raise web.HTTPNotFound from None

    def recheck_media(self, request, camera):
        try:
            with protect_errors():
                camera.refresh(self.hass, request[KEY_HASS_USER], media=True)
        except AccessDeniedError, UnavailableError:
            raise web.HTTPNotFound from None


class ThumbnailView(_View):
    url = "/api/hombee/protect/thumbnail/{entity_id}/{event_id}"
    name = "api:hombee:protect:thumbnail"

    async def get(self, request, entity_id, event_id):
        camera = self.camera(request, entity_id)
        if not EVENT_ID.fullmatch(event_id) or event_id.startswith("e-"):
            raise web.HTTPBadRequest
        try:
            with protect_errors():
                async with asyncio.timeout(10):
                    event = await camera.api.get_event(event_id)
                    if event.camera_id != camera.device.id:
                        raise AccessDeniedError
                    image = await camera.api.get_event_thumbnail(
                        event_id, width=384, retry_timeout=1
                    )
        except AccessDeniedError, UnavailableError:
            raise web.HTTPNotFound from None
        self.recheck_media(request, camera)
        return _image(image)


class SnapshotView(_View):
    url = "/api/hombee/protect/snapshot/{entity_id}/{time}"
    name = "api:hombee:protect:snapshot"

    async def get(self, request, entity_id, time):
        camera = self.camera(request, entity_id)
        dt = datetime.fromtimestamp(_timestamp(time) / 1000, UTC)
        try:
            with protect_errors():
                async with asyncio.timeout(10):
                    image = await camera.device.get_snapshot(width=768, dt=dt)
        except UnavailableError:
            raise web.HTTPNotFound from None
        self.recheck_media(request, camera)
        return _image(image)


def _image(image):
    if not image:
        raise web.HTTPNotFound
    return web.Response(body=image, content_type="image/jpeg", headers=_HEADERS)


def _range(request, size):
    """AVPlayer first probes bytes 0-1. Protect may only offer full exports."""
    if not size or "Range" not in request.headers:
        return None
    try:
        requested = request.http_range
        start, stop, _ = requested.indices(size)
        if start < stop:
            return start, stop
    except ValueError:
        pass
    raise web.HTTPRequestRangeNotSatisfiable(
        headers={"Content-Range": f"bytes */{size}"}
    )


async def _stream(request, size, chunks, *, seek=None):
    span = _range(request, size)
    headers = {**_HEADERS, "Content-Type": "video/mp4"}
    if request.query.get("download") == "1":
        headers["Content-Disposition"] = 'attachment; filename="hombee-camera.mp4"'
    if size:
        headers["Accept-Ranges"] = "bytes"
    start, stop = span or (0, size)
    if span:
        headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
    response = web.StreamResponse(status=206 if span else 200, headers=headers)
    if stop is not None:
        response.content_length = stop - start
    await response.prepare(request)
    if request.method == "HEAD":
        return response
    offset = await seek(start) if seek is not None else 0
    async for chunk in chunks:
        end = offset + len(chunk)
        if end > start:
            left = max(0, start - offset)
            right = None if stop is None else stop - offset
            await response.write(chunk[left:right])
        offset = end
        if stop is not None and offset >= stop:
            break
    await response.write_eof()
    return response


class VideoView(_View):
    url = "/api/hombee/protect/video/{entity_id}/{start}/{end}"
    name = "api:hombee:protect:video"

    def __init__(self, hass):
        super().__init__(hass)
        self._streams = asyncio.Semaphore(4)

    async def get(self, request, entity_id, start, end):
        start, end = _timestamp(start), _timestamp(end)
        if not 0 < end - start <= _MAX_VIDEO_MS:
            raise web.HTTPBadRequest
        if self._streams.locked():
            raise web.HTTPServiceUnavailable(headers={"Retry-After": "2"})
        async with self._streams:
            camera = self.camera(request, entity_id)
            # Same endpoint and local client as get_camera_video. Owning the
            # response lets us close it as soon as the player seeks/disconnects.
            try:
                with protect_errors():
                    async with asyncio.timeout(35):
                        upstream = await camera.api.request(
                            "get",
                            f"{camera.api.private_api_path}video/export",
                            require_auth=True,
                            auto_close=False,
                            timeout=0,
                            allow_redirects=False,
                            params={
                                "camera": camera.device.id,
                                "start": start,
                                "end": end,
                                "channel": 0,
                            },
                        )
            except UnavailableError:
                raise web.HTTPBadGateway from None
            try:
                self.recheck_media(request, camera)
                if (
                    upstream.status != 200
                    or upstream.content_length == 0
                    or upstream.content_type
                    not in {"video/mp4", "application/octet-stream"}
                ):
                    raise web.HTTPNotFound
                async with asyncio.timeout(180):
                    chunks = upstream.content.iter_chunked(_CHUNK)
                    if upstream.content_length is None and "Range" in request.headers:
                        return await self._seekable(request, camera, chunks)
                    return await _stream(request, upstream.content_length, chunks)
            finally:
                upstream.close()

    head = get

    async def _seekable(self, request, camera, chunks):
        # A chunked export has no total size for Content-Range. Only stage
        # those requests, in a bounded anonymous file, never in HA's media dir.
        run = self.hass.async_add_executor_job
        spool = await run(TemporaryFile)
        try:
            size = 0
            async for chunk in chunks:
                size += len(chunk)
                if size > _MAX_SEEK_BYTES:
                    raise web.HTTPInsufficientStorage
                await run(spool.write, chunk)
            if not size:
                raise web.HTTPNotFound
            self.recheck_media(request, camera)

            async def seek(offset):
                return await run(spool.seek, offset)

            async def read():
                while chunk := await run(spool.read, _CHUNK):
                    yield chunk

            return await _stream(request, size, read(), seek=seek)
        except OSError:
            raise web.HTTPBadGateway from None
        finally:
            await run(spool.close)


def _voice_file(pcm):
    # The client supplies raw samples only. No user-defined path, URL, codec,
    # playlist, file header or external resource is ever handed to the decoder.
    directory = TemporaryDirectory()
    try:
        path = Path(directory.name) / "message.wav"
        with wave.open(str(path), "wb") as target:
            target.setparams((1, 2, _SAMPLE_RATE, 0, "NONE", "not compressed"))
            target.writeframes(pcm)
        return directory, str(path)
    except Exception:
        directory.cleanup()
        raise


class TalkView(_View):
    url = "/api/hombee/protect/talk/{entity_id}"
    name = "api:hombee:protect:talk"

    def __init__(self, hass):
        super().__init__(hass)
        self._busy = set()

    async def post(self, request, entity_id):
        camera = self.camera(request, entity_id, media=False)
        if not (speaker := camera.speaker(self.hass, request[KEY_HASS_USER])):
            raise web.HTTPNotFound
        if (
            request.content_type != "application/octet-stream"
            or not request.content_length
            or request.content_length > _MAX_VOICE_BYTES
            or request.content_length % 2
            or "Content-Encoding" in request.headers
        ):
            raise web.HTTPBadRequest
        if speaker in self._busy:
            raise web.HTTPConflict
        self._busy.add(speaker)
        try:
            async with asyncio.timeout(10):
                pcm = await request.read()
            if len(pcm) != request.content_length:
                raise web.HTTPBadRequest
            with protect_errors():
                await self._speak(camera, pcm, request[KEY_HASS_USER], speaker)
        except AccessDeniedError:
            raise web.HTTPNotFound from None
        except UnavailableError, TimeoutError:
            raise web.HTTPBadGateway from None
        finally:
            self._busy.remove(speaker)
        return web.Response(status=204, headers=_HEADERS)

    async def _speak(self, camera, pcm, user, speaker):
        directory, path = await self.hass.async_add_executor_job(_voice_file, pcm)
        try:
            async with asyncio.timeout(25):
                camera = camera.refresh(self.hass, user)
                if camera.speaker(self.hass, user) != speaker:
                    raise AccessDeniedError
                stream = await camera.device.create_talkback_stream(path)
                try:
                    await stream.run_until_complete()
                finally:
                    if stream.is_running:
                        await stream.stop()
        finally:
            await self.hass.async_add_executor_job(directory.cleanup)
