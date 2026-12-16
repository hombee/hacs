"""Bound multi-step conversation transport by the reserved turn's expiry."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.hombee.assist_client import HombeeAssistClient, _Turn
from custom_components.hombee.backend import Reply


def _client(hass):
    return HombeeAssistClient(
        hass,
        SimpleNamespace(
            data={
                "token": "test-token",
                "gatewayUrl": "https://hombee.app",
                "instanceId": "a" * 32,
            }
        ),
    )


@pytest.mark.parametrize(
    ("stage", "remaining", "expected"),
    [
        ("conversation", 240, 240),
        ("conversation", 0.25, 0.25),
        ("speech", 240, 40),
        ("transcription", 240, 40),
        ("turn", 240, 40),
        ("finish", 240, 40),
    ],
)
async def test_transport_deadlines_follow_turn_lifetime_only_for_conversation(
    hass, stage, remaining, expected
):
    client = _client(hass)
    request = AsyncMock(return_value=Reply(200, {"ok": True}))
    with (
        patch("custom_components.hombee.assist_client.time", return_value=1000),
        patch("custom_components.hombee.backend.Endpoint.request", new=request),
    ):
        assert await client._send(
            stage, {}, "request-1", turn=_Turn("turn-1", expires_at=1000 + remaining)
        ) == {"ok": True}
    request.assert_awaited_once()
    assert request.await_args.kwargs["deadline_seconds"] == expected
    assert request.await_args.kwargs["request_id"] == "request-1"
    assert request.await_args.kwargs["turn"] == "turn-1"


@pytest.mark.parametrize("remaining", [0, -1])
async def test_expired_conversation_never_opens_transport(hass, remaining):
    client = _client(hass)
    request = AsyncMock()
    with (
        patch("custom_components.hombee.assist_client.time", return_value=1000),
        patch("custom_components.hombee.backend.Endpoint.request", new=request),
        pytest.raises(HomeAssistantError),
    ):
        await client._send(
            "conversation",
            {},
            "request-1",
            turn=_Turn("turn-1", expires_at=1000 + remaining),
        )
    request.assert_not_awaited()
    assert client.diagnostic["code"] == "turn_expired"


async def test_conversation_transport_timeout_releases_turn_without_retry(hass):
    client = _client(hass)
    request = AsyncMock(side_effect=TimeoutError)
    with (
        patch("custom_components.hombee.assist_client.time", return_value=1000),
        patch("custom_components.hombee.backend.Endpoint.request", new=request),
        patch.object(client, "_begin", return_value=_Turn("turn-1", expires_at=1200)),
        patch.object(client, "finish", new=AsyncMock()) as finish,
        pytest.raises(HomeAssistantError),
    ):
        await client.request("conversation", {"messages": []})
    request.assert_awaited_once()
    finish.assert_awaited_once()


@pytest.mark.parametrize(
    ("turn", "expected"),
    [
        (None, False),
        (_Turn("turn-1", expires_at=1001), True),
        (_Turn("turn-1", expires_at=1000), False),
        (_Turn("turn-1", expires_at=1001, failed=True), False),
        (_Turn("turn-1", expires_at=1001, closed=True), False),
    ],
)
def test_native_execution_requires_a_live_reserved_turn(hass, turn, expected):
    with (
        patch("custom_components.hombee.assist_client._TURN") as current,
        patch("custom_components.hombee.assist_client.time", return_value=1000),
    ):
        current.get.return_value = turn
        assert _client(hass).can_execute_tools() is expected
