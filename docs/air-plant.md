# Offline Hombee Air plant

Run from the HACS root after installing the development dependencies.

```sh
uv run --locked python -m scripts.simulate_air --minutes 60 > runs.csv
uv run --locked python -m scripts.simulate_air --minutes 10 --model LV2200-water --case winter --case free-cooling
uv run --locked pytest tests/test_air_plant.py
```

The simulator uses frozen selection sheets from `legacy_ratings.py` as test
fixtures. HAI converts older selections once and runs on [individual ratings](air-intelligence.md#equipment-ratings).
The simulator and HAI share air streams, condensation, fan
power and coil energy balance in `intelligence/plant.py`. The two sides use
the same nominal coil response times. The independent single-zone building
and injected faults live in `scripts/air_plant.py` and `scripts/simulate_air.py`.
This is a closed-loop regression test. It cannot validate the assumed pump
parameters against a real machine. The restricted and missing wet flow cases
provide measured wet flow to HAI. The reversed and nonlinear mixer cases
change only the simulated plant, leaving the planner unaware of the faults.

The simulator invokes the production sensor conversion, guard, planner, plan validation and component target functions without a running Home Assistant, network, PLC, telemetry or any writer. Every 10 seconds, simulated observations from the last step are fed back as scaled register values. The controller replans every 300 seconds. Each case starts with fresh estimator state, a 22 °C / 40% RH target, no Autopilot and no meter. There is no emulation of PLC programs, manual ownership conflicts, communication, defrost or icing. The simulated heat pump has permission in the indicated direction. Resistive heat is excluded. On guard failure or loss of direct control, the trace ends at the evaluation time. It does not predict the subsequent PLC response.

## Geometry and data

The Rotor-Vent section drawing and the selection sheets show five connections. The outdoor side of the bypass follows the specified Hombee arrangement.

```text
wet extract ────────────── exchanger B ── exhaust fan ── outdoors
                              ↕ heat only
intake ── damper ──┬────── exchanger A ──┐
                   └────── bypass ───────┤
dry return ────────────── recirculation ─┴─ mixer ─ conditioning ─ supply
```

The fans and filters are lumped into the rated operating points. The internal order of the supply fan and coil varies by model. No fan heat or filter pressure changes are simulated. The following independent design points come from the fan and exchanger sections of the Rotor-Vent selection sheets. Flow units are m³/h. The coil type for LV2200-water follows the water/glycol details on page 8.

| Selection | Supply | Wet fan | Each exchanger side | Winter effectiveness |
| --- | ---: | ---: | ---: | ---: |
| LV2200-water | 2200 | 300 | 367 | 92.4% |
| LV2200-DX | 2200 | 300 | 367 | 92.4% |
| L2700-DX | 2700 | 450 | 450 | 92.7% |
| LV3600-DX | 3600 | 600 | 600 | 91.0% |
| LS1250 | 1250 | 150 | 150 | 97.2% |
| LS2200 | 2200 | 300 | 300 | 96.2% |
| LS3300 | 3300 | 400 | 400 | 95.9% |
| LS4850 | 4850 | 500 | 500 | 96.7% |

Checks use −20 °C at saturation and return air at 18 °C, 40% RH for LS and 45% for the other units. The rated recovery efficiency is an input. Checking temperatures at these points tests arithmetic and mixing only. LV2200 uses 367 m³/h for the exchanger check and 300 m³/h for mixing. For LS3300 the calculated winter transfer is 4.90 kW at the stated 400 m³/h, while the sheet lists 6.1 kW. The model retains the stated flows and effectiveness.

## Assumptions to verify on each unit

| HR | Physical interpretation in this simulation |
| --- | --- |
| 416, 417 | Independent supply and wet fan speeds. Flow is linear in speed. Electrical power follows a cubic approximation for each fan. The assumed speed curves are 40/75/100 and 30/75/100. |
| 414, 427 | Intake fraction is 0.16 × (HR414 / 16)^p, capped at one sixth of nominal flow, with the outdoor shutoff open. Default p is 1. Slow and fast curves use 2 and 0.5. Dry return supplies the rest. |
| 415 | Assumed fraction of intake going through the core. 0% means full outdoor bypass. The reversed case tests opposite polarity. Wet extract always goes through the core, even with full bypass. |
| 425 | Signed heating or cooling capacity proportional to demand. First-order lag of 180 s for water or 30 s for DX. |
| 418 | Steam proportional to demand. Assume zero native steam when released (101). |

The rated effectiveness is held constant off design. Following the [EnergyPlus heat exchanger energy balance](https://bigladdersoftware.com/epx/docs/22-1/engineering-reference/heat-exchangers.html), transfer is limited by the smaller heat capacity rate of the two active streams. No moisture crosses the plates. Mix by dry-air enthalpy and humidity ratio at standard pressure. Condensate drains at reference enthalpy. Coil dehumidification occurs only at saturation. Steam adds 2676 kJ/kg. Dry-air density is fixed at 1.2 kg/m³.

The house is a single 500 m³ zone with 4 kWh/K thermal capacity and 0.1 kW/K transmission loss. Each occupant adds 75 W, 50 g/h water and 18 L/h CO₂. Ambient CO₂ is 420 ppm. A shower imposes 26 °C and 90% RH at the wet inlet. The excess is exhausted locally. The unknown-RH case hides outdoor humidity from HAI but sets it to 70% in the plant.

The `no-co2-away`, `no-co2-comfort` and `no-co2-guests` scenarios omit the
CO₂ register for the whole run. In `co2-dropout` the reading disappears
at 120 s and returns at 600 s. Run for at least 11 minutes to include
recovery. The CSV separates the simulated zone concentration at the end of
the step (`ppm`) from the sensor input at the start (`measured_ppm`, blank
if missing). Only the latter reaches HAI.

CSV flow columns are m³/h. Negative balance means an assumed compensating infiltration through the envelope. Positive balance means exfiltration. There is no duct or building pressure solver. Neither the indicated opening nor the calculated imbalance establishes a measured airflow. Calibrate with simultaneous supply, outdoor and wet flows at multiple speeds and damper positions, wet inlet and outlet temperatures, bypass end stops and power measurements.

Positive hx_kw and coil_kw warm the supply. Negative values cool it. Both are thermal. Fan and steam power are electrical estimates. No compressor electricity or savings can be inferred. Pressures, frost protection, actual commissioning limits and an installed unit's variant cannot be established from these simulations.
