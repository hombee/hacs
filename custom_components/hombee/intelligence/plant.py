"""Shared five-port Hombee Air plant. See docs/air-plant.md for assumptions."""

from dataclasses import astuple, dataclass

from .psychrometrics import (
    enthalpy,
    humidity_ratio,
    relative_humidity,
)

MAX_OPENING = 16
DENSITY = 1.2  # kg dry air per standard m³
CP = 1.006  # kJ/(kg K)


@dataclass(frozen=True)
class Rating:
    supply: int
    exhaust: int
    core: int
    effectiveness: float
    supply_w: int
    exhaust_w: int
    heat_kw: float
    cool_kw: float
    steam_kg_h: int
    steam_kw: float


# Independent design points, not necessarily maximum achievable flows.
RATINGS = {
    "LV2200-water": Rating(2200, 300, 367, 0.924, 1145, 93, 8.1, 7.70, 5, 4.24),
    "LV2200-DX": Rating(2200, 300, 367, 0.924, 1132, 93, 8.1, 9.53, 4, 3.1),
    "L2700-DX": Rating(2700, 450, 450, 0.927, 1117, 101, 10.1, 11.30, 4, 3.1),
    "LV3600-DX": Rating(3600, 600, 600, 0.910, 1882, 194, 13.5, 13, 5, 4.24),
    "LS1250": Rating(1250, 150, 150, 0.972, 681, 34, 8, 5.26, 8, 6.63),
    "LS2200": Rating(2200, 300, 300, 0.962, 1537, 80, 14.1, 9.25, 15, 12.18),
    "LS3300": Rating(3300, 400, 400, 0.959, 1893, 99, 20, 13.88, 20, 16.07),
    "LS4850": Rating(4850, 500, 500, 0.967, 3496, 120, 30.1, 20.39, 30, 24.01),
}


@dataclass(frozen=True)
class Air:
    t: float
    w: float  # g/kg dry air

    @classmethod
    def from_rh(cls, t, rh):
        return cls(t, humidity_ratio(t, rh))

    @property
    def h(self):
        return enthalpy(self.t, self.w)

    @property
    def rh(self):
        return relative_humidity(self.t, self.w)


def equilibrate(h, w):
    """Condensate drains at reference enthalpy. No freezing model."""
    t = (h - 2.501 * w) / (CP + 0.00186 * w)
    if w <= humidity_ratio(t, 100):
        return Air(t, w)
    lo, hi = t, h / CP
    for _ in range(32):
        mid = (lo + hi) / 2
        if enthalpy(mid, humidity_ratio(mid, 100)) < h:
            lo = mid
        else:
            hi = mid
    return Air.from_rh(hi, 100)


@dataclass(frozen=True)
class Flow:
    supply: float
    wet: float
    core: float
    bypass: float

    @property
    def intake(self):
        return self.core + self.bypass

    @property
    def recirculated(self):
        return self.supply - self.intake

    @property
    def imbalance(self):
        """Positive means exfiltration. Negative means infiltration."""
        return self.intake - self.wet


@dataclass(frozen=True)
class Commands:
    supply: float
    wet: float
    mixer: float
    recovery: float
    isolation: float = 100
    coil: float = 0
    steam: float = 0

    def __post_init__(self):
        if not all(0 <= v <= 100 for v in astuple(self)) or self.mixer > MAX_OPENING:
            raise ValueError("Expected direct percentages, mixer at most 16%")

    def flows(self, rating, *, wet_factor=1, reverse=False, exponent=1):
        if not 0 <= wet_factor <= 1:
            raise ValueError("Wet path availability must be in [0,1]")
        supply = rating.supply * self.supply / 100
        wet = rating.exhaust * self.wet / 100 * wet_factor
        if exponent <= 0:
            raise ValueError("Expected a rising mixer curve")
        share = MAX_OPENING / 100 * (self.mixer / MAX_OPENING) ** exponent
        intake = min(rating.supply / 6, supply * share) * self.isolation / 100
        fraction = self.recovery / 100
        core = intake * (1 - fraction if reverse else fraction)
        return Flow(supply, wet, core, intake - core)


@dataclass(frozen=True)
class Recovery:
    fresh: Air
    exhaust: Air
    mixed: Air
    kw: float
    drain_kg_h: float


def capacity_flow(core, wet, outdoor_w, wet_w):
    """Equivalent outdoor m³/h exchanging sensible heat, limited by either side."""
    return min(core, wet * (CP + 0.00186 * wet_w) / (CP + 0.00186 * outdoor_w))


def fan_power(rating, supply, wet):
    return (
        rating.supply_w * (supply / 100) ** 3 + rating.exhaust_w * (wet / 100) ** 3
    ) / 1000


def mix_streams(flow, efficiency, outside, room, wet):
    """Wet exhaust never reaches the mixer. Bypass affects only the intake."""
    if not (
        flow.supply > 0
        and flow.recirculated >= 0
        and min(flow.core, flow.wet, flow.bypass) >= 0
    ):
        raise ValueError("Invalid running air flows")
    capacity = capacity_flow(flow.core, flow.wet, outside.w, wet.w) * (
        CP + 0.00186 * outside.w
    )
    kw = efficiency * capacity * DENSITY / 3600 * (wet.t - outside.t)
    fresh = (
        equilibrate(outside.h + kw * 3600 / (DENSITY * flow.core), outside.w)
        if flow.core
        else outside
    )
    h = (
        room.h * flow.recirculated + fresh.h * flow.core + outside.h * flow.bypass
    ) / flow.supply
    w = (
        room.w * flow.recirculated + fresh.w * flow.core + outside.w * flow.bypass
    ) / flow.supply
    return fresh, equilibrate(h, w), kw, w


def recover(flow, efficiency, outside, room, wet):
    fresh, mixed, kw, w = mix_streams(flow, efficiency, outside, room, wet)
    exhaust = (
        equilibrate(wet.h - kw * 3600 / (DENSITY * flow.wet), wet.w)
        if flow.wet
        else wet
    )
    drain = (
        (
            flow.wet * (wet.w - exhaust.w)
            + flow.core * (outside.w - fresh.w)
            + flow.supply * (w - mixed.w)
        )
        * DENSITY
        / 1000
    )
    return Recovery(fresh, exhaust, mixed, kw, max(0, drain))


@dataclass(frozen=True)
class Output:
    flow: Flow
    hx: Recovery
    supply: Air
    coil_kw: float
    fan_kw: float
    steam_kw: float
    drain_kg_h: float


def condition(mixed, kw, flow):
    return equilibrate(mixed.h + 3600 * kw / (flow * DENSITY), mixed.w)


def operate(
    rating,
    command,
    outside,
    room,
    wet,
    *,
    heating,
    wet_factor=1,
    reverse=False,
    exponent=1,
):
    flow = command.flows(
        rating, wet_factor=wet_factor, reverse=reverse, exponent=exponent
    )
    hx = recover(flow, rating.effectiveness, outside, room, wet)
    mass = flow.supply * DENSITY
    coil = command.coil / 100 * (rating.heat_kw if heating else -rating.cool_kw)
    # A saturation-limited coil. Drain liquid before injecting steam.
    leaving = condition(hx.mixed, coil, flow.supply)
    steam = rating.steam_kg_h * command.steam / 100
    supply = equilibrate(
        leaving.h + 2676 * steam / mass, leaving.w + 1000 * steam / mass
    )
    drain = hx.drain_kg_h + max(0, steam + (hx.mixed.w - supply.w) * mass / 1000)
    fans = fan_power(rating, command.supply, command.wet)
    return Output(
        flow, hx, supply, coil, fans, rating.steam_kw * command.steam / 100, drain
    )
