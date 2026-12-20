"""Names, states and attribute labels for the Air observation sensors."""


def observation_translations(language: str) -> dict:
    """Return labels shared by all numbered filter stages on a given air path."""
    entries = {}
    pl = language == "pl"

    def add(key, name, *, states=None, **attributes):
        entry = {"name": f"HAI: {name}"}
        if states:
            entry["state"] = states
        if attributes:
            entry["state_attributes"] = {
                attr: {"name": label} for attr, label in attributes.items()
            }
        if "stream" in attributes:
            labels = entry["state_attributes"]
            labels["stream"]["state"] = {
                "unassigned": "Nieprzypisany" if pl else "Unassigned",
                "supply": "Nawiew" if pl else "Supply",
                "fresh": "Powietrze zewnętrzne" if pl else "Outdoor air",
                "exhaust": "Wywiew" if pl else "Extract",
                "recirculation": "Recyrkulacja" if pl else "Recirculation",
                "inferred_supply": "Prawdopodobny nawiew" if pl else "Inferred supply",
            }
            sources = {
                "meter": "Pomiar" if pl else "Meter",
                "rating": "Wydajność nominalna" if pl else "Fan rating",
                "curve": "Charakterystyka wentylatora" if pl else "Fan curve",
            }
            labels["flow_source"]["state"] = {
                **sources,
                "mix": "Położenie przepustnicy" if pl else "Damper position",
                "single_pass": "Szacunek z nawiewu" if pl else "Supply estimate",
                "difference": "Różnica przepływów" if pl else "Flow difference",
                **{
                    f"inferred_{source}": (
                        "Przypuszczalny nawiew" if pl else "Inferred supply"
                    )
                    + " - "
                    + label
                    for source, label in sources.items()
                },
            }
        entries[f"intelligence_{key}"] = entry

    for hours in (1, 3, 6, 24):
        add(
            f"temperature_forecast_error_{hours}h",
            (
                f"Średni błąd bezwzględny prognozy temperatury w domu za {hours} h"
                if pl
                else f"Room temperature forecast MAE ({hours} h)"
            ),
            samples="Liczba porównań" if pl else "Scored forecasts",
            rmse_c=(
                "Pierwiastek błędu średniokwadratowego (°C)"
                if pl
                else "Root mean square error (°C)"
            ),
            bias_c=(
                "Średnia różnica prognoza minus pomiar (°C)"
                if pl
                else "Mean forecast minus observation (°C)"
            ),
        )

    runtime = "Czas pracy (h)" if pl else "Operating time (h)"
    starts = "Liczba uruchomień" if pl else "Starts"
    reason = "Przyczyna" if pl else "Reason"
    for side, label in {
        "supply": "filtr nawiewu" if pl else "supply filter",
        "return": "filtr wywiewu" if pl else "return filter",
        "hepa": "filtr HEPA" if pl else "HEPA filter",
    }.items():
        stage = label + " {number}"
        add(
            f"{side}_filter_status",
            stage + (" - stan" if pl else " status"),
            states={
                "insufficient_data": "Brak danych" if pl else "Insufficient data",
                "disabled": "Wejście wyłączone" if pl else "Input disabled",
                "monitoring": "Monitorowanie" if pl else "Monitoring",
                "service_due": "Wymagany serwis" if pl else "Service due",
                "alarm": "Alarm",
            },
            enabled="Aktywne wejście presostatu" if pl else "Pressure switch enabled",
            switch="Sygnał presostatu" if pl else "Pressure switch input",
            alarm="Alarm sterownika" if pl else "Controller alarm",
            last_alarm="Ostatni alarm" if pl else "Last alarm",
            running="Praca wentylatorów" if pl else "Fan operation",
            runtime_h=runtime,
            switch_changes=(
                "Zmiany stanu presostatu" if pl else "Pressure switch transitions"
            ),
        )
        add(
            f"{side}_filter_method",
            stage + (" - diagnostyka" if pl else " diagnostics"),
            states={
                "inactive": "Brak obserwacji" if pl else "No observations",
                "exposure": "Czas pracy i przepływ" if pl else "Runtime and flow",
                "missing_contact": (
                    "Brak sygnału presostatu"
                    if pl
                    else "Pressure switch signal missing"
                ),
                "suspect": (
                    "Sprawdź presostat na postoju"
                    if pl
                    else "Check switch with fans off"
                ),
                "below_threshold": (
                    "Poniżej progu presostatu" if pl else "Below switch threshold"
                ),
                "tripped": "Presostat zadziałał" if pl else "Pressure switch tripped",
                "bracket": (
                    "Oszacowany zakres zadziałania" if pl else "Estimated trip range"
                ),
                "differential": (
                    "Pomiar różnicy ciśnień"
                    if pl
                    else "Differential pressure measurement"
                ),
            },
            level="Poziom diagnostyki" if pl else "Diagnostic level",
            stream="Strumień powietrza" if pl else "Air path",
            flow_source="Źródło przepływu" if pl else "Flow source",
            clear_flow_m3h=(
                "Najwyższy przepływ bez alarmu (m³/h)"
                if pl
                else "Highest clear flow (m³/h)"
            ),
            trip_shift_pct=(
                "Spadek progu przepływu od wymiany (%)"
                if pl
                else "Trip flow decline since replacement (%)"
            ),
            trip_low_m3h=(
                "Dolna granica zadziałania (m³/h)" if pl else "Lower trip bound (m³/h)"
            ),
            trip_high_m3h=(
                "Górna granica zadziałania (m³/h)" if pl else "Upper trip bound (m³/h)"
            ),
            release_low_m3h=(
                "Dolna granica powrotu (m³/h)" if pl else "Lower reset bound (m³/h)"
            ),
            release_high_m3h=(
                "Górna granica powrotu (m³/h)" if pl else "Upper reset bound (m³/h)"
            ),
            resistance_low_pa=(
                "Dolna granica oporu (Pa)" if pl else "Lower resistance bound (Pa)"
            ),
            resistance_high_pa=(
                "Górna granica oporu (Pa)" if pl else "Upper resistance bound (Pa)"
            ),
            estimated_pressure_pa=(
                "Szacowany opór odniesienia (Pa)"
                if pl
                else "Estimated reference drop (Pa)"
            ),
            switch_trend_pa_day=(
                "Szacowany trend (Pa/dzień)" if pl else "Estimated trend (Pa/day)"
            ),
            switch_forecast_days=(
                "Prognoza z presostatu (dni)" if pl else "Switch forecast (days)"
            ),
        )
        add(
            f"{side}_filter_volume",
            stage + (" - objętość przefiltrowanego powietrza" if pl else " air volume"),
            coverage_pct="Pokrycie czasu pracy (%)" if pl else "Runtime coverage (%)",
            volume_used_pct=(
                "Wykorzystany limit objętości (%)" if pl else "Volume budget used (%)"
            ),
        )
        add(
            f"{side}_filter_loading",
            stage + (" - wykorzystany zakres oporu" if pl else " pressure rise used"),
            loading_low_pct=(
                "Szacowana dolna granica (%)" if pl else "Estimated lower bound (%)"
            ),
            loading_high_pct=(
                "Szacowana górna granica (%)" if pl else "Estimated upper bound (%)"
            ),
        )
        add(
            f"{side}_filter_remaining_days",
            stage + (" - czas do serwisu" if pl else " time to service"),
            service_on="Planowana wymiana" if pl else "Scheduled replacement",
            scheduled_days=(
                "Dni do planowanej wymiany"
                if pl
                else "Days until scheduled replacement"
            ),
            forecast_days=(
                "Dni do granicznego spadku ciśnienia"
                if pl
                else "Estimated days to final pressure drop"
            ),
        )
        add(
            f"{side}_filter_pressure",
            stage + (" - spadek ciśnienia" if pl else " pressure drop"),
            flow_m3h="Przepływ (m³/h)" if pl else "Airflow (m³/h)",
            at_reference_flow=(
                "Przepływ odniesienia osiągnięty" if pl else "At reference flow"
            ),
            loading_pct=(
                "Wykorzystany zakres oporu (%)" if pl else "Pressure rise used (%)"
            ),
            observed_days="Dni obserwacji" if pl else "Observed days",
            pressure_trend_pa_day=(
                "Trend spadku ciśnienia (Pa/dzień)"
                if pl
                else "Pressure drop trend (Pa/day)"
            ),
        )
    for output, label in {
        "supply_fan": "wentylator nawiewu" if pl else "supply fan",
        "return_fan": "wentylator wywiewu" if pl else "return fan",
        "heat_recovery": "odzysk ciepła" if pl else "heat recovery",
        "mix_damper": "przepustnica mieszająca" if pl else "mixing damper",
        "heater": "nagrzewnica 1" if pl else "heater 1",
        "humidifier": "nawilżacz" if pl else "humidifier",
    }.items():
        add(
            f"{output}_delta",
            label + (" - odchylenie wyjścia" if pl else " output deviation"),
            request_pct="Żądanie (%)" if pl else "Request (%)",
            output_pct="Wyjście analogowe (%)" if pl else "Analog output (%)",
            tracking_fault="Trwała rozbieżność" if pl else "Persistent mismatch",
            skew_s="Różnica czasu pomiarów (s)" if pl else "Sample time difference (s)",
            runtime_h="Czas aktywnego żądania (h)" if pl else "Request active time (h)",
            changes="Zmiany żądania" if pl else "Request changes",
            starts=starts,
        )
    add(
        "recovery_efficiency",
        (
            "sprawność temperaturowa odzysku"
            if pl
            else "heat recovery temperature efficiency"
        ),
        return_proxy_pct=(
            "Oszacowanie z wywiewu (%)" if pl else "Return air estimate (%)"
        ),
        rated_pct="Sprawność znamionowa (%)" if pl else "Rated efficiency (%)",
        reason=reason,
    )
    recovery = entries["intelligence_recovery_efficiency"]["state_attributes"]
    recovery["reason"]["state"] = {
        "inactive_or_partial_recovery": (
            "Odzysk wyłączony lub częściowy" if pl else "Recovery off or partial"
        ),
        "check_recovery_probes": (
            "Sprawdź czujniki odzysku ciepła" if pl else "Check recovery probes"
        ),
        "low_temperature_difference": (
            "Za mała różnica temperatur"
            if pl
            else "Insufficient temperature difference"
        ),
        "return_proxy": (
            "Oszacowanie z temperatury wywiewu" if pl else "Return temperature estimate"
        ),
    }
    add(
        "pump_cop",
        "COP pompy dla ciepła jawnego" if pl else "pump sensible COP",
        direction="Tryb pracy" if pl else "Operating mode",
        runtime_h=runtime,
        starts=starts,
        measured_power_kw=(
            "Zmierzona moc elektryczna (kW)" if pl else "Measured electrical power (kW)"
        ),
        sensible_kw="Moc jawna (kW)" if pl else "Sensible capacity (kW)",
        rated_cop="Znamionowy COP lub EER" if pl else "Rated COP or EER",
        reason=reason,
    )
    pump = entries["intelligence_pump_cop"]["state_attributes"]
    pump["direction"]["state"] = {
        "heat": "Grzanie" if pl else "Heating",
        "cool": "Chłodzenie" if pl else "Cooling",
    }
    pump["reason"]["state"] = {
        "inactive": "Pompa nie pracuje" if pl else "Pump inactive",
        "unconfirmed_measurements": (
            "Brak potwierdzonych pomiarów" if pl else "Unconfirmed measurements"
        ),
        "stabilizing": "Stabilizacja" if pl else "Stabilizing",
    }
    add(
        "pump_degradation",
        "spadek sprawności pompy" if pl else "pump efficiency loss",
        baseline_cop="Referencyjny COP" if pl else "Baseline COP",
        matched_days="Porównywalne dni" if pl else "Matched days",
    )
    add(
        "recommendation",
        "zalecenie serwisowe" if pl else "service recommendation",
        states={
            "none": "Brak zaleceń" if pl else "No recommendations",
            "inspect_filters": "Sprawdź filtry" if pl else "Inspect filters",
            "configure_filter_service": (
                "Ustaw harmonogram wymiany filtrów"
                if pl
                else "Set filter service schedule"
            ),
            "calibrate_filter_pressure": (
                "Skalibruj pomiar oporu filtrów"
                if pl
                else "Calibrate filter pressure drop"
            ),
            "check_output_tracking": (
                "Sprawdź wyjścia analogowe" if pl else "Check analog outputs"
            ),
            "check_recovery_probes": (
                "Sprawdź czujniki odzysku ciepła"
                if pl
                else "Check heat recovery probes"
            ),
            "calibrate_airflow": (
                "Skalibruj pomiar przepływu" if pl else "Calibrate airflow"
            ),
            "measure_coil_inlet": (
                "Zmierz temperaturę przed wymiennikiem pompy"
                if pl
                else "Measure pump coil inlet temperature"
            ),
            "meter_pump": (
                "Podłącz osobny licznik pompy" if pl else "Use a separate pump meter"
            ),
            "inspect_pump": "Sprawdź pompę ciepła" if pl else "Inspect heat pump",
        },
        recommendations="Wszystkie zalecenia" if pl else "All recommendations",
    )
    add(
        "panel_health",
        "stan komunikacji z panelem" if pl else "panel communication",
        states={
            "pending": "Oczekiwanie na odczyt" if pl else "Waiting for data",
            "unsupported": "Brak rozpoznanych danych" if pl else "No recognized data",
            "critical_data_missing": (
                "Brak danych zabezpieczeń" if pl else "Missing safety data"
            ),
            "partial": "Niepełne dane" if pl else "Partial data",
            "ok": "Pełne dane" if pl else "Complete",
        },
        groups="Stan i czasy odczytów grup" if pl else "Group status and timestamps",
    )
    add(
        "airflow_source",
        "źródło potwierdzenia nawiewu" if pl else "supply airflow evidence",
        states={
            "external": "Czujnik zewnętrzny" if pl else "External flow meter",
            "plc": "Pomiar sterownika" if pl else "Controller flow meter",
            "pressure": "Pomiar ciśnienia" if pl else "Pressure sensor",
            "pressure_switch": "Presostat" if pl else "Pressure switch",
            "unconfirmed": "Brak potwierdzenia" if pl else "Unconfirmed",
        },
        supply_flow_m3h="Nawiew (m³/h)" if pl else "Supply airflow (m³/h)",
        supply_flow_measured="Nawiew zmierzony" if pl else "Measured supply airflow",
        exhaust_flow_m3h="Wywiew (m³/h)" if pl else "Exhaust airflow (m³/h)",
        exhaust_flow_measured="Wywiew zmierzony" if pl else "Measured exhaust airflow",
        supply_pressure_pa="Ciśnienie nawiewu (Pa)" if pl else "Supply pressure (Pa)",
        exhaust_pressure_pa="Ciśnienie wywiewu (Pa)" if pl else "Exhaust pressure (Pa)",
        airflow_limits_met=(
            "Spełnione wymagania przepływu" if pl else "Airflow limits met"
        ),
        heater_airflow_permitted=(
            "Przepływ pozwala na grzanie" if pl else "Airflow permits heating"
        ),
    )
    add(
        "water_freeze_margin",
        "zapas do krzepnięcia płynu" if pl else "fluid freezing margin",
        water_return_temperature_c=(
            "Temperatura powrotu (°C)" if pl else "Return fluid temperature (°C)"
        ),
        water_frost_limit_c=(
            "Próg ochrony sterownika (°C)" if pl else "Controller frost limit (°C)"
        ),
        water_frost_risk="Ryzyko zamarzania" if pl else "Frost risk",
    )
    return entries
