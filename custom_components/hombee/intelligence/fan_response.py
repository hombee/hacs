"""Short-lived thermal evidence for live fan commands, independent of pump permits."""

from dataclasses import dataclass, field

from .airflow import SUPPLY, fan
from .model import clamp, valid
from .pump import AIR_KW, configured_pump
from .thermal_response import ThermalResponse

# Allow for delayed probes and the time needed to accelerate through several
# bounded fan steps. Water circuits have a much longer transport lag.
_LOOKAHEAD = {"air_to_air": 20, "air_to_water": 60}


@dataclass(slots=True)
class FanResponse:
    """Track one uninterrupted startup and its subsequent confirmed run."""

    basis: tuple | None = None
    stamp: float = 0
    temperature: float = 0
    fraction: float = 0
    guard_until: float = 0
    thermal: ThermalResponse = field(default_factory=ThermalResponse)

    def reset(self):
        self.thermal.reset()
        self.basis = None
        self.guard_until = 0

    def load(self, sample, channel, state, *, isolated=True):
        """Return a conservative fraction for fan sizing, never a pump command."""
        if state not in ("starting", "running"):
            self.reset()
            return 0.0 if state == "idle" else 1.0

        speed = sample.get("supply_speed")
        bank = fan(sample, SUPPLY)
        flow = bank.flow(speed)
        pump = configured_pump(sample, flow)
        supply = sample.get("supply_temperature")
        inlet = sample.get("coil_inlet_temperature")
        measured = valid(inlet, -40, 70)
        if not measured:
            inlet = sample.get("temperature")
        if (
            pump is None
            or not valid(speed, 1, 100)
            or not valid(supply, pump.low, pump.high)
            or not valid(inlet, pump.low, pump.high)
            or not valid(
                sample.get("coil_heat_kw" if pump.heating else "coil_cool_kw"),
                0.01,
                1000,
            )
        ):
            self.reset()
            return 1.0

        basis = (
            channel,
            pump.kind,
            pump.heating,
            pump.capacity,
            pump.rated_flow,
            pump.low,
            pump.high,
            bank.source,
            sample.get("supply_meter_source"),
            measured,
            sample.get("supply_fan_curve"),
        )
        dt = sample["now"] - self.stamp
        continuous = self.basis == basis and 0 < dt <= 25
        rise = pump.direction * (supply - self.temperature) if continuous else 0
        self.basis, self.stamp, self.temperature = basis, sample["now"], supply
        # Sensible heat only. A room probe and projected flow are less certain
        # than a dedicated inlet probe and meter. Reserve extra delivery there.
        lift = pump.direction * (supply - inlet)
        observed = sensible = clamp(flow * AIR_KW * lift / pump.capacity, 0, 1)
        if continuous:
            # Follow increases immediately. Let old peaks decay with coil lag.
            _, residual, *_ = pump.advance(self.fraction, 0, dt)
            observed = max(observed, residual)
        self.fraction = observed
        margin = pump.high - supply if pump.heating else supply - pump.low
        if not continuous:
            self.thermal.reset()
            self.guard_until = 0
            # A fresh start has a known initial condition. An unknown
            # running coil after a telemetry gap may already be at full load.
            if state != "starting":
                return 1.0
        # A higher fan speed can immediately reverse the outlet trend.
        # Avoid alternating full and reduced flow while the coil catches up.
        if margin <= pump.duct_margin + 1 + max(0, rise) * 25 / max(dt, 5):
            self.guard_until = self.stamp + min(pump.lag, 60)
        if self.stamp < self.guard_until:
            self.thermal.reset()
            return 1.0

        # Project from the observed lift every scan. Do not feed the
        # projected load back into the next scan during relay lag.
        uncertainty = 0.05 if measured and bank.source == "measured" else 0.15
        initial = min(1, observed + uncertainty * max(0.25, observed))
        target = 1.0
        if (
            isolated
            and continuous
            and state == "running"
            and not sample.get("window_open")
            and lift >= 1
            and margin >= pump.duct_margin + 3
        ):
            target = self.thermal.target(
                pump,
                list(basis),
                sample,
                inlet=inlet,
                observed=sensible,
                initial=initial,
                stable=abs(rise) <= 0.04 * dt,
            )
        else:
            self.thermal.reset()
        _, upper, *_ = pump.advance(initial, target, _LOOKAHEAD[pump.kind])
        return upper
