# Hombee Air Intelligence

## Setup and control

In Home Assistant, open **Settings → Devices & services → Hombee → Devices**.
Choose the Air unit and turn on **HAI: control** under Controls.
Each unit starts with the switch off. The switch controls both local supervision
and analytics, and takes full control over all installed components immediately.
While Intelligence is enabled, all direct PLC register writes through Home
Assistant (entities, services, and controller clock sync) are blocked. Most
HAI settings remain editable during operation. Turn HAI off to change
the pump channel. It does not start a stopped unit. The switch stays
on during a temporary hold. Inspect its `control_status`, `reason`,
`last_decision`, `restore_pending` and `analytics` attributes (or the
diagnostic **HAI: status** and **HAI: pump phase** sensors) to see why.

Intelligence checks running status, fan operation, direction and interlocks.
It can run during a schedule when the unit reports normal operation. It
does not choose or edit a PLC program. Off, Standby, startup, unit-wide
defrost, blocking alarms and other service overrides prevent takeover.

## Configuration through MCP

Use `get_hombee_air_configuration` with the Home Assistant installation key.
The administrator connection returns one snapshot per loaded Air entry.
Select the unit by `entryId`. Its `options` include explicitly saved overrides.
The `control` object includes local targets, profile, heater types, permissions
and switch state. Compare configured groups with `ownedOutputs`,
`controlStatus` and `reason` to check actual takeover.

For `update_hombee_air_configuration`, send the installation key, entry ID,
the latest `revision` as `expectedRevision` and a new `idempotencyKey`.
Choose one of the following edits.

* Set fields in `options` or remove overrides by name in `resetOptions`.
  Unmentioned fields survive the update.
  Map AUX and diffuser inputs only after commissioning their physical functions.
* Set one field in `control`. Stage local objectives while disabled, then
  enable separately. The profile `auto` follows the unit program.
  Classify each heater before granting permission in a separate request.
  Changing heat source type can revoke existing backup permissions.

Each successful mutation returns the updated unit. Read again after a
conflict, timeout or failed reload before deciding on another change.
The administrator WebSocket commands are `hombee/air/options/get` and
`hombee/air/options/update`. They never accept arbitrary register writes.

The planner runs locally when Autopilot is absent, its advice expires,
the solver versions differ or internet access fails. Valid advice is
used again automatically. Local interlocks and the configured output
selection apply in both modes.

## Direct outputs

When enabled, Intelligence automatically takes full control over all installed
component groups (permitted fans, selected pump channel, heat
exchanger, humidifier, mixing damper, isolation damper, coolers, and heat pumps)
and journals each channel's pre-HAI value before writing whole percentages
(0–100) to HR400–427. When Intelligence is turned off, every channel it
controlled is restored to its pre-HAI value (typically 101 for automatic mode).
HAI replans every minute and on changes such as a new occupancy profile,
a CO₂ boost threshold crossing or loss of the sensor. During control it
polls live readings every 5 seconds and settings every 30 seconds. It
rechecks a hold or recoverable error after 10 seconds. Modbus write pacing
and safety interlocks still apply. The actual intervals depend on PLC latency.

With the switch on, the climate entity edits local targets stored per Air
unit in Home Assistant. Initial targets are 22 °C, 40% RH and fan level 2.
They persist across restarts. PLC program targets do not seed, constrain or
confirm these objectives. They can still appear in the raw history. With
the switch off, the climate entity again displays and edits the PLC program.
Automatic fan control respects the PLC speed limits and the building's airflow
cap. Fixed levels use 40%, 75% and 100% of the capped maximum, subject to
the lower limit.

### Automatic fan minimum and pressure protection

HAI learns a separate minimum per fan bank in automatic mode when the
corresponding pressure switch is explicitly enabled and healthy. The learned
minimum starts at 30% and never exceeds 30%. Ordinary control respects the
commissioned PLC minimum. The manual test can lower that setting from 30%
on the supply (HR314) or exhaust (HR316) bank. Independent airflow, gear,
balance and ventilation limits continue to apply. During thermal demand or a dirty-filter indication it reserves
30% on monitored banks within the operating limits. Higher speeds remain
available for heating, cooling and air quality.

Press **HAI: Test minimum speed** in Controls to start a supervised test.
Press again to cancel. HAI never schedules a test automatically. Inspect
**HAI: Minimum speed test result** for the current stage, target percentage,
lowest confirmed supply and exhaust commands, or the reason for stopping.
HAI must be active with automatic fans, an idle thermal plant, PLC permission,
room temperature 18–26 °C, outdoor temperature 12–26 °C and indoor humidity
25–65%. The test can cause a pressure trip that requires intervention.
Run it only while attending the unit.

A linked Autopilot forecast can stay active and refresh during the manual
test. An active household temperature command or a competing filter test
still blocks the sweep. Scheduled filter tests continue to wait until the
linked forecast is inactive.

One bank at a time, HAI checks the current floor and steps down one
percentage point every 30 seconds with matching feedback and healthy
pressure. A delayed response restarts the observation period at the first
matching reading. Allow up to 60 seconds to reach each command. A stronger
ventilation demand always wins. The test stops at 15% or the first
independent operating limit. It never lowers an unmonitored bank.

At the PLC floor, the button authorizes a persistent change. HAI saves
the pending step, rechecks the live permits, writes the new minimum,
verifies readback and immediately replans the fan command. Confirmed
changes remain in the PLC after the test, including after cancellation or
disabling HAI. Cancelling, a telemetry gap over 25 seconds, handback or
restart rolls back an unconfirmed step. If communication fails, the trial
value can remain in the PLC until reconnection. HAI retries recovery
without resuming the test and leaves a different panel setting alone.

A pressure trip with recent HAI ownership raises the operating floor to
at least three points above the failed command, capped at 30%. A trip at or
above 30% raises a Home Assistant Repairs warning to check the filters,
ducts, fan and pressure switch. Five minutes of confirmed healthy operation
at 30% clears this maintenance hint. The control switch's `fan_minimum`
attribute shows the learned minimum, effective floor and service flag.
HAI stores these learned minima, service flags and any pending recovery.

PremiumBox+ v1.0.019, pages 31 and 33, describes filter dirt indications
A29–A36 and A75–A78 as advisory. HAI can continue heating on a running unit
with explicit PLC permission, a healthy supply pressure switch and all other
permits intact. The indications remain visible and suspend downward tests.
A23–A25 (pressure loss), a lost pressure contact, A37 (filter hours) and
unclassified alarms still prevent control. HAI releases its overrides,
keeps monitoring and never automatically resets an alarm. Verify the alarm
table and pressure switch polarity for the installed firmware.

### Operator reset

After inspecting the unit and correcting the cause, use **HAI: Reset fan
pressure alarms and start HAI**. Resetting the PLC can let its own program
resume, so keep clear of moving parts. HR62 is global. The button pulses
it once only for A24 or A25, optionally accompanied by A23, with healthy
corresponding contacts, PLC permission, released overrides and no other
alarm. Unresolved faults require local service. A23 alone is ambiguous.
The button never writes individual alarm bits or the program selector.
It verifies HR62 returned to zero and checks the alarm list again.
If there are no alarms it skips the pulse. A successful action replans
immediately or enables HAI (including its usual analytics) if disabled.
HAI still needs a running unit and all ordinary control permits.

### Fan response during heating and cooling

In automatic mode the planner budgets for rated pump output. It penalizes
high fan speeds and large changes between running and idle speeds. These
preferences affect the score only. Estimated power and energy retain their
physical units. The writer checks the selected coil or PC channel again
on each control scan. A planned start that the live demand check rejects
leaves the normal ventilation floor in effect. An accepted start uses
the live duct temperature from the first scan, including during the
20-second relay confirmation window. Each scan projects from the observed
temperature lift. Repeating the start request cannot accumulate a fictitious
thermal load. A confirmed run continues to receive airflow even when the
next plan requests a stop. Unexpected or contradictory relay feedback
restores rated sizing.

During a confirmed run HAI estimates sensible delivery from airflow and the
temperature change across the coil. It uses room temperature as a proxy
when no inlet sensor is configured and reserves more capacity when either
flow or inlet temperature is estimated. It projects a return to full power
over 20 seconds for direct expansion or 60 seconds for water. A fast
approach to a duct limit restores rated sizing and holds it for 30 or 60
seconds respectively. Missing measurements, long gaps, defrost and handback
interrupt adaptation. The estimate cannot authorize a compressor start.
The duct cutouts, paired fan limits, ventilation floor and minimum pump
times remain independent. Compare the planned speed to the actual fan
override and PLC feedback when reviewing a cycle.

### Passive thermal learning

Confirmed heating and cooling runs update separate local response profiles
without any scheduled fan or heater tests. After steady operation for one
coil time constant (30 seconds for DX, 180 seconds for water), HAI samples
sensible delivery at intervals of at least 30 seconds. Three consistent
observations start adjusting the live fan forecast automatically. Each
additional observation increases the weight by three percentage points up
to 30%. The weight applies to the predicted rise toward full load, never
directly to fan speed. The current delivery estimate and its uncertainty
reserve still apply. The last decision exposes `thermal_learning_weight`.

The profiles survive HA restarts. A new run needs fresh relay and temperature
feedback. The learned correction requires comparable equipment, flow source,
direction, inlet and outdoor temperature and expires after seven days without
a matching update. Unstable outlet temperatures, additional heating, cooling
or humidification, filter warnings and small duct margins suspend learning.
Estimated airflow and room temperature can support the relative correction.
They cannot establish a measured flow or COP.

### Mixing and wet exhaust

In automatic mode HAI estimates a useful outdoor opening from the ventilation
floor, thermal and humidity demand and the lowest reachable wet exhaust.
It matches the exhaust to this intake and rounds the damper to the closest
feasible opening at the actual ramp step. Minimum ventilation and CO₂ boost
take priority over exact balance. Pressure limits can force excess outdoor
air even in Economy. Closing the intake alone would cause infiltration.

On units with a recirculation branch and separate wet exhaust, the supply
fan moves both recirculated and outdoor air. Compare the outdoor intake to
the wet exhaust, not the total supply to the wet exhaust. At 85% of 3600 m³/h
and a 3% outdoor fraction, the estimated intake is 91.8 m³/h. At 15% of
600 m³/h, the estimated exhaust is 90 m³/h. During a ramp the estimates
use the fan commands for that cycle. Neither fan percentages nor damper
position establish measured airflow. Verify both streams on site.

These are service overrides. Before selecting a channel, confirm on the
installed PLC that alarm, frost, fire and airflow interlocks retain priority,
that the command direction is correct and that 101 releases the channel.
Readback confirms a register value only. The integration does not change
protection settings or write equipment enable flags.

| Holding registers | Control |
| --- | --- |
| 400–403 | Each heater requires an assigned type, individual permission and an enabled PLC channel. Resistance backup follows the separate defrost rules below. |
| 404–407 | Modulate active cooling stages in cooling mode. |
| 408–413 | Control the selected PC through separate heating and cooling overrides. |
| 414 | Control the outdoor-air fraction on a verified increasing-opening mixer. HAI commands at most 16%. |
| 415 | Adjust heat recovery using indoor and outdoor temperature and the planned target. |
| 416–417 | Apply paired fan speeds within the configured limits. Pressure, airflow and air quality regulation keep priority. |
| 418 | Modulate humidification from the local RH error below the duct humidity limit. |
| 419–424, 426 | Map a local percentage sensor for each known AUX function or diffuser. Missing, invalid or stale input releases that output. |
| 425 | Modulate the reversible coil and optionally start or stop it via BMS. |
| 427 | Maintain a verified open isolation damper during operation. |

The unit must already be running. The controller checks physical run and
direction contacts, installed equipment and safety limits before modulation.
Smart Controls is read automatically. Enabled fire, frost, fan pressure switch, cooler
alarm and heater overload signals inhibit control. An enabled water return
probe also inhibits control at or below its frost limit. A disabled probe
cannot provide this protection. Normal thermal,
humidity and recovery adjustments are limited to five percentage points
from observed output per scan. Demands are released outside the seasonal
supply temperature bounds or on an unapproved separate heater request. The integration
checks permits before writes, journals the old and intended values and
verifies the resulting register values. No direct commands are issued to
a unit that lacks commissioned mappings.

### Outdoor airflow and occupancy

In **Configure**, enter the unit's total nominal supply flow at 100% fan
speed in m³/h, including recirculation. Select the mixer for HR414 control.
Select both fans to adjust speed and the heat exchanger for recovery control.
HR427 remains a separate isolation damper. The 16% limit applies only to
HAI commands for HR414. A release to 101 hands that channel back to the PLC.

The model treats the building as one well-mixed zone. With Intelligence
enabled, the climate presets select local occupancy profiles. Initially
they follow the unit's operating status, with Comfort as the fallback.
Choosing a profile in HA saves it locally across restarts without changing
PLC programs, comfort targets or schedules.

| Profile | Assumed occupancy | Outdoor airflow with the default floor |
| --- | ---: | ---: |
| Economy | 0 | 30 m³/h |
| Comfort | 3 (2–3 people) | 60 m³/h |
| Comfort+ | 10 (8–10 people) | 200 m³/h |

The table shows defaults. The configured occupant count replaces the Comfort
count. Comfort+ assumes at least ten people. A configured ventilated volume
lets HAI calculate air changes and model moisture dilution and occupant
gains. Use the actual served volume, excluding unventilated areas.

The planner takes the greater of the configured building minimum and
20 m³/h per assumed person. Set the minimum from the building design,
including extraction requirements. The 30 m³/h default is a planning
assumption, not a site assessment. A positive or unavailable configured
presence sensor raises Economy to at least Comfort demand. High CO₂ can
request more ventilation. When the mixer cannot meet the floor, HAI can
raise the paired fans by one level per planning cycle within local limits.

CO₂ is optional. No special setting is required for installations without a
sensor. If the selected reading is absent, disabled, stale in HA or outside
300–20,000 ppm, HAI uses the profile and building floor above. The decision
reports `co2_available: false` and the sample carries no CO₂ value. Outdoor
temperature, humidity and recovery optimization continue. A missing reading
cannot authorize a reduction below the local baseline. A blocking PLC alarm,
including A10, still triggers handback.

With a configured mixer and usable rated flow, `profile_ventilation` tracks
the profile without CO₂ feedback. After a high reading triggers a boost,
loss of the sensor keeps that boost for one minute from detection (`co2_boost_hold`). Then the fans can step down one gear per cycle
if the outdoor-air floor and current Autopilot request permit it. Sensor
recovery triggers replanning on the next scan. Air quality remains unknown
while the reading is missing. When an external sensor fails, a valid native
reading is used only if the panel explicitly confirms the probe is enabled.
If both CO₂ and the nominal airflow rating are missing, automatic fan
control uses the local fan level as its minimum.

The model prefers measured total supply and scales it for planned fan speed
changes using the configured fan curve. Without a curve or meter, it
multiplies nominal flow by the supply speed fraction. See [Air
commissioning](air-commissioning.md) for topology, calibration and meter
requirements.
It estimates outdoor airflow as the supply flow times the opening fraction,
limited to one sixth of nominal flow. The independent 16% command limit
rounds down, so modeled delivery at full speed can be less than one sixth.
A fresh-air flow sensor can increase the requested minimum or tighten the
opening limit. Verify actual flow on site because damper travel and flow
may not be proportional. Estimated outdoor flow never authorizes resistance heating.
Without a nominal rating or usable flow estimate, only the bounded CO₂
boost operates on the mixer.

Each scan evaluates the permitted whole-percent openings together with heat
recovery. HAI compares the remaining heating or cooling load and the cost
of adding or removing moisture. For example, warm outdoor air can reduce
coil demand when the building needs heat. Cool humid air may be expensive
to dry. Without outdoor humidity, the comparison uses temperature alone.

### Equipment ratings

Enter the installed unit's design values in **Configure** or edit the HAI
number entities under **Configuration**. Leave unknown values blank. The
example shows a water coil. Set the coil type separately. Ratings never
grant control permissions.

| Setting | Option | Example |
|---|---|---:|
| Nominal supply | `nominal_air_flow_m3h` | 2700 m³/h |
| Wet exhaust | `rated_wet_flow_m3h` | 450 m³/h |
| Heat recovery efficiency | `recovery_efficiency_pct` | 92.7% |
| Supply fan electrical power | `supply_fan_w` | 1137 W |
| Exhaust fan electrical power | `exhaust_fan_w` | 101 W |
| Coil heating capacity | `coil_heat_kw` | 10.1 kW |
| Coil cooling capacity | `coil_cool_kw` | 9.9 kW |
| Steam output | `steam_kg_h` | 4 kg/h |
| Humidifier electrical power | `steam_kw` | 3.1 kW |

The planner uses the steam ratings together when steam control is enabled.
Admin WebSocket clients receive the full set of configured ratings and
the selected pump channel on both `hombee/air/options/get` and
`hombee/air/options/update`. Use `resetOptions` to clear individual ratings.

Enable the wet exhaust measurement option only when the return flow register
has been verified to measure the wet branch. A measured zero then means no
recoverable heat. Otherwise HAI estimates wet flow using the commissioned
return speed and rated wet exhaust flow. Measured fresh flow at a known damper
opening calibrates the local slope. The planner and live mixer include heat
recovery limited by the smaller active stream, condensation and the thermal
and moisture cost of infiltration. A small imbalance penalty breaks close
trade-offs. The wet exhaust never enters recirculation. Without a wet estimate
HAI assumes balanced exchange. Missing ratings default to 75% effectiveness,
315 W supply fan power and no additional exhaust fan power. Estimated flows cannot prove balance.

Inspect `last_decision` for the required and estimated outdoor flows, the
capacity and command limits, measurement flags and `fresh_air_shortfall_m3h`.
The shortfall uses measured outdoor flow when available, otherwise the
model estimate. Positive shortfall indicates unmet demand at this scan.

With wet flow information, inspect `wet_flow_m3h`, `wet_flow_measured`,
`air_balance_m3h` and `recirculation_m3h`. Negative balance indicates possible
infiltration. The normal alarm and handback rules remain in force.

### Heat pump control channel

Turn HAI off and wait for output restoration. Under **Configuration**, use
**HAI heat pump control channel** to select the installed output pair.
The selection is stored per unit. Set the air-to-air or air-to-water type
separately. Changing the channel does not issue a Modbus command. It
revokes resistance heater permissions. Recheck the defrost backup pairing
before granting permission again.

| Channel | Heating | Cooling | Feedback |
| --- | --- | --- | --- |
| Reversible coil (default) | HR425 | HR425 | Coil contacts and Y4 |
| PC1 | HR408 | HR409 | PC1 contacts and output levels |
| PC2 | HR410 | HR411 | PC2 contacts and output levels |
| PC3 | HR412 | HR413 | PC3 contacts and output levels |

Confirm the PLC mapping, shared season control, interlocks and response to
zero before enabling HAI. The selected PC must be enabled in the PLC and
both overrides must be in automatic mode (101). HAI takes both to zero,
waits for a confirmed stop and observes the minimum off time. Only one
direction can receive 100%. A conflicting contact or opposite demand
stops operation. HAI leaves HR425 and the other PC overrides alone in PC
mode. An unconfigured pump type prevents PC control.

Write `control.pump_channel` as `coil`, `pc1`,
`pc2` or `pc3` while HAI is off. All clients share the same revision.

### Pump start, stop and BMS season

When the reversible coil has a heat pump type (`intelligence_coil_type`),
Intelligence automatically takes full BMS season and pump control (`bms_coil_mode`
defaults to `auto`). Conflicting PLC season settings (`auto_season`,
`unit_season_transition_period_unlock`, `season_source`, `unit_season_bms`)
are journaled and overridden immediately once the coil is safely stopped, and
restored to their pre-HAI values when Intelligence is turned off. Hardware
interlocks remain enforced: the coil is always brought to neutral before
changing season, and minimum run, off, changeover, and outdoor temperature
limits are respected. For HR425, confirm NO4 is run, NO7 is heat and NO8 is cool,
including physical mutual exclusion and stop on zero. Do not enable this on a
different wiring scheme. Software can verify reported contacts at scan time only.

Use the **HAI** entities under **Configuration**, **Configure**, or
`get_hombee_air_configuration` / `update_hombee_air_configuration` with the
current revision. Policy changes apply live without releasing the coil.

| Option | Meaning | Default |
| --- | --- | --- |
| `bms_coil_mode` | `auto`, `heat_only`, `cool_only`, `off` (hold zero under HAI) | `auto` |
| `bms_changeover_s` | Confirmed stop before changing direction, 30 to 3600 seconds | 60 |
| `bms_cooling_min_outdoor_c` | Cooling lockout below this temperature, −25 to 35 °C | 5 |

The pump type sets the local cycle limits. Earlier run and stop options
are removed on upgrade. The changeover delay runs concurrently with the
minimum stop. An explicitly configured changeover delay is retained.

| Pump type | Minimum normal run | Minimum confirmed stop |
| --- | ---: | ---: |
| Air-to-air | 180 s | 180 s |
| Air-to-water | 300 s | 240 s |

The longer water cycle allows for hydronic lag. These are scheduling
defaults. Check the installed compressor's required limits and retain its
hardware protections. A fault or a safety stop overrides the minimum run.

The default outdoor limits follow the [LG HM143MR U34 operating envelope](https://www.lg.com/uk/business/hvac/residential-solutions/heating/air-to-water-heat-pumps_back/monobloc/hm143mr-u341/).
Heating is limited to −25 through 35 °C and cooling to 48 °C maximum.
Only lower the cooling threshold on equipment rated for it.

The controller compares the local plan to zone temperature, with a smaller
stop band than start band. It uses the same live demand calculation and
pump-specific ramp as modulation. A change of direction first brings the selected commands
to zero. The two stop timers run together from observed zero demand, zero output
and all three contacts off. The selector is written with the coil stopped.
A separate scan must confirm the BMS source and actual season before start.
The controller checks feedback again before increasing demand. A conflicting
direction forces zero even during minimum run. The controller never writes
the contacts, comfort setpoints, protections or heater permissions.

Read `bms` in the configuration response for phase, requested mode, reported
contacts, winter flag, selection, override and output for the selected channel. These observations do not
change the configuration revision. The original source and BMS selection
are journaled locally. A restart requires a fresh confirmed stop. Handback
stops the coil and restores owned selections before returning the selected overrides to 101.
An unconfirmed stop leaves restoration pending. Factory control can restart
the pump after handback, including on an interlock or controller shutdown.

### Reversible heat pump

The local coil type selector determines the pump dynamics, independently of
the ratings. Predictive modulation needs a selected heating/cooling output,
known air-to-air or air-to-water type, nominal supply, a usable flow estimate
and valid seasonal duct limits. Without these inputs the existing bounded
error controller remains available where permitted. A typed coil without a capacity
for the active season uses a design temperature lift of 11 K heating or 10 K cooling at full
nominal flow as an initial capacity estimate.

The 24-hour search carries both command and delivered heat between intervals.
It integrates a ramp and first-order response. The initial time constants
are 30 s for DX and 180 s for water. The PC and HR425 overrides use binary commands. The same demand function runs on fresh
observations between planning cycles. It combines learned building losses,
ventilation, comfort-band drift, available free heating or cooling and duct
headroom. The predicted supply margin is 1.5 K for DX and 2 K for water.
Observed headroom below 2 K also reduces demand. Existing PLC permissives,
defrost handling and the four independent heater permissions still apply.

The weather and part-load efficiency curves are bounded engineering priors.
They account for lift, outdoor temperature and a cycling penalty at low load.
The [EnergyPlus coil reference](https://bigladdersoftware.com/epx/docs/26-2/engineering-reference/coils.html)
describes the part-load method. The numerical priors here are illustrative,
not certified performance maps. Water temperature and compressor state are
not commanded. Use measured electricity to evaluate a commissioned unit.
Inspect `diagnostics.coil_type`, `coil_lag_s`, `estimated_full_load_cop` and
`estimated_fan_kw` in the local decision.

### Heater permissions

Open the linked HVAC installation in Hombee and look for **Hombee Air
Intelligence heaters**, or open the Air device in Home Assistant under
**Configuration**. Both views use the same four configuration switches,
identified by `intelligence_heater_1` through `intelligence_heater_4`.
They start off, persist locally per Air entry, and do not require Autopilot.
A linked HA connection is required to edit them from Hombee, including
when the app can also reach the PLC over Modbus.

Set a type before granting permission. Choosing a type does not start a heater.
Changing a heater type revokes its permission. Changing any source or heater
type also revokes all resistance permissions, including previously paired
banks. Existing permissions without a saved type are dropped on upgrade.
Intelligence adjusts running heat pump stages only in heating mode, with
no simultaneous cooling or dehumidification.
Revocation returns an owned override to automatic mode after checking the
last readback. The unit can continue heating under factory control. These
permissions neither isolate power nor inhibit manual service commands.
Keep channels off unless their power supply and PLC interlocks are verified.

The heater number identifies a dedicated output register, independent of
the order of heating stages on the operator panel. A reversible coil uses
HR425 even if the PLC lists it as a heating stage. The PLC panel configures the electrical
interface (for example PWM). The app only sets the local control policy.

### Heat sources and defrost

Outside defrost, HAI first takes an active, permitted resistance bank out
of factory control by commanding zero. That write can change the PLC's
heater demand before the next fan command. HAI journals the change, verifies
the override and runs a new observation and planning pass before commanding
other outputs. The history records this step as `resistive_takeover`.
Interlocks and readback checks still apply to every write.

Classify the reversible coil and the four independent heaters in the linked
installation or HA. The coil can be air-to-air or air-to-water. A dedicated
heater can also be resistive. Unconfigured dedicated heaters stay with the
PLC. An unclassified reversible coil retains its existing direct-control
behavior. If any source is water-based, the controller never requests
positive resistance power, including mixed systems with ambiguous signals.

For an air-to-air source, use an enabled, proportionally controlled resistance
stage with verified PLC protection and a supply sensor downstream of the
heater. A permitted bank receives 0% outside defrost, including during
cooling. A loss of control, blocking alarm, manual takeover or disabled Intelligence
returns owned channels to factory control (101). Factory control may heat
independently. A network outage can delay the release until reconnection.
The former peak power and defrost temperature options are removed on
upgrade. A permitted bank can draw its full nameplate power during a PWM
pulse. Check the circuit capacity before enabling a bank.

* Set each permitted resistance bank's full nameplate power in kW. HAI
  uses the smallest bank that covers the deficit, or the largest available
  if none can cover it. Only one bank can run at a time. A zero or missing
  rating excludes that bank. Do not configure binary-only contactors as PWM outputs.
* The supply target follows the local climate setpoint. In heat/cool mode
  it follows the lower heating threshold. It is bounded by the winter duct
  minimum and the winter maximum minus 0.5 °C.
* Use measured supply airflow from the PLC or select a local m³/h sensor
  reporting at least once per minute. A missing, stale or invalid selected
  sensor blocks resistance heating. Once HAI observes a positive PLC flow,
  a subsequent zero signals loss of flow, including after a restart.
* On speed-controlled units without a flow meter, HAI estimates supply
  flow from the commissioned curve or rating and the final PLC request.
  The estimate allows for the full configured filter loss. A configured
  minimum flow requires a meter. PWM quantization must fit within the
  remaining duct temperature margin.
  For example, 3,600 m³/h at 50% gives an estimate of 1,800 m³/h. The fan
  percentage alone cannot verify airflow. HAI also requires positive
  supply pressure or a healthy, enabled supply pressure switch reported by
  the diagnostic panel. A zero from an explicitly enabled pressure sensor
  inhibits the estimate. Verify the switch polarity and heater interlocks
  on site. Static pressure cannot determine actual flow through a duct.
* The estimated request stops at the supply target. Inspect
  `last_decision.supply_flow_measured` and `supply_flow_source` during
  defrost. The source identifies the external sensor, PLC meter, pressure
  transmitter, pressure switch or an unconfirmed estimate.
* Confirm the PC1, PC2 or PC3 defrost indication for an enabled pump.
  An optional local binary sensor overrides detection and must report within
  120 seconds. Unconfirmed PLC defrost alarms remain blocking. A cold
  supply reading alone cannot start a heater.

During confirmed pump defrost the controller pauses normal optimization,
releases ordinary direct outputs and skips model learning. Only matching PC
defrost bits are accepted in this dedicated cycle. Other alarms, unit-wide
defrost, cooling, dehumidification, fan and running status checks retain priority.
The defrost branch can start a permitted bank from zero. It checks permits
and the requested percentage again before writing. A continuous indication
allows up to 15 minutes of assistance. Missing temperature, flow, power
data or an unavailable signal prevents a positive request.

Each scan estimates the supply temperature without the previous heater
contribution and projects a falling temperature ten seconds ahead. It requests
the estimated shortfall times 0.000335 kWh/(m³ K) times supply flow, with
a 0.05 K allowance for sensor rounding only when heating is needed. It
rounds up to whole PWM points. The decision log includes predicted supply,
target, flow and calculated backup kW when available. Actual energy comes
from configured meters. A shared meter cannot isolate the heater. Sensor
lag, scan time and limited capacity can allow brief dips below target.

## Manual intervention and restart

While Intelligence is enabled, all direct PLC register writes through Home
Assistant (entities, services, and controller clock sync) are blocked and never
sent to the controller. Editing climate targets triggers immediate replanning.
The pump channel can only be changed after handback. Changing PLC program targets while HAI is off has no effect on
the local objectives. When Intelligence is turned off, every output and BMS
season register it took over is restored to its pre-HAI value. Failed releases
remain pending for retry on reconnection. During loss of HA power or Modbus,
the PLC can retain the last output demands until communication returns. Normal
shutdown and entry unload attempt release. The switch setting, targets, model
and pending output journal survive restart. After an HA restart or controller
reconnect, Intelligence checks the running state and live overrides, then
recomputes demand from current readings. No separate watchdog is used.

An OFF request can stop the PLC program even when an output has yet to
confirm its release. While `restore_pending` is set, HAI retains the saved
program and blocks restart through HA. Check the actual pump output and
restore communication before requesting a running program again. After
disabling HAI with a failed release, verify the PLC program on site.
If the pump has already reverted to AUTO, a remaining season selection
waits for neutral feedback. A technician may need to stop the unit locally
before HAI can restore that selection.

## Sensors and power

Use **Configure** on the Air entry. Leave optional entities blank to use
native readings. Temperature and humidity follow the independent lead sensor
selectors. When the lead probe is in the supply duct, HAI uses return air
temperature to represent the occupied zone. For comfort at a
specific indoor location, choose dedicated temperature (°C) and humidity (%)
sensors. A missing required reading prevents a new move. A window contact
in the open or unavailable state suspends optimization. Optional occupancy,
CO₂ (ppm), outdoor humidity (%), purchase price (currency/kWh) and measured
fresh-air flow (m³/h) can inform planning. External readings older than
15 minutes are treated as unknown.

### Optional room feedback

To use several rooms, create a Home Assistant label named
`HAI room temperature <unit>`. Replace `<unit>` with the normalized unit
identifier shown in `hombee/air/options/get`. Apply the label directly to
indoor temperature sensor entities in at least two distinct HA areas. Use
only representative rooms. Remove or rename the label to stop using this
feedback. A dedicated temperature entity still takes precedence, including
its normal freshness checks.

With HAI active, each area contributes its median deviation from the native
zone reading. The reference used by climate and planning includes half the
median area deviation, limited to ±0.5 °C. Native probe readings and duct
limits stay unchanged. HAI ignores restored, future, non-°C and non-temperature
readings and deviations above 4 °C. For hourly wireless sensors, the
correction fades from 60 to 90 minutes after the last report. Fewer than
two usable areas leave the original reference unchanged. Room feedback
cannot replace missing required measurements.

### Comfort and humidity

The default temperature band is ±0.5 °C and the CO₂ target is 900 ppm.
The band bounds the local temperature plan. It cannot guarantee the
resulting air temperature. Humidity targets stay within three percentage
points of the local objective. A high CO₂ reading can boost ventilation.

When the occupancy model reports zero occupants, the planner and the live
humidifier allow a deficit of two humidity percentage points before adding
steam. Demand returns to normal at a deficit of 3.5 percentage points.
With occupants or unknown occupancy the normal half-point threshold applies.
A zero target disables steam demand. The target, duct limit and output
slew limit remain independent of this adjustment.

Lowering speed below the local baseline requires a commissioned minimum
gear, Economy occupancy, positive measured fresh-air delivery and low CO₂.
Supply flow alone does not establish outdoor airflow.

| Meter layout | Configuration |
| --- | --- |
| Single shared meter | Use the combined power and energy fields. Leave pump fields empty. |
| Separate unit and heat pump | Set both power fields and both energy fields for the two disjoint circuits. |
| Template sensors attached to the Air device | Leave fields blank for automatic discovery. Explicit settings take priority per quantity. |

Two sensors are added automatically only when labels distinguish the unit
and pump. Do not select a whole-system measurement plus its submeter as two
circuits. Power and cumulative energy are normalized to W and kWh for each
source. A missing circuit leaves the total unknown. The remaining measured
channel is still recorded. Power readings expire after five minutes. Treat
counter resets separately when calculating consumption from cumulative values.

## Local model and Autopilot

Home Assistant runs the optimizer in a worker thread. Every minute it
searches a 24-hour horizon. Thermal learning combines short observations
into intervals of at least three minutes. With a linked plan it splits the first half hour
into steps of up to five minutes, cutting steps at UTC quarter boundaries.
The rest uses individual quarters. Offline the tail can use hourly steps.
A bounded beam search scores energy, cost, comfort, changes of setting and
peak power across three scenarios. Only the first move is executed. A
two-node thermal model, Kalman filter, recursive least squares and Bayesian
weighting of trend and residual predictions adapt independently per unit.
Moisture calculations use humidity ratio, dew point and enthalpy. The
optimizer checks implausible changes and sustained opposing supply demand.
Predicted cost, energy and power limits are estimates. Without price data,
the cost score uses a unit price. Local operation requires neither internet
nor an Autopilot subscription.

### Building response and room forecast errors

HAI learns how quickly room air exchanges heat with the fabric of the
building and how slowly that mass follows the air. These effective rates
apply during heating and cooling. The second rate starts at 0.045 per hour
and stays between 0.012 and 0.12. Its reciprocal in hours describes the
slow node of the model. It is not a measurement of building heat capacity.
The filter propagates sensitivity of the hidden mass temperature to that rate.
Bounded updates feed subsequent plans immediately. Saved coefficients survive
restarts. An observation gap longer than 15 minutes resets the estimated
temperatures and prevents training across the gap.

With one available hourly HA weather entity, HAI requests
`weather.get_forecasts` locally every 15 minutes, with or without a linked
Autopilot plan. It converts wind to m/s and estimates horizontal irradiance
in W/m² from solar elevation at the HA location and cloud cover. This is a
clear-sky approximation with cloud attenuation. Shading and window orientation
are unknown. The gain coefficient adapts to the site's observed response.
PV surplus in kW affects energy cost separately. Wind increases heat exchange
in the direction of the outdoor temperature. The response saturates at
15 m/s and 1000 W/m². Only recent current conditions train these coefficients.
When a forecast field is missing, a current value may cover the first
15 minutes. Missing or ambiguous sources leave the corresponding terms out.

Once an hour HAI stores the nominal room temperature predicted by the selected
plan for 1, 3, 6 and 24 hours ahead. Later plans cannot rewrite a saved
prediction. Four HA diagnostic sensors track mean absolute error in °C.
Attributes report the sample count, root mean square error and signed bias
(prediction minus observation in °C). A positive bias means the room was
cooler than predicted. The first valid solve within five minutes after each
deadline scores that prediction once. Missed deadlines are skipped. A model
fault clears outstanding predictions and retains accumulated scores. Before
the first comparison the sensor has no value. Replanning and changes in
occupancy or settings can also affect the observed error.

### Linked energy plan

With an existing HA to Victron link, Hombee checks the HA administrator
connection and VRM management access during background discovery every
five minutes. One installation-wide client reads the confirmed live plan
over WebSocket every 20 seconds. The client keeps its credential and plan
in memory. Restarting HA triggers new enrollment at the next discovery.
This works independently of history delivery and the app can stay closed.

HAI distinguishes curtailed generation, foregone export revenue, energy
available from storage and grid purchases. The battery solver estimates the
opportunity cost of storage from later imports, sales, replenishment prices,
conversion losses and terminal energy value. It computes a soft power budget
using the planned grid flow, charging, inverter limits and energy above
reserves. The budget is an estimate. Electrical protection remains local.

With thermal control active, the same WebSocket sends up to 96 quarters of
expected HVAC power, minimum and maximum demand, estimated COP, comfort
band and a fixed-comfort reference. The next live battery solve adds only
the difference from that reference to each whole-site scenario. Several
units share the site budget, prioritizing their comfort floors. The server
forgets unrefreshed inputs after one minute. No new actuator lease is issued.

Material changes trigger a fresh local solve. Renewing the same advice
does not. Check `autopilot_site` and `autopilot_plan` on the switch.
Turning off Autopilot, unlinking the site or losing access withdraws the
forecast on the next read. A failed read drops the forecast. Advice expires
within one minute even if refreshes stop. HA uses an unambiguous hourly
weather source if available and local observations for missing periods.
Manual changes, comfort limits and PLC interlocks retain priority.

For separate household temperature objectives, confirm the Air climate entity as a thermostat
in Autopilot, including its power sensor, maximum electrical input and phases.
Use a confirmed climate temperature mapping for its zone. The local executor
checks plan identity, time, manual overrides, protections and headroom.
Temperature objectives expire with the action or lease. The optimizer can
decline a target outside local constraints. Verification confirms the leased
objective displayed by the HA climate entity. It does not confirm that a
room has reached the target. An Air climate objective requires an active
thermal output. Direct program register actions are rejected for HAI units.

## History delivery

Enabling the switch starts a local SQLite queue under
`.storage/hombee.air-history`. Link HA to Hombee using the HA owner account or
the administrator account that turned on Intelligence. Hombee checks for enabled
installations every five minutes and automatically pairs over the authenticated
HA WebSocket. You can close the app. A local automation without a user context
requires the HA owner for initial automatic pairing. Multiple Air devices
share one publisher per HA installation. Only enabled devices send data.
An existing publisher or a server-side revocation prevents automatic takeover.
A paired unit uploads directly to Hombee
using the `air-history` action over a secure WebSocket with a scoped
credential. Check `analytics.configured`,
`analytics.pending` and `analytics.diagnostic` on the switch. Unpaired or
offline units continue to run and accumulate history. The queue has no
automatic expiry or size cap. Monitor free space during prolonged outages.

Decision records contain the raw register snapshot, available numeric panel
readings, selected model inputs including occupancy and window flags where
configured, meter channels, forecast and Autopilot objectives, computed
targets, diagnostics, outcome and raw writes. Between decisions, changed
readings and meters are sampled on the live coordinator cadence (normally
ten seconds) and batched. Changes between polls may be missed. Neither
credentials nor arbitrary HA state attributes are included. Records have
stable IDs for retries. The queue removes delivered records only after
acknowledgement. Disabling the switch purges unsent records. Already received
records remain in the owner's account.

## Offline verification

Run the following commands from the HACS repository in its development
environment. The SQLite input must have the exported units, entities,
history and statistics tables.

```sh
python scripts/replay_air_optimizer.py /path/to/Hombee-Air.sqlite
python scripts/replay_air_optimizer.py /path/to/Hombee-Air.sqlite --integration
```

The first report compares one-step forecasts against persistence. The second
checks unambiguous register mappings and reports guard outcomes separately
from simulated direct demands. Neither command connects to a controller.
Recorded observations cannot show how a building would have responded to
different commands. Measuring savings requires a controlled field comparison.

## Offline simulation

See the [drawing-based plant model](air-plant.md) for running the planner and
component logic against simulated air streams without a connected unit.
