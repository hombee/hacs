"""Attached electricity sensors and explicit circuit mappings for Hombee Air."""

from __future__ import annotations

import math
import re
import time

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter

from ..const import DOMAIN

_METRICS = {
    "power": (PowerConverter, "W", "powerW"),
    "energy": (EnergyConverter, "kWh", "energyKwh"),
}
_PUMP = re.compile(r"\b(?:pump|pomp[ay]|outdoor)\b")
_UNIT = re.compile(r"\b(?:centrala|centrali|indoor|ahu|ventilation|wentylacja)\b")


def air_device(hass, entry_id, slug):
    """Match only the owning entry, even if a second unit shares a slug."""
    return next(
        (
            device
            for device in dr.async_entries_for_config_entry(
                dr.async_get(hass), entry_id
            )
            if (DOMAIN, slug) in device.identifiers
        ),
        None,
    )


def _attached(hass, entry_id, slug):
    """Use registry links, including template sensors attached to the Air device."""
    result = {"power": {}, "energy": {}}
    device = air_device(hass, entry_id, slug)
    if device:
        for entity in er.async_entries_for_device(er.async_get(hass), device.id):
            if (
                entity.domain != "sensor"
                or entity.platform == DOMAIN
                or entity.disabled
            ):
                continue
            state = hass.states.get(entity.entity_id)
            metric = (
                (state and state.attributes.get("device_class"))
                or entity.device_class
                or entity.original_device_class
            )
            if metric in result:
                label = entity.name or entity.original_name or entity.entity_id
                result[metric][entity.entity_id] = label.lower().replace("_", " ")
    return result


def _sources(options, metric, candidates):
    """Never infer that a shared total and a submeter are additive."""
    main = options.get(f"{metric}_entity")
    pump = options.get(f"pump_{metric}_entity")
    if main or pump:
        if main and pump == main:
            return {"shared": main}
        if pump:
            return {"indoor": main, "outdoor": pump}
        return {"shared": main}
    if len(candidates) == 1:
        return {"shared": next(iter(candidates))}
    if len(candidates) == 2:
        pump = [key for key, name in candidates.items() if _PUMP.search(name)]
        unit = [key for key, name in candidates.items() if _UNIT.search(name)]
        if len(pump) == len(unit) == 1 and pump != unit:
            return {"indoor": unit[0], "outdoor": pump[0]}
    return {}


def _value(hass, entity_id, metric):
    """Read only finite consumption values with compatible HA units."""
    if not entity_id or not entity_id.startswith("sensor."):
        return None
    state = hass.states.get(entity_id)
    if (
        not state
        or state.attributes.get("restored")
        or state.attributes.get("device_class") not in (None, metric)
    ):
        return None
    # Unchanged cumulative counters are meaningful even during long idle periods.
    if (
        metric == "power"
        and not 0 <= time.time() - state.last_reported.timestamp() <= 300
    ):
        return None
    converter, target, _ = _METRICS[metric]
    try:
        value = converter.convert(
            float(state.state), state.attributes.get("unit_of_measurement"), target
        )
    except ValueError, TypeError, HomeAssistantError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def read_meters(hass, entry, slug) -> dict:
    """Return one total per quantity plus measured channels without entity IDs.

    Preserve partial measurements for history. A missing circuit makes the
    corresponding total unknown, so a failed meter cannot look like zero load.
    """
    attached = _attached(hass, entry.entry_id, slug)
    channels = {}
    totals = {}
    for metric, (_, _, field) in _METRICS.items():
        sources = _sources(entry.options, metric, attached[metric])
        values = []
        for role, entity_id in sources.items():
            value = _value(hass, entity_id, metric)
            if value is not None:
                channels.setdefault(role, {"role": role})[field] = value
                values.append(value)
        total = sum(values) if sources and len(values) == len(sources) else None
        totals[metric] = total if total is not None and math.isfinite(total) else None
    return {
        "power_kw": totals["power"] / 1000 if totals["power"] is not None else None,
        "energy_kwh": totals["energy"],
        "channels": list(channels.values()),
    }
