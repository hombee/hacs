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
    entities["switch"]["intelligence"] = {"name": "Intelligence"}
    entities["switch"]["intelligence_use_wet_flow"] = {
        "name": ("HAI: pomiar wywiewu mokrego" if pl else "HAI wet exhaust flow sensor")
    }
    entities["switch"]["intelligence_panel_diagnostics"] = {
        "name": "HAI: diagnostyka panelu" if pl else "HAI panel diagnostics"
    }
    entities["select"]["intelligence_coil_type"] = {
        "name": "HAI: typ chłodnico-nagrzewnicy" if pl else "HAI reversible coil type",
        "state": pumps,
    }
    entities["select"]["intelligence_bms_coil_mode"] = {
        "name": "HAI: tryb pompy ciepła" if pl else "HAI pump mode",
        "state": bms_modes,
    }
    entities["select"]["intelligence_min_gear"] = {
        "name": "HAI: minimalny bieg wentylatorów" if pl else "HAI minimum fan gear",
        "state": {
            "auto": "Automatyczny" if pl else "Automatic",
            "1": "1",
            "2": "2",
            "3": "3",
        },
    }
    for n in range(1, 5):
        entities["select"][f"intelligence_heater_{n}_type"] = {
            "name": f"HAI: typ nagrzewnicy {n}" if pl else f"HAI heater {n} type",
            "state": {
                **pumps,
                "resistive": "Nagrzewnica oporowa" if pl else "Resistance heater",
            },
        }
        entities["switch"][f"intelligence_heater_{n}"] = {
            "name": (
                f"HAI: zezwolenie na nagrzewnicę {n}" if pl else f"HAI allow heater {n}"
            )
        }
    hai_numbers = {
        "intelligence_comfort_band": (
            "HAI: pasmo komfortu" if pl else "HAI comfort band"
        ),
        "intelligence_co2_target": ("HAI: docelowe CO₂" if pl else "HAI CO₂ target"),
        "intelligence_nominal_air_flow_m3h": (
            "HAI: przepływ nominalny" if pl else "HAI nominal airflow"
        ),
        "intelligence_minimum_fresh_air_m3h": (
            "HAI: minimalny dopływ powietrza zewnętrznego"
            if pl
            else "HAI minimum outdoor airflow"
        ),
        "intelligence_bms_min_run_s": (
            "HAI: minimalny czas pracy pompy" if pl else "HAI pump minimum run time"
        ),
        "intelligence_bms_min_off_s": (
            "HAI: minimalny czas postoju pompy" if pl else "HAI pump minimum off time"
        ),
        "intelligence_bms_changeover_s": (
            "HAI: czas przełączenia kierunku pompy"
            if pl
            else "HAI pump changeover delay"
        ),
        "intelligence_bms_cooling_min_outdoor_c": (
            "HAI: minimalna temperatura zewnętrzna chłodzenia"
            if pl
            else "HAI minimum outdoor cooling temperature"
        ),
        "intelligence_defrost_supply_target": (
            "HAI: minimalna temperatura nawiewu w odszranianiu"
            if pl
            else "HAI defrost minimum supply temperature"
        ),
        "intelligence_defrost_max_kw": (
            "HAI: maksymalna moc dogrzewania w odszranianiu"
            if pl
            else "HAI defrost backup peak power"
        ),
        **{
            f"intelligence_heater_{n}_kw": (
                f"HAI: moc znamionowa nagrzewnicy {n}"
                if pl
                else f"HAI heater {n} rated power"
            )
            for n in range(1, 5)
        },
    }
    for key, label in _ratings(pl).items():
        hai_numbers[f"intelligence_{key}"] = f"HAI: {label}" if pl else f"HAI {label}"
    for key, label in hai_numbers.items():
        entities["number"][key] = {"name": label}
    entities.setdefault("text", {})["intelligence_supply_fan_curve"] = {
        "name": ("HAI: krzywa wentylatora nawiewu" if pl else "HAI supply fan curve")
    }
    entities["text"]["intelligence_return_fan_curve"] = {
        "name": ("HAI: krzywa wentylatora wywiewu" if pl else "HAI return fan curve")
    }
    entities["sensor"]["intelligence_status"] = {
        "name": "HAI: status" if pl else "HAI status",
        "state": {
            "off": "Wyłączone" if pl else "Off",
            "active": "Aktywne" if pl else "Active",
            "waiting": "Oczekuje" if pl else "Waiting",
            "hold": "Wstrzymane" if pl else "Hold",
            "error": "Błąd" if pl else "Error",
        },
    }
    entities["sensor"]["intelligence_bms_phase"] = {
        "name": "HAI: faza pompy ciepła" if pl else "HAI pump phase",
        "state": {
            "disabled": "Wyłączona" if pl else "Disabled",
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
    return entities


def _with_generated_sections(
    content: dict[str, Any],
    language: str,
) -> dict[str, Any]:
    updated = dict(content)
    updated["issues"] = {
        "active_alarm": (
            PL_ACTIVE_ALARM_ISSUE if language == "pl" else EN_ACTIVE_ALARM_ISSUE
        )
    }
    updated["entity"] = _entity_translations(language)
    program_states = updated["entity"]["select"]["program_mode"]["state"]
    updated["entity"]["climate"] = {
        "air_climate": {
            "state_attributes": {
                "preset_mode": {
                    "state": {
                        preset: program_states[preset] for preset in PRESET_TO_PROGRAM
                    }
                }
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
    options["error"]["invalid_fan_curve"] = (
        "Podaj trzy niemalejące liczby całkowite od 1 do 100 oddzielone przecinkami."
        if pl
        else "Enter three nondecreasing integers from 1 to 100 separated by commas."
    )
    options.setdefault("step", {})["air"] = {
        "title": "Hombee Air",
        "description": (
            "Przełącznik Hombee Air Intelligence na urządzeniu włącza lokalne "
            "sterowanie oraz wysyłanie historii pomiarów, zużycia energii i decyzji "
            "do Hombee. Czujniki są opcjonalne. Zostaw puste pola liczników, "
            "aby wykryć je na urządzeniu centrali."
            if language == "pl"
            else "The Hombee Air Intelligence device switch enables local control and "
            "sends measurement, energy and decision history to Hombee. Sensors "
            "are optional. Leave meters blank to detect them on the Air device."
        ),
        "data": {
            **{
                key: f"{label} ({FIELDS[key].unit})"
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
            "minimum_fresh_air_m3h": (
                "Minimalny dopływ powietrza zewnętrznego dla budynku (m³/h)"
                if pl
                else "Minimum outdoor airflow for the building (m³/h)"
            ),
            "supply_fan_curve": (
                "Nawiew HAI, prędkości dla biegów 1, 2 i 3 w % oddzielone przecinkami"
                if pl
                else "HAI supply fan speeds for levels 1, 2 and 3 in %, comma-separated"
            ),
            "return_fan_curve": (
                "Wywiew HAI, prędkości dla biegów 1, 2 i 3 w % oddzielone przecinkami"
                if pl
                else "HAI return fan speeds for levels 1, 2 and 3 in %, comma-separated"
            ),
            "bms_coil_mode": (
                "Sterowanie pompą przez BMS (wybierz typ, sprawdź NO4/7/8)"
                if pl
                else "BMS pump control (select pump type, verify NO4/7/8)"
            ),
            "bms_min_run_s": (
                "Minimalna praca pompy (s, domyślnie 300)"
                if pl
                else "Minimum run (s, default 300)"
            ),
            "bms_min_off_s": (
                "Minimalny postój pompy (s, domyślnie 300)"
                if pl
                else "Minimum off (s, default 300)"
            ),
            "bms_changeover_s": (
                "Postój przed zmianą sezonu (s, domyślnie 300)"
                if pl
                else "Off before changeover (s, default 300)"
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
            "defrost_supply_target": (
                "Minimalna temperatura nawiewu podczas odszraniania (°C)"
                if language == "pl"
                else "Minimum supply temperature during defrost (°C)"
            ),
            "defrost_max_kw": (
                "Dopuszczalna moc szczytowa dogrzewania (kW, domyślnie 0)"
                if language == "pl"
                else "Allowed peak backup power (kW, default 0)"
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
            "panel_diagnostics": (
                "Odczyt diagnostyki z lokalnego panelu Smart Controls (HTTP, port 80)"
                if language == "pl"
                else "Read local Smart Controls diagnostics (HTTP, port 80)"
            ),
        },
    }
    for section, labels in lighting["options"].items():
        options.setdefault(section, {}).update(labels)
    updated.setdefault("services", {}).update(lighting["services"])
    return {
        key: updated[key]
        for key in ("config", "options", "selector", "entity", "issues", "services")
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
