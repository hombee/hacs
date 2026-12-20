"""Local executor health remains visible without a running Hombee app."""

from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory

from ..const import DOMAIN
from . import RUNTIME_KEY


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([ExecutorHealth(hass.data[RUNTIME_KEY][entry.entry_id], entry)])


class ExecutorHealth(SensorEntity):
    _attr_has_entity_name = True
    _attr_name = "Executor status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, runner, entry):
        self.runner = runner
        self._attr_unique_id = entry.entry_id + "_status"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Hombee household Autopilot",
            manufacturer="Hombee",
        )

    async def async_added_to_hass(self):
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                RUNTIME_KEY + "_" + self.runner.entry.entry_id,
                self.async_write_ha_state,
            )
        )

    @property
    def native_value(self):
        return self.runner.health["state"]

    @property
    def extra_state_attributes(self):
        return {
            **self.runner.health,
            "executor_id": self.runner.config["executor_id"],
            "confirmed_devices": list(self.runner.engine.mappings),
            "discovered_climates": self.runner.port.discover(),
            "sequence": self.runner.engine.state["sequence"],
            "lease_expires_at": self.runner.engine.state.get("expires_at"),
            "manual_overrides": self.runner.engine.state["manual"],
            "manual_since": self.runner.engine.state["manual_since"],
            "pending_measured_evidence": len(self.runner.evidence.state["pending"]),
        }
