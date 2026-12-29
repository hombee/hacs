"""Optional room feedback for a single air unit, independent of duct permits."""

from statistics import median

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr

from .model import clamp, valid


def room_adjustment(hass, slug, now, native):
    """Use one vote per room. Never substitute for a missing controller probe."""
    if not slug or not valid(native, 2, 45):
        return 0.0
    label = lr.async_get(hass).async_get_label_by_name(f"HAI room temperature {slug}")
    if not label:
        return 0.0
    rooms = {}
    for entry in er.async_entries_for_label(er.async_get(hass), label.label_id):
        if entry.disabled or entry.domain != "sensor":
            continue
        area = er.async_get_effective_area_id(hass, entry)
        state = hass.states.get(entry.entity_id)
        if not area or not state or state.attributes.get("restored"):
            continue
        if (
            state.attributes.get("device_class") != "temperature"
            or state.attributes.get("unit_of_measurement") != "°C"
        ):
            continue
        age = now - state.last_reported.timestamp()
        # Wireless probes can report hourly. Fade their small correction
        # after one interval, independently of required sensor freshness.
        if not 0 <= age < 5400:
            continue
        try:
            delta = float(state.state) - native
        except ValueError:
            continue
        if valid(delta, -4, 4):
            rooms.setdefault(area, []).append(delta * min(1, (5400 - age) / 1800))
    if len(rooms) < 2:
        return 0.0
    offset = median(median(values) for values in rooms.values())
    return round(clamp(offset / 2, -0.5, 0.5), 3)
