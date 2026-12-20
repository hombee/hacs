"""Paired PC1-PC3 overrides for the reversible pump sequencer."""

from . import bms, components

CHANNELS = ("coil", "pc1", "pc2", "pc3")


class PumpChangeover(bms.Changeover):
    """Use separate heating and cooling commands and the selected PC's feedback."""

    def __init__(self, unit, channel):
        super().__init__(unit)
        self.channel = channel
        self.commands = tuple(
            f"{name}_manual_override"
            for name in components.GROUPS[f"heat_pump_{channel[-1]}"]
        )
        self.relays = tuple(
            f"do_{channel}_{mode}_dout_val" for mode in ("com", "heat", "cool")
        )
        self.levels = tuple(f"{channel}_{mode}_req_final" for mode in ("heat", "cool"))
        self.enable = f"en_{channel}"
        self.extra = (*bms.EXTRA, *self.levels)
        self.points = (
            *bms.POINTS,
            *self.commands,
            *self.relays,
            *self.levels,
            self.enable,
        )

    def view(self, raw):
        """Project PC feedback for the sequencer only. Never write these aliases."""
        start, heat, cool = (raw[key] for key in self.relays)
        hot, cold = (raw[key] for key in self.levels)
        return {
            **raw,
            bms.COIL: max(raw[key] for key in self.commands),
            bms.START: start,
            bms.HEAT: heat,
            bms.COOL: cool,
            bms.OUTPUT: max(hot, cold) if min(hot, cold) >= 0 else -1,
        }

    def command(self):
        return self.commands[0 if self.direction else 1]

    def feedback_valid(self, raw, heat):
        opposite = int(heat)
        return (
            raw[self.enable] == 1
            and 0 <= raw[self.levels[int(not heat)]] <= 1000
            and raw[self.commands[opposite]] == 0
            and raw[self.levels[opposite]] == 0
            and super().feedback_valid(raw, heat)
        )

    def can_run(self, raw, heat, now=None, hvac_mode=None):
        return self.feedback_valid(raw, heat) and super().can_run(
            raw, heat, now, hvac_mode
        )

    async def take_over(self, raw, sample, plan, writes):
        if raw[self.enable] != 1:
            self.phase = "inhibited"
            return
        if any(raw[key] != components.AUTO for key in self.commands):
            self.phase = "manual"
            return
        if any(raw[k] not in choices for k, choices in bms.SELECTION.items()):
            raise ValueError("invalid_bms_configuration")
        self.journal = {k: [int(raw[k]), int(raw[k])] for k in bms.SELECTION}
        self.phase = "stopping"
        await self.stop(raw, writes)

    async def stop(self, raw, writes):
        """Journal both directions before the first write, stop active side first."""
        active = self.command() if self.direction is not None else None
        self.direction = self.run_since = self.off_since = self.start_since = None
        unit = self.unit
        missing = [key for key in self.commands if key not in unit.owned]
        if missing:
            if any(raw[key] != components.AUTO for key in missing):
                raise ValueError("pc_override_changed")
            pending = {key: [components.AUTO, 0, components.AUTO] for key in missing}
            await unit.save(pending=pending)
            unit.owned.update(pending)
        changed = False
        for key in sorted(self.commands, key=lambda k: (k != active, raw[k] != 100)):
            actual = (await unit.read([key]))[key]
            if actual not in unit.owned[key][1:]:
                # A manual edit on the other side must not strand our run command.
                changed = True
                continue
            if actual:
                await unit.journal_pump_stop(key, actual, writes)
                if (await unit.read([key]))[key] != actual:
                    changed = True
                    continue
                await unit.write(key, 0)
                writes[key] = 0
            unit.owned[key] = [components.AUTO, 0]
        await unit.save()
        await self.read()
        if changed:
            raise ValueError("pc_override_changed")
