# Hombee Air Intelligence

## Setup and control

In Home Assistant, open **Settings → Devices & services → Hombee → Devices**.
Choose the Air unit and turn on **Hombee Air Intelligence** under Configuration.
Each unit starts with the switch off. The switch controls both local supervision
and analytics. It does not start a stopped unit. The switch stays on during
a temporary hold. Inspect its `control_status`, `reason`, `last_decision`,
`manual_until`, `restore_pending` and `analytics` attributes to see why.

Select Economy, Comfort, Comfort+ or Manual locally. The controller must report
the same active program and status with fans running. Off, Standby, scheduled
Auto, startup, unit-wide defrost, alarms, service overrides and conflicting effective
targets keep the unit under native control. The register map must use 101 as
the released value on all 28 service override inputs. Commissioning on a new
firmware revision must verify this convention.

## Direct outputs

Use **Configure → Direct control** once per unit to select installed groups.
The Intelligence switch then manages these outputs as well as the active
program's seasonal temperature, humidity and fan gear. An empty selection
with no mapped outputs or heater permissions retains program control alone. Check `direct_outputs`
on the switch for the commands in effect. The planner runs every five
minutes. Output demands are updated on the live scan, normally every ten
seconds. Values are percentages and 101 releases a channel to the PLC.

These are service overrides. Before selecting a channel, confirm on the
installed PLC that alarm, frost, fire and airflow interlocks retain priority,
that the command direction is correct and that 101 releases the channel.
Readback confirms a register value only. The integration does not reset
alarms, change protection settings or write equipment enable flags.

| Holding registers | Control |
| --- | --- |
| 400–403 | Each heater requires an assigned type, individual permission and an enabled PLC channel. Resistance backup follows the separate defrost rules below. |
| 404–407 | Modulate active cooling stages in cooling mode. |
| 408–413 | Modulate the active direction of each enabled heat pump. |
| 414 | Increase outdoor-air opening for high CO₂ only on a verified increasing-opening mixer. |
| 415 | Adjust heat recovery using indoor and outdoor temperature and the planned target. |
| 416–417 | Apply the paired speed curves for the planned gear within the configured limits. Pressure, airflow and air quality regulation keep priority. |
| 418 | Modulate active humidification below the duct humidity limit. |
| 419–424, 426 | Map a local percentage sensor for each known AUX function or diffuser. Missing, invalid or stale input releases that output. |
| 425 | Modulate the reversible hydronic coil in its running direction. |
| 427 | Maintain a verified open isolation damper during operation. |

The PLC selects and starts normal heating and cooling stages. Normal thermal,
humidity and recovery adjustments are limited to five percentage points
from observed output per scan. Demands are released outside the seasonal
supply temperature bounds or on an unapproved separate heater request. The integration
checks permits before writes, journals the old and intended values and
verifies the resulting register values. No direct commands are issued to
a unit that lacks commissioned mappings.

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

Classify the reversible coil and the four independent heaters in the linked
installation or HA. The coil can be air-to-air or air-to-water. A dedicated
heater can also be resistive. Unconfigured dedicated heaters stay with the
PLC. An unclassified reversible coil retains its existing direct-control
behavior. A classified water coil or water heating stage moves by at most
one percentage point per scan from measured output, compared with five
for air-to-air. If any source is water-based, the controller never requests
positive resistance power, including mixed systems with ambiguous signals.

For an air-to-air source, use an enabled, proportionally controlled resistance
stage with verified PLC protection and a supply sensor downstream of the
heater. A permitted bank receives 0% outside defrost, including during
cooling. A loss of control, alarm, manual takeover or disabled Intelligence
returns owned channels to factory control (101). Factory control may heat
independently. A network outage can delay the release until reconnection.
A software power budget cannot replace circuit protection.

In the Air integration options, set the following for defrost backup.

* Set the minimum supply temperature in °C within the winter duct limits.
  The room or return-air setpoint is independent.
* Enter each resistance bank's full nameplate kW and the permitted peak kW.
  The default budget is zero. Only one bank may be used, and its entire
  rating must fit. Do not configure binary-only contactors as PWM outputs.
* Confirm measured supply airflow from the PLC or select a local m³/h
  sensor reporting at least once per minute. A missing, stale or invalid
  selected sensor blocks heating. Outdoor airflow is a separate measurement.
* Confirm the PC1, PC2 or PC3 defrost indication for an enabled pump.
  An optional local binary sensor overrides detection and must report within
  120 seconds. Unconfirmed PLC defrost alarms remain blocking. A cold
  supply reading alone cannot start a heater.

During confirmed pump defrost the controller pauses normal optimization,
releases ordinary direct outputs and skips model learning. Only matching PC
defrost bits are accepted in this dedicated cycle. Other alarms, unit-wide
defrost, cooling, dehumidification, fan and program checks retain priority.
The defrost branch can start a permitted bank from zero. It checks permits
and the requested percentage again before writing. A continuous indication
allows up to 15 minutes of assistance. Missing temperature, flow, power
data or an unavailable signal prevents a positive request.

Each scan estimates the supply temperature without the previous heater
contribution and projects a falling temperature one scan ahead. It requests
the estimated shortfall times 0.000335 kWh/(m³ K) times supply flow, with
a 0.05 K allowance for sensor rounding only when heating is needed. It
rounds up to whole PWM points. The decision log includes predicted supply,
target, flow and calculated backup kW when available. Actual energy comes
from configured meters. A shared meter cannot isolate the heater. Sensor
lag, scan time and limited capacity can allow brief dips below target.

## Manual intervention and restart

A manual HA register write or a detected panel setpoint change pauses supervision for
30 minutes. On release the integration compares each point with its own last
write before restoring it. Someone else's new value wins. Failed restores
remain pending for retry on reconnection. During loss of HA power or Modbus,
the PLC can retain the last setpoints and output demands until communication returns.
Normal shutdown and entry unload attempt restoration. The switch setting,
model and pending restoration journal survive restart. After an HA restart
or controller reconnect, Intelligence reads the current program and outputs,
recognizes surviving commands and recomputes demand from current readings.
It waits for a running program before resuming. No separate watchdog is used.

## Sensors and power

Use **Configure** on the Air entry. Leave optional entities blank to use
native readings. Temperature and humidity follow the independent lead sensor
selectors. Duct control uses the PLC regulation readings. For comfort at a
specific indoor location, choose dedicated temperature (°C) and humidity (%)
sensors. A missing required reading prevents a new move. A window contact
in the open or unavailable state suspends optimization. Optional occupancy,
CO₂ (ppm), outdoor humidity (%), purchase price (currency/kWh) and measured
fresh-air flow (m³/h) can inform planning. External readings older than
15 minutes are treated as unknown.

The default temperature band is ±0.5 °C and the CO₂ target is 900 ppm.
The band limits changes to the programmed setpoint. It cannot guarantee the
resulting air temperature. Humidity targets stay within three percentage
points of the original setting. A high CO₂ reading can boost ventilation.
Lowering speed below the original program requires a commissioned minimum
gear, confirmed absence, positive measured fresh-air delivery and low CO₂.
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

Home Assistant runs the optimizer in a worker thread. Every five minutes it
searches a 24-hour horizon over five-minute, quarter-hour and hourly steps.
A bounded beam search scores energy, cost, comfort, changes of setting and
peak power across three scenarios. Only the first move is executed. A
two-node thermal model, Kalman filter, recursive least squares and Bayesian
weighting of trend and residual predictions adapt independently per unit.
Moisture calculations use humidity ratio, dew point and enthalpy. The
optimizer checks implausible changes and sustained opposing supply demand.
Predicted cost, energy and power limits are estimates. Without price data,
the cost score uses a unit price. Local operation requires neither internet
nor an Autopilot subscription.

With an existing HA to Victron link, Hombee checks the HA administrator
connection and VRM management access during background discovery every
five minutes. One installation-wide client reads the confirmed live plan
over WebSocket every 20 seconds. The client keeps its credential and plan
in memory. Restarting HA triggers new enrollment at the next discovery.
This works independently of history delivery and the app can stay closed.

Air Intelligence uses the plan's purchase and sale prices and median PV and
load estimates. It subtracts planned solar battery charging before estimating
surplus, and counts the lost sale value of solar consumed locally. Check
`autopilot_site` and `autopilot_plan` on the switch. Turning off Autopilot,
unlinking the site or losing access withdraws the forecast on the next read.
A failed read drops the forecast. Advice expires within one minute even if
refreshes stop. The local controller remains subject to manual changes,
comfort limits and PLC interlocks. Linking grants no actuator authority.

For separate household temperature objectives, confirm the Air climate entity as a thermostat
in Autopilot, including its power sensor, maximum electrical input and phases.
Use a confirmed climate temperature mapping for its zone. The local executor
checks plan identity, time, manual overrides, protections and headroom.
Temperature objectives expire with the action or lease. The optimizer can
decline a target outside local constraints. Only matching PLC readback is
reported as verified. A mapped Air entity has one writer. Direct register
mappings for the manual temperature retain their additional readiness checks.
Autopilot forecasts supply prices, excess PV and outdoor temperatures when
available. Missing forecast slots use local inputs.

## History delivery

Enabling the switch starts a local SQLite queue under
`.storage/hombee.air-history`. Link HA using an administrator account and
open [Connections and links](https://hombee.app/integrations/links) as the
owner for publisher discovery. A paired unit uploads directly to Hombee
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
from offline proposal encoding. Neither command connects to a controller.
Recorded observations cannot show how a building would have responded to
different commands. Measuring savings requires a controlled field comparison.
