"""Text entities for Hombee Air Intelligence configuration curves."""

from __future__ import annotations

from homeassistant.components.text import TextEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import HombeeAirConfigEntry
from .entity import device_info

_FAN_CURVE_SPECS: tuple[tuple[str, str], ...] = (
    ("supply_fan_curve", "mdi:fan-chevron-up"),
    ("return_fan_curve", "mdi:fan-chevron-down"),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HombeeAirConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Sets up HAI text configuration entities."""
    runtime = entry.runtime_data
    async_add_entities(
        AirOptionText(runtime, entry.title, key, icon) for key, icon in _FAN_CURVE_SPECS
    )


class AirOptionText(TextEntity):
    """Editable HAI text configuration option (e.g. fan speed curves)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_max = 32

    def __init__(self, runtime, title: str, option_key: str, icon: str) -> None:
        self.control = runtime.intelligence
        self._option_key = option_key
        self._attr_icon = icon
        self._attr_device_info = device_info(runtime.slug, title)
        self._attr_translation_key = f"intelligence_{option_key}"
        self._attr_unique_id = f"{DOMAIN}_{runtime.slug}_intelligence_{option_key}"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.control.signal, self.async_write_ha_state
            )
        )

    @property
    def native_value(self) -> str:
        value = self.control.entry.options.get(self._option_key)
        return value if isinstance(value, str) else ""

    async def async_set_value(self, value: str) -> None:
        cleaned = value.strip()
        await self.control.async_set_option(
            self._option_key, cleaned if cleaned else None
        )
