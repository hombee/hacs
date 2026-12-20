# Hombee Air measurement sources

The Modbus catalog uses zero-based addresses. The Smart Controls service page
uses named variables. The `id` column in its CSV belongs to the web interface.
Use the variable name for panel reads and the catalog address for Modbus.

## Diagnosing a zero climate reading

Check the two lead selectors and compare the selected probe with the regulation
readings. A controller can report zero on an unused room input while operating
normally on a duct sensor.

| Measurement | Holding register | Selected input register | Regulation input register |
| --- | --- | --- | --- |
| Temperature | 300 | 0 selects supply IR2, 1 selects return IR1, 2 selects room IR0 | 256 |
| Relative humidity | 305 | 0 selects return IR7, 1 selects room IR6 | 257 |

All these measurements use tenths. The room selection preserves the room
probe. Duct selections prefer the regulation reading because the controller
can filter the signal. Missing feedback or raw -32768 falls back to the
selected probe. Without a selector, the room probe is used. A disabled
room input can return 0 or -32768 depending on firmware. The probe entity,
climate and HAI all exclude a disabled input. A missing known enable flag
cannot turn it back on.

A read-only check on a return-controlled unit gave the following results.
The panel and Modbus samples were taken separately.

| Signal | Smart Controls | Modbus |
| --- | --- | --- |
| Room | `AIN_RoomTemp.Enabled` and `AIN_RoomHum.Enabled` both 0 | IR0 and IR6 both 0 |
| Return | `AIN_RetTemp.Val` 16.81 °C and `AIN_RetHum.Val` 46.19% | IR1 16.8 °C and IR7 46.4% |
| Regulation | Both lead selectors set to return | IR256 16.8 °C and IR257 46.3% |
| Targets | `CurrTempSetP.Val` 20 °C and `CurrHumSetP.Val` 40% | IR250 20 °C and IR251 40% |
| Program | `PrgMode` 3, `CurrUnitProgram` 3, `UnitStatus` 13 | HR60 3, IR254 3, IR255 13 |
| Fans | `CurrFanGear` 2 and both analog fan outputs 75% | IR253 2 and both requests IR144/145 75% |

The service page labels programs 3 and 4 as Comfort and Comfort+. Some
internal variable names use Precomfort and Comfort for the same pair.

## Automatic panel coverage

The [panel catalog](../custom_components/hombee/air_panel.py) lists the exact
names. Each request to `getvar.csv` includes explicit `name` parameters.
Each request contains at most twelve allowlisted names and accepts up to
32 KiB. Acquisition starts independently from Modbus. A standard pass uses
eight groups covering up to 77 names. For an assigned input, one additional
request reads the dynamic channels together with their indices and units.
A changed binding invalidates the batch. All of these reads are local.

Up to twenty-four safety fields use two batches on the ten-second schedule. HAI checks
the critical groups again for control, including a new read before an
energizing write on a known panel. Slower groups normally update about once
a minute. Stale data expires after 25 seconds for safety and 150 seconds for
the other groups. Responses replace each group independently. Missing known
interlocks, malformed pairs and ambiguous values inhibit dependent control.
An unsupported host backs off to five minutes. Modbus polling continues.

The integration remembers supported input names across restarts without
restoring their values. Units with the former switch enabled must confirm
the work permit after upgrade. Check the panel health sensor before replacing
a controller with a different set of interlocks. See [commissioning and
maintenance](air-commissioning.md) for examples.

| Family | What is read |
| --- | --- |
| Probe configuration | Explicit enable flags for supported analog probes, including room temperature, room humidity and CO₂ |
| Operation | Unit permission, humidity control and dehumidification control |
| Digital inputs | Fan pressure switches, supply and return filters 1 and 2, HEPA filters 1 to 6, frost thermostat, heater overload, cooler and fire alarm contacts |
| Analog outputs | Supply and return fans, heat recovery, mixing damper, heater 1 and humidifier |
| Additional probes | Slots 1 to 3, resolved via `AIN_FreeSensorN.Index`, `FreeSensorUnit[N]`, `BIn[index].Enable` and `BIn[index].RealVal` |
| Additional alarms | On/off heat pump, high pressure, low pressure SP1 and SP2, and UV lamp |

The tested controller assigned slot 1 to input 6, which measured about
17.3 °C. The integration resolves each assignment on every poll. It exposes
the underlying analog input without applying a second calibration offset.

## Firmware differences and limits

The observed panel contained 2,300 named variables, including settings,
character arrays, I/O metadata and separate alarm triggers. These do not
correspond one-to-one with the 718 keys in the Modbus catalog. All 16 Modbus
read blocks succeeded. This verifies readability, but does not establish
the semantics of every inactive input or the behavior of writes.

The observed panel and catalog shared 282 numbered alarm codes. The panel
described A286 for the on/off heat pump and A287 for the UV lamp. Its active
alarm descriptions omitted A283 and A284, which the Modbus catalog assigns
to UV operating time and fault. Three pressure alarms had no numeric label.
The panel sensors use symbolic names across versions. The existing Modbus
addresses and Repairs codes remain unchanged pending a firmware-specific map.

For previously unseen pump or lamp names, a bounded discovery read checks
`Al_PC1Alarm.Active` through `Al_PC3Alarm.Active` and `Al_LampUVAlarm.Active`.
The panel heat pump entity reports any active compressor fault. The older
`Al_BPC_Alarm.Active` and `Al_LampUV.Active` remain supported. On PC firmware
without BPC pressure channels their entities stay unavailable. A missing
previously observed interlock still inhibits control. Alarm triggers, service
hours and defrost flags never substitute for fault contacts.

The integration leaves panel-only commissioning settings, custom text,
raw I/O assignments, alarm triggers, PID parameters and bus settings outside
the additional diagnostics. The Modbus catalog continues to provide its
existing settings. Panel availability and supported channels vary by firmware.
