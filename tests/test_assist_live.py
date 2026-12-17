"""Exercise live audio and follow-ups through HA's satellite entry point."""

import asyncio
import json
from contextlib import contextmanager, suppress
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import WSMsgType
from homeassistant.components import assist_pipeline, stt, tts
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hombee.assist_live import LiveChat, LiveTurn
from custom_components.hombee.const import DOMAIN


class VoiceSocket:
    def __init__(self, direct):
        self.direct = direct
        self.frames = asyncio.Queue()
        self.frames.put_nowait({"ready": True})
        self.sent = []
        self.called = False

    async def send_bytes(self, chunk):
        self.sent.append(chunk)
        if not self.called:
            self.called = True
            self.frames.put_nowait(
                {
                    "transcription": {
                        "text": "Turn on the kitchen lamp",
                        "finished": True,
                    }
                }
            )
            self.frames.put_nowait(
                {
                    "call": {
                        "name": "home_command" if self.direct else "home_context",
                        "id": "direct" if self.direct else "context",
                        "args": {},
                    }
                }
            )
            if not self.direct:
                self.frames.put_nowait(b"\x08\x01" * 1600)

    async def send_json(self, frame):
        if frame["id"] == "context":
            tools = json.loads(frame["response"]["page"])["tools"]
            name = next(t["name"] for t in tools if t["name"].endswith("HassTurnOn"))
            self.frames.put_nowait(
                {
                    "call": {
                        "id": "lamp",
                        "name": "call_home_tool",
                        "args": {
                            "name": name,
                            "arguments": json.dumps({"name": "Kitchen lamp"}),
                        },
                    }
                }
            )
            return
        if frame["id"] == "direct":
            assert frame["response"]["matched"]
        else:
            assert frame["id"] == "lamp"
            assert frame["response"]["error"] is False
        self.frames.put_nowait(b"\x10\x01" * 1600)
        self.frames.put_nowait({"spoken": "Kitchen lamp is on."})

    async def receive(self):
        frame = await self.frames.get()
        return SimpleNamespace(
            type=WSMsgType.BINARY if isinstance(frame, bytes) else WSMsgType.TEXT,
            data=frame if isinstance(frame, bytes) else json.dumps(frame),
        )

    async def close(self):
        pass


class ToolSocket(VoiceSocket):
    def __init__(self):
        super().__init__(direct=False)
        self.frames.get_nowait()
        self.responses = asyncio.Queue()

    async def send_json(self, frame):
        self.responses.put_nowait(frame)

    def call(self, call_id, name="home_context"):
        self.frames.put_nowait({"call": {"id": call_id, "name": name, "args": {}}})


def tool_turn(socket):
    async def finish(turn):
        turn.closed = True

    turn = SimpleNamespace(id="test-turn", closed=False, actions={})
    client = SimpleNamespace(
        can_execute_tools=lambda: not turn.closed,
        finish=finish,
        audio_replies={},
        active_voice=set(),
    )
    output = SimpleNamespace(start=lambda _source: None)
    live = LiveTurn(client, turn, LiveChat("synthetic"), socket, output)
    turn.live = live
    return live


async def test_parallel_lookups_keep_receiving_audio_and_cancel_by_id():
    socket = ToolSocket()
    live = tool_turn(socket)
    fast_started = asyncio.Event()
    cancelled_started = asyncio.Event()
    cancelled = asyncio.Event()
    allow_slow = asyncio.Event()
    calls = []
    spoken = asyncio.Queue()

    async def on_tool(call):
        call_id = call["id"]
        calls.append(call_id)
        if call_id == "slow":
            await allow_slow.wait()
        elif call_id == "fast":
            fast_started.set()
        else:
            cancelled_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return {"page": call_id}

    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        reply = group.create_task(live.reply(on_tool, spoken.put_nowait))
        socket.call("slow")
        socket.call("cancelled")
        socket.call("slow")
        socket.call("fast")
        await fast_started.wait()
        await cancelled_started.wait()
        assert await socket.responses.get() == {
            "id": "fast",
            "response": {"page": "fast"},
        }
        socket.frames.put_nowait(b"old")
        socket.frames.put_nowait({"spoken": "Still working."})
        assert await spoken.get() == "Still working."
        socket.frames.put_nowait({"interrupted": True})
        socket.frames.put_nowait(b"new")
        socket.frames.put_nowait({"cancelTools": ["cancelled"]})
        await cancelled.wait()
        allow_slow.set()
        assert await socket.responses.get() == {
            "id": "slow",
            "response": {"page": "slow"},
        }
        assert socket.responses.empty()
        assert live.audio.get_nowait() == b"new"
        socket.frames.put_nowait({"done": True, "ended": True})
        assert not await reply
    await live.close()
    assert calls == ["slow", "cancelled", "fast"]


async def test_teardown_cancels_active_and_queued_actions():
    socket = ToolSocket()
    live = tool_turn(socket)
    started = asyncio.Event()
    cancelled = asyncio.Event()
    calls = []

    async def on_tool(call):
        calls.append(call["id"])
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        reply = group.create_task(live.reply(on_tool, lambda _text: None))
        socket.call("first", "call_home_tool")
        socket.call("queued", "home_command")
        await started.wait()
        assert calls == ["first"]
        assert set(live.tool_tasks) == {"first", "queued"}
        reply.cancel()
        with suppress(asyncio.CancelledError):
            await reply
        await cancelled.wait()
    await live.close()
    assert calls == ["first"]
    assert not live.tool_tasks
    assert socket.responses.empty()


async def test_actions_preserve_order_through_async_dispatch():
    socket = ToolSocket()
    live = tool_turn(socket)
    allow_first = asyncio.Event()
    calls = asyncio.Queue()

    async def on_tool(call):
        calls.put_nowait(call["id"])
        if call["id"] == "first":
            await allow_first.wait()
        return {"ok": True}

    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        reply = group.create_task(live.reply(on_tool, lambda _text: None))
        socket.call("first", "home_command")
        socket.call("second", "call_home_tool")
        assert await calls.get() == "first"
        assert calls.empty()
        allow_first.set()
        assert (await socket.responses.get())["id"] == "first"
        assert await calls.get() == "second"
        assert (await socket.responses.get())["id"] == "second"
        socket.frames.put_nowait({"done": True, "ended": True})
        assert not await reply
    await live.close()


async def microphone():
    yield b"\x01\x01" * 3200
    await asyncio.Event().wait()


async def silent():
    yield bytes(3200)


async def assert_reply(hass, events):
    assert events["stt-start"]["audio_processing"]["requires_external_vad"] is False
    result = events["intent-end"]["intent_output"]
    assert result["continue_conversation"]
    assert result["response"]["speech"]["plain"]["speech"] == "Kitchen lamp is on."
    stream = tts.async_get_stream(hass, events["run-start"]["tts_output"]["token"])
    wav = b"".join([part async for part in stream.async_stream_result()])
    assert wav.startswith(b"RIFF") and b"\x10\x01" * 100 in wav


@contextmanager
def observe_live_playback():
    context_pending = asyncio.Event()
    interim_playback = asyncio.Event()
    playback = LiveTurn.playback
    execute_tool = LiveTurn.execute_tool

    async def delayed_context(live, call, on_tool):
        if call["name"] == "home_context":
            context_pending.set()
            await interim_playback.wait()
            assert not live.completed
        await execute_tool(live, call, on_tool)

    async def observed_playback(live):
        async for part in playback(live):
            if part.startswith(b"\x08\x01"):
                await context_pending.wait()
                interim_playback.set()
            if part.startswith(b"\x10\x01"):
                # Consume native samples before the gateway completes its response.
                live.socket.frames.put_nowait({"done": True, "ended": False})
            yield part

    with (
        patch.object(LiveTurn, "execute_tool", delayed_context),
        patch.object(LiveTurn, "playback", observed_playback),
    ):
        yield interim_playback


async def test_satellite_streams_audio_and_reuses_session(hass, ws_gateway):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="assist",
        data={
            "entry_kind": "assist",
            "instanceId": "a" * 32,
            "gatewayUrl": "https://hombee.app",
            "token": "test-voice",
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    base = f"wss://hombee.app/api/assist/instances/{'a'*32}"
    ws_gateway.reply(base + "/ws", "turn", body={"expiresAt": 4070908800000})
    ws_gateway.reply(base + "/ws", "finish", body={"finished": True})
    ws_gateway.reply(base + "/ws", "end-live", status=204)
    hass.states.async_set("light.kitchen", "off", {"friendly_name": "Kitchen lamp"})
    async_expose_entity(hass, "conversation", "light.kitchen", True)
    actions = []

    async def turn_on(call):
        actions.append(call)

    hass.services.async_register("light", "turn_on", turn_on)

    connections = []

    async def connect(_session, url, *, headers, **kwargs):
        assert url == base + "/live"
        socket = VoiceSocket(direct=not connections)
        connections.append((headers, socket))
        return socket

    async def run(chat_id, audio):
        events = []

        def receive(event):
            if event.type == "intent-end":
                assert any(e.data and e.data.get("tts_start_streaming") for e in events)
            events.append(event)

        async with asyncio.timeout(8):
            await assist_pipeline.async_pipeline_from_audio_stream(
                hass,
                context=Context(),
                event_callback=receive,
                pipeline_id=entry.options["pipeline_id"],
                conversation_id=chat_id,
                stt_metadata=stt.SpeechMetadata(
                    language="en",
                    format=stt.AudioFormats.WAV,
                    codec=stt.AudioCodecs.PCM,
                    bit_rate=stt.AudioBitRates.BITRATE_16,
                    sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
                    channel=stt.AudioChannels.CHANNEL_MONO,
                ),
                stt_stream=audio,
                tts_audio_output={"preferred_format": "wav"},
            )
        return {event.type: event.data for event in events}

    with (
        patch("aiohttp.ClientSession.ws_connect", new=connect),
        observe_live_playback() as interim_playback,
    ):
        first = await run(None, microphone())
        assert "error" not in first, first
        chat_id = first["run-start"]["conversation_id"]
        await assert_reply(hass, first)
        with patch("custom_components.hombee.assist_live.MicroVad") as vad:
            vad.return_value.Process10ms.return_value = 1
            second = await run(chat_id, microphone())
            assert "error" not in second, second
            await assert_reply(hass, second)
        idle = await run(chat_id, silent())
        assert idle["error"]["code"] == "stt-no-text-recognized"
    assert len(actions) == len(connections) == 2
    assert interim_playback.is_set()
    (first_headers, _), (second_headers, _) = connections
    assert (
        first_headers["X-Hombee-Live-Session"]
        == second_headers["X-Hombee-Live-Session"]
    )
    assert (
        first_headers["X-Hombee-Assist-Turn"] != second_headers["X-Hombee-Assist-Turn"]
    )
    assert [first_headers["X-Hombee-Resume"], second_headers["X-Hombee-Resume"]] == [
        "0",
        "1",
    ]
    assert [call["action"] for call in ws_gateway.calls] == [
        "turn",
        "finish",
    ] * 2 + ["end-live"]
    assert ws_gateway.calls[-1]["payload"] == {
        "session": first_headers["X-Hombee-Live-Session"]
    }
