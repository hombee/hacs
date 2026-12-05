"""Turn-scoped cloud requests and content-free operational diagnostics."""

from __future__ import annotations

import logging
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from time import monotonic, time
from typing import Any
from uuid import uuid4

from aiohttp import ClientError, ClientTimeout
from homeassistant.components import persistent_notification
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .assist_device_notices import DeviceNotices, NoticeTarget, VoiceNotice

_LOGGER = logging.getLogger(__name__)


class ActionOutcome(StrEnum):
    """Evidence Home Assistant has for a potentially mutating tool call."""

    NOT_DISPATCHED = "not_dispatched"
    UNKNOWN = "unknown"
    CONFIRMED = "confirmed"


class AssistRequestError(HomeAssistantError):
    """Keep the backend failure code and the stage that produced it."""

    def __init__(self, code: str, stage: str) -> None:
        super().__init__(
            "Hombee Voice could not complete this request. Check Pro configuration."
        )
        self.code = code
        self.stage = stage


@dataclass
class _Turn:
    id: str
    started: float = field(default_factory=monotonic)
    actions: dict[str, ActionOutcome] = field(default_factory=dict)
    expires_at: float = 0
    failed: bool = False
    conversation_started: bool = False
    closed: bool = False
    notice_target: NoticeTarget | None = None
    notice_queued: bool = False
    live: Any = None


_TURN: ContextVar[_Turn | None] = ContextVar("hombee_assist_turn", default=None)


class HombeeAssistClient:
    """Carry one reservation through the native pipeline task and its TTS task."""

    def __init__(self, hass, entry) -> None:
        self.hass = hass
        self.entry = entry
        self.diagnostic: dict[str, Any] | None = None
        self.voice_chats = {}
        self.audio_replies = {}
        self.active_voice = set()
        self.notices = DeviceNotices(hass, entry)

    async def end_voice_chat(self, key):
        """Release the held gateway session when the local follow-up window closes."""
        data = self.entry.data
        url = f"{data['gatewayUrl']}/api/assist/instances/{data['instanceId']}/live"
        # A disconnected satellite also expires on the gateway's idle timer.
        with suppress(ClientError, TimeoutError):
            async with async_get_clientsession(self.hass).delete(
                url,
                headers={
                    "Authorization": f"Bearer {data['token']}",
                    "X-Hombee-Live-Session": key,
                },
                timeout=ClientTimeout(total=2),
                allow_redirects=False,
            ):
                pass

    async def begin_voice(self, target):
        return await self._begin(force=True, notice_target=target)

    def current_voice(self):
        turn = _TURN.get()
        return (
            turn.live
            if turn and not turn.closed and turn.live in self.active_voice
            else None
        )

    async def begin_conversation(self) -> None:
        """A follow-up is a new turn, even when it shares a conversation ID."""
        current = _TURN.get()
        await self._begin(force=current is not None and current.conversation_started)
        if current := _TURN.get():
            current.conversation_started = True

    def can_execute_tools(self) -> bool:
        """Native actions must still belong to a live, reserved voice turn."""
        current = _TURN.get()
        return bool(
            current
            and not current.closed
            and not current.failed
            and current.expires_at > time()
        )

    @property
    def actions(self) -> dict[str, ActionOutcome]:
        """Retain tool outcomes through turn cleanup and playback."""
        turn = _TURN.get()
        return turn.actions if turn else {}

    def log_voice_outcome(
        self, code: str, stage: str, *, failed: bool, record_diagnostic: bool = True
    ) -> None:
        """Log phase and counts without recording any voice or tool content."""
        turn = _TURN.get()
        if turn is None:
            return
        outcomes = list(turn.actions.values())
        log = _LOGGER.warning if failed else _LOGGER.info
        log(
            "Hombee Voice turn: turn_id=%s phase=%s code=%s confirmed=%d "
            "unknown=%d not_dispatched=%d",
            turn.id,
            stage,
            code,
            outcomes.count(ActionOutcome.CONFIRMED),
            outcomes.count(ActionOutcome.UNKNOWN),
            outcomes.count(ActionOutcome.NOT_DISPATCHED),
        )
        if failed and record_diagnostic:
            self._record_diagnostic(code, stage, turn.started, turn.id)

    def _record_diagnostic(self, code, stage, started, support_id) -> None:
        self.diagnostic = {
            "code": code,
            "stage": stage,
            "durationMs": round((monotonic() - started) * 1000),
            "occurredAt": datetime.now(UTC).isoformat(),
            "supportId": support_id,
        }
        persistent_notification.async_create(
            self.hass,
            f"Open Pro configuration in Hombee for usage, subscription status "
            f"and connection repair. Code: {code}. "
            f"Support reference: {support_id}.",
            title="Hombee Voice needs attention",
            notification_id="hombee_voice",
        )

    async def _begin(self, *, force=False, notice_target=None) -> _Turn:
        current = _TURN.get()
        if not force and current and not current.closed:
            if current.failed or current.expires_at <= time():
                raise HomeAssistantError("This voice turn could not be completed.")
            return current
        current = _Turn(str(uuid4()), notice_target=notice_target)
        _TURN.set(current)
        try:
            result = await self._send("turn", {}, current.id)
            current.expires_at = result["expiresAt"] / 1000
        except HomeAssistantError, KeyError, TypeError:
            current.failed = True
            raise
        return current

    async def finish(self, turn=None) -> None:
        """Release unused capacity; ambiguous in-flight costs stay reserved."""
        current = turn or _TURN.get()
        if current is None or current.closed:
            return
        current.closed = True
        # The backend also expires unused capacity after five minutes.
        with suppress(HomeAssistantError):
            await self._send("finish", {}, str(uuid4()), turn=current, diagnose=False)

    def set_notice_target(self, target: NoticeTarget | None) -> None:
        current = _TURN.get()
        if current is not None and current.notice_target is None:
            current.notice_target = target

    def play_notice(
        self, notice: VoiceNotice, target: NoticeTarget | None = None
    ) -> bool:
        current = _TURN.get()
        if current is None:
            return self.notices.play(target, notice)
        if current.notice_queued:
            return True
        current.notice_queued = self.notices.play(
            current.notice_target or target, notice
        )
        return current.notice_queued

    async def request(
        self, stage: str, payload: dict[str, Any], *, notice_target=None
    ) -> dict[str, Any]:
        """Reserve before recognition/actions and never retry provider writes."""
        current = await self._begin(
            force=stage == "transcription", notice_target=notice_target
        )
        try:
            result = await self._send(stage, payload, str(uuid4()), turn=current)
        except HomeAssistantError:
            current.failed = True
            await self.finish()
            raise
        if stage == "speech":
            await self.finish()
        return result

    async def _send(self, stage, payload, request_id, *, turn=None, diagnose=True):
        data = self.entry.data
        started = monotonic()
        support_id = request_id
        code = "connection_unavailable"
        try:
            if not data.get("token"):
                code = "not_associated"
                raise HomeAssistantError(
                    "Repair this instance in Hombee Pro configuration."
                )
            timeout = ClientTimeout(total=40)
            if stage == "conversation":
                remaining = turn.expires_at - time() if turn is not None else 0
                if remaining <= 0:
                    code = "turn_expired"
                    raise HomeAssistantError("This voice turn has expired.")
                # One request can include several cloud inferences and tool calls.
                # Disable aiohttp's deadline rounding so it stops by turn expiry.
                timeout = ClientTimeout(total=remaining, ceil_threshold=float("inf"))
            headers = {
                "Authorization": f"Bearer {data['token']}",
                "Idempotency-Key": request_id,
            }
            if turn is not None:
                headers["X-Hombee-Assist-Turn"] = turn.id
            url = (
                f"{data['gatewayUrl']}/api/assist/instances/"
                f"{data['instanceId']}/{stage}"
            )
            async with async_get_clientsession(self.hass).post(
                url,
                json=payload,
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
            ) as response:
                result = await response.json()
                if response.status != 200:
                    code = result.get("code", "assist_unavailable")
                    support_id = result.get("supportId", support_id)
                    raise HomeAssistantError(
                        result.get("message", "Hombee Voice is unavailable.")
                    )
                if diagnose:
                    self.diagnostic = None
                    persistent_notification.async_dismiss(self.hass, "hombee_voice")
                return result
        except (ClientError, TimeoutError, ValueError, HomeAssistantError) as error:
            if diagnose:
                self._record_diagnostic(code, stage, started, support_id)
            raise AssistRequestError(code, stage) from error
