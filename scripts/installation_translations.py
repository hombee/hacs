"""Air commissioning labels used by the options editor and entity platforms."""


def ratings_labels(pl):
    return {
        "ventilated_volume_m3": "Kubatura wentylowana" if pl else "Ventilated volume",
        "occupants": "Liczba mieszkańców" if pl else "Occupants",
        "rated_cop": "Znamionowy COP przy 7°C" if pl else "Rated COP at 7°C",
        "rated_eer": "Znamionowy EER przy 35°C" if pl else "Rated EER at 35°C",
        "glycol_pct": "Stężenie glikolu" if pl else "Glycol concentration",
        "fluid_freezing_point_c": (
            "Temperatura krzepnięcia płynu według producenta"
            if pl
            else "Manufacturer fluid freezing point"
        ),
        "minimum_supply_flow_m3h": (
            "Minimalny bezpieczny przepływ nawiewu"
            if pl
            else "Minimum safe supply airflow"
        ),
        "minimum_exhaust_flow_m3h": (
            "Minimalny bezpieczny przepływ wywiewu"
            if pl
            else "Minimum safe exhaust airflow"
        ),
        "supply_filter_loss_pct": (
            "Utrata przepływu przy końcowym oporze filtrów nawiewu"
            if pl
            else "Flow loss at final supply filter pressure drop"
        ),
        "exhaust_filter_loss_pct": (
            "Utrata przepływu przy końcowym oporze filtrów wywiewu"
            if pl
            else "Flow loss at final exhaust filter pressure drop"
        ),
    }


def choices(pl):
    return {
        "fan_topology": {
            "wet_exhaust": "Osobny wywiew mokry" if pl else "Separate wet exhaust",
            "balanced": (
                "Nawiew i całkowity wywiew" if pl else "Supply and total extract"
            ),
        },
        "glycol_type": {
            "water": "Woda" if pl else "Water",
            "propylene": "Glikol propylenowy" if pl else "Propylene glycol",
            "ethylene": "Glikol etylenowy" if pl else "Ethylene glycol",
        },
    }


def installation_labels(pl):
    return {
        "fan_topology": "Układ wentylatorów" if pl else "Fan layout",
        "glycol_type": "Czynnik w obiegu wodnym" if pl else "Water circuit fluid",
        "filter_test_enabled": (
            "Okresowy test filtrów" if pl else "Periodic filter test"
        ),
        "filters": (
            "Filtry i terminy wymiany" if pl else "Filters and replacement schedule"
        ),
        "probe_roles": (
            "Funkcje czujników dodatkowych" if pl else "Additional probe assignments"
        ),
        "supply_fan_curve": "Charakterystyka nawiewu" if pl else "Supply fan curve",
        "exhaust_fan_curve": "Charakterystyka wywiewu" if pl else "Exhaust fan curve",
        "coil_inlet_temperature_entity": (
            "Temperatura powietrza przed wymiennikiem pompy"
            if pl
            else "Air temperature entering the pump coil"
        ),
        "wet_inlet_temperature_entity": (
            "Temperatura wywiewu mokrego przed odzyskiem"
            if pl
            else "Wet exhaust temperature before recovery"
        ),
    }


_FILTER_EXAMPLE = """

```yaml
supply_filter_1:
  type: HEPA
  class: H13
  replaced_on: "2026-01-01"
  interval_days: 180
  stream: supply
  clean_pa: 40
  final_pa: 160
  switch_pa: 120
  pressure_exponent: 1.8
  service_volume_m3: 2500000
  reference_flow_m3h: 1800
  pressure_entity: sensor.filter_pressure
  flow_entity: sensor.filter_flow
```"""


def installation_help(pl):
    curve = (
        "Wpisz od 2 do 21 rosnących par [wysterowanie w %, przepływ w m³/h], "
        "np. [[0, 0], [50, 1650], [100, 3600]]."
        if pl
        else "Enter 2 to 21 increasing [speed %, airflow m³/h] pairs, "
        "e.g. [[0, 0], [50, 1650], [100, 3600]]."
    )
    return {
        "minimum_supply_flow_m3h": (
            "Wymaga sprawnego przepływomierza nawiewu. "
            "Brak pomiaru zablokuje zależne sterowanie."
            if pl
            else "Requires a working supply flow meter. "
            "A missing reading inhibits dependent control."
        ),
        "minimum_exhaust_flow_m3h": (
            "Wymaga pomiaru wywiewu z IR18 i włączenia go w ustawieniach."
            if pl
            else "Requires the verified IR18 exhaust measurement to be enabled."
        ),
        "coil_inlet_temperature_entity": (
            "Po przypisaniu wymagany jest pomiar w °C co najmniej raz na minutę. "
            "Utrata danych wstrzyma sterowanie pompą przez BMS."
            if pl
            else "Once assigned, this sensor must report °C at least once "
            "a minute. Stale data puts BMS pump control on hold."
        ),
        "filter_test_enabled": (
            "Zezwól raz w tygodniu na zwiększenie nawiewu do 15 punktów"
            " procentowych w trybie samej wentylacji z automatycznym"
            " sterowaniem wentylatorami."
            if pl
            else "Permit a weekly supply increase of up to 15 percentage points in"
            " fan-only mode with automatic fan control."
        ),
        "supply_fan_curve": curve,
        "exhaust_fan_curve": curve,
        "filters": (
            "Wpisz ustawienia w YAML dla supply_filter_1-2, return_filter_1-2 "
            "lub hepa_filter_1-6. Wpisz tylko potwierdzony próg presostatu"
            " (switch_pa), limit objętości (service_volume_m3) i strumień"
            " (fresh, supply, exhaust, recirculation). Przykład dla jednego"
            " filtra"
            if pl
            else "Enter YAML settings for supply_filter_1-2, return_filter_1-2 "
            "or hepa_filter_1-6. Enter only a verified trip pressure"
            " (switch_pa), volume budget (service_volume_m3) and path (fresh,"
            " supply, exhaust, recirculation). Single filter example"
        )
        + _FILTER_EXAMPLE,
        "probe_roles": (
            "Przypisz do aux1-4 lub free1-3 po jednej funkcji, np. "
            "`free1: room_temperature`. Sprawdź jednostkę AUX na centrali. "
            "Dostępne funkcje"
            if pl
            else "Assign a distinct role to each aux1-4 or free1-3, e.g. "
            "`free1: room_temperature`. Verify AUX units on the controller. "
            "Available roles"
        )
        + " (room_temperature, room_humidity, outdoor_temperature, "
        "outdoor_humidity, co2, supply_flow, fresh_air, water_return_temperature).",
        "fluid_freezing_point_c": (
            "Wartość z karty produktu dla danego stężenia. "
            "Nie zmienia zabezpieczeń sterownika."
            if pl
            else "Use the product data sheet for the actual concentration. "
            "Controller protections remain unchanged."
        ),
    }
