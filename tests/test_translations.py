"""Tests for native Home Assistant translation coverage."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.icon import async_get_icons
from homeassistant.helpers.translation import async_get_translations

from custom_components.hombee.air_panel import PANEL_FLAGS, PANEL_SENSORS
from custom_components.hombee.catalog_translations import (
    OPTION_STATE_KEYS,
    POLISH_ENTITY_NAMES,
    POLISH_OPTION_STATES,
)
from custom_components.hombee.const import DOMAIN, HAI_FAN_MODES, PRESET_TO_PROGRAM
from custom_components.hombee.entity import is_writable
from custom_components.hombee.intelligence.options import (
    OPTION_KEYS,
)
from custom_components.hombee.intelligence.ratings import FIELDS
from custom_components.hombee.registers import REGISTERS, HombeeAirRegister
from custom_components.hombee.sensor import (
    _HAI_BMS_PHASE_OPTIONS,
    _HAI_STATUS_OPTIONS,
)
from scripts.observation_translations import observation_translations

COMPONENT_PATH = Path("custom_components/hombee")


def _load_translation(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _platform(register: HombeeAirRegister) -> str:
    writable = is_writable(register)
    if not writable and register.is_binary:
        return "binary_sensor"
    if not writable:
        return "sensor"
    if register.is_binary:
        return "switch"
    if register.options:
        return "select"
    return "number"


def _entity_count(translation: dict[str, Any]) -> int:
    return sum(len(platform) for platform in translation["entity"].values())


def test_native_entity_translation_files_cover_register_catalog() -> None:
    strings = _load_translation(COMPONENT_PATH / "strings.json")
    english = _load_translation(COMPONENT_PATH / "translations/en.json")
    polish = _load_translation(COMPONENT_PATH / "translations/pl.json")

    permissions = {f"intelligence_heater_{n}" for n in range(1, 5)}
    hai_entities = (
        1  # switch.intelligence
        + 2  # wet flow and optional filter test switches
        + len(permissions)
        + 5  # coil + heater types
        + 5  # option selects
        + 11  # existing option numbers
        + len(FIELDS)
        + 3  # diagnostic sensors
        + 2  # manual service buttons
        + len(observation_translations("en"))
    )
    matter_sensors = {
        f"unifi_matter_{key}" for key in ("paired", "pending", "errors", "last_sync")
    }
    expected = (
        len(matter_sensors)
        + len(REGISTERS)
        + len(PANEL_SENSORS)
        + len(PANEL_FLAGS)
        + 4  # climate + 3 lighting entities
        + hai_entities
    )
    for translation in (strings, english, polish):
        assert _entity_count(translation) == expected
        for key in matter_sensors:
            name = translation["entity"]["sensor"][key]["name"]
            assert name.startswith("UniFi Matter: ")
            english_name = english["entity"]["sensor"][key]["name"]
            if translation is polish:
                assert name != english_name
            else:
                assert name == english_name
        assert translation["entity"]["switch"]["intelligence_filter_test_enabled"][
            "name"
        ].startswith("HAI: ")
        selects = translation["entity"]["select"]
        assert "intelligence_air_model" not in selects
        assert set(selects["intelligence_pump_channel"]["state"]) == {
            "coil",
            "pc1",
            "pc2",
            "pc3",
        }
        numbers = translation["entity"]["number"]
        assert all(f"intelligence_{key}" in numbers for key in FIELDS)
        pumps = {"unconfigured", "air_to_air", "air_to_water"}
        assert set(selects["intelligence_coil_type"]["state"]) == pumps
        assert set(selects["intelligence_bms_coil_mode"]["state"]) == {
            "auto",
            "heat_only",
            "cool_only",
            "off",
        }
        for key in permissions:
            assert set(selects[key + "_type"]["state"]) == pumps | {"resistive"}
        switches = translation["entity"]["switch"]
        assert permissions <= switches.keys()
        for key in permissions:
            n = key[-1]
            assert switches[key]["name"] == (
                f"HAI: zezwolenie na nagrzewnicę {n}"
                if translation is polish
                else f"HAI: allow heater {n}"
            )
        for platform, points in (
            ("sensor", PANEL_SENSORS),
            ("binary_sensor", PANEL_FLAGS),
        ):
            for point in points:
                name = point.polish if translation is polish else point.english
                assert (
                    translation["entity"][platform][f"panel_{point.key}"]["name"]
                    == name
                )
    assert set(POLISH_ENTITY_NAMES) == {register.key for register in REGISTERS}

    for register in REGISTERS:
        platform = _platform(register)
        assert strings["entity"][platform][register.key]["name"] == register.name
        assert english["entity"][platform][register.key]["name"] == register.name
        expected_polish_name = POLISH_ENTITY_NAMES[register.key]
        if register.alarm_code is not None:
            expected_polish_name = f"{expected_polish_name} ({register.alarm_code})"
        assert polish["entity"][platform][register.key]["name"] == expected_polish_name


def test_native_entity_state_translations_cover_register_options() -> None:
    strings = _load_translation(COMPONENT_PATH / "strings.json")
    english = _load_translation(COMPONENT_PATH / "translations/en.json")
    polish = _load_translation(COMPONENT_PATH / "translations/pl.json")
    option_labels = {label for register in REGISTERS for _, label in register.options}

    assert set(OPTION_STATE_KEYS) == option_labels
    assert set(POLISH_OPTION_STATES) == option_labels
    for register in REGISTERS:
        platform = _platform(register)
        entry_path = ["entity", platform, register.key]
        strings_entry = strings[entry_path[0]][entry_path[1]][entry_path[2]]
        english_entry = english[entry_path[0]][entry_path[1]][entry_path[2]]
        polish_entry = polish[entry_path[0]][entry_path[1]][entry_path[2]]
        if not register.options:
            assert "state" not in strings_entry
            assert "state" not in english_entry
            assert "state" not in polish_entry
            continue

        expected_english = {
            OPTION_STATE_KEYS[label]: label for _, label in register.options
        }
        expected_polish = {
            OPTION_STATE_KEYS[label]: POLISH_OPTION_STATES[label]
            for _, label in register.options
        }
        assert strings_entry["state"] == expected_english
        assert english_entry["state"] == expected_english
        assert polish_entry["state"] == expected_polish


def test_air_climate_preset_attributes_have_labels_and_icons() -> None:
    icons = _load_translation(COMPONENT_PATH / "icons.json")
    paths = ("strings.json", "translations/en.json", "translations/pl.json")
    for path in paths:
        entity = _load_translation(COMPONENT_PATH / path)["entity"]
        program_states = entity["select"]["program_mode"]["state"]
        labels = _air_climate_preset_attributes(entity)
        assert labels == {
            preset: program_states[preset] for preset in PRESET_TO_PROGRAM
        }

    preset_icons = _air_climate_preset_attributes(icons["entity"])
    assert preset_icons.keys() == PRESET_TO_PROGRAM.keys()
    assert all(icon.startswith("mdi:") for icon in preset_icons.values())
    assert len(set(preset_icons.values())) == len(preset_icons)
    # Every Hombee Air register and panel entity has a valid mdi icon.
    for register in REGISTERS:
        plat = _platform(register)
        assert icons["entity"][plat][register.key]["default"].startswith("mdi:")
    for platform, points in (("sensor", PANEL_SENSORS), ("binary_sensor", PANEL_FLAGS)):
        for point in points:
            assert icons["entity"][platform][f"panel_{point.key}"][
                "default"
            ].startswith("mdi:")


def _air_climate_preset_attributes(entity: dict[str, Any]) -> dict[str, str]:
    attributes = entity["climate"]["air_climate"]["state_attributes"]
    return attributes["preset_mode"]["state"]


async def test_home_assistant_exposes_climate_preset_resources(
    hass: HomeAssistant,
) -> None:
    icons = await async_get_icons(hass, "entity", {DOMAIN})
    assert _air_climate_preset_attributes(icons[DOMAIN]).keys() == (
        PRESET_TO_PROGRAM.keys()
    )

    preset_path = f"component.{DOMAIN}.entity.climate.air_climate.state_attributes"
    for language in ("en", "pl"):
        resources = await async_get_translations(hass, language, "entity", {DOMAIN})
        for mode in HAI_FAN_MODES:
            assert resources[f"{preset_path}.fan_mode.state.{mode}"]
        for preset in PRESET_TO_PROGRAM:
            label_path = f"{preset_path}.preset_mode.state.{preset}"
            assert resources[label_path]


def test_hai_fields_and_enum_translations():
    for language in ("en", "pl"):
        tr = _load_translation(COMPONENT_PATH / f"translations/{language}.json")
        labels = tr["options"]["step"]["air"]["data"]
        assert labels.keys() == OPTION_KEYS
        assert all(label.startswith("HAI: ") for label in labels.values())
        for platform, entities in tr["entity"].items():
            for key, entry in entities.items():
                if key.startswith("intelligence"):
                    assert entry["name"].startswith("HAI: ")
                    if platform == "select":
                        assert all(entry["state"].values())
        sensors = tr["entity"]["sensor"]
        assert set(sensors["intelligence_bms_phase"]["state"]) == set(
            _HAI_BMS_PHASE_OPTIONS
        )
        assert set(sensors["intelligence_status"]["state"]) == set(_HAI_STATUS_OPTIONS)
