"""Optional Supervisor adapter, loaded only on managed installations."""

import asyncio
import re
from contextlib import aclosing
from datetime import datetime

from aiohasupervisor import SupervisorError
from aiohasupervisor.models import LogFormat, LogsOptions, Plugin
from homeassistant.components.hassio.handler import get_supervisor_client

from .log_records import MAX_BYTES, MAX_LINES, Batch, redact


async def sources(hass) -> dict[str, str]:
    """Use only the system endpoints and currently installed apps."""
    client = get_supervisor_client(hass)
    try:
        apps = await client.addons.list()
    except SupervisorError:
        raise OSError from None
    return {
        "core": "Home Assistant",
        "host": "Host",
        "supervisor": "Supervisor",
        **{plugin.value: plugin.value.title() for plugin in Plugin},
        **{
            f"app:{app.slug}": redact(app.name)[:160] or app.slug
            for app in apps
            if re.fullmatch(r"[a-zA-Z0-9_-]{1,124}", app.slug)
        },
    }


async def boots(hass) -> dict[int, str]:
    """Fetch retained boots, including the current boot."""
    try:
        return await get_supervisor_client(hass).host.log_boots()
    except SupervisorError:
        raise OSError from None


async def _open(client, source: str, options: LogsOptions, boot: str | None):
    if source.startswith("app:"):
        return await client.addons.addon_logs(
            source.removeprefix("app:"), options, boot=boot
        )
    targets = {
        "core": client.homeassistant,
        "host": client.host,
        "supervisor": client.supervisor,
    }
    if source in targets:
        return await targets[source].logs(options, boot=boot)
    return await client.plugins.logs(Plugin(source), options, boot=boot)


async def read(
    hass, source: str, start: datetime, end: datetime, boot: str | None
) -> Batch | None:
    """Close each response even on cancellation, timeout or a local limit."""
    options = LogsOptions(
        format=LogFormat.TIMESTAMP,
        no_colors=True,
        range=f"realtime={start.timestamp():.6f}:{end.timestamp():.6f}:{MAX_LINES+1}",
    )
    batch = Batch([])
    size = 0
    try:
        async with (
            asyncio.timeout(6),
            aclosing(
                await _open(get_supervisor_client(hass), source, options, boot)
            ) as stream,
        ):
            async for line in stream:
                size += len(line.encode())
                if size > MAX_BYTES or len(batch.lines) >= MAX_LINES:
                    batch.incomplete = True
                    break
                batch.lines.append(line)
    except SupervisorError, OSError, ValueError:
        return None
    return batch
