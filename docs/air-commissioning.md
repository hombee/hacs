# Air commissioning and condition monitoring

Air reads its [Modbus and Smart Controls inputs](air.md) as soon as the
entry loads. The optional settings in **Configure** describe the physical
installation. The previous diagnostics switch is retired, including on
entries where it was off. Local observation runs while **HAI: control** is
off. Enabling HAI also enables its existing Hombee reporting path. Numeric
panel readings can appear in that history. Filter service history stays
in local HA storage. Removing the integration removes that local history.

## Commission the streams

1. Set the rated total supply at 100% and the building cap. Enter the
   ventilated volume in m³ and the normal Comfort occupant count. Enter
   the design minimum for outdoor air separately. Missing CO₂ leaves the
   occupancy profile and the outdoor-air floor in effect.
2. Select the topology by tracing the duct connected to each PLC command.
   With separate wet exhaust, HR416 moves supply including recirculation
   and HR417 controls the wet exhaust. With balanced return, HR417 controls
   total extract. A bank with two fans on one output uses their combined
   curve. The planner accounts for recirculation when comparing streams.
   In balanced mode HAI checks both pending speeds together before each
   fan write. A changed override, insufficient return or an infeasible
   damper position invalidates the plan.
3. Enter each fan curve as 2 to 21 increasing pairs of speed in percent
   and flow in m³/h, for example `[[0, 0], [50, 1650], [100, 3600]]`.
   Use data from the installed operating point. Where a meter is available,
   HAI projects the measured flow along the curve. An observed correction
   requires three consistent, stable readings. It expires after 15 minutes
   or a change to the curve, layout or filter loss assumption.
4. Configure a safe minimum only with a verified meter. Supply requires a
   native meter or the selected external flow sensor. Exhaust requires
   confirming IR18 with `use_wet_flow`. Verify its meaning for the selected
   layout first. A heat request cannot use an estimate to meet those limits.
   Retain independent fan, fire, frost and heater protection at the PLC.
   Check actual flow on site and test the PLC response to lost communication.

## Assign additional measurements

Use `probe_roles` to map enabled auxiliary inputs or panel slots. The keys
are `aux1` through `aux4` and `free1` through `free3`. Each role can be
assigned once. Check engineering units at the PLC for AUX. A free slot
also requires an enabled channel, a stable assignment and matching units.

```yaml
free1: room_temperature
aux2: co2
```

Other roles include `room_humidity`, `outdoor_temperature`,
`outdoor_humidity`, `supply_flow`, `fresh_air` and
`water_return_temperature`. They supplement planning and monitoring.
They cannot independently authorize heater operation or replace PLC frost
protection. Check the panel enable flags and source before interpreting zero.

## Configure filters

Use `supply_filter_1`, `supply_filter_2`, `return_filter_1`,
`return_filter_2` and `hepa_filter_1` through `hepa_filter_6` in the
`filters` object. Configure only the fields supported by commissioning
data. The example values are illustrative. No physical switch threshold,
replacement interval or filter rating is assumed.

```yaml
supply_filter_1:
  type: bag
  class: ePM1
  stream: supply
  replaced_on: "2026-01-01"
  interval_days: 180
  service_volume_m3: 5000000
  reference_flow_m3h: 1800
  switch_pa: 120
  pressure_exponent: 2
  clean_pa: 40
  final_pa: 160
```

Set `stream` to `fresh`, `supply`, `exhaust` or `recirculation` for the
actual installation. Supply and return normally follow their respective banks.
For a wet exhaust layout with rated exhaust flow, return 2 defaults to
recirculation and supply 1 defaults to fresh air when its reference flow
matches rated exhaust. Assign HEPA explicitly for measured pressure.
For existing wet exhaust installations, HAI can estimate HEPA exposure
and switch flow when the HEPA reference matches nominal supply and
all four other design flows confirm the layout. The source shows this
inference and it never qualifies as a meter. A dedicated `flow_entity`
in m³/h takes precedence. An unavailable configured meter stays unknown.

### Level 1 — observed use

Update `replaced_on` after replacement to reset that stage. HA counts observed
fan hours and integrates flow over consecutive running samples. Coverage
shows the fraction of those hours with usable flow. Check the source before
using a volume budget. Unmetered paths can use a fan curve or nominal output,
damper position or the difference between supply and fresh air. These are
estimates. Calendar and volume limits are optional service reminders.

### Level 2 — pressure switch

The normal mode is passive and works with HAI off. The PLC's enabled logical
contact or an independent alarm raises the status immediately. Raw digital
wiring can have inverted polarity. A missing contact stays unknown. Check the
wiring and tubing if the contact stays active with stopped fans for two minutes.

A clear contact establishes only the highest observed clear flow. Two distinct
panel reads at each stable flow confirm a transition. The last clear and first
tripped flows bracket the rising threshold. Falling edges track release separately.
Changes of flow source, long sampling gaps and defrost interrupt learning.
Raw intervals expire after seven days. The first narrow rising interval after
a recorded replacement provides a reference for subsequent shifts.

Use the actual rising setting on the physical switch for `switch_pa`. A PLC
analog alarm setting or the catalogue final pressure cannot establish it.
With a reference flow, estimated pressure limits are
`switch_pa × (reference_flow / trip_flow) ^ pressure_exponent`, reversing
the endpoints. The exponent defaults to 2 and can be set from 1 to 2.
Clean and final pressure at that same flow enable a loading interval. It
describes consumed pressure margin. The accuracy depends on the flow model,
the switch and the filter curve. Only brackets within 15% yield a midpoint.
Forecasting requires seven days of narrow brackets in 28 days, a recent
observation, a consistent rise and a good fit. Estimates never feed fan
calibration, replace alarms or establish a safety interlock.

The optional `filter_test_enabled` switch defaults off. In fan-only mode
with automatic speed, HAI may request a temporary supply floor once a week
between 10:00 and 15:00 local time. Each step lasts 90 seconds at the
starting speed and then +5, +10 and +15 percentage points. Normal limits,
balance and ramp rules apply. Missing or tripped contacts, stale data,
thermal demand, control holds or inadequate headroom stop the sequence.
It never requests a mode change or writes directly to the PLC.

### Level 3 — measured pressure drop

Add `pressure_entity` in Pa and use a measured stage flow. Check that the
sensor spans only this filter. Duct pressure and digital contacts cannot
substitute for a differential sensor. Raw pressure remains visible. Only
samples within 5% of reference flow enter the normalized pressure trend.
The loading sensor uses measured pressure and the clean-to-final span.
The forecast requires seven comparable days with at least 30 minutes per day
in a 28-day window. Predictions beyond one year are withheld. The earlier
of schedule and forecast determines days left.

Where commissioning data quantifies the loss at final pressure, enter
`supply_filter_loss_pct` or `exhaust_filter_loss_pct`. Only the worst
comparable measured stage on the matching bank influences projected flow.

## Check thermal performance

- Set rated heating COP at 7 °C and cooling EER at 35 °C for the planner.
  For a separate sensible performance estimate, provide a dedicated pump
  power meter, measured airflow and an air temperature sensor immediately
  upstream of the coil. Once selected, the inlet reading is also a BMS
  interlock. It must report in °C at least every 60 seconds, even at a
  constant temperature. Missing or stale data puts BMS control on hold.
  The estimate excludes latent heat. It requires ten uninterrupted minutes of
  isolated operation in one direction, with power within 10% and temperature
  lift within 0.5 °C of their starting readings. Output must stay in the same
  five-percentage-point band. The comparison also groups outdoor and inlet
  temperatures in 2 °C bands and airflow in roughly 10% bands.
- Each qualifying day needs ten minutes of accepted readings after stabilization.
  HAI keeps the first three qualifying days as a reference and compares their
  median with the median of the latest three other qualifying days within
  180 days. A reference spread above 20% of its median prevents comparison.
  The reference stays fixed through a long loss of performance. HAI keeps
  up to 14 daily summaries per group and 32 groups per unit, evicting the
  least recently used group first. Changing the pump channel, coil type,
  or mapped power, airflow or coil inlet sensor starts a new comparison.
- For recovery, measure the wet inlet when it differs from zone return.
  A return-based proxy is labeled separately. Low temperature differences
  and partial recovery prevent a reliable direct efficiency estimate.
- For hydronic units, record the fluid and glycol percentage. Use the
  manufacturer's freezing point at that concentration. The margin is an
  observation. The PLC's return-water and thermostat limits still apply.
- Check command tracking after a stable request. HAI compares a new analog
  output sample to a request stable for 20 seconds, within 15 seconds of the
  Modbus read. Three independent deviations above five percentage points
  flag a mismatch. Actual airflow still requires a flow meter.

## Update through Hombee

Deploy the matching Hombee contract before submitting new options. Read
the current configuration and revision first. A patch replaces each supplied
curve or map in full. Preserve other stages when editing one filter.
`resetOptions` clears an entire option. Older snapshots can contain the
retired switch. The updated gateway strips that field and preserves the
revision. Grant control of equipment separately after commissioning.
