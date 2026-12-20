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
`filters` object. All keys are optional. A filter switch reports an alarm
state. It cannot establish pressure drop or remaining life. Configure
measurements only when the sensor observes that stage.

```yaml
supply_filter_1:
  type: bag
  class: ePM1
  replaced_on: "2026-01-01"
  interval_days: 180
  clean_pa: 40
  final_pa: 160
  reference_flow_m3h: 1800
  pressure_entity: sensor.supply_filter_drop
  flow_entity: sensor.supply_filter_flow
```

After replacement, update the date to reset the stage's counters and trend.
The schedule uses calendar days. Filter runtime counts observed fan operation.
For a pressure forecast, use differential pressure in Pa and measured air
flow in m³/h. Supply and return can use their verified bank readings.
HEPA requires an explicit flow source. The raw pressure remains available.

Only samples within 5% of the reference flow enter the trend. In this narrow
band HAI approximates the pressure drop at the reference flow by multiplying
the measured drop by the squared reference-to-measured flow ratio. The loading
percentage describes the rise between clean and final pressure drops.
A projection requires at least seven comparable days with 30 minutes per day
in a 28-day window, a rising trend and a good fit. Estimates beyond one year
are withheld. The earlier of the schedule and forecast determines days left.

Where commissioning data quantifies the loss at final pressure, enter
`supply_filter_loss_pct` or `exhaust_filter_loss_pct`. The worst comparable
stage in the respective bank influences projected flow. HEPA stage placement
is never assumed. Without suitable measurements, use the contact and schedule.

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
