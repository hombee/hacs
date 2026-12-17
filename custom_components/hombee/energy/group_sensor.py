"""Label membership is configured on the source sensor entities in HA."""

from decimal import Decimal, InvalidOperation

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity

from ..const import DOMAIN, ENTRY_KIND_ENERGY_GROUP

POWER = SensorDeviceClass.POWER
ENERGY = SensorDeviceClass.ENERGY
FACTORS = {
    POWER: {"W": Decimal(1), "kW": Decimal(1000), "MW": Decimal(1000000)},
    ENERGY: {"Wh": Decimal("0.001"), "kWh": Decimal(1), "MWh": Decimal(1000)},
}


def members(hass, label_id):
    """Exclude aggregate outputs even if a user tags them with another label."""
    return {
        item.entity_id: item
        for item in er.async_entries_for_label(er.async_get(hass), label_id)
        if item.domain == "sensor"
        and not item.disabled
        and not (
            item.platform == DOMAIN
            and item.unique_id.startswith(f"{ENTRY_KIND_ENERGY_GROUP}:")
        )
    }


def kind_of(item, state):
    """Keep the original class while a registered meter is unavailable."""
    if state is not None and (kind := state.attributes.get("device_class")):
        return kind
    return item.device_class or item.original_device_class


def reading(state, kind):
    if (
        state is None
        or state.attributes.get("restored")
        or state.attributes.get("assumed_state")
    ):
        return None
    factor = FACTORS[kind].get(state.attributes.get("unit_of_measurement"))
    if factor is None:
        return None
    if kind == ENERGY and state.attributes.get("state_class") not in (
        SensorStateClass.TOTAL_INCREASING,
        SensorStateClass.TOTAL,
    ):
        return None
    try:
        value = Decimal(state.state)
    except InvalidOperation:
        return None
    if not value.is_finite() or value < 0:
        return None
    return value * factor


class GroupSensor(SensorEntity, RestoreEntity):
    """Track only labelled sources and checkpoint all counter cursors together."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, entry, kind):
        self.label_id = entry.data["labelId"]
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{ENTRY_KIND_ENERGY_GROUP}:{entry.entry_id}")},
            name=entry.title,
            manufacturer="Hombee",
            model="Energy group",
        )
        self._attr_device_class = kind
        self._attr_unique_id = f"{ENTRY_KIND_ENERGY_GROUP}:{entry.entry_id}:{kind}"
        self._attr_suggested_object_id = f"{entry.title}_{kind}"
        self._attr_native_unit_of_measurement = "W" if kind == POWER else "kWh"
        self._attr_state_class = (
            SensorStateClass.MEASUREMENT
            if kind == POWER
            else SensorStateClass.TOTAL_INCREASING
        )
        self._unsubscribe = None
        self._sources = {}
        self._values = {}
        self._total = Decimal(0)
        self._last = {}

    @property
    def extra_restore_state_data(self):
        if self.device_class != ENERGY:
            return None
        return RestoredExtraData(
            {
                "group": self.unique_id,
                "total": str(self._total),
                "last": {key: str(value) for key, value in self._last.items()},
            }
        )

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        if self.device_class == ENERGY and (
            previous := await self.async_get_last_extra_data()
        ):
            data = previous.as_dict()
            if data.get("group") == self.unique_id:
                self._total = Decimal(data["total"])
                self._last = {
                    key: Decimal(value) for key, value in data["last"].items()
                }
        self.async_on_remove(
            self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_change
            )
        )
        self.async_on_remove(self._unwatch)
        self._refresh()

    @callback
    def _unwatch(self):
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None

    @callback
    def _registry_change(self, event):
        data = event.data
        entity_id = data["entity_id"]
        item = er.async_get(self.hass).async_get(entity_id)
        if (
            entity_id in self._sources
            or data.get("old_entity_id") in self._sources
            or (item and self.label_id in item.labels)
        ):
            self._refresh()
            self.async_write_ha_state()

    @callback
    def _refresh(self):
        self._unwatch()
        self._sources = members(self.hass, self.label_id)
        active = {item.id for item in self._sources.values()}
        self._last = {key: value for key, value in self._last.items() if key in active}
        self._values = {}
        if self._sources:
            self._unsubscribe = async_track_state_change_event(
                self.hass, list(self._sources), self._changed
            )
        for item in self._sources.values():
            self._sample(item, self.hass.states.get(item.entity_id))
        self._publish()

    @callback
    def _changed(self, event):
        if item := self._sources.get(event.data["entity_id"]):
            self._sample(item, event.data["new_state"])
            self._publish()
            self.async_write_ha_state()

    def _sample(self, item, state):
        key = item.id
        kind = kind_of(item, state)
        if kind != self.device_class:
            if kind is not None:
                self._values.pop(key, None)
                self._last.pop(key, None)
            elif key in self._values:
                self._values[key] = None
            return
        value = reading(state, kind)
        self._values[key] = value
        if kind == ENERGY and value is not None:
            # Joining starts at the current reading. A missing reading keeps the
            # cursor, but removing the label forgets it without reducing total.
            previous = self._last.get(key, value)
            if value >= previous:
                self._total += value - previous
            elif state.attributes["state_class"] == SensorStateClass.TOTAL_INCREASING:
                # Match HA Recorder's reset threshold. Keep the high-water
                # mark across small dips so a correction cannot add a full meter.
                if value >= previous * Decimal("0.9"):
                    return
                self._total += value
            self._last[key] = value

    def _publish(self):
        complete = bool(self._values) and None not in self._values.values()
        self._attr_available = complete
        if complete:
            self._attr_native_value = (
                self._total
                if self.device_class == ENERGY
                else sum(self._values.values())
            )
