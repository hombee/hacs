from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from custom_components.hombee.air_panel import PANEL_FLAGS, PANEL_SENSORS  # noqa: E402
from custom_components.hombee.catalog_translations import (  # noqa: E402
    OPTION_STATE_KEYS,
    POLISH_ENTITY_NAMES,
    POLISH_OPTION_STATES,
)
from custom_components.hombee.const import PRESET_TO_PROGRAM  # noqa: E402
from custom_components.hombee.entity import is_writable  # noqa: E402
from custom_components.hombee.intelligence.ratings import FIELDS  # noqa: E402
from custom_components.hombee.lighting_translations import (  # noqa: E402
    lighting_translations,
)
from custom_components.hombee.registers import (  # noqa: E402
    REGISTERS,
    HombeeAirRegister,
)
from scripts.installation_translations import (  # noqa: E402
    choices,
    installation_help,
    installation_labels,
    ratings_labels,
)
from scripts.observation_translations import observation_translations  # noqa: E402

COMPONENT_PATH = ROOT / "custom_components/hombee"
TRANSLATIONS_PATH = COMPONENT_PATH / "translations"

EN_ACTIVE_ALARM_ISSUE = {
    "title": "Active Hombee Air alarm {alarm_code}",
    "description": "{unit} reports active alarm {alarm_code}.",
}

PL_ACTIVE_ALARM_ISSUE = {
    "title": "Aktywny alarm Hombee Air {alarm_code}",
    "description": "{unit} zgłasza aktywny alarm {alarm_code}.",
}


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, content: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(content, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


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


def _entity_entry(
    register: HombeeAirRegister,
    name: str,
    option_states: dict[str, str] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": name}
    if register.options:
        entry["state"] = {
            OPTION_STATE_KEYS[label]: (
                option_states[label] if option_states is not None else label
            )
            for _, label in register.options
        }
    return entry


def _ratings(pl: bool) -> dict[str, str]:
    return {
        **ratings_labels(pl),
        "rated_wet_flow_m3h": (
            "Nominalny przepływ wywiewu mokrego" if pl else "Rated wet exhaust airflow"
        ),
        "recovery_efficiency_pct": (
            "Sprawność odzysku ciepła" if pl else "Heat recovery efficiency"
        ),
        "supply_fan_w": (
            "Moc wentylatora nawiewnego w punkcie pracy"
            if pl
            else "Supply fan design power"
        ),
        "exhaust_fan_w": (
            "Moc wentylatora wywiewnego w punkcie pracy"
            if pl
            else "Exhaust fan design power"
        ),
        "coil_heat_kw": "Moc grzewcza wymiennika" if pl else "Coil heating capacity",
        "coil_cool_kw": "Moc chłodnicza wymiennika" if pl else "Coil cooling capacity",
        "steam_kg_h": (
            "Wydajność maksymalna nawilżacza" if pl else "Maximum steam output"
        ),
        "steam_kw": (
            "Moc elektryczna nawilżacza" if pl else "Humidifier electrical power"
        ),
    }


def _entity_translations(language: str) -> dict[str, dict[str, dict[str, Any]]]:
    entities: dict[str, dict[str, dict[str, Any]]] = {}
    for register in REGISTERS:
        platform = _platform(register)
        if language == "pl":
            name = POLISH_ENTITY_NAMES[register.key]
            if register.alarm_code is not None:
                name = f"{name} ({register.alarm_code})"
            option_states = POLISH_OPTION_STATES
        else:
            name = register.name
            option_states = None
        entities.setdefault(platform, {})[register.key] = _entity_entry(
            register,
            name,
            option_states,
        )
    for platform, points in (("sensor", PANEL_SENSORS), ("binary_sensor", PANEL_FLAGS)):
        for point in points:
            entities[platform][f"panel_{point.key}"] = {
                "name": point.polish if language == "pl" else point.english
            }
    pl = language == "pl"
    pumps = {
        "unconfigured": "Nie ustawiono" if pl else "Unconfigured",
        "air_to_air": (
            "Pompa ciepła powietrze-powietrze" if pl else "Air-to-air heat pump"
        ),
        "air_to_water": (
            "Pompa ciepła powietrze-woda" if pl else "Air-to-water heat pump"
        ),
    }
    bms_modes = {
        "auto": "Automatyczny" if pl else "Automatic",
        "heat_only": "Tylko grzanie" if pl else "Heating only",
        "cool_only": "Tylko chłodzenie" if pl else "Cooling only",
        "off": "Postój pompy" if pl else "Hold pump off",
    }
    entities["button"] = {
        "intelligence_test_minimum": {
            "name": "HAI: Test minimum" if pl else "HAI: Test minimum speed"
        },
        "intelligence_reset_alarms": {
            "name": (
                "HAI: Skasuj alarmy sprężu i uruchom HAI"
                if pl
                else "HAI: Reset fan pressure alarms and start HAI"
            )
        },
    }
    for key, english, polish in (
        ("paired", "Paired devices", "Sparowane urządzenia"),
        ("pending", "Pending devices", "Oczekujące urządzenia"),
        ("errors", "Device errors", "Urządzenia z błędami"),
        ("last_sync", "Last sync", "Ostatnia synchronizacja"),
    ):
        entities["sensor"][f"unifi_matter_{key}"] = {
            "name": f"UniFi Matter: {polish if pl else english}"
        }
    entities["sensor"]["intelligence_minimum_result"] = {
        "name": "HAI: Wynik testu minimum" if pl else "HAI: Minimum speed test result",
        "state": {
            "idle": "Brak testu" if pl else "No test",
            "starting": "Przygotowanie" if pl else "Preparing",
            "supply": "Test nawiewu" if pl else "Testing supply",
            "return": "Test wywiewu" if pl else "Testing exhaust",
            "complete": "Potwierdzono minimum" if pl else "Minimum confirmed",
            "cancelled": "Anulowano" if pl else "Cancelled",
            "pressure_loss": "Utrata sprężu" if pl else "Fan pressure lost",
            "inactive": (
                "Wymagane aktywne sterowanie HAI"
                if pl
                else "Active HAI control required"
            ),
            "automatic_required": (
                "Ustaw wentylatory na Auto" if pl else "Set fan mode to Auto"
            ),
            "plant_busy": (
                "Zapotrzebowanie cieplne lub aktywna obróbka powietrza"
                if pl
                else "Thermal demand or active air treatment"
            ),
            "inhibited": (
                "Blokada pracy lub brak danych"
                if pl
                else "Operation inhibited or data missing"
            ),
            "no_switch": (
                "Brak czynnego presostatu wentylatora"
                if pl
                else "No active fan pressure switch"
            ),
            "limited": (
                "Nie osiągnięto prędkości testowej" if pl else "Test speed not reached"
            ),
            "weather": (
                "Temperatura lub wilgotność poza zakresem testu"
                if pl
                else "Temperature or humidity outside test range"
            ),
        },
        "state_attributes": {
            "target_pct": {"name": "Badana nastawa (%)" if pl else "Test command (%)"},
            "supply_pct": {
                "name": "Potwierdzony nawiew (%)" if pl else "Verified supply (%)"
            },
            "return_pct": {
                "name": "Potwierdzony wywiew (%)" if pl else "Verified exhaust (%)"
            },
        },
    }
    entities["switch"]["intelligence"] = {
        "name": "HAI: sterowanie" if pl else "HAI: control"
    }
    entities["switch"]["intelligence_filter_test_enabled"] = {
        "name": "HAI: " + installation_labels(pl)["filter_test_enabled"]
    }
    entities["switch"]["intelligence_use_wet_flow"] = {
        "name": (
            "HAI: pomiar wywiewu mokrego" if pl else "HAI: wet exhaust flow sensor"
        )
    }
    for key, states in choices(pl).items():
        if key == "glycol_type":
            states["unconfigured"] = "Nie ustawiono" if pl else "Unconfigured"
        entities["select"][f"intelligence_{key}"] = {
            "name": f"HAI: {installation_labels(pl)[key]}",
            "state": states,
        }
    entities["select"]["intelligence_coil_type"] = {
        "name": "HAI: typ chłodnico-nagrzewnicy" if pl else "HAI: reversible coil type",
        "state": pumps,
    }
    entities["select"]["intelligence_pump_channel"] = {
        "name": (
            "HAI: kanał sterowania pompą ciepła"
            if pl
            else "HAI: heat pump control channel"
        ),
        "state": {
            "coil": (
                "Chłodnico-nagrzewnica (HR425)" if pl else "Reversible coil (HR425)"
            ),
            "pc1": "PC1 (HR408/409)",
            "pc2": "PC2 (HR410/411)",
            "pc3": "PC3 (HR412/413)",
        },
    }
    entities["select"]["intelligence_bms_coil_mode"] = {
        "name": "HAI: tryb pompy ciepła" if pl else "HAI: pump mode",
        "state": bms_modes,
    }
    entities["select"]["intelligence_min_gear"] = {
        "name": "HAI: minimalny bieg wentylatorów" if pl else "HAI: minimum fan gear",
        "state": {
            "auto": "Automatyczny" if pl else "Automatic",
            "1": "1 - niski" if pl else "1 - low",
            "2": "2 - średni" if pl else "2 - medium",
            "3": "3 - wysoki" if pl else "3 - high",
        },
    }
    for n in range(1, 5):
        entities["select"][f"intelligence_heater_{n}_type"] = {
            "name": f"HAI: typ nagrzewnicy {n}" if pl else f"HAI: heater {n} type",
            "state": {
                **pumps,
                "resistive": "Nagrzewnica oporowa" if pl else "Resistance heater",
            },
        }
        entities["switch"][f"intelligence_heater_{n}"] = {
            "name": (
                f"HAI: zezwolenie na nagrzewnicę {n}"
                if pl
                else f"HAI: allow heater {n}"
            )
        }
    hai_numbers = {
        "intelligence_comfort_band": (
            "HAI: pasmo komfortu" if pl else "HAI: comfort band"
        ),
        "intelligence_co2_target": ("HAI: docelowe CO₂" if pl else "HAI: CO₂ target"),
        "intelligence_nominal_air_flow_m3h": (
            "HAI: przepływ nominalny" if pl else "HAI: nominal airflow"
        ),
        "intelligence_maximum_air_flow_m3h": (
            "HAI: maksymalny przepływ powietrza" if pl else "HAI: maximum airflow"
        ),
        "intelligence_minimum_fresh_air_m3h": (
            "HAI: minimalny dopływ powietrza zewnętrznego"
            if pl
            else "HAI: minimum outdoor airflow"
        ),
        "intelligence_bms_changeover_s": (
            "HAI: czas przełączenia kierunku pompy"
            if pl
            else "HAI: pump changeover delay"
        ),
        "intelligence_bms_cooling_min_outdoor_c": (
            "HAI: minimalna temperatura zewnętrzna chłodzenia"
            if pl
            else "HAI: minimum outdoor cooling temperature"
        ),
        **{
            f"intelligence_heater_{n}_kw": (
                f"HAI: moc znamionowa nagrzewnicy {n}"
                if pl
                else f"HAI: heater {n} rated power"
            )
            for n in range(1, 5)
        },
    }
    for key, label in _ratings(pl).items():
        hai_numbers[f"intelligence_{key}"] = f"HAI: {label}"
    for key, label in hai_numbers.items():
        entities["number"][key] = {"name": label}
    entities["sensor"]["intelligence_status"] = {
        "name": "HAI: status",
        "state": {
            "off": "Wyłączone" if pl else "Off",
            "active": "Aktywne" if pl else "Active",
            "waiting": "Oczekuje" if pl else "Waiting",
            "hold": "Wstrzymane" if pl else "Hold",
            "error": "Błąd" if pl else "Error",
        },
    }
    entities["sensor"]["intelligence_bms_phase"] = {
        "name": "HAI: faza pompy ciepła" if pl else "HAI: pump phase",
        "state": {
            "disabled": "Wyłączona" if pl else "Disabled",
            "manual": "Sterowanie ręczne" if pl else "Manual control",
            "taking_over": "Przejmowanie sterowania" if pl else "Taking control",
            "idle": "Bezczynna" if pl else "Idle",
            "stopping": "Zatrzymywanie" if pl else "Stopping",
            "waiting_for_stop": "Oczekiwanie na stop" if pl else "Waiting for stop",
            "changeover": "Zmiana kierunku" if pl else "Changeover",
            "waiting_for_season": (
                "Oczekiwanie na sezon" if pl else "Waiting for season"
            ),
            "minimum_off": "Minimalny postój" if pl else "Minimum off",
            "starting": "Uruchamianie" if pl else "Starting",
            "running": "Praca" if pl else "Running",
            "minimum_run": "Minimalna praca" if pl else "Minimum run",
            "inhibited": "Zablokowana" if pl else "Inhibited",
            "feedback_mismatch": (
                "Niezgodność sygnałów" if pl else "Feedback mismatch"
            ),
            "restoring": "Przywracanie" if pl else "Restoring",
            "external": "Zewnętrzna" if pl else "External",
        },
    }
    entities["sensor"].update(observation_translations(language))
    return entities


def _with_generated_sections(
    content: dict[str, Any],
    language: str,
) -> dict[str, Any]:
    updated = dict(content)
    updated["exceptions"] = {
        "reset_unsafe": {
            "message": (
                "Reset zablokowany. Sprawdź zabezpieczenia i aktywne alarmy na panelu."
                if language == "pl"
                else "Reset blocked. Check safety inputs and panel alarms."
            )
        },
        "reset_failed": {
            "message": (
                "Alarm nadal aktywny. Sprawdź centralę przed kolejną próbą."
                if language == "pl"
                else "Alarm still active. Inspect the unit before trying again."
            )
        },
    }
    updated["issues"] = {
        "active_alarm": (
            PL_ACTIVE_ALARM_ISSUE if language == "pl" else EN_ACTIVE_ALARM_ISSUE
        ),
        "fan_pressure_service": (
            {
                "title": "HAI: sprawdź filtry i wentylatory",
                "description": (
                    "{unit} zgłasza utratę sprężu przy wysterowaniu co najmniej 30%. "
                    "Sprawdź drożność kanałów. Wymień zabrudzone filtry. "
                    "Jeśli to nie pomoże, zleć kontrolę wentylatora i presostatu."
                ),
            }
            if language == "pl"
            else {
                "title": "HAI: check filters and fans",
                "description": (
                    "{unit} reported pressure loss at a fan command of 30% or higher. "
                    "Check the ducts and replace dirty filters. If needed, "
                    "have the fan and pressure switch inspected."
                ),
            }
        ),
    }
    updated["entity"] = _entity_translations(language)
    program_states = updated["entity"]["select"]["program_mode"]["state"]
    updated["entity"]["climate"] = {
        "air_climate": {
            "state_attributes": {
                "fan_mode": {
                    "state": {
                        "auto": "Automatyczny" if language == "pl" else "Automatic",
                        "low": "Niski" if language == "pl" else "Low",
                        "medium": "Średni" if language == "pl" else "Medium",
                        "high": "Wysoki" if language == "pl" else "High",
                    }
                },
                "preset_mode": {
                    "state": {
                        preset: program_states[preset] for preset in PRESET_TO_PROGRAM
                    }
                },
            }
        }
    }
    lighting = lighting_translations(language)
    for platform, entries in lighting["entity"].items():
        updated["entity"].setdefault(platform, {}).update(entries)
    # Lighting owns its translations. Keep the other features' option flows.
    options = updated.setdefault("options", {})
    pl = language == "pl"
    selectors = updated.setdefault("selector", {})
    selectors.pop("air_outputs", None)
    selectors["bms_mode"] = {
        "options": {
            "auto": "Automatyczny" if pl else "Automatic",
            "heat_only": "Tylko grzanie" if pl else "Heating only",
            "cool_only": "Tylko chłodzenie" if pl else "Cooling only",
            "off": "Postój pompy" if pl else "Hold pump off",
        }
    }
    options.setdefault("error", {}).pop("missing_coil", None)
    options["error"].pop("invalid_fan_curve", None)
    options["error"]["minimum_above_capacity"] = (
        "Minimalny przepływ przekracza skonfigurowaną wydajność."
        if pl
        else "Minimum airflow exceeds the configured capacity."
    )
    options["error"]["exhaust_meter_required"] = (
        "Najpierw włącz potwierdzony pomiar przepływu wywiewu z centrali."
        if pl
        else "Enable the verified return airflow meter first."
    )
    for key, states in choices(pl).items():
        selectors[key] = {"options": states}
    options.setdefault("step", {})["air"] = {
        "title": "Hombee Air",
        "description": (
            "Smart Controls jest odczytywany lokalnie przez HTTP na porcie 80. "
            "Przełącznik „HAI: sterowanie” na urządzeniu włącza lokalne "
            "sterowanie oraz wysyłanie historii pomiarów, zużycia energii i decyzji "
            "do Hombee. Czujniki są opcjonalne. Zostaw puste pola liczników, "
            "aby wykryć je na urządzeniu centrali."
            if language == "pl"
            else "Smart Controls is read automatically over local HTTP on port 80. "
            "The HAI: control switch enables local control and "
            "sends measurement, energy and decision history to Hombee. Sensors "
            "are optional. Leave meters blank to detect them on the Air device."
        ),
        "data": {
            **{
                key: f"{label} ({FIELDS[key].unit})" if FIELDS[key].unit else label
                for key, label in _ratings(pl).items()
            },
            "use_wet_flow": (
                "Używaj potwierdzonego pomiaru wywiewu mokrego z centrali"
                if pl
                else "Use verified wet exhaust airflow sensor on the unit"
            ),
            "nominal_air_flow_m3h": (
                "Całkowity przepływ nominalny przy 100% wentylatorów (m³/h)"
                if pl
                else "Nominal total airflow at 100% fan speed (m³/h)"
            ),
            "maximum_air_flow_m3h": (
                "Maksymalny przepływ dla budynku (m³/h)"
                if pl
                else "Maximum building airflow (m³/h)"
            ),
            "minimum_fresh_air_m3h": (
                "Minimalny dopływ powietrza zewnętrznego dla budynku (m³/h)"
                if pl
                else "Minimum outdoor airflow for the building (m³/h)"
            ),
            "bms_coil_mode": (
                "Sterowanie pompą przez BMS (wybierz typ, sprawdź NO4/7/8)"
                if pl
                else "BMS pump control (select pump type, verify NO4/7/8)"
            ),
            "bms_changeover_s": (
                "Postój przed zmianą sezonu (s, domyślnie 60)"
                if pl
                else "Off before changeover (s, default 60)"
            ),
            "bms_cooling_min_outdoor_c": (
                "Minimalna temperatura zewnętrzna chłodzenia (°C, domyślnie 5)"
                if pl
                else "Minimum outdoor temperature for cooling (°C, default 5)"
            ),
            "air_diffuser_entity": (
                "Sterowanie nawiewnikiem (%), tylko po weryfikacji zabezpieczeń PLC"
                if pl
                else "Diffuser command (%), verify PLC interlocks first"
            ),
            **{
                f"aux_reg_{i}_entity": (
                    f"AUX {i} (%), sprawdź funkcję i zabezpieczenia PLC"
                    if pl
                    else f"AUX {i} (%), verify role and PLC interlocks"
                )
                for i in range(1, 7)
            },
            "comfort_band": (
                "Tolerancja temperatury (±°C)"
                if language == "pl"
                else "Temperature tolerance (±°C)"
            ),
            "co2_target": ("Cel CO₂ (ppm)" if language == "pl" else "CO₂ target (ppm)"),
            "min_gear": (
                "Zweryfikowany minimalny bieg wentylacji (1-3, "
                "domyślnie lokalny bieg HAI)"
                if language == "pl"
                else "Verified minimum fan speed (1-3, defaults to local HAI speed)"
            ),
            "power_entity": (
                "Moc wspólna lub centrali"
                if language == "pl"
                else "Combined or unit power"
            ),
            "energy_entity": (
                "Energia wspólna lub centrali"
                if language == "pl"
                else "Combined or unit energy"
            ),
            "pump_power_entity": (
                "Moc pompy (tylko osobny pomiar)"
                if language == "pl"
                else "Heat pump power (separate meter only)"
            ),
            "pump_energy_entity": (
                "Energia pompy (tylko osobny pomiar)"
                if language == "pl"
                else "Heat pump energy (separate meter only)"
            ),
            "temperature_entity": (
                "Temperatura w domu (°C)"
                if language == "pl"
                else "Indoor temperature (°C)"
            ),
            "humidity_entity": (
                "Wilgotność w domu (%)" if language == "pl" else "Indoor humidity (%)"
            ),
            "co2_entity": (
                "Stężenie CO₂ (ppm)" if language == "pl" else "CO₂ concentration (ppm)"
            ),
            "outdoor_humidity_entity": (
                "Wilgotność na zewnątrz (%)"
                if language == "pl"
                else "Outdoor humidity (%)"
            ),
            "defrost_entity": (
                "Odszranianie pompy (opcjonalny sygnał z HA)"
                if language == "pl"
                else "Heat pump defrost (optional HA signal)"
            ),
            "supply_flow_entity": (
                "Przepływ nawiewu zamiast odczytu PLC (m³/h)"
                if language == "pl"
                else "Supply flow instead of PLC reading (m³/h)"
            ),
            **{
                f"heater_{n}_kw": (
                    f"Moc znamionowa nagrzewnicy oporowej {n} (kW)"
                    if language == "pl"
                    else f"Resistance heater {n} rated power (kW)"
                )
                for n in range(1, 5)
            },
            "fresh_air_entity": (
                "Zmierzony przepływ świeżego powietrza (m³/h)"
                if language == "pl"
                else "Measured outdoor air flow (m³/h)"
            ),
            "occupied_entity": (
                "Obecność domowników" if language == "pl" else "Occupancy"
            ),
            "window_entity": ("Otwarte okno" if language == "pl" else "Open window"),
            "price_entity": (
                "Cena zakupu energii za kWh"
                if language == "pl"
                else "Purchase price per kWh"
            ),
            **installation_labels(pl),
        },
        "data_description": installation_help(pl),
    }
    air = options["step"]["air"]
    air["data"] = {key: f"HAI: {label}" for key, label in air["data"].items()}
    for section, labels in lighting["options"].items():
        options.setdefault(section, {}).update(labels)
    updated.setdefault("services", {}).update(lighting["services"])
    return {
        key: updated[key]
        for key in (
            "config",
            "options",
            "selector",
            "entity",
            "issues",
            "exceptions",
            "services",
        )
        if key in updated
    }


def main() -> int:
    strings = _load_json(COMPONENT_PATH / "strings.json")
    english = _load_json(TRANSLATIONS_PATH / "en.json")
    polish = _load_json(TRANSLATIONS_PATH / "pl.json")

    _write_json(
        COMPONENT_PATH / "strings.json", _with_generated_sections(strings, "en")
    )
    _write_json(TRANSLATIONS_PATH / "en.json", _with_generated_sections(english, "en"))
    _write_json(TRANSLATIONS_PATH / "pl.json", _with_generated_sections(polish, "pl"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
