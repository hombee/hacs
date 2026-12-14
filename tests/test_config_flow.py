"""Tests for the Hombee Air config flow."""

from __future__ import annotations

from unittest.mock import patch

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hombee.const import DOMAIN

_USER_INPUT = {
    "host": "192.168.1.50",
    "name": "Hombee Air",
    "installation_id": "Test-Unit",
    "port": 502,
}


async def test_user_flow_creates_entry(hass: HomeAssistant) -> None:
    with (
        patch(
            "custom_components.hombee.config_flow._probe",
            return_value=True,
        ),
        patch(
            "custom_components.hombee.async_setup_entry",
            return_value=True,
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "air"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _USER_INPUT
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Hombee Air"
    assert result["result"].unique_id == "test_unit"
    assert result["data"]["host"] == "192.168.1.50"


async def test_user_flow_shows_error_when_unreachable(
    hass: HomeAssistant,
) -> None:
    with patch(
        "custom_components.hombee.config_flow._probe",
        return_value=False,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "air"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _USER_INPUT
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_duplicate_installation_aborts(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id="test_unit", data=_USER_INPUT).add_to_hass(
        hass
    )
    with patch("custom_components.hombee.config_flow._probe", return_value=True):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "air"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _USER_INPUT
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_user_flow_creates_singleton_managed_lighting_entry(
    hass: HomeAssistant,
) -> None:
    with patch(
        "custom_components.hombee.async_setup_entry",
        return_value=True,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "managed_lighting"}
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Hombee managed lighting"
    assert result["result"].unique_id == "managed_lighting"
    assert result["data"] == {"entry_kind": "managed_lighting"}


async def test_base_entry_loads_shared_apis_once(hass: HomeAssistant) -> None:
    """The app can enable Hombee without any optional hardware or service."""
    for expected in (FlowResultType.CREATE_ENTRY, FlowResultType.ABORT):
        menu = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            menu["flow_id"], {"next_step_id": "base"}
        )
        assert result["type"] is expected
        await hass.async_block_till_done()
    assert result["reason"] == "already_configured"
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.data == {"entry_kind": "base"}
    assert entry.state.value == "loaded"
    assert not entry.supports_options
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_app_can_enable_base_via_ha_http(
    hass: HomeAssistant, hass_client
) -> None:
    # The test HTTP server freezes route registration when the client starts.
    assert await async_setup_component(hass, DOMAIN, {})
    assert await async_setup_component(hass, "config", {})
    client = await hass_client()
    path = "/api/config/config_entries/flow"
    response = await client.post(path, json={"handler": DOMAIN})
    assert response.status == 200, await response.text()
    menu = await response.json()
    assert menu["type"] == "menu"
    assert menu["handler"] == DOMAIN
    assert menu["step_id"] == "user"
    assert isinstance(menu["menu_options"], list)
    assert "base" in menu["menu_options"]
    response = await client.post(
        f"{path}/{menu['flow_id']}", json={"next_step_id": "base"}
    )
    assert response.status == 200, await response.text()
    result = await response.json()
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert DOMAIN in hass.config.components
