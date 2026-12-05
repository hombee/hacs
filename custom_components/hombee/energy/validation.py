"""Validate a telemetry-only binding using the same samples as publication."""

import voluptuous as vol

from .adapter import observation
from .discovery import discover
from .models import BINDING


def validate_solaredge_binding(hass, candidate):
    """Check registered identities and fresh, coherent measurements."""
    binding = BINDING(candidate)
    policy = binding["policy"]
    if (
        binding["site"]["provider"] != "solaredge"
        or policy["enabled"]
        or policy["rules"]
    ):
        raise vol.Invalid("Select a telemetry-only SolarEdge binding")

    source_ids = set(binding["sourceIds"])
    sources = [source for source in discover(hass) if source.id in source_ids]
    if len(sources) != len(binding["sourceIds"]):
        raise vol.Invalid("Select current official SolarEdge Modbus sources")
    meter_id = binding.get("gridMeterId")
    if meter_id and not any(
        meter.id == meter_id for s in sources for meter in s.meters
    ):
        raise vol.Invalid("Select a meter from the inverter group")
    batteries = set(binding["batteryIds"])
    if len(batteries) != len(binding["batteryIds"]) or not batteries.issubset(
        battery.id for source in sources for battery in source.batteries
    ):
        raise vol.Invalid("Select batteries from the inverter group")

    sample = observation(hass, binding, sources)
    fields = set(sample["telemetry"]) - {"site", "timestamp"}
    if sample["gridState"] != "unknown":
        fields.add("gridState")
    quality = sample["quality"] if fields - {"gridState"} else "unavailable"
    return {
        "quality": quality,
        "observedAtMs": sample["observedAtMs"],
        "fields": sorted(fields),
    }


def require_solaredge_telemetry(hass, msg, existing):
    """Protect existing rules and check live samples again at the write boundary."""
    binding_id = msg.get("verifySolarEdgeBindingId")
    if binding_id is None:
        return
    if any(item["policy"]["enabled"] or item["policy"]["rules"] for item in existing):
        raise vol.Invalid("Publisher has local load rules")
    binding = next(
        (
            item
            for item in msg.get("bindings", [])
            if isinstance(item, dict) and item.get("bindingId") == binding_id
        ),
        None,
    )
    if (
        binding is None
        or validate_solaredge_binding(hass, binding)["quality"] != "fresh"
    ):
        raise vol.Invalid("Fresh SolarEdge telemetry is required")


def require_telemetry_only_removal(msg, binding):
    """A telemetry caller can only remove its own SolarEdge channel."""
    if msg.get("solarEdgeTelemetryOnly") and (
        binding["site"]["provider"] != "solaredge"
        or binding["policy"]["enabled"]
        or binding["policy"]["rules"]
    ):
        raise vol.Invalid("Select a telemetry-only SolarEdge binding")
