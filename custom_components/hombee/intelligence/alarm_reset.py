"""One explicit operator request, one global HR62 pulse, no automatic retries."""

from homeassistant.exceptions import HomeAssistantError

from ..const import DOMAIN
from ..registers import REGISTERS_BY_KEY
from .fan_pressure import PRESSURE_ALARMS, pressure_contact_ok
from .inputs import ALARMS, OVERRIDES, panel_interlock

RESET = "alarm_reset_by_bms"
_PRESSURE = frozenset(PRESSURE_ALARMS.values())
_SUMMARY = "alarm_air_flw_sw"


def refused(reason):
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=reason)


async def _snapshot(control):
    runtime = control.runtime
    fresh = await control.read((*ALARMS, *OVERRIDES, RESET))
    await control.refresh_panel(force=True)
    live = {**control.raw(), **fresh}
    if (
        not runtime.fast.last_update_success
        or not runtime.slow.last_update_success
        or (runtime.panel and not runtime.panel.last_update_success)
        or panel_interlock(live)
        or fresh.get(RESET) != 0
        or any(fresh.get(k) not in (0, 1) for k in ALARMS)
    ):
        raise refused("reset_unsafe")
    return live, {k for k in ALARMS if fresh[k]}


async def reset_alarms(control):
    """Run under the controller lock. Never clear individual alarm bits."""
    live, alarms = await _snapshot(control)
    if not alarms:
        return
    if not alarms & _PRESSURE or alarms - _PRESSURE - {_SUMMARY}:
        raise refused("reset_unsafe")
    if control.has_control_journal:
        await control.handback("native_alarm")
        control.require_handback()
        live, current = await _snapshot(control)
        if current != alarms:
            raise refused("reset_unsafe")
    if (
        live.get("panel_UnitWorkPermit") != 1
        or any(
            key in alarms and not pressure_contact_ok(live, side)
            for side, key in PRESSURE_ALARMS.items()
        )
        or any(live.get(k) != 101 for k in OVERRIDES)
        or control.blocked()
    ):
        raise refused("reset_unsafe")
    client = control.runtime.client
    register = REGISTERS_BY_KEY[RESET]
    try:
        # Await the high edge first. The paced writer coalesces pending writes.
        await client.async_write(register, 1)
    finally:
        await client.async_write(register, 0)
    await control.runtime.fast.async_refresh()
    await control.runtime.slow.async_refresh()
    _, remaining = await _snapshot(control)
    if remaining:
        raise refused("reset_failed")
