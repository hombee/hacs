"""Exercise uncertain and silent outcomes through the HA satellite pipeline."""

import asyncio
import json
import logging
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from aiohttp import ClientConnectionError, WSMsgType
from homeassistant.components import assist_pipeline, stt
from homeassistant.components.assist_pipeline import pipeline
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context
from pytest_homeassistant_custom_component.common import MockConfigEntry
from test_assist_turn import _add_voice_device

from custom_components.hombee.const import DOMAIN

_TRANSCRIPT = "Synthetic utterance kept out of diagnostics."
_ACCESS_POINTS = [f"light.fixture_ap_{index}" for index in range(4)]


class OutcomeSocket:
    def __init__(self, case):
        self.case = case
        self.frames = asyncio.Queue()
        self.frames.put_nowait({"ready": True})
        self.started = False

    async def send_bytes(self, _audio):
        if self.started:
            return
        self.started = True
        self.frames.put_nowait(
            {"transcription": {"text": _TRANSCRIPT, "finished": True}}
        )
        if self.case == "before_dispatch":
            self.frames.put_nowait(None)
        elif self.case == "non_action_silence":
            self.done()
        else:
            self.call("context", "home_context", {})

    def call(self, call_id, name, args):
        self.frames.put_nowait({"call": {"id": call_id, "name": name, "args": args}})

    def done(self):
        self.frames.put_nowait({"done": True, "ended": True})

    def native(self, call_id, entity_name):
        self.call(
            call_id,
            "call_home_tool",
            {"name": self.tool, "arguments": json.dumps({"name": entity_name})},
        )

    async def send_json(self, frame):
        if "id" not in frame:
            return
        if frame["id"] == "context":
            tools = json.loads(frame["response"]["page"])["tools"]
            self.tool = next(
                t["name"] for t in tools if t["name"].endswith("HassTurnOff")
            )
            self.native("first", "Fixture LEDs")
            return
        assert frame["id"] == "first", frame
        assert not frame["response"]["error"]
        if self.case == "ack_write_failed":
            raise ClientConnectionError("Fixture could not send HA result")
        if self.case == "after_ack":
            self.frames.put_nowait(None)
        elif self.case == "mixed":
            self.native("second", "Fixture pending")
            self.native("queued", "Fixture queued")
        elif self.case == "queued_cancelled":
            self.native("queued", "Fixture queued")
            self.frames.put_nowait({"cancelTools": ["queued"]})
            self.done()
        else:
            # Text without audio is also a clean completion once the gateway says done.
            if self.case == "text_only":
                self.frames.put_nowait({"spoken": "Fixture LEDs are off."})
            self.done()

    async def receive(self):
        frame = await self.frames.get()
        if frame is None:
            return SimpleNamespace(type=WSMsgType.CLOSE, data=None)
        return SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps(frame))

    async def close(self):
        pass


async def _microphone():
    yield bytes(6400)
    await asyncio.Event().wait()


async def _run_satellite(hass, aioclient_mock, caplog, case, *, language):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="assist",
        data={
            "entry_kind": "assist",
            "instanceId": "a" * 32,
            "gatewayUrl": "https://gateway.invalid",
            "token": "fixture-voice-token",
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    pipeline_id = entry.options["pipeline_id"]
    await pipeline.async_update_pipeline(
        hass,
        pipeline.async_get_pipeline(hass, pipeline_id),
        language=language,
        conversation_language=language,
        stt_language=language,
        tts_language=language,
    )
    gateway = f"https://gateway.invalid/api/assist/instances/{'a'*32}"
    aioclient_mock.post(gateway + "/turn", json={"expiresAt": 4070908800000})
    aioclient_mock.post(gateway + "/finish", json={"finished": True})

    names = {
        "light.fixture_led_group": "Fixture LEDs",
        "light.fixture_pending": "Fixture pending",
        "light.fixture_queued": "Fixture queued",
    }
    for entity_id, name in names.items():
        hass.states.async_set(entity_id, "on", {"friendly_name": name})
        async_expose_entity(hass, "conversation", entity_id, True)
    for entity_id in _ACCESS_POINTS:
        hass.states.async_set(entity_id, "on")

    notices = []
    satellite = _add_voice_device(hass, "fixture-voice", notices)
    actions = []
    socket = OutcomeSocket(case)
    release_service = asyncio.Event()

    async def turn_off(call):
        (entity_id,) = call.data["entity_id"]
        actions.append(entity_id)
        hass.states.async_set(entity_id, "off", {"friendly_name": names[entity_id]})
        if entity_id == "light.fixture_led_group":
            for led in _ACCESS_POINTS:
                hass.states.async_set(led, "off")
        if case == "unknown_dispatch":
            socket.frames.put_nowait(None)
            await release_service.wait()
        if case == "mixed" and entity_id == "light.fixture_pending":
            socket.frames.put_nowait({"cancelTools": ["second", "queued"]})
            socket.done()
            await release_service.wait()

    hass.services.async_register("light", "turn_off", turn_off)
    events = {}

    async def connect(_session, url, **_kwargs):
        assert url == gateway + "/live"
        return socket

    try:
        with (
            patch("aiohttp.ClientSession.ws_connect", new=connect),
            caplog.at_level(
                logging.INFO, logger="custom_components.hombee.assist_client"
            ),
        ):
            async with asyncio.timeout(5):
                await assist_pipeline.async_pipeline_from_audio_stream(
                    hass,
                    context=Context(),
                    event_callback=lambda event: events.update(
                        {event.type: event.data}
                    ),
                    pipeline_id=pipeline_id,
                    satellite_id=satellite,
                    stt_metadata=stt.SpeechMetadata(
                        language=language,
                        format=stt.AudioFormats.WAV,
                        codec=stt.AudioCodecs.PCM,
                        bit_rate=stt.AudioBitRates.BITRATE_16,
                        sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
                        channel=stt.AudioChannels.CHANNEL_MONO,
                    ),
                    stt_stream=_microphone(),
                    tts_audio_output={"preferred_format": "wav"},
                )
    finally:
        release_service.set()
    await hass.async_block_till_done()

    return entry, satellite, actions, notices, events


@dataclass(frozen=True, slots=True)
class OutcomeCase:
    name: str
    language: str
    dispatched: int
    counts: tuple[int, int, int]
    response_type: str
    code: str | None = None
    notice: str | None = None


@pytest.mark.parametrize(
    "case",
    [
        OutcomeCase("silent_action", "pl", 1, (1, 0, 0), "action_done"),
        OutcomeCase("text_only", "en", 1, (1, 0, 0), "action_done"),
        OutcomeCase("non_action_silence", "en", 0, (0, 0, 0), "query_answer"),
        OutcomeCase(
            "after_ack", "pl", 1, (1, 0, 0), "action_done", "voice_live_disconnected"
        ),
        OutcomeCase(
            "ack_write_failed",
            "en",
            1,
            (1, 0, 0),
            "action_done",
            "voice_live_disconnected",
        ),
        OutcomeCase(
            "unknown_dispatch",
            "pl",
            1,
            (0, 1, 0),
            "error",
            "voice_live_disconnected",
            "uncertain_pl",
        ),
        OutcomeCase(
            "before_dispatch",
            "en",
            0,
            (0, 0, 0),
            "error",
            "voice_live_disconnected",
            "retry_en",
        ),
        OutcomeCase(
            "mixed",
            "en",
            2,
            (1, 1, 1),
            "error",
            "voice_tool_outcome_unknown",
            "uncertain_en",
        ),
        OutcomeCase(
            "queued_cancelled",
            "pl",
            1,
            (1, 0, 1),
            "error",
            "voice_actions_not_dispatched",
        ),
    ],
    ids=lambda case: case.name,
)
async def test_satellite_uses_local_action_result(hass, aioclient_mock, caplog, case):
    entry, satellite, actions, notices, events = await _run_satellite(
        hass, aioclient_mock, caplog, case.name, language=case.language
    )
    assert len(actions) == case.dispatched
    assert "light.fixture_queued" not in actions
    assert {hass.states.get(led).state for led in _ACCESS_POINTS} == {
        "off" if case.dispatched else "on"
    }
    assert notices == ([(satellite, case.notice)] if case.notice else [])
    assert "tts-start" not in events
    response = events["intent-end"]["intent_output"]["response"]
    assert response["response_type"] == case.response_type
    assert not response["speech"]["plain"]["speech"]
    assert not entry.runtime_data.active_voice
    confirmed, unknown, not_dispatched = case.counts
    log = next(
        x.getMessage()
        for x in caplog.records
        if x.name == "custom_components.hombee.assist_client"
        and "Hombee Voice turn:" in x.getMessage()
    )
    assert f"code={case.code or 'voice_completed_silently'}" in log
    assert (
        f"confirmed={confirmed} unknown={unknown} not_dispatched={not_dispatched}"
        in log
    )
    assert _TRANSCRIPT not in log and "Fixture LEDs" not in log
    diagnostic = entry.runtime_data.diagnostic
    if case.code:
        assert diagnostic["code"] == case.code
        assert f"turn_id={diagnostic['supportId']} phase=conversation" in log
    else:
        assert diagnostic is None
