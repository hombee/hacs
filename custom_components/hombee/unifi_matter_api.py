"""Handle the UniFi Network v2 Matter queue over HA's existing site session."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

from aiounifi.errors import (
    AiounifiException,
    AuthenticationRateLimitError,
    EndpointNotFound,
    Forbidden,
    LoginRequired,
    NoPermission,
    Unauthorized,
)
from aiounifi.models.api import ApiRequestV2

_TRAFFIC = logging.getLogger("aiounifi.interfaces.connectivity")
_NODES = "/matter/nodes"
_PENDING = {"QUEUED", "COMMISSIONING", "PROVISIONING", "UNVERIFIED"}
_DUPLICATES = {
    "api.err.MatterNodeAlreadyQueued",
    "api.err.MatterNodeStillCommissioning",
    "api.err.MatterNodeStillPaired",
}
_NODE_ERRORS = {
    "api.err.MatterSetupCodeInvalid",
    "api.err.MatterAddressInvalid",
    "api.err.MatterCommissioningWindowNotOpened",
}
_FAILURES = {
    "MATTER_CONTROLLER_UNREACHABLE",
    "COMMISSIONING_REJECTED",
    "COMMISSIONING_TIMED_OUT",
    "NO_SETUP_CODE",
}


def traffic_logging():
    """aiounifi debug logging includes setup codes in both requests and replies."""
    return _TRAFFIC.isEnabledFor(logging.DEBUG)


@dataclass(frozen=True)
class Result:
    """Only allowlisted descriptions may reach HA logs and diagnostics."""

    status: str
    reason: str = ""
    stop: bool = False
    retry: bool = False


def _error_code(error):
    # aiounifi may attach the entire reply, including the manual code.
    body = error.args[0] if error.args else None
    if isinstance(body, dict):
        for key in ("message", "errorCode", "code"):
            value = body.get(key)
            if isinstance(value, str) and value.startswith("api.err.Matter"):
                return value
    return None


def _http_status(error):
    if error.args and isinstance(error.args[0], dict):
        for key in ("status", "statusCode"):
            value = error.args[0].get(key)
            if isinstance(value, int) and 400 <= value <= 599:
                return value
    # Only extract the status field from the client's transport message.
    match = re.match(r"Call \S+ received ([45][0-9]{2})\b", str(error))
    return int(match[1]) if match else None


def _failure(error):
    code = _error_code(error)
    if code in _DUPLICATES:
        return Result("already_submitted", code, retry=True)
    if code in _NODE_ERRORS:
        return Result("rejected", code)
    if code == "api.err.MatterControllerUnavailable":
        return Result("rejected", code, stop=True, retry=True)

    return _transport_failure(error)


def _transport_failure(error):
    status = _http_status(error)
    reason = type(error).__name__
    if status:
        reason += f" HTTP {status}"
    if status in (401, 403, 404) or isinstance(
        error, (Forbidden, LoginRequired, Unauthorized, NoPermission, EndpointNotFound)
    ):
        return Result("rejected", reason, stop=True)
    if status == 429 or isinstance(error, AuthenticationRateLimitError):
        return Result("rejected", reason, stop=True, retry=True)
    if status in (400, 422):
        return Result("rejected", reason)
    # Lost replies, including a 5xx from a proxy, do not prove rejection.
    return Result("uncertain", reason, stop=True, retry=True)


async def inventory(hub):
    """Read the inventory, rejecting unrelated or malformed response bodies."""
    if traffic_logging():
        return Result("paused", "traffic_logging", stop=True)
    try:
        async with asyncio.timeout(15):
            reply = await hub.api.request(ApiRequestV2(method="get", path=_NODES))
    except (AiounifiException, OSError) as error:
        return _failure(error)
    rows = reply.get("data") if isinstance(reply, dict) else None
    if not isinstance(rows, list) or not all(
        isinstance(row, dict) and isinstance(row.get("status"), str) for row in rows
    ):
        return Result("unsupported", "invalid_inventory", stop=True)
    return rows


def _outcome(row):
    status = row.get("status")
    if not isinstance(status, str):
        return None
    if status in _PENDING or status == "COMMISSIONED":
        return Result(status.lower(), retry=status in _PENDING)
    if status == "FAILED":
        reason = row.get("error_code")
        if not isinstance(reason, str) or reason not in _FAILURES:
            reason = "unknown_failure"
        offline = reason == "MATTER_CONTROLLER_UNREACHABLE"
        return Result("rejected", reason, stop=offline, retry=offline)
    return None


async def submit(hub, code):
    """Queue once. Some versions acknowledge the write without a node body."""
    if traffic_logging():
        return Result("rejected", "traffic_logging", stop=True)
    try:
        async with asyncio.timeout(30):
            reply = await hub.api.request(
                ApiRequestV2(method="post", path=_NODES, data={"setup_code": code})
            )
    except (AiounifiException, OSError) as error:
        return _failure(error)
    rows = reply.get("data") if isinstance(reply, dict) else None
    node_id = None
    if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict):
        if outcome := _outcome(rows[0]):
            return outcome
        node_id = rows[0].get("node_id")

    # Network's own client refreshes the queue after success. HA and UniFi
    # assign different node IDs. Never infer identity from queue position.
    current = await inventory(hub)
    if isinstance(current, Result):
        return Result(
            "uncertain", f"readback {current.reason}", stop=True, retry=current.retry
        )
    matches = [
        row
        for row in current
        if row.get("setup_code") == code
        or (type(node_id) is int and row.get("node_id") == node_id)
    ]
    if len(matches) == 1 and (outcome := _outcome(matches[0])):
        return outcome
    return Result("unconfirmed", "no_unique_match", retry=True)
