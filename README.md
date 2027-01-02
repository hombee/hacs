# Hombee for Home Assistant

[Latest release](https://github.com/hombee/hacs/releases/latest)

The Hombee custom integration for Home Assistant, maintained by Hombee.

## Features

- **Hombee Voice** adds cloud transcription, AI conversation and
  AI-generated speech to native Home Assistant Assist pipelines. Requires
  Home Assistant 2026.11 or later and a Hombee Pro association.
- **Managed lighting** controls brightness for dimmable lamps and color
  temperature for lamps that support it. Both attributes are applied in the
  first physical `light.turn_on` call. Room profiles set daily targets and
  optional illuminance sensors adjust brightness to the measured light.
  Manual brightness and color changes remain independent and last until the
  lamp turns off. Active lights are checked once per minute.
- **Hombee Air** controls ventilation programs, temperature, humidity, and fan
  gears over Modbus TCP. It also exposes controller readings, configuration,
  alarms, and automatic clock synchronization.
- **[UniFi Matter](#unifi-matter)** automatically shares existing and new Matter
  devices with the local UniFi Network site.
- **UniFi Protect** adds camera controls, recording history, event filters,
  matched people and plates, and recorder health through the existing Home
  Assistant connection.
- **Doorbells** connect entrance ring sources, cameras, and optional entrance
  actions to Hombee, with persisted delivery of ring events to the Hombee gateway.
- **[Energy groups](#energy-groups)** create a native power sensor and energy
  counter for each Home Assistant label you choose in Hombee or MCP.
- **Local energy** publishes coherent readings from HA's official SolarEdge
  Modbus integration and optionally runs explicit load-switch policies in HA.
  It works with the phone closed and uses a separate account-scoped energy
  pairing. See [local energy setup and API](docs/energy.md).
- **[Log diagnostics](#log-diagnostics-through-mcp)** lets HA administrators read
  and correlate system and app logs on demand through Hombee MCP.
- **Shelly configuration** exposes local Gen2+ discovery, inspection, and generic
  RPC to Hombee MCP. Agents read official Shelly documentation directly; new RPC
  methods and JSON fields do not require an integration update.
- **Hombee invitations** let HA administrators email a link from Hombee's
  **Home configuration → Users**. The first signed-in Hombee account to use the
  link receives credentials for the invited HA user and is linked to their
  Person. Administrators can select an existing user or create a new one;
  existing permissions and Person tracking settings are preserved. Links expire
  after seven days and invitation access can be revoked without deleting the
  HA user or Person. This requires the matching Hombee app/backend release and
  the administrator's connected instance to have a reachable remote URL.

Jump to [installation](#installation), [Hombee Air](#hombee-air),
[Hombee Voice](#hombee-voice), [managed lighting](#managed-lighting),
[UniFi Protect](#unifi-protect), [doorbells](#doorbells), or [integration APIs](#integration-apis).

## Requirements

Home Assistant 2026.11 or later is required. Configuration uses Home Assistant's
integration UI; there is no `hombee:` YAML setup.

Air control runs locally and requires a reachable Hombee Air Modbus TCP
controller. Managed lighting runs locally using lights already provided by
other HA integrations. Neither feature requires a Voice association.
Voice requires internet access and a Hombee Pro association. Doorbell delivery
requires a pairing with the Hombee gateway and internet access.

## Installation

If your unit still uses a saved Air model, first run 2.28.0 and verify the
individual ratings and pump channel before upgrading. For a direct upgrade,
enter the ratings from the unit selection sheet before enabling HAI.

<!-- ha-marketplace:exclude-start -->

### Home Assistant 2026.11 or later

[![Open Hombee in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=hombee&repository=hacs&category=integration)

Open the link above, or go to **Settings > Marketplace > Add from link** and
enter `https://github.com/hombee/hacs`. Connect GitHub when prompted to add the
custom repository. Open **Hombee** and select **Install**.

<!-- ha-marketplace:exclude-end -->

After installation, open the setup page or go to
**Settings > Devices & services > Add integration** and search for **Hombee**.
Choose **Connect to the Hombee app** to enable the shared integration without adding hardware.
You can add managed lighting, a Hombee Air unit, Hombee Voice, or Household
Autopilot separately.

## Energy groups

Assign a label directly to the power and cumulative energy sensor entities
for independent loads. In Hombee, open **Manage measurements → Energy groups**,
choose the label, and save a name. Each label can have one group. An HA
administrator can also use `get_hombee_energy_groups` and pass the returned
`labelId` and revision as `labelId` and `expectedRevision` to
`set_hombee_energy_group`. Supply a name to create or rename a group.
An explicit null name removes its two sensors and leaves the sources intact.

Power is reported in W. The kWh counter starts at zero and tracks individual
increments from the moment each meter joins. Removing a label preserves the
energy already counted. A missing reading makes the affected output unavailable
until readings resume. Hombee excludes its own group sensors from all groups.

Choose the aggregate or its component meters in your energy dashboard to avoid
counting the same usage twice. Creating a group leaves HA Energy preferences
unchanged.

## Hombee Air

### Connect a unit

Choose **Hombee Air** when adding the integration, then enter the controller's
host or IP address, display name, installation ID, and TCP port (default `502`).
The integration checks that the controller responds before adding it. Each unit
has its own entry and device; use a distinct installation ID for each unit.
The Modbus device address is `1`. If the controller is unreachable at startup,
Home Assistant retries setup automatically.

### Hombee Air Intelligence

Each Air device has a **HAI: control** switch under Controls.
It starts off. Turning it on enables local predictive control and history
reporting to Hombee. Configure direct outputs per unit after verifying PLC
interlock priority. Turning the switch off stops reporting, discards pending
uploads and returns owned outputs to 101. Intelligence writes manual overrides at HR400–427.
[Optional BMS pump control](docs/air-intelligence.md#pump-start-stop-and-bms-season)
also uses HR100 and HR110 to select a single direction at standstill. It never writes a PLC program, fan gear,
temperature or humidity target. Verify the pump channel and PLC fan limits before enabling control.
Check the switch attributes for a pending restore after a communication failure.

For [outdoor airflow and occupancy](docs/air-intelligence.md#outdoor-airflow-and-occupancy),
enter total nominal flow at full fan speed and the building's outdoor-air
minimum in **Configure**. With Intelligence enabled, Economy, Comfort and
Comfort+ set occupancy locally. HR414 commands are limited to 16%.

Classify the heat sources under Configuration. Air-to-water systems use
slower modulation. Only air-to-air systems can request resistance backup
during confirmed defrost. The supply target follows the climate target
within duct limits. Set the rated kW and grant permission for each bank.
Without a flow meter, HAI uses nominal airflow and current fan speed only
when a supply pressure reading or an enabled pressure switch supports the
estimate. HAI selects pump run and stop times by pump type.
[Heat sources and defrost](docs/air-intelligence.md#heat-sources-and-defrost)
explains commissioning, power limits and handback.

Control works over the LAN without an Autopilot subscription. For history
delivery, connect Home Assistant to Hombee as the HA owner or the administrator
who enabled Intelligence. Pairing runs automatically in the background every
five minutes. Offline records stay queued until pairing and delivery succeed.
[Setup, measurements, limits and recovery](docs/air-intelligence.md)
cover single and split meters, optional sensors and Autopilot coordination.

### Climate controls

The main `climate` entity provides the following controls and readings.

| Feature | Behavior |
| --- | --- |
| Programs | `off`, `economy`, `comfort`, `comfort_plus`, and `manual`, selected through presets |
| Power | Standard `climate.turn_on` and `climate.turn_off`; turning on restores the last active program remembered during the current runtime, with comfort as the initial default |
| Temperature | Control temperature and target (5–35 °C in 0.1 °C steps) |
| Humidity | Control humidity and target (0–100% in steps of 1 percentage point) |
| Fan gear | `1`, `2`, or `3` through `climate.set_fan_mode`; changes the active program's fan gear, or the manual supply fan gear in manual mode |
| Operating state | `auto` while an active program is selected and `off` when stopped |
| Current action | Heating, cooling, drying, fan operation, idle, or off, based on controller demand signals |

The controller selects the temperature and humidity sources independently.
With room control, the climate entity keeps the room probe readings. With
return or supply control, it reports the controller's regulation values
(input registers 256 and 257). If feedback is missing or carries the invalid
reading marker, the corresponding selected probe supplies the reading.
Zero is a valid measurement. Changing the lead sensor changes which measurement
the climate entity reports. It does not rename the individual probe entities.

With Intelligence off, select a program using `climate.set_preset_mode`.
The climate entity exposes
`auto` as its selectable HVAC mode; heating and cooling are resolved by the
controller. Program selection is separate from the controller's additional
low-level program and season settings.

With Intelligence enabled, temperature, humidity and fan controls change
only the local Air objectives in HA. Initial values are 22 °C, 40% and level 2.
With Intelligence off, temperature and humidity changes require an active
preset. In economy, comfort and comfort+, a change updates both that program's heating and cooling setpoints.
In manual mode it updates the corresponding manual setpoint. To keep different
seasonal values, edit their individual `number` entities instead.

For example, select comfort before setting its target temperature:

```yaml
actions:
  - action: climate.set_preset_mode
    target:
      entity_id: climate.hombee_air
    data:
      preset_mode: comfort
  - action: climate.set_temperature
    target:
      entity_id: climate.hombee_air
    data:
      temperature: 22.5
```

Entity IDs in the examples are illustrative. Use your unit's actual entity ID.

### Humidity on the dashboard

The Air climate entity exposes measured and target humidity and supports
`climate.set_humidity`. Target humidity ranges from 0 to 100% in steps of
1 percentage point. Select an active preset before changing the target:
economy, comfort, and comfort+ update both seasonal setpoints; manual updates
the manual setpoint. Humidity changes are rejected while the unit is off.

The Home Assistant climate tile supports the
[Target humidity feature](https://www.home-assistant.io/dashboards/features/#target-humidity).
Add **Target humidity** in the tile card's feature editor, or use this example
with your unit's entity ID:

```yaml
type: tile
entity: climate.hombee_air
features:
  - type: target-humidity
```

The same target is available to automations:

```yaml
action: climate.set_humidity
target:
  entity_id: climate.hombee_air
data:
  humidity: 55
```

### Readings and controller configuration

In addition to the main climate entity, the integration exposes the controller
catalog as native Home Assistant entities. Numeric readouts become `sensor`
entities, read-only flags become `binary_sensor` entities, numeric settings become
`number` entities, enumerated settings become `select` entities, and writable
flags become `switch` entities. Display names and enumerated options have English
and Polish translations.

| Controller area | Available information and settings |
| --- | --- |
| Overview | Room, return, supply, exhaust, and outdoor temperatures; room, return, and supply humidity; active temperature, humidity, and CO₂ setpoints; current program and gear; fan, filter, mixing damper, and humidifier status or requests |
| Program setpoints | Separate heating/cooling temperature and humidity targets for economy, comfort, and comfort+; CO₂ targets; manual targets and supply gear; standby thresholds and direction |
| Season and BMS control | Program and BMS enable, season source and dates, transition-period settings, heating/cooling locks, lead sensors, and automatic season/humidity settings |
| Fan configuration | Supply/return speed, pressure, and airflow settings for gears 1–3; program gears; regulation flags; minimum and maximum fan requests |
| Alarms | Sensor, fire, antifreeze, overheating, fan, pressure, filter, motor, inverter, communication, heat recovery, heat pump, humidifier, UV, and operating-time alarms, plus alarm reset |
| Diagnostics and service settings | CO₂, pressure, airflow and absolute humidity readings; internal demands and I/O; work counters; PID tuning and deadbands; duct limits, delays, protection and preheating settings; mixing presets; auxiliary regulators; manual overrides; controller clock and schedule registers |

The catalog includes controller vacation, special-day, and timed-event schedule
registers. They are exposed individually; there is no dedicated schedule editor.
Available readings and their practical effect depend on the unit's installed
equipment and controller configuration.

Service and advanced writable entities are categorized as configuration.
Advanced writable entities are disabled by default and can be enabled from
Home Assistant's entity settings. Read-only alarm and advanced diagnostic
entities are categorized as diagnostics. For the complete list of keys,
addresses, scales, options, and access tiers, see the
[register catalog](custom_components/hombee/registers.py).

### Smart Controls and condition monitoring

Air automatically reads the Smart Controls panel on the configured Modbus
host over local HTTP port 80. The old diagnostics switch is removed on upgrade.
Use a trusted device network. The integration requests named variables only,
without credentials, redirects or HTTP writes. No change to a PLC input or
permission to control equipment is needed for monitoring.

Modbus-only hosts continue to work. A lost, previously detected safety
signal can put HAI on hold while Modbus polling continues. A missing filter
or output batch affects only the associated observations. The panel health
sensor shows the last update, missing fields and errors for each group.
Hiding individual entities has no effect on polling.

All ten filter contacts are read automatically. To track service dates,
pressure drop and performance, see [Air commissioning](docs/air-commissioning.md).
[Measurement sources](docs/air.md) explains the difference between a disabled
sensor, a measured zero and a missing reading.

### Alarms, clock, and communication

Active coded alarms appear both as problem binary sensors and as warnings in
Home Assistant **Repairs**, with the unit name and controller alarm code.
Warnings clear when the alarm clears and are removed when the entry unloads.
The reset-alarm switch writes the controller's reset command.

The controller clock is checked at setup and after configuration refreshes.
Hombee writes Home Assistant's local date and time if the controller's date is
invalid or differs by more than 15 minutes.

HAI polls live registers every 5 seconds and settings every 30 seconds.
With HAI off the intervals are 10 and 60 seconds respectively. Writes
request a refresh. The climate entity becomes
unavailable if either polling group fails. Register entities follow the
availability of their own group.

Writes are queued at no more than one per second per unit. Pending writes to
the same point are combined so the latest queued value wins. Entity controls
show the requested value immediately for up to 30 seconds while awaiting
readback; failed writes clear that temporary value and report an error.

### Direct register actions

For advanced automations, `hombee.write_register` accepts `installation_id`,
`key`, and an integer `value`; `hombee.write_coil` accepts `installation_id`,
`key`, and a boolean `state`. Both require a known writable catalog point of
the matching Modbus type. Read-only points are rejected.

Register actions take **raw values**, without the scaling applied by `number`
and `climate` entities. For example, a register with scale `0.1` uses raw `225`
for a displayed value of `22.5`. These actions do not apply the entity's display
limits or ask for confirmation on service/advanced points. Prefer the ordinary
entity actions for daily control.

## Hombee Voice

### Association and pipeline

Open **Pro configuration** in the Hombee app after subscribing. Associate a
connected Home Assistant instance using an administrator connection and a
reachable remote URL. Pro includes one instance; additional Home Assistant
packages add instance slots. Hombee creates a **Hombee Voice** Assist
pipeline automatically. Select it on your Assist device or voice satellite.

The existing Hombee Voice pipeline streams English or Polish microphone audio
to the Hombee gateway, which detects the end of speech and streams the spoken
reply back. On Voice Preview Edition, wait for playback
to finish before speaking again. You have seven seconds to start a follow-up
without repeating the wake word. Say goodbye or let that window expire to end
the conversation. A silent follow-up stays local.

Home Assistant executes native tools using its exposed entities and the
satellite's room context. Hombee account and Workforce requests use the
existing authorized cloud agent. Each spoken turn keeps the same conversation
and gets its own reservation. Typed requests and standalone announcements
continue to use the conversation and TTS entities. The gateway selects the
voice for conversations and announcements. Pairing and satellite pipeline
selections carry over when upgrading.

### Usage and subscription

Each instance has a US$2 API allowance per UTC calendar month. Before recognition
or cloud-controlled device actions, the gateway reserves a US$0.27 turn allowance
from that balance. A turn can include one recording, up to 20 model requests,
and one spoken reply; each step must fit the remaining allowance and time.
Capacity for the final report and spoken reply stays reserved even if concurrent
turns use the remaining monthly allowance. Pro configuration separates consumed
and reserved amounts, warns at
80% usage, and shows the reset date in your local time zone. Unused capacity is
released when the final response finishes, retaining only the speech allowance
until speech finishes, the turn closes, or the original five-minute expiry.
Requests with uncertain provider outcomes retain their individual reservations.
Cloud stages stop when there is insufficient capacity for a complete turn.
Usage resets on the first day of the next month, and removing or reconnecting
an instance does not reset it. A separate Assist pipeline using local providers
can still run local intents when the cloud allowance is exhausted.

Cancelling renewal preserves paid access until expiry. Expired Pro access
disables cloud voice; expired additional packages pause assignments beyond the
remaining allowance, in association order. Remove an association in Pro
configuration to select another instance. The app explains missing or outdated
Hombee installations and offers refresh after installation or upgrade.

### Repair and diagnostics

Use **Repair connection** in Pro configuration to renew the scoped token and
restore the three Hombee pipeline providers after a restore or reinstall.
It preserves the association, existing pipeline ID, other pipeline preferences and usage.
A connection pointing at a different HA identity must be explicitly reassociated.
Unavailable HA connections must first be restored in Settings > Connections.

Failures create a Home Assistant notification without a model call. Conversation
failures use bundled English/Polish spoken notices, also without an API call.
An action may already have completed if a later stage fails; check its state
before repeating a command. Hombee's latest request diagnostics contain only
stage, duration, time, error code and support reference. They do not store audio,
transcripts, prompts, tool arguments or credentials. Home Assistant's own
conversation history and optional pipeline debug recordings remain under its
normal settings.

## Managed lighting

### Discovery and existing automations

After enabling managed lighting, Hombee automatically discovers registered
dimmable lights at startup and when new lights appear. Light groups
are excluded to avoid wrapping both a group and its members. No reconciliation
API call is needed.

Brightness-only and RGB lights can receive brightness adaptation. Color
temperature adaptation requires the light to advertise `color_temp` support.
On/off-only lights and disabled entities are excluded.

Existing public `light.*` IDs are preserved for dashboards, scenes, and
automations. Hombee forwards commands to hidden `*_physical` entities belonging
to the original integrations. Removing the managed lighting entry restores the
original IDs and hidden status. Use the public entities when controlling lamps.

Hombee adjusts lights that are already on; presence automations decide when to
turn them on or off. An ordinary public `light.turn_on` without explicit
brightness or color receives the current automatic settings in the first
physical command. A physical power switch may still expose the lamp firmware's
startup state before Home Assistant receives its report.

### Circadian color temperature

Use `switch.hombee_circadian_lighting` to control circadian lighting throughout
the home through the UI or the standard `switch.turn_on` and `switch.turn_off`
service API. The setting survives restarts. Disabling it preserves ordinary
light control and stops automatic temperature writes. Enabling it clears manual
color overrides and updates currently active lights. The `sun` integration must be
enabled for the daytime curve; without solar data the warm temperature is used.

The default curve runs from 2200 K at night toward 5000 K at solar noon, then
back toward warm light at sunset. Commands are clamped to each lamp's supported
temperature range. Color and brightness adaptation are independent.

### Brightness profiles and activities

Brightness has its own `switch.hombee_adaptive_brightness`. Open the managed
lighting entry's **Configure** menu to change the default daily profile,
assign a room profile and lux sensor, or set an individual lamp's automatic
brightness limits. Room activity selectors support reading, cooking, relaxation,
night lighting, and the daily schedule. All settings survive restarts.

The initial brightness schedule uses 07:00 wake time, 23:00 sleep time, a
30-minute morning ramp, and a two-hour evening ramp. It starts with 100% day,
40% relaxation, and 5% night brightness. Adjust these values to your rooms and
sleep schedule. Existing managed-light installations gain automatic brightness
when upgrading; turn off the brightness switch to retain manual brightness.

Profiles use Home Assistant's local time zone, including daylight saving time
and sleep times after midnight. Rooms inherit the default profile until given
their own settings. Individual lamp settings control brightness/color adaptation
separately, minimum and maximum automatic brightness, and transitions from
0 to 60 seconds. Explicit manual commands take priority over automatic limits.

| Activity | Behavior |
| --- | --- |
| `auto` | Follow the daily brightness schedule |
| `reading`, `cooking` | Hold the task target, including at night |
| `relax` | Hold the relaxation target |
| `night` | Hold the night target |
| `inherit` | Room selectors only: follow the home activity |

Activities persist until changed, survive restarts, and do not turn lights on.
Restoring a room's default profile also removes its room activity override.

### Room illuminance feedback

A room profile can use an illuminance sensor reporting in `lx`. Default targets
are 300 lx for day, 100 lx for relaxation, 10 lx for night, and 500 lx for reading
or cooking. A sensor belongs to a room profile, not the home default.

The room controller averages the brightness of active lamps still under
automatic brightness control and applies a shared percentage target within each
lamp's limits. It checks once per minute and corrects at most once per fresh
sensor report, by no more than five percentage points. Readings are smoothed;
correction stops within 10% of the target or 2 lx, whichever is larger.

Readings taken before a command settles are ignored for at least ten seconds
or the configured transition, whichever is longer. Missing, invalid, wrong-unit,
or stale readings fall back to the scheduled/activity brightness; the default
maximum sensor age is 300 seconds. The controller holds configured limits when
a target is unreachable and never turns a lamp off to meet a lux target.

### Manual control and resuming adaptation

Explicit brightness and color commands pause only their respective adaptation.
Scenes follow the same rules. Effects pause both attributes; flash commands do
not change stored overrides. Changes reported by an already-on physical lamp
can also pause the changed attribute, with a settling window to avoid treating
Hombee's own transitions as manual changes.

Overrides survive reloads and restarts while a lamp remains on. Turning the
lamp off clears them. Turning a global adaptation switch on clears overrides
for that attribute; changing a profile or activity preserves manual overrides.

Use `hombee.resume_adaptation` to resume either attribute without changing the
power state. Both fields default to `true`; specify `false` to preserve an
override for the other attribute:

```yaml
action: hombee.resume_adaptation
target:
  entity_id: light.kitchen
data:
  brightness: true
  color: false
```

Public lights expose `brightness_control` (`disabled`, `manual`, `schedule`, or
`lux`), `brightness_manual_override`, `color_manual_override`, `lighting_activity`,
`target_brightness`, `target_illuminance`, and `illuminance_sensor` for diagnostics.
Use one adaptation controller per attribute and lamp to avoid competing writes.

See [the lighting setup guide](docs/lighting.md) for sensor placement, room
configuration, automation examples, manual-control edge cases, and troubleshooting.

## UniFi Matter

When Home Assistant has exactly one Matter integration and one UniFi Network
site, Hombee automatically shares enabled Matter devices with that site.
**UniFi gains control of the devices as an additional Matter administrator.**
Home Assistant keeps its access. Removing a device from Home Assistant does
not revoke access in UniFi. Remove it in UniFi Network to revoke access.

This requires a UniFi Network administrator account and a console with Matter
support. UniFi Protect alone does not provide it. Hombee uses the existing
local connections, even when the Hombee app is closed. It checks devices
at startup and after integration reloads, reconnections and device additions.
With multiple configured sites, it pauses even if only one is online.
UniFi traffic debug logging also pauses sharing to protect pairing codes.

The Network v2 commissioning API is experimental. Hombee stores attempt IDs
without the temporary codes. If the console does not confirm a request, check
the result under **Settings > Matter** in UniFi Network. Hombee does not
automatically repeat an ambiguous request or restore a manually removed pairing.

Search for **UniFi Matter** in Home Assistant under **Settings > Devices &
services > Entities**. Hombee exposes four diagnostic sensors per installation.
The counts cover enabled Matter devices and update as each device is checked.

- **Paired devices** have a UniFi fabric or a confirmed commissioning response.
- **Pending devices** include offline devices and requests awaiting confirmation.
- **Device errors** count devices with a failed read, pairing window, storage
  write or rejected request. A successful check clears the device error.
- **Last sync** shows when the worker last finished processing a batch. Some
  devices may still be pending or in error.

For individual devices, download diagnostics from any Hombee integration entry
and look for `unifi_matter`. The snapshot includes the last error stage and
reason, HA node IDs, outcomes and the nodes scheduled for another check.
A `previous_unconfirmed` node has a stored attempt without a visible UniFi
fabric, including attempts from version 3.9.0.

Hombee retries temporary device failures and checks unconfirmed pairings after
310 seconds, then 15 minutes, then hourly. Each device has its own schedule.
After a restart, Hombee checks stored attempts again. These checks only read
the device's Matter fabrics. They never resend a pairing request. Offline
devices wait until they reconnect.

For temporary controller failures, Hombee schedules up to three recovery
attempts after 310, 900 and 3,600 seconds. A rejected request can be retried
with a fresh code.
For a permission error, check the UniFi Network account and reload the
integration after correcting its access.

## UniFi Protect

Set up the [official UniFi Protect integration](https://www.home-assistant.io/integrations/unifiprotect/)
and enable the camera channels and controls you want to use in Home Assistant.
Hombee discovers them automatically. It shares the existing Protect connection,
with no additional Protect login in the app or gateway pairing.

- Recording history requires the local Protect account and permission to read
  media. API-key-only connections retain Home Assistant streams and controls.
  Recording status follows the effective settings, including NVR-wide defaults.
- With a local Protect account and control permission, each arrow press moves
  a PTZ camera one step. Optical zoom buttons appear when Protect reports the
  lens range. Manual controls use the local Protect API and require no presets.
- Presets and voice replies also require the Protect API key and a compatible
  camera. Save positions in Protect. Enable the speaker entity for replies.
  Each reply lasts up to 12 seconds. The temporary audio file is removed after
  playback or failure.
- Home Assistant entity permissions and Protect account permissions apply on
  each request. Only HA administrators see recorder details, names and license
  plate values. Matches come from Protect. Hombee does no face recognition.
- Events are read in pages. Thumbnails, historical frames and clips of up to
  five minutes are served on demand through authenticated HA endpoints. If a
  player requests a byte range and the NVR omits the clip size, HA uses a
  temporary file (up to 256 MiB) until that request finishes. Hombee keeps
  no separate library of images, video or identities.

### Hombee Media

On Home Assistant OS (amd64 or aarch64), an administrator can enable Hombee
Media from the Hombee update screen. Supervisor installs this repository's
app, sets a private key and starts it automatically. App updates appear
alongside other Supervisor updates. When Media is installed, Hombee enables
all supported RTSPS tiers in Protect and the corresponding camera entities
disabled by default in Home Assistant. This requires a Protect API key with
permission to enable streams. Discovery also runs at startup and when cameras
are added. Explicit Home Assistant entity disables, disabled streaming and
privacy mode are respected. Enabling a tier does not open a connection.

The gateway shares one encrypted NVR connection per active profile and
repackages H.264 or H.265 for WebRTC without transcoding video. The viewer
needs a compatible decoder. Local viewers connect on the private
network. Remote viewers share a Cloudflare Realtime SFU publication per
active profile. The last viewer leaving stops the publication. The gateway
keeps the NVR connection warm for 10 to 15 seconds and holds up to 4 MiB of
recent compressed video per profile in memory for quick rejoining.
Abandoned sessions expire after 45 seconds. Sound is opt-in on both routes.
Opus and G.711 pass through. For AAC, the gateway shares one audio-only
Opus encoder per profile while someone is listening. Remote listeners
share a separate audio publication that stops with the last listener.
Incompatible sources use Home Assistant playback.

The app pins the recorder certificate at first use. If the certificate
changes, verify the replacement on the NVR before clearing the app data
and enabling the app again. Leave Home Assistant and Protect installed.

## Doorbells

### Sources, cameras, and entrance actions

Doorbell support is initialized with the Hombee integration and managed through
Hombee's authenticated API. It does not add a separate entry to the integration
setup menu. Pairing connects this Home Assistant instance to the Hombee gateway.
Administrators can save up to 50 named doorbells and enable or disable each one.

| Ring source | Trigger |
| --- | --- |
| Event entity | A new event timestamp whose `event_type` matches the configured type |
| Binary sensor | An exact configured transition, such as `off` to `on` |
| Automation | An explicit call to `hombee.report_doorbell_ring` for a doorbell configured with a manual source |

Standard event entities with device class `doorbell` are suggested automatically,
along with cameras belonging to the same HA device. Suggestions must be saved
before they become configured doorbells. Startup states and transitions involving
`unknown` or `unavailable` are ignored. Event-source timestamps more than
60 seconds from the current time are ignored as well.

Each doorbell can associate up to eight camera entities and one optional entrance
action: unlock or unlatch a lock, open a cover, press a button, or run a script.
The integration publishes these associations for the Hombee client; receiving a
ring does not execute the entrance action. Registry identities preserve the
associations when entities are renamed. Removing a registered source disables
its doorbell; removed cameras and action entities are omitted.

Doorbell visibility requires read access to its source entity. Camera visibility
and control access to the entrance action are checked separately. Configuration
and pairing require an HA administrator.

### Report a ring from an automation

Copy the saved doorbell ID from its Hombee setup. For a manual-source doorbell:

```yaml
action: hombee.report_doorbell_ring
data:
  doorbellId: "<saved-doorbell-id>"
  eventId: "<stable-source-event-id>"
```

The optional `eventId` should identify one ring. Reuse it when retrying the same
event and use a new value for a new ring. Omitting it generates a new ID for each
call. Disabled doorbells and doorbells using other source kinds reject this action.

### Delivery and diagnostics

Rings are sent to the paired Hombee gateway. The first associated camera is used
for an optional snapshot, requested at 640 pixels wide with a two-second timeout.
JPEG and PNG images up to 256,000 bytes are accepted. Camera failure or an
unsupported image does not suppress the ring. This integration sends snapshots;
it does not implement a video or two-way audio call.

The persisted outbox holds up to 20 pending events and survives HA restarts.
Each event expires after 60 seconds and permits at most six delivery attempts.
Connection errors, timeouts, gateway statuses 408 and 429, and server errors
trigger retries with backoff. Other unsuccessful replies stop delivery of
that event.
Duplicate pending event IDs are suppressed; the same source ID produces the
same ring event ID. The status API reports the latest delivery diagnostic.

### Home notifications

A paired home reports live transitions to `unavailable` and disarming of an
armed alarm panel through the same authenticated WebSocket outbox. The gateway
limits offline alerts to one per entity and home every ten minutes. For a
disarm, HA supplies the previous panel state, the number of people and the
number known to be `not_home`. The gateway requires at least one person and
everyone away. It discards the counts before saving the notification.

HA verifies the event against current state and checks read access for each
recipient, including every person entity for a disarm. Restore placeholders
and startup states cannot generate these events. Notifications continue with
the app closed or another home selected. Install the gateway update before
upgrading this integration.

## Outbound connections to Hombee

Air Intelligence, Energy, Household Autopilot, Voice, doorbell events and
Hombee Media signaling use secure WebSockets. Keep the configured HTTPS server origin and allow outbound
WebSocket upgrades on port 443. Home Assistant verifies the TLS certificate,
sends the scoped bearer token during the upgrade and rejects redirects.
There is no HTTP fallback. Coordinate the backend change with the HACS
update and Hombee Media 2.0.0. Older clients cannot use the retired HTTP
routes. The local encrypted connection between HA and the Media add-on
and the actual WebRTC media streams retain their own transports.

Each request opens one `/ws` connection, sends a JSON message with a UUID,
action and payload, and accepts only a matching reply. Voice requests also
carry the reserved turn ID when applicable. Streaming audio uses the separate
`/live` WebSocket. Local device connections and HA's own API are unchanged.

## Integration APIs

These commands use Home Assistant's authenticated `/api/websocket` connection.
They support the Hombee app and other authenticated clients; feature settings
remain stored in Home Assistant.

| Command | Purpose and access |
| --- | --- |
| `hombee/lighting/get` | Administrator: read configuration, revision, areas, lights, sensor candidates, and current lighting decisions |
| `hombee/lighting/update` | Administrator: update profiles, individual lamps, activities, global switches, or resume adaptation using `expected_revision` |
| `hombee/assist/status` | Administrator: inspect protocol, instance identity, integration version, association, pipeline readiness, and latest failure diagnostic |
| `hombee/assist/configure` | Administrator: apply the Hombee-issued association and create or repair the native Assist pipeline on the matching instance |
| `hombee/doorbells/status` | Read configured doorbells filtered by HA permissions; administrators also receive discovery suggestions and configuration candidates |
| `hombee/doorbells/configure` | Administrator: pair the matching instance with the Hombee gateway |
| `hombee/doorbells/save` | Administrator: replace the doorbell list using `instanceId`, `expectedRevision`, and a unique `requestId` |
| `hombee/energy/status` | Administrator: discover official SolarEdge sources and inspect a scoped publisher's bindings, revision, and health |
| `hombee/energy/configure` | Administrator: configure the matching instance's account-scoped energy publisher and binding list |
| `hombee/energy/save` | Administrator: atomically replace one publisher's mappings and opt-in local policies using its current revision |
| `hombee/energy/unconfigure` | Administrator: remove one energy binding and delete its grant on final removal |
| `hombee/shelly/list` | Administrator: list configured devices and optionally discover unconfigured Gen2+ devices using mDNS |
| `hombee/shelly/inspect` | Administrator: inspect one device by `device_id` or identify an explicit local `host` |
| `hombee/shelly/call` | Administrator: call one advertised RPC `method` with arbitrary JSON `params` on a stable `device_id` |

Lighting supports the `profile`, `reset_profile`, `light`, `activity`, `enabled`,
and `resume` operations. It rejects stale revisions before changing settings.
Doorbell saves also reject stale revisions; repeating the last successful
`requestId` is treated as an already completed request. Read the current state
before editing and check it again if a connection fails during a write.

Lighting configuration is also available through the Hombee app's homeowner
MCP tools for reading configuration, editing/resetting profiles, editing lamp
settings, selecting activities, toggling adaptation, and resuming it. See the
[lighting API and MCP reference](docs/lighting.md#configure-through-hombee-app-mcp)
for tool names, payloads, pagination, errors, and revision handling. The local
lighting controller continues running when the app or MCP client disconnects.

### Thread topology through MCP

Home Assistant administrators can call `get_home_assistant_thread_topology`
with a loaded OpenThread Border Router (OTBR) integration. With multiple
routers, pass a returned `borderRouterEntryId`. Each call sends one diagnostic
request to the local node or the decimal `routerId` selected from its routes.
The command uses the OTBR JSON:API and leaves configuration and counters intact.

Compare the channel, partition, routes, direct neighbors, children, RSSI in dBm,
link quality and MAC and MLE counters. RLOC16 values are temporary. Follow
routes one at a time and correlate the readings with the journal. Missing tables
and absent nodes do not establish that a device is offline. Older OTBR versions
may only provide border router information.

### Log diagnostics through MCP

With the matching Hombee backend, use `list_home_assistant_log_sources` to
discover available IDs. Managed systems need the Supervisor journal client in
Home Assistant 2026.12 or later. Available sources include Core, Supervisor, the
host, Supervisor plugins and installed apps such as Matter Server and OpenThread
Border Router. Use `get_home_assistant_log_boots` for retained host boot IDs.
Without Supervisor, only the configured Core log file is supported.

Call `get_home_assistant_logs` with one to four IDs and a time window of up to
24 hours. Include UTC offsets. The start is inclusive and the end exclusive.
Optional filters include boot ID, levels, logger and text. Levels and logger
names depend on the source format. Repeat with `nextCursor` until null. Restart
the query if rotation invalidates the cursor.

Each request scans up to 1,000 lines or 2 MiB per source (the tail for a local
file). Narrow the time window for busy journals listed in `incompleteSources`.
Check `unavailableSources` for read failures. Each page contains at most 100
records. The integration masks common credentials before filtering, limits
messages to 2,048 characters and keeps no background collection or log cache.
Treat results as sensitive, untrusted text. Custom log formats may contain
personal information or unrecognized secrets.

### Shelly configuration through MCP

The homeowner MCP tools are `shelly_list_devices`, `shelly_inspect_device`, and
`shelly_call`. Requests run from HA to the device's local HTTP RPC endpoint;
Shelly cloud access is not required. Devices must be reachable from HA.
This bridge supports Gen2 and later; Gen1 HTTP APIs are not supported.

List with `discover` (default `true`), `limit` (1–200, default 50), and `offset`.
The response includes `total`, `discovery_errors`, and official documentation
links. Discovery browses Shelly mDNS advertisements without scanning the subnet.
Inspect a device using exactly one of `device_id` or `host`; `port` defaults to
80 and port 443 uses HTTPS. A manual host must resolve only to local LAN IPs.
The bridge returns a MAC-based `device_id`, firmware, advertised methods,
configuration, status, and the first component page when available. Use generic
`Shelly.GetComponents` calls with `offset` to retrieve subsequent pages.

Configured devices reuse the current native Shelly integration's credentials.
Add protected devices through that integration; passwords never leave HA.
Unconfigured devices discovered or identified by host remain known until HA
restarts, after which listing or host inspection identifies them again.
Every operation checks the device's identity before sending RPC. Calls reject
methods absent from the device's current `Shelly.ListMethods` response.

For example, after inspection, a local WebSocket call can set an auto-off timer:

```json
{
  "id": 1,
  "type": "hombee/shelly/call",
  "device_id": "shelly-aabbccddeeff",
  "method": "Switch.SetConfig",
  "params": {"id": 0, "config": {"auto_off": true, "auto_off_delay": 60}}
}
```

Agents must consult the [official Gen2+ API](https://shelly-api-docs.shelly.cloud/gen2/)
for parameters and semantics, accounting for model, firmware, and device profile.
The live method list confirms availability but supplies no parameter schemas.
Read the relevant configuration before a change and verify it afterwards.
The bridge serializes RPC calls per device, limits request JSON to 64 KiB and
response JSON to 256 KiB, and redacts credential fields in responses.
Successful WebSocket delivery does not imply successful RPC: check `rpc_error`,
which is `null` on success, and `result` for the vendor result.
A timeout or broken response after RPC dispatch returns `shelly_call_unconfirmed`;
inspect the device before further action and never retry automatically.

## Updates

Install new Hombee releases under **Settings > Updates** in Home Assistant
2026.11 or later. Restart Home Assistant
after updating to load the new version.

## Development

Install dependencies and run the checks:

```bash
uv sync --locked --extra dev
bun install --frozen-lockfile
uv run --locked ruff check .
uv run --locked black --check .
uv run --locked pytest
```

To update dependencies:

```bash
uv lock --upgrade
bun update
```

## Linked energy Autopilot

Hombee automatically discovers the energy installation linked to this Home
Assistant in Hombee. A single WebSocket client supplies the live Victron
forecast to all enabled Air Intelligence controllers. Use the Autopilot
switch in the Hombee app. No additional HA entry or device mapping is needed
for this forecast. [Automatic coordination](docs/air-intelligence.md#local-model-and-autopilot)
explains permissions, timing and local fallback.

## Household Autopilot

For explicit device control, add **Household Autopilot** under **Settings > Devices & services > Add
integration > Hombee**. Use the scoped executor credential from Hombee and
confirm the local meter, phase limits, and device mappings. Hombee Air,
lighting, and Voice keep their existing entries.
