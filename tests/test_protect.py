"""Integration with HA's actual registry, users, WS and HTTP request handlers."""

import asyncio
import hashlib
import json
import wave
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from tempfile import TemporaryFile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.loader import async_get_integration
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.hombee.protect import async_setup_protect
from custom_components.hombee.protect.cameras import resolve
from custom_components.hombee.protect.gateway import _configure, _sync_profiles

_LENS = {"featureFlags": {"zoom": {"steps": {"min": 10, "max": 510, "step": 5}}}}
_IDS = count(1)
_DOMAIN = "unifiprotect"
_CAMERA = "camera.entry"
_PATH = "/api/hombee/protect"
_QUERY = {"entityIds": [_CAMERA], "startMs": 500, "endMs": 3000}


async def request(client, command, **data):
    await client.send_json(
        {"id": next(_IDS), "type": f"hombee/protect/{command}", **data}
    )
    return await client.receive_json()


@pytest.fixture
async def protect(hass):
    assert await async_setup_component(hass, "websocket_api", {})
    await async_get_integration(hass, _DOMAIN)
    entry = MockConfigEntry(domain=_DOMAIN, state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(_DOMAIN, "camera1")},
        name="Entry",
    )
    for entity_id, key, state, attrs in (
        (_CAMERA, "0", "idle", {"friendly_name": "Entry"}),
        ("camera.substream", "2", "idle", {}),
        ("camera.parcels", "3", "idle", {}),
        (
            "binary_sensor.entry_person",
            "person_detected",
            "on",
            {"friendly_name": "Entry person"},
        ),
        ("binary_sensor.entry_motion", "motion", "off", {"device_class": "motion"}),
        ("binary_sensor.entry_audio", "audio_object_detected", "unavailable", {}),
        ("binary_sensor.entry_ssh", "ssh_enabled", "on", {}),
        ("switch.private", "privacy_mode", "off", {}),
        ("switch.tracking", "tracking_person", "off", {}),
        ("switch.unsafe", "ssh_enabled", "off", {}),
        ("media_player.speaker", "speaker", "idle", {"volume_level": 0.6}),
        ("number.zoom", "zoom_level", "20", {"min": 0, "max": 100, "step": 5}),
        ("select.patrol", "ptz_patrol", "stop", {"options": ["stop", "Garden"]}),
    ):
        domain, name = entity_id.split(".")
        entity = er.async_get(hass).async_get_or_create(
            domain,
            _DOMAIN,
            f"mac_{key}",
            config_entry=entry,
            device_id=device.id,
            suggested_object_id=name,
            translation_key=key,
        )
        hass.states.async_set(entity.entity_id, state, attrs)
    hass.states.async_set("camera.unrelated", "idle")
    feature_flags = SimpleNamespace(
        is_ptz=True, is_doorbell=True, has_mic=True, has_speaker=True
    )
    camera = SimpleNamespace(
        id="camera1",
        feature_flags=feature_flags,
        is_connected=True,
        can_read_media=Mock(return_value=True),
        can_write=Mock(return_value=True),
        is_recording_enabled=True,
        is_recording=True,
        use_global=True,
        is_privacy_on=False,
        recording_settings=SimpleNamespace(mode=SimpleNamespace(value="never")),
        get_ptz_presets=AsyncMock(return_value=[SimpleNamespace(name="Path", slot=3)]),
        get_snapshot=AsyncMock(return_value=b"frame"),
        stats=SimpleNamespace(
            video=SimpleNamespace(
                earliest_recording_start=datetime.fromtimestamp(10, UTC),
            )
        ),
    )
    nvr = SimpleNamespace(
        display_name="NVR",
        global_camera_settings=SimpleNamespace(
            recording_settings=SimpleNamespace(mode=SimpleNamespace(value="always"))
        ),
        version="7.4",
        storage_stats=SimpleNamespace(capacity=timedelta(days=20)),
        system_info=SimpleNamespace(
            storage=SimpleNamespace(
                size=2048,
                available=1024,
                devices=[SimpleNamespace(model="Drive", size=2048, healthy=True)],
            )
        ),
    )
    api = SimpleNamespace(
        is_public_only=False,
        is_api_key_set=lambda: True,
        private_api_path="/local/",
        bootstrap=SimpleNamespace(
            get_device_from_mac={"mac": camera}.get,
            cameras={camera.id: camera},
            auth_user=object(),
            nvr=nvr,
        ),
        ptz_goto_preset_public=AsyncMock(),
        api_request_raw=AsyncMock(),
        api_request_obj=AsyncMock(return_value=_LENS),
        api_request_list=AsyncMock(return_value=[]),
        request=AsyncMock(),
        get_event=AsyncMock(return_value=SimpleNamespace(camera_id="camera1")),
        get_event_thumbnail=AsyncMock(return_value=b"image"),
    )
    entry.runtime_data = SimpleNamespace(api=api)
    async_setup_protect(hass)
    yield SimpleNamespace(api=api, camera=camera, entry=entry)
    entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def test_catalog_uses_effective_recording_and_groups_channels(
    hass, protect, hass_ws_client
):
    client = await hass_ws_client(hass)
    result = (await request(client, "cameras"))["result"]
    (camera,) = result["cameras"]
    assert camera["entityId"] == _CAMERA
    assert [c["quality"] for c in camera["channels"]] == ["high", "low", "package"]
    assert camera["globalSettings"] and camera["recordingMode"] == "always"
    assert camera["firstMs"] == 10000 and "lastMs" not in camera
    assert camera["ptz"] and camera["talk"]
    assert result["identities"]
    (nvr,) = result["recorders"]
    assert nvr["drives"][0]["healthy"] and nvr["capacitySeconds"] == 20 * 86400
    protect.camera.get_ptz_presets.assert_not_called()
    protect.api.api_request_list.assert_not_called()
    hass.states.async_set(_CAMERA, "unavailable")
    assert (await request(client, "cameras"))["result"]["cameras"][0][
        "entityId"
    ] == "camera.substream"


async def test_private_api_is_optional(hass, protect, hass_ws_client):
    client = await hass_ws_client(hass)
    protect.api.is_public_only = True
    del protect.api.bootstrap
    result = (await request(client, "cameras"))["result"]
    assert not result["recorders"]
    (camera,) = result["cameras"]
    assert not camera["media"] and not camera["ptz"] and not camera["talk"]
    assert (await request(client, "camera", entityId=_CAMERA))["result"]["controls"]
    assert not (await request(client, "events", **_QUERY))["success"]
    protect.api.api_request_list.assert_not_called()


async def test_read_only_access(
    hass, protect, hass_ws_client, hass_read_only_access_token
):
    client = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    catalog = (await request(client, "cameras"))["result"]
    assert not catalog["recorders"] and not catalog["identities"]
    assert not catalog["cameras"][0]["talk"]
    detail = (await request(client, "camera", entityId=_CAMERA))["result"]
    assert not detail["manualPtz"] and not detail["manualZoom"]
    assert not detail["ptzCenter"]
    assert not (await request(client, "control", entityId=_CAMERA, direction="left"))[
        "success"
    ]
    protect.api.api_request_raw.assert_not_called()
    assert not detail["presets"]
    assert not any(c["enabled"] for c in detail["controls"])
    assert not (await request(client, "control", entityId=_CAMERA, slot=-1))["success"]
    protect.api.ptz_goto_preset_public.assert_not_called()
    protect.api.api_request_list.return_value = [_raw()]
    (event,) = (await request(client, "events", **_QUERY))["result"]["events"]
    assert (
        event["matches"] == []
        and "Riley" not in str(event)
        and "ABC123" not in str(event)
    )


async def test_detection_sources_are_readable_but_never_controls(
    hass, protect, hass_ws_client
):
    client = await hass_ws_client(hass)
    detail = (await request(client, "camera", entityId=_CAMERA))["result"]
    assert {s["key"]: s["entityId"] for s in detail["signals"]} == {
        "person": "binary_sensor.entry_person",
        "motion": "binary_sensor.entry_motion",
    }
    assert not (
        await request(
            client,
            "control",
            entityId=_CAMERA,
            controlId="binary_sensor.entry_person",
            value="off",
        )
    )["success"]
    assert hass.states.get("binary_sensor.entry_person").state == "on"


async def test_settings_follow_entity_subscription(hass, protect, hass_ws_client):
    client = await hass_ws_client(hass)
    entity = "switch.private"
    subscription = next(_IDS)
    await client.send_json(
        {"id": subscription, "type": "subscribe_entities", "entity_ids": [entity]}
    )
    assert (await client.receive_json())["success"]
    assert (await client.receive_json())["event"]["a"][entity]["s"] == "off"

    for value in ("unavailable", "unknown", "on"):
        hass.states.async_set(entity, value)
        event = await client.receive_json()
        assert event["id"] == subscription
        assert event["event"]["c"][entity]["+"]["s"] == value
        detail = (await request(client, "camera", entityId=_CAMERA))["result"]
        controls = {item["entityId"]: item for item in detail["controls"]}
        if value == "on":
            assert controls[entity]["value"] == value
        else:
            assert entity not in controls
            assert not (
                await request(
                    client, "control", entityId=_CAMERA, controlId=entity, value="on"
                )
            )["success"]


async def test_controls_validate_permissions_targets_and_values(
    hass, protect, hass_ws_client
):
    client = await hass_ws_client(hass)
    detail = (await request(client, "camera", entityId=_CAMERA))["result"]
    assert detail["presets"] == [{"slot": 3, "name": "Path"}]
    controls = {item["key"]: item for item in detail["controls"]}
    assert "ssh_enabled" not in controls
    assert controls["speaker"]["value"] == "60"
    assert not controls["tracking_person"]["enabled"]
    for slot in (-1, 3):
        assert (await request(client, "control", entityId=_CAMERA, slot=slot))[
            "success"
        ]
        protect.api.ptz_goto_preset_public.assert_awaited_with("camera1", slot=slot)
    for data in (
        {"slot": 5},
        {"direction": "stop"},
        {"centerX": 0},
        {"centerY": 0},
        {"centerX": -1, "centerY": 500},
        {"centerX": 500, "centerY": 1001},
        {"centerX": True, "centerY": 500},
        {"centerX": 500, "centerY": 1.5},
        {"centerX": 100, "centerY": 400, "direction": "left"},
        {"centerX": 100, "centerY": 400, "slot": -1},
        {"direction": "up", "slot": -1},
        {"direction": "up", "controlId": "number.zoom", "value": "20"},
        {"direction": "left", "speed": 100},
        {"slot": -1, "controlId": "number.zoom", "value": "20"},
        {"controlId": "switch.unsafe", "value": "on"},
        {"controlId": "switch.tracking", "value": "on"},
        {"controlId": "select.patrol", "value": "Patio"},
        {"controlId": "number.zoom", "value": "101"},
        {"controlId": "number.zoom", "value": "32"},
        {"controlId": "number.zoom", "value": "nan"},
        {"controlId": "switch.other", "value": "on"},
    ):
        assert not (await request(client, "control", entityId=_CAMERA, **data))[
            "success"
        ]
    assert protect.api.ptz_goto_preset_public.await_count == 2


@pytest.mark.parametrize(
    ("target", "value", "service", "args"),
    [
        ("switch.private", "on", "turn_on", {}),
        ("select.patrol", "Garden", "select_option", {"option": "Garden"}),
        ("select.patrol", "stop", "select_option", {"option": "stop"}),
        ("media_player.speaker", "45", "volume_set", {"volume_level": 0.45}),
        ("number.zoom", "40", "set_value", {"value": 40}),
    ],
)
async def test_action_preserves_ha_context(
    hass, protect, hass_ws_client, hass_admin_user, *, target, value, service, args
):
    client = await hass_ws_client(hass)
    calls = []

    async def record(call):
        calls.append(call)

    hass.services.async_register(target.split(".")[0], service, record)
    reply = await request(
        client, "control", entityId=_CAMERA, controlId=target, value=value
    )
    assert reply["success"]
    (call,) = calls
    assert call.data == {**args, "entity_id": target}
    assert call.context.user_id == hass_admin_user.id


def _raw(**data):
    return {
        "id": "event1",
        "camera": "camera1",
        "type": "smartDetectZone",
        "start": 1000,
        "end": 1500,
        "thumbnail": "e-event1",
        "smartDetectTypes": ["person"],
        "metadata": {
            "detectedThumbnails": [
                {"type": "face", "group": {"matchedName": "Riley", "confidence": 98}},
                {"type": "vehicle", "name": "ABC123"},
            ]
        },
        **data,
    }


async def test_history_is_paged_and_scoped(hass, protect, hass_ws_client):
    client = await hass_ws_client(hass)
    protect.api.api_request_list.return_value = [
        _raw(camera="unknown"),
        _raw(),
        _raw(start=3000),
        _raw(id="../untrusted"),
    ]
    reply = await request(client, "events", limit=4, offset=4, filter="face", **_QUERY)
    page = reply["result"]
    assert page["nextOffset"] == 8
    (event,) = page["events"]
    assert event["labels"] == ["person", "face", "vehicle", "licensePlate"]
    assert [item["name"] for item in event["matches"]] == ["Riley", "ABC123"]
    params = protect.api.api_request_list.await_args.kwargs["params"]
    assert params["cameras"] == ["camera1"] and params["limit"] == 4
    assert params["offset"] == 4 and params["end"] == 2999
    assert params["types"] and "metadata" not in event
    empty = (await request(client, "events", filter="ring", **_QUERY))["result"]
    assert empty == {"events": [], "nextOffset": None}


async def test_match_details_use_recorder_labels_and_valid_frame_times(
    hass, protect, hass_ws_client
):
    client = await hass_ws_client(hass)
    protect.api.api_request_list.return_value = [
        _raw(
            metadata={
                "detectedThumbnails": [
                    {
                        "type": "vehicle",
                        "name": "Family car",
                        "clockBestWall": 1250,
                        "group": {"matchedName": "AB 123", "confidence": 81},
                    },
                    {
                        "type": "face",
                        "clockBestWall": 1500,
                        "confidence": 90,
                        "group": {
                            "name": "Kai",
                            "matchedName": "KAI",
                            "confidence": 400,
                        },
                    },
                    {"type": "person", "group": {"matchedName": "  "}},
                    {"type": "vehicle", "name": "CD 789", "clockBestWall": 980},
                ]
            }
        ),
        _raw(type=["unexpected"]),
    ]
    reply = await request(client, "events", **_QUERY)
    (event,) = reply["result"]["events"]
    assert event["matches"] == [
        {
            "type": "licensePlate",
            "name": "AB 123",
            "alias": "Family car",
            "atMs": 1250,
            "confidence": 81,
        },
        {"type": "face", "name": "KAI", "confidence": None},
        {"type": "licensePlate", "name": "CD 789", "confidence": None},
    ]
    assert not (await request(client, "control", entityId=_CAMERA, slot=True))[
        "success"
    ]


async def test_lost_permission_and_invalid_ranges(hass, protect, hass_ws_client):
    client = await hass_ws_client(hass)
    for invalid in (
        {"entityIds": ["camera.unrelated"]},
        {"entityIds": ["camera.parcels"]},
        {"limit": 101},
        {"limit": True},
        {"offset": False},
        {"startMs": True},
        {"endMs": 500},
        {"endMs": 40 * 86400000},
        {"offset": -1},
    ):
        assert not (await request(client, "events", **(_QUERY | invalid)))["success"]
    protect.camera.can_read_media.return_value = False
    protect.camera.can_write.return_value = False
    result = (await request(client, "cameras"))["result"]["cameras"][0]
    assert not result["media"] and not result["writable"] and "firstMs" not in result
    assert not (await request(client, "events", **_QUERY))["success"]
    assert not (await request(client, "control", entityId=_CAMERA, slot=3))["success"]
    protect.api.api_request_list.assert_not_called()


async def test_isolated_failures(hass, protect, hass_ws_client, caplog):
    client = await hass_ws_client(hass)
    protect.camera.get_ptz_presets.side_effect = ValueError("private-url")
    detail = (await request(client, "camera", entityId=_CAMERA))["result"]
    assert detail["presetsUnavailable"] and detail["controls"]
    protect.api.api_request_list.side_effect = RuntimeError("private-url")
    result = await request(client, "events", **_QUERY)
    assert result["error"]["code"] == "unavailable"
    assert "private-url" not in str(result) and "private-url" not in caplog.text


def _video(status=200, size=10):
    async def chunks(_):
        yield b"01234"
        yield b"56789"

    return SimpleNamespace(
        status=status,
        content_length=size,
        content_type="video/mp4",
        content=SimpleNamespace(iter_chunked=chunks),
        close=Mock(),
    )


@pytest.mark.parametrize(
    ("header", "status", "data", "content_range"),
    [
        (None, 200, b"0123456789", None),
        ("bytes=0-1", 206, b"01", "bytes 0-1/10"),
        ("bytes=4-7", 206, b"4567", "bytes 4-7/10"),
        ("bytes=-3", 206, b"789", "bytes 7-9/10"),
        ("bytes=8-", 206, b"89", "bytes 8-9/10"),
        ("bytes=12-", 416, None, "bytes */10"),
    ],
)
async def test_clip_ranges(
    protect, hass_client, *, header, status, data, content_range
):
    client = await hass_client()
    protect.api.request.return_value = upstream = _video()
    response = await client.get(
        f"{_PATH}/video/{_CAMERA}/10/1000", headers={"Range": header} if header else {}
    )
    assert response.status == status
    assert response.headers.get("Content-Range") == content_range
    if data is not None:
        assert await response.read() == data
        assert response.content_type == "video/mp4"
        assert response.headers["Cache-Control"] == "private, no-store"
    upstream.close.assert_called_once()
    protect.api.request.assert_awaited_once_with(
        "get",
        "/local/video/export",
        auto_close=False,
        timeout=0,
        allow_redirects=False,
        require_auth=True,
        params={"camera": "camera1", "channel": 0, "start": 10, "end": 1000},
    )


async def test_player_probes_with_head(protect, hass_client):
    client = await hass_client()
    protect.api.request.return_value = upstream = _video()
    response = await client.head(f"{_PATH}/video/{_CAMERA}/10/1000")
    assert response.status == 200 and response.content_length == 10
    assert response.headers["Accept-Ranges"] == "bytes"
    assert not await response.read()
    upstream.close.assert_called_once()


@pytest.mark.parametrize(
    ("header", "limit", "status", "data"),
    [
        ("bytes=0-1", 10, 206, b"01"),
        ("bytes=5-", 10, 206, b"56789"),
        ("bytes=-3", 10, 206, b"789"),
        ("bytes=11-", 10, 416, None),
        ("bytes=1-3", 9, 507, None),
    ],
)
async def test_seek_chunked_export_and_release(
    hass, protect, hass_client, *, header, limit, status, data
):
    client = await hass_client()
    protect.api.request.return_value = upstream = _video(size=None)
    closed = asyncio.Event()
    upstream.close.side_effect = closed.set
    spool = await hass.async_add_executor_job(TemporaryFile)
    with (
        patch(
            "custom_components.hombee.protect.media.TemporaryFile", return_value=spool
        ),
        patch("custom_components.hombee.protect.media._MAX_SEEK_BYTES", limit),
    ):
        response = await client.get(
            f"{_PATH}/video/{_CAMERA}/10/1000", headers={"Range": header}
        )
        assert response.status == status
        if data:
            assert await response.read() == data
            assert response.headers["Content-Range"].endswith("/10")
    # The client may finish reading before the HTTP handler resumes from
    # closing the temporary file in HA's executor. Wait for its finalizer.
    await asyncio.wait_for(closed.wait(), timeout=5)
    assert spool.closed
    upstream.close.assert_called_once()


async def test_full_chunked_export_never_staged(protect, hass_client):
    client = await hass_client()
    protect.api.request.return_value = upstream = _video(size=None)
    with patch("custom_components.hombee.protect.media.TemporaryFile") as spool:
        response = await client.get(f"{_PATH}/video/{_CAMERA}/10/1000")
        assert response.status == 200
        assert await response.read() == b"0123456789"
        spool.assert_not_called()
    upstream.close.assert_called_once()


async def test_media_access_revoked_while_preparing_clip(protect, hass_client):
    client = await hass_client()
    upstream = _video()

    async def revoke(*_args, **_kwargs):
        protect.camera.can_read_media.return_value = False
        return upstream

    protect.api.request.side_effect = revoke
    response = await client.get(f"{_PATH}/video/{_CAMERA}/10/1000")
    assert response.status == 404
    upstream.close.assert_called_once()


async def test_media_rechecks_access_and_ownership(protect, hass_client):
    client = await hass_client()
    thumb = f"{_PATH}/thumbnail/{_CAMERA}/event1"
    frame = f"{_PATH}/snapshot/{_CAMERA}/1500"
    video = f"{_PATH}/video/{_CAMERA}/10/1000"
    assert await (await client.get(thumb)).read() == b"image"
    assert await (await client.get(frame)).read() == b"frame"
    protect.camera.get_snapshot.assert_awaited_with(
        width=768, dt=datetime.fromtimestamp(1.5, UTC)
    )
    protect.api.get_event.return_value.camera_id = "other"
    assert (await client.get(thumb)).status == 404
    protect.api.get_event_thumbnail.assert_awaited_once()
    for times in ("1/360001", "20/10", "0/100", "text/200"):
        assert (await client.get(f"{_PATH}/video/{_CAMERA}/{times}")).status == 400
    protect.api.request.assert_not_called()
    protect.api.request.return_value = unavailable = _video(status=404)
    assert (await client.get(video)).status == 404
    unavailable.close.assert_called_once()
    protect.camera.can_read_media.return_value = False
    for url in (thumb, frame, video):
        assert (await client.get(url)).status == 404
    protect.api.request.assert_awaited_once()
    protect.camera.get_snapshot.assert_awaited_once()


async def test_auth_required(protect, hass_client_no_auth):
    client = await hass_client_no_auth()
    assert (await client.get(f"{_PATH}/video/{_CAMERA}/100/500")).status == 401
    assert (await client.post(f"{_PATH}/talk/{_CAMERA}", data=b"ab")).status == 401
    protect.api.request.assert_not_called()


async def test_bounded_voice_and_cleanup(hass, protect, hass_client):
    client = await hass_client()
    url = f"{_PATH}/talk/{_CAMERA}"
    pcm = bytes(3200)
    files = []
    stream = SimpleNamespace(is_running=False, run_until_complete=AsyncMock())

    def check_file(path):
        files.append(Path(path))
        with wave.open(path, "rb") as wav:
            assert wav.getparams()[:4] == (1, 2, 16000, 1600)
            assert wav.readframes(1600) == pcm

    async def create(path):
        await hass.async_add_executor_job(check_file, path)
        return stream

    protect.camera.create_talkback_stream = AsyncMock(side_effect=create)
    for payload in ("not audio", b"!", bytes(400000)):
        assert (await client.post(url, data=payload)).status == 400
    protect.camera.create_talkback_stream.assert_not_called()
    assert (await client.post(url, data=pcm)).status == 204
    stream.run_until_complete.assert_awaited_once()
    stream.run_until_complete.side_effect = ValueError()
    assert (await client.post(url, data=pcm)).status == 502
    assert len(files) == 2 and not any(path.exists() for path in files)
    protect.camera.can_write.return_value = False
    assert (await client.post(url, data=pcm)).status == 404
    assert len(files) == 2


async def test_playback_signed_by_ha_is_bound_to_camera_and_user(
    hass,
    protect,
    hass_ws_client,
    hass_client_no_auth,
    hass_read_only_access_token,
    *,
    hass_read_only_user,
):
    assert await async_setup_component(hass, "auth", {})
    ws = await hass_ws_client(hass, access_token=hass_read_only_access_token)
    path = f"{_PATH}/video/{_CAMERA}/10/1000?download=1"
    await ws.send_json(
        {"id": next(_IDS), "type": "auth/sign_path", "path": path, "expires": 600}
    )
    signed = (await ws.receive_json())["result"]["path"]
    client = await hass_client_no_auth()
    assert (await client.get(path)).status == 401
    assert (await client.get(signed.replace("/1000?", "/2000?"))).status == 401
    protect.api.request.return_value = _video()
    with patch(
        "custom_components.hombee.protect.media.resolve", wraps=resolve
    ) as lookup:
        response = await client.get(signed)
        assert lookup.call_args.args[1] is hass_read_only_user
    assert response.status == 200
    assert response.headers["Content-Disposition"].startswith("attachment")
    assert await response.read() == b"0123456789"
    protect.camera.can_read_media.return_value = False
    assert (await client.get(signed)).status == 404
    protect.api.request.assert_awaited_once()


async def test_partial_bootstrap_does_not_hide_working_cameras(
    hass, protect, hass_ws_client
):
    client = await hass_ws_client(hass)
    protect.api.bootstrap.nvr.system_info.storage = None
    other = MockConfigEntry(domain=_DOMAIN, state=ConfigEntryState.LOADED)
    other.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id,
        identifiers={(_DOMAIN, "other")},
    )
    entity = er.async_get(hass).async_get_or_create(
        "camera", _DOMAIN, "other_0", config_entry=other, device_id=device.id
    )
    hass.states.async_set(entity.entity_id, "idle")
    other.runtime_data = SimpleNamespace(
        api=SimpleNamespace(is_public_only=False, bootstrap=None)
    )
    result = (await request(client, "cameras"))["result"]
    other.mock_state(hass, ConfigEntryState.NOT_LOADED)
    assert not result["recorders"]
    assert [camera["entityId"] for camera in result["cameras"]] == [_CAMERA]


async def test_recheck_permission_after_network_wait(hass, protect, hass_ws_client):
    client = await hass_ws_client(hass)

    async def positions():
        protect.camera.can_write.return_value = False
        return [SimpleNamespace(name="Path", slot=3)]

    async def read_page(*args, **kwargs):
        protect.camera.can_read_media.return_value = False
        return [_raw()]

    protect.camera.get_ptz_presets.side_effect = positions
    assert not (await request(client, "control", entityId=_CAMERA, slot=3))["success"]
    protect.api.ptz_goto_preset_public.assert_not_called()
    protect.api.api_request_list.side_effect = read_page
    assert not (await request(client, "events", **_QUERY))["success"]


async def test_unknown_optional_detection_data_keeps_events(
    hass, protect, hass_ws_client
):
    client = await hass_ws_client(hass)
    protect.api.api_request_list.return_value = [
        _raw(smartDetectTypes=True, metadata={"detectedThumbnails": {}})
    ]
    (event,) = (await request(client, "events", **_QUERY))["result"]["events"]
    assert event["labels"] == event["matches"] == []


async def test_local_recording_and_manual_ptz_without_public_key(
    hass, protect, hass_ws_client
):
    client = await hass_ws_client(hass)
    protect.camera.stats.video.recording_end = datetime.fromtimestamp(110, UTC)
    protect.camera.stats.video.recording_end_lq = datetime.fromtimestamp(130, UTC)
    protect.camera.use_global = False
    protect.api.is_api_key_set = lambda: False
    (camera,) = (await request(client, "cameras"))["result"]["cameras"]
    assert camera["recordingMode"] == "never" and not camera["ptz"]
    assert camera["lastMs"] == 130000
    detail = (await request(client, "camera", entityId=_CAMERA))["result"]
    assert detail["manualPtz"] and detail["manualZoom"]
    assert detail["ptzCenter"]
    protect.camera.get_ptz_presets.assert_not_called()
    for direction, pan, tilt in (
        ("left", -500, 0),
        ("right", 500, 0),
        ("up", 0, 500),
        ("down", 0, -500),
    ):
        result = await request(client, "control", entityId=_CAMERA, direction=direction)
        assert result["success"]
        protect.api.api_request_raw.assert_awaited_once_with(
            "cameras/camera1/move",
            method="post",
            json={
                "type": "relative",
                "payload": {
                    "panPos": pan,
                    "tiltPos": tilt,
                    "panSpeed": 50,
                    "tiltSpeed": 50,
                },
            },
        )
        protect.api.api_request_raw.reset_mock()


@pytest.mark.parametrize(("x", "y"), [(250, 500), (500, 700), (0, 1000), (820, 130)])
async def test_center_in_current_frame(hass, protect, hass_ws_client, *, x, y):
    client = await hass_ws_client(hass)
    result = await request(client, "control", entityId=_CAMERA, centerX=x, centerY=y)
    assert result["success"]
    protect.api.api_request_raw.assert_awaited_once_with(
        "cameras/camera1/move",
        method="post",
        json={"type": "center", "payload": {"x": x, "y": y}},
    )


@pytest.mark.parametrize(
    "command", [{"direction": "left"}, {"centerX": 200, "centerY": 0}]
)
async def test_failed_pan_is_not_replayed(hass, protect, hass_ws_client, *, command):
    client = await hass_ws_client(hass)
    protect.api.api_request_raw.side_effect = TimeoutError("private-url")
    result = await request(client, "control", entityId=_CAMERA, **command)
    assert not result["success"]
    assert result["error"] == {"code": "unavailable", "message": "Protect unavailable"}
    protect.api.api_request_raw.assert_awaited_once()


@pytest.mark.parametrize(
    ("direction", "current", "expected"),
    [
        ("zoomIn", 110, 160),
        ("zoomOut", 110, 60),
        ("zoomIn", 505, 510),
        ("zoomOut", 25, 10),
    ],
)
async def test_zoom_uses_native_range(
    hass, protect, hass_ws_client, *, direction, current, expected
):
    client = await hass_ws_client(hass)
    protect.api.api_request_obj.side_effect = [_LENS, {"steps": {"zoom": current}}]
    assert (await request(client, "control", entityId=_CAMERA, direction=direction))[
        "success"
    ]
    assert [call.args[0] for call in protect.api.api_request_obj.await_args_list] == [
        "cameras/camera1",
        "cameras/camera1/ptz/position",
    ]
    protect.api.api_request_raw.assert_awaited_once_with(
        "cameras/camera1/move",
        method="post",
        json={"type": "zoom", "payload": {"zoomPos": expected, "zoomSpeed": 50}},
    )


async def test_manual_ptz_rechecks_access_and_capabilities(
    hass, protect, hass_ws_client
):
    client = await hass_ws_client(hass)

    async def lookup(path):
        if path.endswith("/position"):
            protect.camera.can_write.return_value = False
            return {"steps": {"zoom": 100}}
        return _LENS

    protect.api.api_request_obj.side_effect = lookup
    assert not (
        await request(client, "control", entityId=_CAMERA, direction="zoomOut")
    )["success"]
    protect.camera.can_write.return_value = True
    protect.api.api_request_obj.side_effect = RuntimeError("private-url")
    detail = (await request(client, "camera", entityId=_CAMERA))["result"]
    assert detail["manualPtz"] and not detail["manualZoom"]
    assert not (await request(client, "control", entityId=_CAMERA, direction="zoomIn"))[
        "success"
    ]
    assert not (
        await request(client, "control", entityId="camera.parcels", direction="up")
    )["success"]
    protect.camera.feature_flags.is_ptz = False
    assert not (
        await request(client, "control", entityId=_CAMERA, centerX=5, centerY=10)
    )["success"]
    assert not (await request(client, "control", entityId=_CAMERA, direction="up"))[
        "success"
    ]
    protect.camera.feature_flags.is_ptz = True
    hass.states.async_set(_CAMERA, "unavailable")
    assert not (await request(client, "control", entityId=_CAMERA, direction="up"))[
        "success"
    ]
    protect.api.is_public_only = True
    hass.states.async_set(_CAMERA, "idle")
    assert not (await request(client, "control", entityId=_CAMERA, direction="up"))[
        "success"
    ]
    protect.api.api_request_raw.assert_not_called()


async def test_live_lease_rechecks_read_and_privacy(hass, protect, hass_ws_client):
    client = await hass_ws_client(hass)
    hass.data["hombee"] = {"media_token": "x" * 36}
    session = Mock()
    response = AsyncMock()
    response.status = 200
    cipher = AESGCM(hashlib.sha256(b"x" * 36).digest())

    async def reply():
        body = session.post.call_args.kwargs["data"]
        assert b"nvr" not in body
        payload = json.loads(cipher.decrypt(body[:12], body[12:], b"request"))
        assert payload["source"] == "rtsps://nvr/live"
        assert payload["audio"] is True
        result = json.dumps(
            {"lease": "viewer", "sdp": "answer", "source": "nvr"}
        ).encode()
        nonce = b"y" * 12
        return nonce + cipher.encrypt(nonce, result, b"response" + body[:12])

    response.read.side_effect = reply
    session.post.return_value.__aenter__ = AsyncMock(return_value=response)
    session.post.return_value.__aexit__ = AsyncMock(return_value=False)
    module = "custom_components.hombee.protect.gateway"
    with (
        patch(f"{module}.async_get_clientsession", return_value=session),
        patch(f"{module}.async_get_stream_source", return_value="rtsps://nvr/live"),
    ):
        result = await request(
            client, "live", entityId=_CAMERA, action="local", sdp="offer", audio=True
        )
        assert result["result"] == {
            "available": True,
            "lease": "viewer",
            "sdp": "answer",
        }
        protect.camera.is_privacy_on = True
        denied = await request(
            client, "live", entityId=_CAMERA, action="renew", lease="viewer"
        )
        assert denied["error"]["code"] == "not_found"
        protect.camera.is_privacy_on = False
        protect.camera.can_read_media.return_value = False
        denied = await request(client, "live", entityId=_CAMERA, action="remote")
        assert denied["error"]["code"] == "not_found"
        session.post.assert_called_once()


async def test_gateway_installs_only_on_request(hass, protect, hass_ws_client):
    client = await hass_ws_client(hass)
    store = AsyncMock()
    addons = AsyncMock()
    supervisor = SimpleNamespace(store=store, addons=addons)
    repo = SimpleNamespace(source="https://github.com/hombee/hacs", slug="abcdef")
    store.repositories_list.side_effect = [[], [], [], [repo], [repo]]
    store.addon_info.side_effect = [
        SimpleNamespace(installed=False),
        SimpleNamespace(installed=True),
    ]
    info = SimpleNamespace(state="stopped", options={})
    addons.addon_info.return_value = info
    hass.data["hombee"] = {
        "doorbells": SimpleNamespace(data={"pairing": {"configured": True}})
    }
    hass.config.components.add("hassio")
    with patch(
        "custom_components.hombee.protect.gateway._supervisor", return_value=supervisor
    ):
        assert (await request(client, "gateway"))["result"]["status"] == "install"
        store.add_repository.assert_not_awaited()
        result = await request(client, "gateway", install=True)
        assert result["result"]["status"] == "installing"
        assert await hass.data["hombee"]["media_install"]
        store.install_addon.assert_awaited_once_with("abcdef_hombee_media")
        addons.start_addon.assert_awaited_once_with("abcdef_hombee_media")
        options = addons.set_addon_options.await_args.args[1]
        assert options.boot == "auto"
        assert len(options.config["token"]) >= 32
        info.options = options.config
        info.state = "started"
        assert (await request(client, "gateway"))["result"]["status"] == "ready"


def _profiles(hass, protect):
    public = SimpleNamespace(
        id=protect.camera.id,
        mac="mac",
        hardware_stream_qualities=lambda: ["high", "medium", "low", "package"],
        rtsps_streams=SimpleNamespace(get_active_stream_qualities=lambda: ["high"]),
    )
    protect.camera.mac = public.mac
    protect.camera.is_third_party_camera = False
    data = protect.entry.runtime_data
    data.disable_stream = False
    data.channels_signal = "discover"
    data.get_public_cameras = lambda: [(public, protect.camera)]
    data.get_rtsps_streams = lambda _: public.rtsps_streams
    protect.api.get_camera_rtsps_streams = AsyncMock(
        side_effect=[
            public.rtsps_streams,
            SimpleNamespace(
                get_active_stream_qualities=public.hardware_stream_qualities
            ),
        ]
    )
    protect.api.create_camera_rtsps_streams = AsyncMock()
    registry = er.async_get(hass)
    registry.async_update_entity(
        "camera.substream", disabled_by=er.RegistryEntryDisabler.INTEGRATION
    )
    registry.async_update_entity(
        "camera.parcels", disabled_by=er.RegistryEntryDisabler.USER
    )
    return public


async def test_media_install_activates_missing_profiles_and_discovers_entities(
    hass, protect
):

    public = _profiles(hass, protect)
    registry = er.async_get(hass)
    module = "custom_components.hombee.protect.gateway"
    with (
        patch(f"{module}._supervisor"),
        patch(f"{module}._install", new_callable=AsyncMock),
        patch(
            "custom_components.hombee.protect.profiles.async_dispatcher_send"
        ) as send,
    ):
        assert await _configure(hass)
        send.assert_called_once_with(hass, "discover", public)
        medium = registry.async_get_or_create(
            "camera",
            _DOMAIN,
            "mac_1",
            config_entry=protect.entry,
            disabled_by=er.RegistryEntryDisabler.INTEGRATION,
        )
        await _sync_profiles(hass, installed=True)
        assert not registry.async_get(medium.entity_id).disabled
        assert not registry.async_get("camera.substream").disabled
        assert (
            registry.async_get("camera.parcels").disabled_by
            is er.RegistryEntryDisabler.USER
        )
        protect.api.create_camera_rtsps_streams.assert_awaited_once_with(
            public.id, ["medium", "low", "package"]
        )


async def test_existing_media_only_activates_after_install_and_respects_privacy(
    hass, protect
):
    public = _profiles(hass, protect)
    hass.config.components.add("hassio")
    store = AsyncMock()
    store.repositories_list.return_value = [
        SimpleNamespace(source="https://github.com/hombee/hacs", slug="abc")
    ]
    info = SimpleNamespace(installed=False)
    store.addon_info.return_value = info
    with patch(
        "custom_components.hombee.protect.gateway._supervisor",
        return_value=SimpleNamespace(store=store),
    ):
        await _sync_profiles(hass)
        info.installed = True
        protect.camera.is_privacy_on = True
        await _sync_profiles(hass)
        protect.camera.is_privacy_on = False
        protect.entry.runtime_data.disable_stream = True
        await _sync_profiles(hass)
        protect.api.get_camera_rtsps_streams.assert_not_called()
        protect.entry.runtime_data.disable_stream = False
        await _sync_profiles(hass)
        protect.api.create_camera_rtsps_streams.assert_awaited_once_with(
            public.id, ["medium", "low", "package"]
        )


@pytest.mark.parametrize(
    ("stage", "expected"),
    [
        ("codec", "codec"),
        ("rtsp_describe", "rtsp_describe"),
        ("rtsps://private", "gateway"),
    ],
)
async def test_gateway_only_reports_known_stages(
    hass, protect, hass_ws_client, stage, expected
):
    client = await hass_ws_client(hass)
    hass.data["hombee"] = {"media_token": "x" * 36}
    session = Mock()
    response = SimpleNamespace(status=503, headers={"X-Hombee-Media-Error": stage})
    session.post.return_value.__aenter__ = AsyncMock(return_value=response)
    session.post.return_value.__aexit__ = AsyncMock(return_value=False)
    module = "custom_components.hombee.protect.gateway"
    with (
        patch(f"{module}.async_get_clientsession", return_value=session),
        patch(f"{module}.async_get_stream_source", return_value="rtsps://nvr/live"),
    ):
        result = await request(
            client, "live", entityId=_CAMERA, action="local", sdp="offer"
        )
        assert result["error"]["message"] == f"Media unavailable ({expected})"


async def test_supervisor_install_triggers_profile_discovery(hass, protect):
    public = _profiles(hass, protect)
    await hass.async_block_till_done()
    hass.config.components.add("hassio")
    store = AsyncMock()
    store.repositories_list.return_value = [
        SimpleNamespace(source="https://github.com/hombee/hacs", slug="abc")
    ]
    store.addon_info.return_value = SimpleNamespace(installed=True)
    with patch(
        "custom_components.hombee.protect.gateway._supervisor",
        return_value=SimpleNamespace(store=store),
    ):
        for suffix in ("version", "running"):
            er.async_get(hass).async_get_or_create(
                "sensor", "hassio", f"abc_hombee_media_{suffix}"
            )
        await hass.async_block_till_done()
        async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=2))
        await hass.async_block_till_done()
        store.addon_info.assert_awaited_once_with("abc_hombee_media")
        protect.api.create_camera_rtsps_streams.assert_awaited_once_with(
            public.id, ["medium", "low", "package"]
        )


async def test_failed_refresh_preserves_working_urls_and_other_cameras(hass, protect):
    public = _profiles(hass, protect)
    data = protect.entry.runtime_data
    before = public.rtsps_streams
    other = SimpleNamespace(**vars(public))
    other.id = "second"
    other.mac = "second"
    other_device = SimpleNamespace(**vars(protect.camera))
    other_device.mac = other.mac
    data.get_public_cameras = lambda: [(public, protect.camera), (other, other_device)]
    data.get_rtsps_streams = lambda key: (
        public if key == public.id else other
    ).rtsps_streams
    complete = SimpleNamespace(
        get_active_stream_qualities=public.hardware_stream_qualities
    )
    protect.api.get_camera_rtsps_streams.side_effect = [
        before,
        TimeoutError(),
        before,
        complete,
    ]

    def write_partial(camera_id, _tiers):
        if camera_id == public.id:
            public.rtsps_streams = SimpleNamespace(
                get_active_stream_qualities=lambda: ["low"]
            )

    protect.api.create_camera_rtsps_streams.side_effect = write_partial
    await _sync_profiles(hass, installed=True)
    assert public.rtsps_streams is before
    assert other.rtsps_streams is complete
    assert protect.api.create_camera_rtsps_streams.await_count == 2


async def test_public_only_connected_camera_enables_all_main_tiers(hass, protect):
    public = _profiles(hass, protect)
    public.hardware_stream_qualities = lambda: ["high", "medium", "low"]
    public.state = "DISCONNECTED"
    protect.api.is_public_only = True
    protect.entry.runtime_data.get_public_cameras = lambda: [(public, None)]
    await _sync_profiles(hass, installed=True)
    protect.api.get_camera_rtsps_streams.assert_not_called()
    public.state = "CONNECTED"
    await _sync_profiles(hass, installed=True)
    protect.api.create_camera_rtsps_streams.assert_awaited_once_with(
        public.id, ["medium", "low"]
    )
    assert not er.async_get(hass).async_get("camera.substream").disabled
