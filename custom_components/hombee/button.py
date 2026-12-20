"""Operator actions on the Air device's Controls card."""

from homeassistant.components.button import ButtonEntity

from .const import DOMAIN
from .entity import device_info


async def async_setup_entry(hass, entry, async_add_entities):
    runtime = entry.runtime_data
    async_add_entities(
        [
            MinimumTestButton(runtime, entry.title),
            AlarmResetButton(runtime, entry.title),
        ]
    )


class _AirButton(ButtonEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, runtime, title):
        self.control = runtime.intelligence
        self._attr_device_info = device_info(runtime.slug, title)
        self._attr_unique_id = f"{DOMAIN}_{runtime.slug}_{self._attr_translation_key}"


class MinimumTestButton(_AirButton):
    _attr_translation_key = "intelligence_test_minimum"
    _attr_icon = "mdi:fan-chevron-down"

    async def async_press(self):
        await self.control.async_test_minimum()


class AlarmResetButton(_AirButton):
    _attr_translation_key = "intelligence_reset_alarms"
    _attr_icon = "mdi:alarm-light-off"

    async def async_press(self):
        await self.control.async_reset_alarms(
            user_id=self._context.user_id if self._context else None
        )
