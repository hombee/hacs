"""Single-zone building for offline closed-loop simulations."""

from dataclasses import dataclass
from math import exp

from custom_components.hombee.intelligence.plant import CP, DENSITY, Air
from custom_components.hombee.intelligence.psychrometrics import humidity_ratio


@dataclass(frozen=True)
class Zone:
    room: Air
    ppm: float
    volume: float = 500
    capacity: float = 4  # kWh/K, including building mass
    loss: float = 0.1  # kW/K

    def advance(self, out, outside, people, seconds):
        """Well-mixed house. Wet-room excess moisture goes straight to exhaust."""
        f = out.flow
        leak = max(0, -f.imbalance)
        dt = seconds / 3600
        delta = outside.t - self.room.t
        watts = (
            DENSITY
            * CP
            * (f.supply * (out.supply.t - self.room.t) + leak * delta)
            / 3.6
        )
        t = (
            self.room.t
            + (watts / 1000 + self.loss * delta + 0.075 * people) * dt / self.capacity
        )
        water = f.supply * (out.supply.w - self.room.w) + leak * (
            outside.w - self.room.w
        )
        w = self.room.w + (water + 50 * people / DENSITY) * dt / self.volume
        incoming = max(f.intake, f.wet)
        decay = exp(-incoming * dt / self.volume)
        source = 18000 * people
        rise = (
            source * (1 - decay) / incoming if incoming else source * dt / self.volume
        )
        ppm = 420 + (self.ppm - 420) * decay + rise
        return Zone(
            Air(t, min(w, humidity_ratio(t, 100))),
            ppm,
            self.volume,
            self.capacity,
            self.loss,
        )
