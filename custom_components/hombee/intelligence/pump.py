"""Reversible coil priors for HR425. No compressor or backup enable commands."""

from dataclasses import dataclass
from math import exp

from ..const import FAST_SCAN_INTERVAL
from .model import clamp, valid
from .plant import CP, DENSITY, RATINGS, condition

AIR_KW = DENSITY * CP / 3600
LAG_SECONDS = {"air_to_water": 180.0, "air_to_air": 30.0}


def command_step(water):
    return 1 if water else 5


@dataclass(frozen=True, slots=True)
class Pump:
    kind: str
    heating: bool
    capacity: float
    flow: float
    low: float
    high: float
    initial: float
    band: float

    @property
    def lag(self):
        return LAG_SECONDS[self.kind]

    @property
    def direction(self):
        return 1 if self.heating else -1

    def cop(self, outside, load):
        """Bounded weather, lift and cycling priors, without a vendor map."""
        water = self.kind == "air_to_water"
        lift = load * self.capacity / (self.flow * AIR_KW)
        if self.heating:
            base = (4.1 if water else 4.3) + 0.085 * (outside - 7)
        else:
            base = (3.1 if water else 3.4) - 0.075 * (outside - 35)
        # Below the assumed modulation range, cycling reduces efficiency.
        part = 1 - 0.15 * max(0, 1 - load / 0.25)
        return clamp((base - 0.035 * max(0, lift - 8)) * part, 1.15, 6)

    def limit(self, mixed):
        # Reserve headroom for inertia, sensor quantisation and plant error.
        margin = 2 if self.kind == "air_to_water" else 1.5
        head = (self.high - mixed if self.heating else mixed - self.low) - margin
        return clamp(head * self.flow * AIR_KW / self.capacity, 0, 1)

    def demand(self, error, passive, coupling, mixed):
        """Feed forward envelope and ventilation losses, then correct zone error."""
        gain = 0.45 if self.kind == "air_to_water" else 0.62
        # Coast inside the comfort band when passive drift can be tolerated.
        # Start compensating earlier on a slow water circuit. Preserve the
        # full effect of free cooling/heating when it helps close the error.
        lead = 0.25 if self.kind == "air_to_water" else 0.12
        predicted = self.direction * (error - lead * passive)
        need = clamp((predicted / self.band - 0.25) / 0.65, 0, 1)
        if passive * self.direction < 0:
            passive *= need
        elif passive * self.direction > 0:
            # Give useful outdoor conditions time to close the gap.
            gain *= 0.7
        lift = (gain * error - passive) * self.direction
        # A saturated outlet is not proof of how much moisture a real coil
        # removes. Do not spend predicted condensation as extra duct headroom.
        fraction = lift * self.flow * AIR_KW / (coupling * self.capacity)
        return clamp(fraction, 0, self.limit(mixed))

    def advance(self, previous, command, load, seconds):
        """Integrate a slew-limited ramp followed by a constant command.

        The thermal response follows tau * dy/dt = command - y. Integrating
        the same equation gives mean delivery without stepping the horizon.
        """
        rate = command_step(self.kind == "air_to_water") / (
            100 * FAST_SCAN_INTERVAL.total_seconds()
        )
        duration = min(seconds, abs(load - command) / rate)
        slope = rate if load > command else -rate
        end = command + slope * duration
        offset = slope * self.lag
        ramp = end - offset + (previous - command + offset) * exp(-duration / self.lag)
        terminal = end + (ramp - end) * exp(-(seconds - duration) / self.lag)
        mean_command = end - 0.5 * (end - command) * duration / seconds
        mean = mean_command + self.lag * (previous - terminal) / seconds
        return (
            clamp(mean, 0, 1),
            clamp(terminal, 0, 1),
            clamp(mean_command, 0, 1),
            clamp(end, 0, 1),
        )

    def leaving(self, mixed, load):
        kw = self.direction * load * self.capacity
        return condition(mixed, kw, self.flow)


def configured_pump(sample, flow):
    kind = sample.get("coil_type")
    heating = sample.get("heating_season")
    low, high = sample.get("duct_min"), sample.get("duct_max")
    nominal = sample.get("nominal_air_flow_m3h")
    if (
        kind not in LAG_SECONDS
        or type(heating) is not bool
        or not valid(flow, 1, 100000)
        or not valid(nominal, 1, 100000)
        or not valid(low, 0.1, 70)
        or not valid(high, low + 1, 80)
    ):
        return None
    rating = RATINGS.get(sample.get("air_model"))
    if rating:
        capacity = rating.heat_kw if heating else rating.cool_kw
    else:
        capacity = nominal * AIR_KW * (11 if heating else 10)
    percent = sample.get("coil_percent")
    initial = percent / 100 if valid(percent, 0, 100) else 0
    return Pump(
        kind,
        heating,
        capacity,
        flow,
        low,
        high,
        initial,
        sample.get("comfort_band", 0.5),
    )


def live_demand(sample, plan, flow, outdoor):
    """Re-evaluate the first MPC action with fresh mixed air and duct feedback."""
    pump = configured_pump(sample, flow)
    if not pump:
        return None
    diag = plan.get("diagnostics", {})
    air = sample["temperature"]
    supply = sample["supply_temperature"]
    delta = outdoor.delta_t if outdoor else 0
    leak = outdoor.leak_t if outdoor else 0
    coupling = diag.get("supply_coupling", 0.055)
    passive = diag.get("passive_rate", 0) + coupling * (delta + leak)
    mixed = air + delta
    error = plan["temperature"] - air
    load = pump.demand(error, passive, coupling, mixed)
    # Back off early if measured lift exceeds the assumed full-load slope.
    # Do not let a measured headroom correction increase the planned load.
    head = pump.high - supply if pump.heating else supply - pump.low
    if head < 2:
        load = min(load, max(0, pump.initial - 0.05))
    return round(100 * load)
