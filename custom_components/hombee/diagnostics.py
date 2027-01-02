"""Diagnostic snapshots for the installation, without credentials or pairing codes."""

from .const import DOMAIN


async def async_get_config_entry_diagnostics(hass, config_entry):
    """Report the shared worker without initiating network operations."""
    sync = hass.data[DOMAIN]["unifi_matter"]
    return {"unifi_matter": sync.diagnostics()}
