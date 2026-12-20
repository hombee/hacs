"""Passive sensible delivery estimates for automatic fan sizing only."""

from dataclasses import dataclass, field

from .model import valid

_MAX_AGE = 7 * 86400
_INTERVAL = 30
_MIN_SAMPLES = 3
_MAX_SAMPLES = 12


@dataclass(slots=True)
class ThermalResponse:
    """One bounded local operating point per direction, independent of flow meters.

    Learn the sustained fraction of rated sensible lift at comparable inlet and
    ambient conditions. With estimated flow this is a relative response index,
    never a measurement of capacity, airflow or COP.
    """

    profiles: dict = field(default_factory=dict)
    since: float | None = None
    weight: float = 0

    def reset(self):
        self.since = None
        self.weight = 0

    def restore(self, saved):
        self.reset()
        self.profiles = {}
        if not isinstance(saved, dict):
            return
        for key in ("heat", "cool"):
            p = saved.get(key)
            if (
                isinstance(p, dict)
                and isinstance(p.get("basis"), list)
                and valid(p.get("at"), 0, 1e11)
                and valid(p.get("inlet"), -40, 70)
                and valid(p.get("outside"), -60, 70)
                and valid(p.get("fraction"), 0.05, 1)
                and type(p.get("count")) is int
                and 1 <= p["count"] <= _MAX_SAMPLES
            ):
                self.profiles[key] = p

    def target(self, pump, basis, sample, *, inlet, observed, initial, stable):
        """Blend the full-load forecast toward repeatedly observed delivery."""
        now = sample["now"]
        outside = sample.get("outdoor_temperature")
        self.weight = 0
        if not valid(outside, -60, 70) or not valid(observed, 0.05, 1):
            self.reset()
            return 1.0
        if self.since is None:
            self.since = now
        # A quantized probe can step between closely spaced reads. Ignore
        # that scan without restarting the physical warmup of a running coil.
        # Neither the profile nor its weight may influence this scan.
        if not stable:
            return 1.0
        key = "heat" if pump.heating else "cool"
        prior = self.profiles.get(key)
        if prior and (
            prior["basis"] != basis
            or not 0 <= now - prior["at"] <= _MAX_AGE
            or abs(prior["outside"] - outside) > 5
            or abs(prior["inlet"] - inlet) > 3
        ):
            prior = None
        # Do not train on startup. A water circuit has a longer lag than DX.
        if now - self.since >= pump.lag and (
            not prior or now - prior["at"] >= _INTERVAL
        ):
            if prior and abs(observed - prior["fraction"]) <= 0.12:
                level = 0.75 * prior["fraction"] + 0.25 * observed
                count = min(_MAX_SAMPLES, prior["count"] + 1)
            else:
                level, count = observed, 1
            self.profiles[key] = prior = {
                "basis": basis,
                "at": now,
                "inlet": inlet,
                "outside": outside,
                "fraction": level,
                "count": count,
            }
        if not prior or prior["count"] < _MIN_SAMPLES:
            return 1.0
        if observed > prior["fraction"] + 0.12:
            return 1.0
        # Never lower the current measured/estimated load or its uncertainty
        # allowance. Only soften the speculative rise toward full output.
        self.weight = (prior["count"] - _MIN_SAMPLES + 1) * 0.03
        ceiling = max(initial, min(1.0, prior["fraction"] + 0.15))
        return 1.0 - self.weight * (1.0 - ceiling)
