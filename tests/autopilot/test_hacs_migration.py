"""Exercise the standalone-to-HACS cutover through Home Assistant entries."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.storage import Store
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hombee import autopilot
from custom_components.hombee.autopilot.config_flow import CONF_LEGACY_ENTRY_ID
from custom_components.hombee.const import DOMAIN, ENTRY_KIND_AUTOPILOT

CREDENTIALS = {
    "endpoint": "https://fixture.invalid",
    "installation_id": "fixture",
    "executor_id": "fixture_executor",
    "token": "fixture_only",
}
STANDALONE_DATA = {
    **CREDENTIALS,
    "meter": {
        "tariff_source": "fixed",
        "currency": "PLN",
        "fixed_import_price": 0.4,
        "fixed_export_price": 0.1,
        "import_limit_kw": 10,
        "phase_current_entities": ["sensor.phase"],
        "phase_limit_amps": [25],
    },
    "mappings": [
        {
            "device_id": "fixture_heat",
            "kind": "climate",
            "entity_id": "climate.fixture",
            "confirmed": True,
            "settings": {
                "min_temperature": 17,
                "max_temperature": 28,
                "power_entity": "sensor.fixture",
                "phases": [0],
            },
        }
    ],
}
JOURNAL = {
    "sequence": 7,
    "journal": {"last_action": {"status": "verified"}},
    "manual": {},
    "owned": {},
}


async def start_flow(hass: HomeAssistant, credentials: dict | None = None):
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flow.async_configure(
        result["flow_id"], {"next_step_id": ENTRY_KIND_AUTOPILOT}
    )
    return await flow.async_configure(result["flow_id"], credentials or CREDENTIALS)


@pytest.mark.parametrize(
    ("disabled", "owned", "credentials", "reason"),
    [
        (False, {}, CREDENTIALS, "autopilot_disable_legacy"),
        (True, {"fixture_heat": {}}, CREDENTIALS, "autopilot_legacy_handback"),
        (
            True,
            {},
            {**CREDENTIALS, "executor_id": "different"},
            "autopilot_legacy_identity",
        ),
    ],
)
async def test_cutover_requires_disabled_same_executor_with_verified_handback(
    hass, disabled, owned, credentials, reason
):
    legacy = MockConfigEntry(
        domain=autopilot.LEGACY_DOMAIN,
        data=STANDALONE_DATA,
        disabled_by=ConfigEntryDisabler.USER if disabled else None,
    )
    legacy.add_to_hass(hass)
    await Store(hass, 1, f"hombee_autopilot.{legacy.entry_id}").async_save(
        {**JOURNAL, "owned": owned}
    )
    result = await start_flow(hass, credentials)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


async def test_confirmed_cutover_copies_the_journal_only_after_legacy_removal(
    hass, monkeypatch
):
    legacy = MockConfigEntry(
        domain=autopilot.LEGACY_DOMAIN,
        data=STANDALONE_DATA,
        disabled_by=ConfigEntryDisabler.USER,
    )
    legacy.add_to_hass(hass)
    legacy_store = Store(hass, 1, f"hombee_autopilot.{legacy.entry_id}")
    await legacy_store.async_save(JOURNAL)
    tick = AsyncMock()
    monkeypatch.setattr(autopilot.Runner, "tick", tick)
    migration = await start_flow(hass)
    assert migration["step_id"] == "autopilot_migrate"
    result = await hass.config_entries.flow.async_configure(
        migration["flow_id"], {"confirm_control": False}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        migration["flow_id"], {"confirm_control": True}
    )
    entry = result["result"]
    assert entry.unique_id == "autopilot:fixture"
    assert entry.data[CONF_LEGACY_ENTRY_ID] == legacy.entry_id
    assert entry.data["mappings"] == STANDALONE_DATA["mappings"]
    with pytest.raises(ConfigEntryNotReady):
        await autopilot.async_setup_entry(hass, entry)
    tick.assert_not_awaited()

    await hass.config_entries.async_remove(legacy.entry_id)
    loader = AsyncMock(return_value={autopilot.LEGACY_DOMAIN: object()})
    monkeypatch.setattr(autopilot, "async_get_custom_components", loader)
    with pytest.raises(ConfigEntryNotReady):
        await autopilot.async_setup_entry(hass, entry)
    tick.assert_not_awaited()
    loader.return_value = {}
    assert await hass.config_entries.async_reload(entry.entry_id)
    journal_store = Store(hass, 1, f"hombee_autopilot.{entry.entry_id}")
    assert CONF_LEGACY_ENTRY_ID not in entry.data
    assert await journal_store.async_load() == JOURNAL
    assert await legacy_store.async_load() == JOURNAL
    assert autopilot.RUNTIME_KEY in hass.data
    assert (
        hass.data[autopilot.RUNTIME_KEY][entry.entry_id].engine.state["sequence"] == 7
    )
    assert tick.await_count == 1
    assert await hass.config_entries.async_unload(entry.entry_id)

    # A cleared migration marker prevents any later legacy journal import.
    await legacy_store.async_save({**JOURNAL, "sequence": 99})
    await journal_store.async_remove()
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert (
        hass.data[autopilot.RUNTIME_KEY][entry.entry_id].engine.state["sequence"] == 0
    )
    assert await hass.config_entries.async_unload(entry.entry_id)
