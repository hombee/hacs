"""Air paths for maintenance. Projections are never flow proof for control."""

from dataclasses import dataclass

from ..probes import probe_value
from .airflow import EXHAUST, SUPPLY, fan
from .model import valid


@dataclass(frozen=True, slots=True)
class Flow:
    value: float | None = None
    source: str = "missing"

    @property
    def measured(self):
        return self.value if self.source == "meter" else None


def filter_stream(key, config, options):
    """Preserve conventional supply/return mapping unless a mixing bank is known."""
    if stream := config.get("stream"):
        return stream
    wet = options.get("rated_wet_flow_m3h")
    if key.startswith("hepa_"):
        # In a commissioned wet-exhaust layout only the mixed supply carries
        # the full design volume. Require all four other design points.
        supply = options.get("nominal_air_flow_m3h")
        stages = options.get("filters", {})
        if (
            options.get("fan_topology") == "wet_exhaust"
            and supply
            and wet
            and supply > wet
            and config.get("reference_flow_m3h") == supply
            and not config.get("flow_entity")
            and all(
                stages.get(name, {}).get("reference_flow_m3h") == reference
                and stages.get(name, {}).get("stream", path) == path
                for name, reference, path in (
                    ("supply_filter_1", wet, "fresh"),
                    ("supply_filter_2", supply, "supply"),
                    ("return_filter_1", wet, "exhaust"),
                    ("return_filter_2", supply - wet, "recirculation"),
                )
            )
        ):
            return "inferred_supply"
        return "unassigned"
    if wet and options.get("fan_topology", "wet_exhaust") == "wet_exhaust":
        if key == "supply_filter_1" and config.get("reference_flow_m3h") == wet:
            return "fresh"
        if key == "return_filter_2":
            return "recirculation"
    return "exhaust" if key.startswith("return_") else "supply"


def meter(value):
    return Flow(value, "meter") if valid(value, 0, 100000) else Flow()


def _bank(options, stream, reading, configured, speed):
    if configured or valid(reading, 1, 100000):
        return meter(reading)
    # Unmetered controllers often return a permanent zero in IR17/18.
    bank = fan(options, stream)
    projected = bank.flow(speed)
    if not valid(projected, 0, 100000):
        return Flow()
    return Flow(projected, bank.source)


def paths(raw, options, flows):
    supply = _bank(
        options,
        SUPPLY,
        flows["supply"],
        options.get("supply_flow_entity")
        or "supply_flow" in options.get("probe_roles", {}).values(),
        probe_value("supply_fan_request", raw.get("supply_fan_request"), {}),
    )
    exhaust = _bank(
        options,
        EXHAUST,
        flows["return"],
        options.get("use_wet_flow"),
        probe_value("return_fan_request", raw.get("return_fan_request"), {}),
    )
    fresh = meter(flows.get("fresh"))
    if (
        not options.get("fresh_air_entity")
        and "fresh_air" not in options.get("probe_roles", {}).values()
    ):
        opening = raw.get("mix_damper_request")
        if options.get("fan_topology") == "balanced" and not raw.get("en_mix_damp"):
            fresh = Flow(supply.value, "single_pass")
        elif (
            raw.get("en_mix_damp") == 1
            and supply.value is not None
            and valid(opening, 0, 100)
        ):
            value = supply.value * opening / 100
            capacity = options.get("rated_wet_flow_m3h")
            fresh = Flow(min(value, capacity) if capacity else value, "mix")
    recirculation = Flow()
    if (
        supply.value is not None
        and fresh.value is not None
        and supply.value >= fresh.value
    ):
        # Even two separate meters do not directly measure the recirculation branch.
        recirculation = Flow(supply.value - fresh.value, "difference")
    return {
        "unassigned": Flow(),
        "supply": supply,
        "inferred_supply": Flow(supply.value, "inferred_" + supply.source),
        "exhaust": exhaust,
        "fresh": fresh,
        "recirculation": recirculation,
    }
