"""Tests for the Hombee Air climate entity and write services."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hombee import controller_time
from custom_components.hombee.const import DOMAIN
from custom_components.hombee.modbus_client import HombeeAirModbusError
from custom_components.hombee.registers import REGISTERS_BY_KEY, HombeeAirRegister
from custom_components.hombee.repairs import active_alarm_issue_id

CLIMATE_ENTITY = "climate.hombee_air"

_BASE_RAW: dict[str, int | bool] = {
    "temperature_lead_sensor": 2,
    "humidity_lead_sensor": 1,
    "room_temperature": 219,
    "room_humidity": 455,
    "current_temperature_setpoint": 240,
    "current_humidity_setpoint": 500,
    "current_fan_gear": 2,
    "current_program": 3,
    "program_mode": 3,
    "msk_heat_img": True,
    "msk_cool_img": False,
    "msk_dehum_img": False,
    "fans_running": True,
}

_CLOCK_RAW: dict[str, int | bool] = {
    "controller_year": 26,
    "controller_month": 7,
    "controller_day": 1,
    "controller_hour": 12,
    "controller_minute": 30,
}


class MockModbusClient:
    """In-memory stand-in for the paced Modbus client."""

    def __init__(self, host: str, port: int) -> None:
        self.raw: dict[str, int | bool] = dict(_BASE_RAW)
        self.writes: list[tuple[str, int]] = []
        self.fail_writes = False
        self.reflect_writes = True

    async def async_connect(self) -> None:
        pass

    async def async_close(self) -> None:
        pass

    async def async_read(self, plan: Any) -> dict[str, int | bool]:
        return {
            point.key: self.raw.get(point.key, 0)
            for chunk in plan
            for point in chunk.points
        }

    def async_write(
        self, register: HombeeAirRegister, raw_value: int
    ) -> asyncio.Future[None]:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        if self.fail_writes:
            future.set_exception(HombeeAirModbusError("write failed"))
            return future
        self.writes.append((register.key, raw_value))
        if self.reflect_writes:
            self.raw[register.key] = raw_value
        future.set_result(None)
        return future


@pytest.fixture
async def mock_client(hass: HomeAssistant) -> MockModbusClient:
    client, _entry = await _setup_mock_client(hass)
    return client


async def _setup_mock_client(
    hass: HomeAssistant,
    raw_overrides: dict[str, int | bool] | None = None,
    *,
    old_options: dict | None = None,
) -> tuple[MockModbusClient, MockConfigEntry]:
    client = MockModbusClient("127.0.0.1", 502)
    if raw_overrides is not None:
        client.raw.update(raw_overrides)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test_unit",
        options=old_options or {},
        title="Hombee Air",
        data={
            "host": "127.0.0.1",
            "name": "Hombee Air",
            "installation_id": "test-unit",
            "port": 502,
        },
    )
    entry.add_to_hass(hass)
    if old_options and "panel_diagnostics" in old_options:
        er.async_get(hass).async_get_or_create(
            "switch",
            DOMAIN,
            "hombee_test_unit_intelligence_panel_diagnostics",
            config_entry=entry,
        )
    with patch(
        "custom_components.hombee.HombeeAirModbusClient",
        return_value=client,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return client, entry


async def test_climate_state_reflects_registers(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    state = hass.states.get(CLIMATE_ENTITY)
    assert state is not None
    assert state.state == "auto"
    assert state.attributes["current_temperature"] == 21.9
    assert state.attributes["current_humidity"] == 45.5
    assert state.attributes["temperature"] == 24.0
    assert state.attributes["target_temp_step"] == 0.1
    assert state.attributes["humidity"] == 50.0
    assert state.attributes["min_humidity"] == 0
    assert state.attributes["max_humidity"] == 100
    assert state.attributes["target_humidity_step"] == 1
    assert state.attributes["supported_features"] & ClimateEntityFeature.TARGET_HUMIDITY
    assert state.attributes["hvac_modes"] == [
        "off",
        "heat",
        "cool",
        "heat_cool",
        "auto",
    ]
    assert state.attributes["preset_modes"] == [
        "off",
        "standby",
        "economy",
        "comfort",
        "comfort_plus",
        "manual",
    ]
    assert state.attributes["fan_modes"] == ["low", "medium", "high"]
    assert state.attributes["fan_mode"] == "medium"
    assert state.attributes["preset_mode"] == "comfort"
    assert er.async_get(hass).async_get(CLIMATE_ENTITY).translation_key == "air_climate"
    assert state.attributes["hvac_action"] == "heating"


async def test_set_temperature_writes_active_preset_pair(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": CLIMATE_ENTITY, "temperature": 25.1},
        blocking=True,
    )
    assert ("comfort_heating_temperature_setpoint", 251) in mock_client.writes
    assert ("comfort_cooling_temperature_setpoint", 251) in mock_client.writes
    state = hass.states.get(CLIMATE_ENTITY)
    assert state.attributes["temperature"] == 25.1


async def test_set_temperature_survives_stale_immediate_readback(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    mock_client.reflect_writes = False
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": CLIMATE_ENTITY, "temperature": 25.1},
        blocking=True,
    )
    assert mock_client.raw["current_temperature_setpoint"] == 240
    state = hass.states.get(CLIMATE_ENTITY)
    assert state.attributes["temperature"] == 25.1


@pytest.mark.parametrize(
    ("program", "humidity_keys"),
    [
        (2, ("economy_heating_humidity_setpoint", "economy_cooling_humidity_setpoint")),
        (3, ("comfort_heating_humidity_setpoint", "comfort_cooling_humidity_setpoint")),
        (
            4,
            (
                "comfort_plus_heating_humidity_setpoint",
                "comfort_plus_cooling_humidity_setpoint",
            ),
        ),
        (6, ("manual_humidity_setpoint",)),
    ],
)
@pytest.mark.parametrize("humidity", [0, 55, 100])
async def test_set_humidity_writes_active_preset(
    hass: HomeAssistant,
    program: int,
    humidity_keys: tuple[str, ...],
    humidity: int,
) -> None:
    client, _entry = await _setup_mock_client(
        hass, {"program_mode": program, "current_program": program}
    )
    client.writes.clear()
    await hass.services.async_call(
        "climate",
        "set_humidity",
        {"entity_id": CLIMATE_ENTITY, "humidity": humidity},
        blocking=True,
    )
    assert client.writes == [(key, humidity * 10) for key in humidity_keys]
    state = hass.states.get(CLIMATE_ENTITY)
    assert state.attributes["humidity"] == humidity


async def test_set_humidity_requires_active_mode(hass: HomeAssistant) -> None:
    client, _entry = await _setup_mock_client(
        hass, {"program_mode": 0, "current_program": 0}
    )
    client.writes.clear()
    with pytest.raises(HomeAssistantError, match="Select an active mode"):
        await hass.services.async_call(
            "climate",
            "set_humidity",
            {"entity_id": CLIMATE_ENTITY, "humidity": 55},
            blocking=True,
        )
    assert client.writes == []


async def test_set_humidity_survives_stale_immediate_readback(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    mock_client.reflect_writes = False
    await hass.services.async_call(
        "climate",
        "set_humidity",
        {"entity_id": CLIMATE_ENTITY, "humidity": 55},
        blocking=True,
    )
    assert mock_client.raw["current_humidity_setpoint"] == 500
    state = hass.states.get(CLIMATE_ENTITY)
    assert state.attributes["humidity"] == 55


async def test_set_preset_mode_writes_program(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    await hass.services.async_call(
        "climate",
        "set_preset_mode",
        {"entity_id": CLIMATE_ENTITY, "preset_mode": "economy"},
        blocking=True,
    )
    assert ("program_mode", 2) in mock_client.writes
    state = hass.states.get(CLIMATE_ENTITY)
    assert state.attributes["preset_mode"] == "economy"


async def test_set_preset_mode_survives_stale_immediate_readback(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    mock_client.reflect_writes = False
    await hass.services.async_call(
        "climate",
        "set_preset_mode",
        {"entity_id": CLIMATE_ENTITY, "preset_mode": "economy"},
        blocking=True,
    )
    assert mock_client.raw["program_mode"] == 3
    state = hass.states.get(CLIMATE_ENTITY)
    assert state.attributes["preset_mode"] == "economy"


@pytest.mark.parametrize(
    ("preset_mode", "program", "gear_key", "gear_and_mode"),
    [
        ("economy", 2, "economy_program_fan_gear", (1, "low")),
        ("economy", 2, "economy_program_fan_gear", (3, "high")),
        ("comfort_plus", 4, "comfort_plus_program_fan_gear", (3, "high")),
        ("standby", 1, "standby_program_fan_gear", (1, "low")),
        ("manual", 6, "manual_supply_fan_gear", (3, "high")),
    ],
)
async def test_change_preset_displays_controller_configured_fan_gear(
    hass: HomeAssistant,
    preset_mode: str,
    program: int,
    gear_key: str,
    gear_and_mode: tuple[int, str],
) -> None:
    configured_gear, expected_fan_mode = gear_and_mode
    client, entry = await _setup_mock_client(
        hass, {"comfort_program_fan_gear": 2, gear_key: configured_gear}
    )
    client.writes.clear()
    client.reflect_writes = False

    await hass.services.async_call(
        "climate",
        "set_preset_mode",
        {"entity_id": CLIMATE_ENTITY, "preset_mode": preset_mode},
        blocking=True,
    )

    assert client.writes == [("program_mode", program)]
    assert client.raw["current_fan_gear"] == 2
    state = hass.states.get(CLIMATE_ENTITY)
    assert state.attributes["preset_mode"] == preset_mode
    assert state.attributes["fan_mode"] == expected_fan_mode

    # After the controller acknowledges the change, subsequent poll updates
    # still reflect that unit's configured gear, not stale CurrFanGear.
    runtime = entry.runtime_data
    runtime.slow.async_set_updated_data({**runtime.slow.data, "program_mode": program})
    runtime.fast.async_set_updated_data(
        {**runtime.fast.data, "current_program": program, "current_fan_gear": 2}
    )
    await hass.async_block_till_done()
    assert hass.states.get(CLIMATE_ENTITY).attributes["fan_mode"] == expected_fan_mode


async def test_fan_mode_does_not_show_stale_gear_if_new_profile_has_no_gear(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    await hass.services.async_call(
        "climate",
        "set_preset_mode",
        {"entity_id": CLIMATE_ENTITY, "preset_mode": "economy"},
        blocking=True,
    )

    assert mock_client.raw["current_fan_gear"] == 2
    assert hass.states.get(CLIMATE_ENTITY).attributes.get("fan_mode") is None


async def test_standby_can_edit_its_gear_but_has_no_shared_temperature_setpoint(
    hass: HomeAssistant,
) -> None:
    client, _entry = await _setup_mock_client(
        hass,
        {"program_mode": 1, "current_program": 1, "standby_program_fan_gear": 1},
    )
    client.writes.clear()
    await hass.services.async_call(
        "climate",
        "set_fan_mode",
        {"entity_id": CLIMATE_ENTITY, "fan_mode": "high"},
        blocking=True,
    )
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": CLIMATE_ENTITY, "temperature": 22.0},
            blocking=True,
        )
    assert client.writes == [("standby_program_fan_gear", 3)]
    assert hass.states.get(CLIMATE_ENTITY).attributes["fan_mode"] == "high"


async def test_standby_disables_setpoint_controls_without_losing_fan_and_preset(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    target_controls = (
        ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.TARGET_HUMIDITY
    )
    standby_controls = ClimateEntityFeature.FAN_MODE | ClimateEntityFeature.PRESET_MODE
    assert (
        hass.states.get(CLIMATE_ENTITY).attributes["supported_features"]
        & (target_controls)
        == target_controls
    )

    async def set_preset(preset: str) -> ClimateEntityFeature:
        await hass.services.async_call(
            "climate",
            "set_preset_mode",
            {"entity_id": CLIMATE_ENTITY, "preset_mode": preset},
            blocking=True,
        )
        return hass.states.get(CLIMATE_ENTITY).attributes["supported_features"]

    features = await set_preset("standby")
    assert features & standby_controls == standby_controls
    assert not features & target_controls
    assert await set_preset("comfort") & target_controls == target_controls


async def test_preset_mode_off_writes_program_off(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    await hass.services.async_call(
        "climate",
        "set_preset_mode",
        {"entity_id": CLIMATE_ENTITY, "preset_mode": "off"},
        blocking=True,
    )
    assert ("program_mode", 0) in mock_client.writes
    assert hass.states.get(CLIMATE_ENTITY).state == "off"


async def test_set_temperature_requires_active_mode(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    await hass.services.async_call(
        "climate",
        "set_preset_mode",
        {"entity_id": CLIMATE_ENTITY, "preset_mode": "off"},
        blocking=True,
    )

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": CLIMATE_ENTITY, "temperature": 22.0},
            blocking=True,
        )

    assert ("comfort_heating_temperature_setpoint", 220) not in mock_client.writes


async def test_turn_off_and_on_restores_program(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    await hass.services.async_call(
        "climate",
        "turn_off",
        {"entity_id": CLIMATE_ENTITY},
        blocking=True,
    )
    assert ("program_mode", 0) in mock_client.writes
    assert hass.states.get(CLIMATE_ENTITY).state == "off"
    await hass.services.async_call(
        "climate",
        "turn_on",
        {"entity_id": CLIMATE_ENTITY},
        blocking=True,
    )
    assert ("program_mode", 3) in mock_client.writes
    assert hass.states.get(CLIMATE_ENTITY).state == "auto"


async def test_set_fan_mode_writes_active_preset_gear(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    await hass.services.async_call(
        "climate",
        "set_fan_mode",
        {"entity_id": CLIMATE_ENTITY, "fan_mode": "high"},
        blocking=True,
    )
    assert ("comfort_program_fan_gear", 3) in mock_client.writes
    state = hass.states.get(CLIMATE_ENTITY)
    assert state.attributes["fan_mode"] == "high"
    # "auto" is only available when Hombee Air Intelligence is enabled.
    with pytest.raises(HomeAssistantError, match="not valid"):
        await hass.services.async_call(
            "climate",
            "set_fan_mode",
            {"entity_id": CLIMATE_ENTITY, "fan_mode": "auto"},
            blocking=True,
        )


async def test_set_fan_mode_survives_stale_immediate_readback(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    mock_client.reflect_writes = False
    await hass.services.async_call(
        "climate",
        "set_fan_mode",
        {"entity_id": CLIMATE_ENTITY, "fan_mode": "high"},
        blocking=True,
    )
    assert mock_client.raw["current_fan_gear"] == 2
    state = hass.states.get(CLIMATE_ENTITY)
    assert state.attributes["fan_mode"] == "high"


async def test_number_entity_survives_stale_immediate_readback(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    mock_client.reflect_writes = False
    entity_id = _entity_id_for_unique_id(
        hass, "hombee_test_unit_comfort_heating_temperature_setpoint"
    )

    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": entity_id, "value": 25.1},
        blocking=True,
    )

    assert "comfort_heating_temperature_setpoint" not in mock_client.raw
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "25.1"


@pytest.mark.parametrize(
    ("domain", "key"),
    [
        ("sensor", "current_program"),
        ("binary_sensor", "alarm_room_temp_prb"),
        ("number", "comfort_heating_temperature_setpoint"),
        ("select", "manual_supply_fan_gear"),
        ("switch", "alarm_reset_by_bms"),
    ],
)
async def test_register_entities_use_native_translation_keys(
    hass: HomeAssistant,
    mock_client: MockModbusClient,
    domain: str,
    key: str,
) -> None:
    entity_id = _entity_id_for_domain_and_unique_id(
        hass, domain, f"hombee_test_unit_{key}"
    )
    registry_entry = er.async_get(hass).async_get(entity_id)

    assert registry_entry is not None
    assert registry_entry.translation_key == key


async def test_enum_options_use_translation_keys(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    sensor_id = _entity_id_for_domain_and_unique_id(
        hass, "sensor", "hombee_test_unit_current_program"
    )
    select_id = _entity_id_for_domain_and_unique_id(
        hass, "select", "hombee_test_unit_program_mode"
    )

    sensor_state = hass.states.get(sensor_id)
    select_state = hass.states.get(select_id)
    assert sensor_state is not None
    assert select_state is not None
    assert sensor_state.state == "comfort"
    assert select_state.state == "comfort"
    assert select_state.attributes["options"] == [
        "off",
        "standby",
        "economy",
        "comfort",
        "comfort_plus",
        "auto",
        "manual",
    ]

    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": select_id, "option": "economy"},
        blocking=True,
    )
    assert ("program_mode", 2) in mock_client.writes


async def test_failed_write_rolls_back_optimistic_state(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    mock_client.fail_writes = True
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": CLIMATE_ENTITY, "temperature": 30.0},
            blocking=True,
        )
    state = hass.states.get(CLIMATE_ENTITY)
    assert state.attributes["temperature"] == 24.0


async def test_write_register_service_validates_catalog(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    await hass.services.async_call(
        DOMAIN,
        "write_register",
        {
            "installation_id": "test-unit",
            "key": "manual_temperature_setpoint",
            "value": 230,
        },
        blocking=True,
    )
    assert ("manual_temperature_setpoint", 230) in mock_client.writes
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            "write_register",
            {
                "installation_id": "test-unit",
                "key": "room_temperature",
                "value": 230,
            },
            blocking=True,
        )


async def test_controller_time_sync_writes_clock_when_drift_exceeds_threshold(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        controller_time.dt_util,
        "now",
        lambda: datetime(2026, 7, 1, 12, 30, tzinfo=UTC),
    )

    client, _entry = await _setup_mock_client(
        hass,
        {
            **_CLOCK_RAW,
            "controller_minute": 0,
        },
    )

    assert client.writes == [
        ("controller_year", 26),
        ("controller_month", 7),
        ("controller_day", 1),
        ("controller_hour", 12),
        ("controller_minute", 30),
        ("controller_time_save", 1),
    ]


async def test_controller_time_sync_ignores_small_drift(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        controller_time.dt_util,
        "now",
        lambda: datetime(2026, 7, 1, 12, 44, tzinfo=UTC),
    )

    client, _entry = await _setup_mock_client(hass, _CLOCK_RAW)

    assert client.writes == []


async def test_alarm_binary_sensor_is_diagnostic_problem(
    hass: HomeAssistant, mock_client: MockModbusClient
) -> None:
    registry = er.async_get(hass)
    alarm_entries = [
        entry
        for entry in registry.entities.values()
        if entry.platform == DOMAIN
        and entry.domain == "binary_sensor"
        and entry.entity_category is not None
    ]
    assert alarm_entries


async def test_active_alarm_creates_repair_issue_on_setup(
    hass: HomeAssistant,
) -> None:
    await _setup_mock_client(hass, {"alarm_room_temp_prb": True})

    issue = _alarm_issue(hass, "alarm_room_temp_prb")
    assert issue is not None
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.translation_key == "active_alarm"
    assert issue.is_fixable is False
    assert issue.is_persistent is False
    assert issue.translation_placeholders == {
        "unit": "Hombee Air",
        "alarm_code": "A01",
    }


async def test_alarm_repair_issue_clears_when_alarm_clears(
    hass: HomeAssistant,
) -> None:
    client, entry = await _setup_mock_client(hass, {"alarm_room_temp_prb": True})
    assert _alarm_issue(hass, "alarm_room_temp_prb") is not None

    client.raw["alarm_room_temp_prb"] = False
    await entry.runtime_data.fast.async_refresh()
    await hass.async_block_till_done()

    assert _alarm_issue(hass, "alarm_room_temp_prb") is None


async def test_multiple_active_alarms_create_separate_repair_issues(
    hass: HomeAssistant,
) -> None:
    await _setup_mock_client(
        hass,
        {
            "alarm_room_temp_prb": True,
            "alarm_ret_temp_prb": True,
        },
    )

    assert _alarm_issue(hass, "alarm_room_temp_prb") is not None
    assert _alarm_issue(hass, "alarm_ret_temp_prb") is not None


async def test_noncoded_alarm_boolean_does_not_create_repair_issue(
    hass: HomeAssistant,
) -> None:
    await _setup_mock_client(hass, {"alarm_reset_by_bms": True})

    assert _alarm_issue(hass, "alarm_reset_by_bms") is None


async def test_alarm_repair_issues_clear_on_unload(
    hass: HomeAssistant,
) -> None:
    _client, entry = await _setup_mock_client(hass, {"alarm_room_temp_prb": True})
    assert _alarm_issue(hass, "alarm_room_temp_prb") is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert _alarm_issue(hass, "alarm_room_temp_prb") is None


def _entity_id_for_unique_id(hass: HomeAssistant, unique_id: str) -> str:
    return _entity_id_for_domain_and_unique_id(hass, "number", unique_id)


def _entity_id_for_domain_and_unique_id(
    hass: HomeAssistant, domain: str, unique_id: str
) -> str:
    registry = er.async_get(hass)
    entry = registry.async_get_entity_id(domain, DOMAIN, unique_id)
    assert entry is not None
    return entry


def _alarm_issue(hass: HomeAssistant, key: str) -> ir.IssueEntry | None:
    register = REGISTERS_BY_KEY[key]
    return ir.async_get(hass).async_get_issue(
        DOMAIN, active_alarm_issue_id("test_unit", register)
    )


@pytest.mark.parametrize(
    ("temp_lead", "hum_lead", "feedback", "expected"),
    [
        (1, 0, (168, 463), (16.8, 46.3)),
        (0, 1, (0, 463), (0, 45.5)),
        (2, 0, (168, 0), (21.9, 0)),
        (0, 0, (-32768, -32768), (17.6, 46.4)),
        (1, 0, (-32768, -32768), (16.7, 46.4)),
    ],
)
async def test_independent_regulation_inputs(
    hass: HomeAssistant, temp_lead, hum_lead, feedback, expected
) -> None:
    await _setup_mock_client(
        hass,
        {
            "temperature_lead_sensor": temp_lead,
            "humidity_lead_sensor": hum_lead,
            "room_temperature": 219 if temp_lead == 2 else 0,
            "room_humidity": 455 if hum_lead == 1 else 0,
            "return_temperature": 167,
            "supply_temperature": 176,
            "return_humidity": 464,
            "temp_to_regulation": feedback[0],
            "hum_to_regulation": feedback[1],
        },
    )
    attributes = hass.states.get(CLIMATE_ENTITY).attributes
    assert (
        attributes["current_temperature"],
        attributes["current_humidity"],
    ) == expected


async def test_startup_network_failure_retries_and_closes(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"installation_id": "test-unit", "host": "127.0.0.1"},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.hombee.modbus_client.AsyncModbusTcpClient") as tcp:
        tcp.return_value.connected = False
        tcp.return_value.connect = AsyncMock(return_value=False)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY
        tcp.return_value.close.assert_called_once()
    await hass.config_entries.async_unload(entry.entry_id)


def _panel_state(hass, domain, key):
    entity_id = er.async_get(hass).async_get_entity_id(
        domain, DOMAIN, f"hombee_test_unit_panel_{key}"
    )
    assert entity_id
    return hass.states.get(entity_id)


async def test_panel_diagnostics(hass, aioclient_mock):
    aioclient_mock.get(
        "http://127.0.0.1/getvar.csv",
        text="""name,id,desc,type,access,val
"AIN_RoomTemp.Enabled",441,"Room, sensor",BOOL,R,"0"
"AIN_FreeSensor1.Index",318,"",DINT,RW,"6"
"FreeSensorUnit[1]",3333,"",USINT,RW,"1"
"AIN_FreeSensor2.Index",325,"",DINT,RW,"0"
"AIN_FreeSensor3.Index",332,"",DINT,RW,"999"
"BIn[6].Enable",1884,"",BOOL,RW,"1"
"BIn[6].RealVal",1879,"",REAL,R,"17.26"
"AO_SupplyFanAOUT.Enabled",1,"",BOOL,R,"1"
"AO_SupplyFanAOUT.Val",2,"",REAL,R,"75.00"
"DIN_HepaFiltr1.Enabled",3,"",BOOL,R,"0"
"DIN_HepaFiltr1.Val",4,"",BOOL,R,"0"
"Al_LampUV.Active",1043,"",BOOL,RW,"1"
"UnitWorkPermit",5,"",BOOL,R,"1"
"En_HumReg",6,"",BOOL,R,"NaN"
"Unknown",7,"",INT,R,"42"
""",
    )
    with patch("custom_components.hombee.async_start_controller_time_sync"):
        client, entry = await _setup_mock_client(hass)
    assert not client.writes
    panel = entry.runtime_data.panel
    room = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, "hombee_test_unit_room_temperature"
    )
    assert hass.states.get(room).state == "unavailable"
    alarm = _panel_state(hass, "binary_sensor", "uv_alarm")
    assert alarm.state == "on"
    assert alarm.attributes["device_class"] == "problem"
    assert "Unknown" not in panel.data
    assert "En_HumReg" not in panel.data
    assert (
        _panel_state(hass, "binary_sensor", "room_temperature_enabled").state == "off"
    )
    assert _panel_state(hass, "binary_sensor", "work_permit").state == "on"
    assert _panel_state(hass, "binary_sensor", "hepa_filter_1").state == "unavailable"
    free = _panel_state(hass, "sensor", "free_input_1")
    assert float(free.state) == 17.26
    assert free.attributes["unit_of_measurement"] == "°C"
    assert _panel_state(hass, "sensor", "free_input_2").state == "unavailable"
    assert float(_panel_state(hass, "sensor", "supply_fan_output").state) == 75
    for method, url, *_ in aioclient_mock.mock_calls:
        assert method == "GET"
        assert url.path == "/getvar.csv"
        assert set(url.query) == {"name"}
        assert not any(
            "BIn[0]" in name or "BIn[999]" in name for name in url.query.values()
        )
    panel.async_set_updated_data({**panel.data, "BIn[6].Enable": 0.0})
    assert _panel_state(hass, "sensor", "free_input_1").state == "unavailable"


async def test_optional_panel_failure_does_not_break_modbus(hass, aioclient_mock):
    aioclient_mock.get("http://127.0.0.1/getvar.csv", status=401)
    _, entry = await _setup_mock_client(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(CLIMATE_ENTITY).state == "auto"
    assert _panel_state(hass, "binary_sensor", "work_permit").state == "unavailable"
    entry.runtime_data.panel.async_set_updated_data({"UnitWorkPermit": 1.0})
    assert _panel_state(hass, "binary_sensor", "work_permit").state == "on"


@pytest.mark.parametrize("old", [True, False])
async def test_panel_is_automatic_and_retires_only_old_option(
    hass, aioclient_mock, old
):
    aioclient_mock.get(
        "http://127.0.0.1/getvar.csv", text="name,val\nUnitWorkPermit,1\n"
    )
    _, entry = await _setup_mock_client(
        hass, old_options={"panel_diagnostics": old, "co2_target": 850}
    )
    assert entry.runtime_data.panel is not None
    assert aioclient_mock.mock_calls
    assert dict(entry.options) == {"co2_target": 850}
    assert _panel_state(hass, "binary_sensor", "work_permit").state == "on"
    assert (
        er.async_get(hass).async_get_entity_id(
            "switch", DOMAIN, "hombee_test_unit_intelligence_panel_diagnostics"
        )
        is None
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "air"
    assert "panel_diagnostics" not in result["data_schema"]({})


async def test_native_hvac_modes_range_and_safety_interlocks(
    hass: HomeAssistant,
) -> None:
    client, _entry = await _setup_mock_client(
        hass,
        {
            "msk_heat_img": False,
            "msk_cool_img": False,
            "auto_season": 0,
            "season_source": 3,
            "unit_season_bms": 1,
            "comfort_heating_temperature_setpoint": 205,
            "comfort_cooling_temperature_setpoint": 245,
        },
    )
    client.writes.clear()
    # Heat mode forces BMS winter season and keeps humidification enabled.
    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": CLIMATE_ENTITY, "hvac_mode": "heat"},
        blocking=True,
    )
    state = hass.states.get(CLIMATE_ENTITY)
    assert state.state == "heat"
    assert ("season_source", 1) in client.writes
    assert state.attributes["supported_features"] & ClimateEntityFeature.TARGET_HUMIDITY
    assert (
        state.attributes["supported_features"] & ClimateEntityFeature.TARGET_TEMPERATURE
    )

    # Switching to cool while heating is active is rejected for compressor safety.
    client.raw["msk_heat_img"] = True
    await _entry.runtime_data.fast.async_refresh()
    with pytest.raises(HomeAssistantError, match="heating is active"):
        await hass.services.async_call(
            "climate",
            "set_hvac_mode",
            {"entity_id": CLIMATE_ENTITY, "hvac_mode": "cool"},
            blocking=True,
        )
    client.raw["msk_heat_img"] = False
    await _entry.runtime_data.fast.async_refresh()

    # Switching to cool succeeds once idle.
    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": CLIMATE_ENTITY, "hvac_mode": "cool"},
        blocking=True,
    )
    assert hass.states.get(CLIMATE_ENTITY).state == "cool"
    assert ("unit_season_bms", 0) in client.writes

    # Heat/cool enables auto_season and exposes dual temperature range + humidity.
    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": CLIMATE_ENTITY, "hvac_mode": "heat_cool"},
        blocking=True,
    )
    state = hass.states.get(CLIMATE_ENTITY)
    assert state.state == "heat_cool"
    assert (
        state.attributes["supported_features"]
        & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
    )
    assert not (
        state.attributes["supported_features"] & ClimateEntityFeature.TARGET_TEMPERATURE
    )
    assert state.attributes["supported_features"] & ClimateEntityFeature.TARGET_HUMIDITY
    assert state.attributes["target_temp_low"] == 20.5
    assert state.attributes["target_temp_high"] == 24.5

    await hass.services.async_call(
        "climate",
        "set_temperature",
        {
            "entity_id": CLIMATE_ENTITY,
            "target_temp_low": 19.5,
            "target_temp_high": 25.0,
        },
        blocking=True,
    )
    assert ("comfort_heating_temperature_setpoint", 195) in client.writes
    assert ("comfort_cooling_temperature_setpoint", 250) in client.writes
    state = hass.states.get(CLIMATE_ENTITY)
    assert state.attributes["target_temp_low"] == 19.5
    assert state.attributes["target_temp_high"] == 25.0

    # Back to auto restores the prior non-BMS season_source (3 = calendar).
    await hass.services.async_call(
        "climate",
        "set_hvac_mode",
        {"entity_id": CLIMATE_ENTITY, "hvac_mode": "auto"},
        blocking=True,
    )
    assert hass.states.get(CLIMATE_ENTITY).state == "auto"
    assert ("auto_season", 0) in client.writes
    assert ("season_source", 3) in client.writes

    # "dry" is never supported; "fan_only" is only available under HAI.
    for unsupported in ("dry", "fan_only"):
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                "climate",
                "set_hvac_mode",
                {"entity_id": CLIMATE_ENTITY, "hvac_mode": unsupported},
                blocking=True,
            )
