"""One recoverable, operator-initiated change to HR314 or HR316 at a time."""

from homeassistant.exceptions import HomeAssistantError

from ..modbus_client import HombeeAirModbusError
from ..registers import REGISTERS_BY_KEY
from .fan_pressure import CEILING, PRESSURE_ALARMS, test_permitted
from .ventilation import continuous_fan_speeds, fan_bounds


def minimum_key(side):
    return f"min_{side}_fan_set_value"


def can_reduce(side, raw, sample, options, target):
    """Preview the next command with all independent operating limits intact."""
    if not 15 <= target < CEILING:
        return False
    simulated = {**raw, minimum_key(side): target}
    bounds = fan_bounds(simulated, f"{side}_fan", options)
    if not bounds or not bounds[0] <= target <= bounds[1]:
        return False
    preview = {**sample, f"{side}_fan_min": target}
    supply, exhaust = continuous_fan_speeds(preview)
    return (supply if side == "supply" else exhaust) == target


class FanCommission:
    """Persist only the unconfirmed step. Never replay a reduction on startup."""

    def __init__(self, control):
        self.control = control
        self.pending = None

    def load(self, row):
        if row is None:
            return
        if not (
            isinstance(row, dict)
            and isinstance(row.get("side"), str)
            and row["side"] in PRESSURE_ALARMS
            and type(row.get("target")) is int
            and 15 <= row["target"] < CEILING
        ):
            raise HomeAssistantError("Invalid pending fan test")
        self.pending = {"side": row["side"], "target": row["target"]}

    async def _write(self, key, value):
        control = self.control
        await control.runtime.client.async_write(REGISTERS_BY_KEY[key], value)
        if (await control.read([key]))[key] != value:
            raise HombeeAirModbusError("Unconfirmed fan minimum")
        await control.runtime.slow.async_refresh()
        control.next_cycle = 0

    async def _clear(self):
        previous, self.pending = self.pending, None
        try:
            await self.control.save()
        except BaseException:
            self.pending = previous
            raise

    async def restore(self):
        """Restore the last confirmed minimum only while we own the trial."""
        if not self.pending:
            return
        side, target = self.pending["side"], self.pending["target"]
        key = minimum_key(side)
        maximum = f"max_{side}_fan_set_value"
        fresh = await self.control.read([key, maximum])
        if fresh[key] == target:
            bank = self.control.fan_minimum.banks[side]
            recover = max(target + 1, bank.minimum)
            if recover > fresh[maximum]:
                raise HomeAssistantError("Fan maximum changed during minimum test")
            await self._write(key, recover)
        await self._clear()

    async def step(self, raw, sample, writes) -> bool:
        control = self.control
        test = control.fan_minimum
        if self.pending:
            side, target = self.pending["side"], self.pending["target"]
            if raw[minimum_key(side)] != target:
                test.finish("inhibited")
                await self._clear()
                return False
            if test.confirmed.get(side) == target:
                await self._clear()
            elif not test.testing:
                await self.restore()
        if not test.reduce:
            return False
        side, value = test.side, test.target
        key = minimum_key(side)
        fan = f"{side}_fan_manual_override"
        if (
            self.pending
            or raw[key] != value
            or control.last_decision.get("pump_on")
            or control.last_decision.get(fan) != value
            or not can_reduce(side, raw, sample, control.entry.options, value - 1)
        ):
            test.finish("limited")
            return False
        self.pending = {"side": side, "target": value - 1}
        # Journal I/O can span a PLC scan. Recheck ownership and permits.
        # Until the first write, any change to the floor belongs to the panel.
        try:
            await control.save()
            live, sample = await control.verify(raw, fan, value)
        except BaseException:
            await self._clear()
            raise
        if (
            live[key] != value
            or not test_permitted(live, sample, control.owned, side, value)
            or not can_reduce(side, live, sample, control.entry.options, value - 1)
        ):
            await self._clear()
            test.finish("inhibited")
            return False
        await self._write(key, value - 1)
        writes[key] = value - 1
        test.target = value - 1
        test.reduce = False
        return True
