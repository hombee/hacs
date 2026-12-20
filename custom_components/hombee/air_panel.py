"""Read-only Smart Controls acquisition for Hombee Air."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from time import monotonic

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from yarl import URL

from .air_panel_transport import PanelGroupStatus, read_group
from .const import FAST_SCAN_INTERVAL, SLOW_SCAN_INTERVAL

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PanelPoint:
    """A named web variable, optionally gated by an I/O enable flag."""

    key: str
    variable: str
    english: str
    polish: str
    enabled_by: str | None = None


def _io(key: str, channel: str, english: str, polish: str) -> PanelPoint:
    return PanelPoint(key, f"{channel}.Val", english, polish, f"{channel}.Enabled")


# PLC alarm codes vary across versions. Follow the symbolic name, without
# inferring a Modbus address or a global alarm number from a panel label.
PANEL_ALARMS = (
    PanelPoint(
        "heat_pump_alarm",
        "Al_BPC_Alarm.Active",
        "Panel heat pump alarm",
        "Panel: alarm pompy ciepła",
    ),
    PanelPoint(
        "heat_pump_high_pressure",
        "Al_BPC_HiPress.Active",
        "Panel heat pump high pressure alarm",
        "Panel: alarm wysokiego ciśnienia pompy ciepła",
    ),
    PanelPoint(
        "heat_pump_low_pressure_1",
        "Al_BPC_LowPressSP1.Active",
        "Panel heat pump low pressure alarm 1",
        "Panel: alarm niskiego ciśnienia pompy ciepła 1",
    ),
    PanelPoint(
        "heat_pump_low_pressure_2",
        "Al_BPC_LowPressSP2.Active",
        "Panel heat pump low pressure alarm 2",
        "Panel: alarm niskiego ciśnienia pompy ciepła 2",
    ),
    PanelPoint(
        "uv_alarm",
        "Al_LampUV.Active",
        "Panel UV lamp alarm input",
        "Panel: wejście alarmu lampy UV",
    ),
)

# PC firmware reports faults per compressor. Defrost and service counters
# are separate signals and must not stand in for faults or pressure inputs.
_PC_ALARMS = frozenset(f"Al_PC{n}Alarm.Active" for n in range(1, 4))
_ALARM_ALIASES = {
    "Al_BPC_Alarm.Active": _PC_ALARMS,
    "Al_LampUV.Active": frozenset({"Al_LampUVAlarm.Active"}),
}
ALARM_VARIABLES = frozenset(point.variable for point in PANEL_ALARMS).union(
    *_ALARM_ALIASES.values()
)


PANEL_FLAGS = (
    *PANEL_ALARMS,
    PanelPoint(
        "room_temperature_enabled",
        "AIN_RoomTemp.Enabled",
        "Panel room temperature sensor enabled",
        "Panel: czujnik temperatury pomieszczenia włączony",
    ),
    PanelPoint(
        "room_humidity_enabled",
        "AIN_RoomHum.Enabled",
        "Panel room humidity sensor enabled",
        "Panel: czujnik wilgotności pomieszczenia włączony",
    ),
    PanelPoint(
        "co2_enabled",
        "AIN_RetAir_CO2_Lev.Enabled",
        "Panel CO₂ sensor enabled",
        "Panel: czujnik CO₂ włączony",
    ),
    PanelPoint(
        "work_permit",
        "UnitWorkPermit",
        "Panel unit operation permitted",
        "Panel: zezwolenie na pracę centrali",
    ),
    PanelPoint(
        "humidity_control",
        "En_HumReg",
        "Panel humidity control enabled",
        "Panel: regulacja wilgotności włączona",
    ),
    PanelPoint(
        "dehumidification_control",
        "En_DehumReg",
        "Panel dehumidification control enabled",
        "Panel: regulacja osuszania włączona",
    ),
    _io(
        "supply_pressure_switch",
        "DIN_SupplyAirFlwSw",
        "Panel supply fan pressure switch input",
        "Panel: wejście presostatu wentylatora nawiewu",
    ),
    _io(
        "return_pressure_switch",
        "DIN_ReturnAirFlwSw",
        "Panel return fan pressure switch input",
        "Panel: wejście presostatu wentylatora wywiewu",
    ),
    _io(
        "frost_thermostat",
        "DIN_AFreeze_signal",
        "Panel frost thermostat input",
        "Panel: wejście termostatu przeciwzamrożeniowego",
    ),
    _io(
        "heater_overload",
        "DIN_HeaterOvld",
        "Panel heater overheating input",
        "Panel: wejście przegrzania nagrzewnicy",
    ),
    _io(
        "cooler_alarm",
        "DIN_Cooler1Alrm",
        "Panel cooler 1 alarm input",
        "Panel: wejście alarmu chłodnicy 1",
    ),
    _io(
        "fire_alarm",
        "DIN_FireAlarm",
        "Panel fire alarm input",
        "Panel: wejście alarmu pożarowego",
    ),
    *(
        _io(
            f"{key}_filter_{n}",
            f"DIN_{channel}Filtr{n}",
            f"Panel {english} filter {n} pressure switch input",
            f"Panel: wejście presostatu filtra {polish} {n}",
        )
        for key, channel, english, polish, count in (
            ("supply", "Supply", "supply", "nawiewu", 2),
            ("return", "Return", "return", "wywiewu", 2),
            ("hepa", "Hepa", "HEPA", "HEPA", 6),
        )
        for n in range(1, count + 1)
    ),
)

PANEL_OUTPUTS = (
    _io(
        "supply_fan_output",
        "AO_SupplyFanAOUT",
        "Panel supply fan output level",
        "Panel: wysterowanie wentylatora nawiewu",
    ),
    _io(
        "return_fan_output",
        "AO_ReturnFanAOUT",
        "Panel return fan output level",
        "Panel: wysterowanie wentylatora wywiewu",
    ),
    _io(
        "heat_recovery_output",
        "AO_HeatExchgAOUT",
        "Panel heat recovery output level",
        "Panel: wysterowanie odzysku ciepła",
    ),
    _io(
        "mix_damper_output",
        "AO_MixDampAOUT",
        "Panel mixing damper output level",
        "Panel: wysterowanie przepustnicy mieszającej",
    ),
    _io(
        "heater_output",
        "AO_Heater1AOUT",
        "Panel heater 1 output level",
        "Panel: wysterowanie nagrzewnicy 1",
    ),
    _io(
        "humidifier_output",
        "AO_HumidifierAOUT",
        "Panel humidifier output level",
        "Panel: wysterowanie nawilżacza",
    ),
)

FREE_INPUTS = tuple(
    PanelPoint(
        f"free_input_{n}",
        f"AIN_FreeSensor{n}.Index",
        f"Panel additional sensor {n}",
        f"Panel: czujnik dodatkowy {n}",
    )
    for n in range(1, 4)
)

PANEL_SENSORS = PANEL_OUTPUTS + FREE_INPUTS
# Match only explicit enable flags. An input index alone is not proof that
# a probe is disabled (a controller may use a remote source instead).
PROBE_ENABLE = {
    "room_temperature": "AIN_RoomTemp.Enabled",
    "ain_room_temp_val": "AIN_RoomTemp.Enabled",
    "room_humidity": "AIN_RoomHum.Enabled",
    "room_hum_absolute": "AIN_RoomHum.Enabled",
    "ret_air_co2_lev_mdb": "AIN_RetAir_CO2_Lev.Enabled",
    "return_temperature": "AIN_RetTemp.Enabled",
    "supply_temperature": "AIN_SupplyTemp.Enabled",
    "outdoor_temperature": "AIN_ExtTemp.Enabled",
    "exhaust_temperature": "AIN_ExhTemp.Enabled",
    "supply_humidity": "AIN_SupplyHum.Enabled",
    "supply_hum_absolute": "AIN_SupplyHum.Enabled",
    "ain_afreeze_ret_wat_sens_val": "AIN_AFreezeRetWatSens.Enabled",
    "supply_air_pval_mdb": "AIN_SupplyAirP.Enabled",
    "return_air_pval_mdb": "AIN_ReturnAirP.Enabled",
    **{
        f"ain_aux{n}_prb{suffix.lower()}_val": f"AIN_Aux{n}_Prb{suffix}.Enabled"
        for n in range(1, 5)
        for suffix in ("", "_Lim")
    },
}

_POINT_NAMES = tuple(
    name
    for point in PANEL_FLAGS + PANEL_SENSORS
    for name in (point.variable, point.enabled_by)
    if name
) + tuple(f"FreeSensorUnit[{n}]" for n in range(1, 4))


_VARIABLES = tuple(dict.fromkeys((*_POINT_NAMES, *PROBE_ENABLE.values())))
_CAPABILITIES = frozenset(_VARIABLES) | ALARM_VARIABLES


def input_channel(index: float | None) -> str | None:
    """Index zero means unassigned. Never request arbitrary panel variables."""
    if index is None or not 1 <= index <= 15 or index != int(index):
        return None
    return f"BIn[{int(index)}]"


# Keep each enable/value pair in the same response, including all six
# interlocks. Only two requests are needed for a pre-write safety check.
_CRITICAL = ("alarms", "interlocks")
_SAFETY_PROBES = frozenset(
    PROBE_ENABLE[key]
    for key in (
        "ain_afreeze_ret_wat_sens_val",
        "supply_air_pval_mdb",
        "return_air_pval_mdb",
        "supply_temperature",
        "outdoor_temperature",
        "supply_humidity",
    )
)
_GROUPS = {
    "alarms": frozenset(
        (
            *(point.variable for point in PANEL_ALARMS),
            "UnitWorkPermit",
            *_SAFETY_PROBES,
        )
    ),
    "interlocks": frozenset(
        n for n in _VARIABLES if n.startswith("DIN_") and "Filtr" not in n
    ),
    "probes": frozenset(
        n
        for n in PROBE_ENABLE.values()
        if not n.startswith("AIN_Aux") and n not in _SAFETY_PROBES
    ),
    "configuration": frozenset(
        n for n in _VARIABLES if n.startswith(("AIN_Aux", "En_"))
    ),
    "filters": frozenset(
        n for n in _VARIABLES if "Filtr" in n and not n.startswith("DIN_Hepa")
    ),
    "hepa": frozenset(n for n in _VARIABLES if n.startswith("DIN_Hepa")),
    "outputs": frozenset(n for n in _VARIABLES if n.startswith("AO_")),
    "free_inputs": frozenset(
        n for n in _VARIABLES if n.startswith(("AIN_Free", "FreeSensorUnit"))
    ),
}
_SLOW = tuple(key for key in _GROUPS if key not in _CRITICAL and key != "hepa")
_STORE = "hombee.air.panel."


def _alarm_names(known: frozenset[str]) -> frozenset[str]:
    """Remember physical inputs. Never discard an observed safety capability."""
    names = set(_GROUPS["alarms"])
    for standard, aliases in _ALARM_ALIASES.items():
        if aliases & known:
            names.discard(standard)
    if _PC_ALARMS & known:
        names = {n for n in names if not n.startswith("Al_BPC_")}
    return frozenset(names) | (known & ALARM_VARIABLES)


async def async_remove_panel(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Forget learned capabilities when the unit is removed."""
    await Store(hass, 1, _STORE + entry.entry_id).async_remove()


class AirPanelCoordinator:
    """A read-only panel with per-group freshness and a shared HA scheduler."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._url = URL.build(
            scheme="http", host=entry.data[CONF_HOST], path="/getvar.csv"
        )
        self.groups = {
            key: PanelGroupStatus(names, 25 if key in _CRITICAL else 150)
            for key, names in _GROUPS.items()
        }
        self.groups["channels"] = PanelGroupStatus(frozenset(), 150)
        self._store = Store(hass, 1, _STORE + entry.entry_id, atomic_writes=True)
        self._saved: frozenset[str] = frozenset()
        self._storage_error = False
        self.filter_scan_until = 0.0
        self._wire = asyncio.Lock()
        self._safety = asyncio.Lock()
        self._persist = asyncio.Lock()
        self._retry_at = self._slow_at = self._checked = 0.0
        self._failures = 0
        self._poller = DataUpdateCoordinator(
            hass,
            _LOGGER,
            config_entry=entry,
            name="hombee_air_panel",
            update_interval=FAST_SCAN_INTERVAL,
            update_method=self._poll,
        )
        self.async_add_listener = self._poller.async_add_listener
        self.async_request_refresh = self._poller.async_request_refresh

    async def async_start(self) -> None:
        """Restore capabilities before HAI starts. HTTP never gates Modbus setup."""
        try:
            stored = await self._store.async_load()
            if stored is None and self.entry.data.get("air_panel_commissioned"):
                raise ValueError("Missing panel capability history")
            if stored is not None:
                if not isinstance(stored, list) or not all(
                    isinstance(n, str) for n in stored
                ):
                    raise ValueError("Invalid panel capabilities")
                self._saved = frozenset(stored).intersection(_CAPABILITIES)
        except HomeAssistantError, OSError, ValueError:
            # Keep Modbus online but never erase a potentially known interlock.
            self._storage_error = True
            _LOGGER.warning("Unable to load Smart Controls capabilities")
        names = _alarm_names(self._saved)
        if len(names) > 12:
            self._storage_error = True
        else:
            self.groups["alarms"].names = names
        for group in self.groups.values():
            group.known = group.names & self._saved
        await self._migrate_switch()
        # Keep HA's polling schedule alive even with every entity disabled.
        self.entry.async_on_unload(self.async_add_listener(self._keep_polling))
        self.entry.async_create_background_task(
            self.hass,
            self._poller.async_refresh(),
            "hombee_air_panel_discovery",
            eager_start=True,
        )

    async def _migrate_switch(self) -> None:
        """Keep the original safety dependency even if discovery fails on upgrade."""
        if "panel_diagnostics" not in self.entry.options:
            return
        options = dict(self.entry.options)
        if options.pop("panel_diagnostics"):
            self.groups["alarms"].known |= {"UnitWorkPermit"}
            await self._save()
            if "UnitWorkPermit" not in self._saved:
                # A restart must retry the migration before allowing control.
                return
        self.hass.config_entries.async_update_entry(self.entry, options=options)

    @callback
    def _keep_polling(self) -> None:
        """Independent subscriber for control and telemetry."""

    @property
    def data(self) -> dict[str, float]:
        """Fresh raw observations, excluding any failed or expired batch."""
        return {
            name: value
            for group in self.groups.values()
            if group.fresh
            for name, value in group.readings.items()
        }

    @property
    def known(self) -> frozenset[str]:
        return frozenset().union(*(group.known for group in self.groups.values()))

    @property
    def last_update_success(self) -> bool:
        """Only previously observed safety capabilities can become unavailable."""
        if self._storage_error:
            return False
        for key in _CRITICAL:
            group = self.groups[key]
            if group.error and self.known:
                return False
            if group.known & group.missing or group.known - self._saved:
                return False
        contacts = self.groups["interlocks"].readings
        return all(
            (point.enabled_by in contacts or point.variable not in contacts)
            and (not contacts.get(point.enabled_by) or point.variable in contacts)
            for point in PANEL_FLAGS
            if point.variable in _GROUPS["interlocks"]
        )

    @property
    def health(self) -> str:
        if not self.last_update_success:
            return "unavailable"
        if not any(group.attempted_at for group in self.groups.values()):
            return "pending"
        if not self.known:
            return "unsupported"
        if any(group.missing for group in self.groups.values()):
            return "partial"
        return "ok"

    async def _save(self) -> None:
        # Persist only the allowlisted names, never readings or alarm states.
        async with self._persist:
            known = self.known.intersection(_CAPABILITIES)
            if self._storage_error or known == self._saved:
                return
            try:
                await self._store.async_save(sorted(known))
                # HA Store can log an I/O failure and return normally. Read
                # back before allowing any command to depend on this history.
                if await self._store.async_load() != sorted(known):
                    raise HomeAssistantError("Unconfirmed capability storage")
            except HomeAssistantError, OSError:
                _LOGGER.warning("Unable to persist Smart Controls capabilities")
            else:
                self._saved = known
                if not self.entry.data.get("air_panel_commissioned"):
                    self.hass.config_entries.async_update_entry(
                        self.entry,
                        data={**self.entry.data, "air_panel_commissioned": True},
                    )

    async def _read(self, group: PanelGroupStatus) -> None:
        # Release the wire between batches so slow diagnostics cannot starve
        # a waiting control check. Never overlap requests on a small PLC.
        async with self._wire:
            await read_group(async_get_clientsession(self.hass), self._url, group)

    async def _read_alarms(self) -> None:
        """Discover missing names once, then use one bounded batch per scan."""
        old = self.groups["alarms"]
        group = PanelGroupStatus(old.names, old.ttl, known=old.known)
        await self._read(group)
        candidates = frozenset().union(
            *(
                aliases
                for name, aliases in _ALARM_ALIASES.items()
                if name in group.names and name not in group.known
            )
        )
        # Mixed firmware can have BPC pressure inputs without a general BPC
        # fault. Keep those, with PC1 in the single remaining compressor slot.
        if any(n.startswith("Al_BPC_") for n in group.known):
            candidates -= _PC_ALARMS - {"Al_PC1Alarm.Active"}
        if candidates and group.fresh and not group.error:
            probe = PanelGroupStatus(candidates, group.ttl)
            await self._read(probe)
            if probe.known or probe.error:
                group.names = _alarm_names(group.known | probe.known)
                group.update(
                    group.attempted_at,
                    group.readings | probe.readings,
                    group.invalid | group.readings.keys() | probe.known,
                    probe.error,
                )
        self.groups["alarms"] = group

    async def _critical(self, *, force: bool = False) -> None:
        async with self._safety:
            if not force and monotonic() < self._checked:
                return
            await self._read_alarms()
            await self._read(self.groups["interlocks"])
            await self._save()
            # Avoid probing a Modbus-only host for every actuator command.
            supported = any(self.groups[key].known for key in _CRITICAL)
            self._checked = monotonic() + (1 if supported else 10)

    async def async_refresh_critical(self, *, force: bool = False) -> None:
        """Check interlocks before a control transaction, sharing concurrent reads."""
        # A permit observed before the write journal is insufficient for a
        # subsequent energizing command. Modbus-only hosts retain backoff.
        force = force and bool(self.known)
        if not force and monotonic() < max(self._retry_at, self._checked):
            return
        await self._critical(force=force)
        self._poller.async_update_listeners()

    async def _channels(self) -> None:
        """Confirm the mapping and units in the same batch as the mapped inputs."""
        mapping = self.groups["free_inputs"]
        names = frozenset(
            f"{channel}.{suffix}"
            for point in FREE_INPUTS
            if (channel := input_channel(mapping.readings.get(point.variable)))
            for suffix in ("Enable", "RealVal")
        )
        group = self.groups["channels"] = PanelGroupStatus(names, 150)
        if not names:
            return
        confirmation = PanelGroupStatus(names | mapping.names, group.ttl)
        await self._read(confirmation)
        changed = any(
            mapping.readings.get(name) != confirmation.readings.get(name)
            for name in mapping.names
        )
        group.update(
            confirmation.attempted_at,
            {
                k: v
                for k, v in confirmation.readings.items()
                if k in names and not changed
            },
            confirmation.known & names,
            confirmation.error or ("mapping_changed" if changed else None),
        )

    async def _read_hepa(self, deadline: float) -> None:
        # Fast Modbus listeners also inspect panel.data between HTTP requests.
        # Publish one completed snapshot, never the temporary gap before retry.
        old = self.groups["hepa"]
        group = PanelGroupStatus(old.names, old.ttl, known=old.known)
        if self.hass.loop.time() >= deadline:
            old.update(dt_util.utcnow(), {}, frozenset(), "timeout")
            return
        try:
            async with asyncio.timeout_at(deadline):
                await self._read(group)
        except TimeoutError:
            group.update(dt_util.utcnow(), {}, frozenset(), "timeout")
        await self._retry_hepa(group, deadline)
        self.groups["hepa"] = group

    async def _retry_hepa(self, group: PanelGroupStatus, deadline: float) -> None:
        if group.error or not group.readings or self.hass.loop.time() >= deadline:
            return
        # Six pairs fill a complete PLC batch. Isolate only damaged enabled
        # pairs and require a new, unambiguous reading of both members.
        missing = frozenset(
            name
            for point in PANEL_FLAGS
            if point.variable in group.names
            and group.readings.get(point.enabled_by) == 1
            and point.variable not in group.readings
            for name in (point.variable, point.enabled_by)
        )
        if not missing or missing == group.names:
            return
        retry = PanelGroupStatus(missing, group.ttl)
        try:
            async with asyncio.timeout_at(deadline):
                await self._read(retry)
        except TimeoutError:
            return
        if retry.error:
            return
        for point in PANEL_FLAGS:
            if point.variable not in missing:
                continue
            if (
                retry.readings.get(point.enabled_by) == 1
                and point.variable in retry.readings
            ):
                group.readings[point.variable] = retry.readings[point.variable]
                group.invalid = group.invalid.difference({point.variable})
                group.known |= {point.variable}

    async def _poll(self) -> None:
        if monotonic() < self._retry_at:
            return
        deadline = self.hass.loop.time() + 5
        await self._critical()
        if monotonic() >= self._slow_at:
            # Drop the old channel bindings before reading any new indices.
            self.groups["channels"] = PanelGroupStatus(frozenset(), 150)
            pending = list(_SLOW)
            try:
                async with asyncio.timeout_at(deadline):
                    for key in _SLOW:
                        await self._read(self.groups[key])
                        pending.remove(key)
                    await self._channels()
            except TimeoutError:
                for key in [*pending, "channels"]:
                    self.groups[key].update(
                        dt_util.utcnow(), {}, frozenset(), "timeout"
                    )
            await self._read_hepa(deadline)
            await self._save()
            self._slow_at = monotonic() + SLOW_SCAN_INTERVAL.total_seconds()
        elif monotonic() < self.filter_scan_until:
            await self._read(self.groups["filters"])
            if monotonic() < self.filter_scan_until:
                await self._read_hepa(deadline)
        if self.data:
            self._failures = 0
        else:
            self._failures = min(self._failures + 1, 6)
            self._retry_at = monotonic() + min(300, 10 * 2 ** (self._failures - 1))
            self._slow_at = self._retry_at

    async def async_refresh(self) -> None:
        """Explicit full refresh for diagnostics."""
        self._retry_at = self._slow_at = self._checked = 0
        await self._poller.async_refresh()

    @callback
    def async_set_updated_data(self, data: dict[str, float]) -> None:
        """Replace an entire sample, excluding foreign or unassigned names."""
        now = dt_util.utcnow()
        for group in self.groups.values():
            values = {n: data[n] for n in group.names if n in data}
            group.update(now, values, frozenset(values))
        self._poller.async_update_listeners()

    def value(self, point: PanelPoint) -> float | None:
        """Ignore disabled inputs even if the PLC returns a zero value."""
        data = self.data
        if point.enabled_by and data.get(point.enabled_by) != 1:
            return None
        value = data.get(point.variable)
        if aliases := _ALARM_ALIASES.get(point.variable):
            supported = aliases & self.known
            if supported:
                value = 0 if supported <= data.keys() else None
                if any(data.get(name) == 1 for name in supported):
                    value = 1
        if point not in FREE_INPUTS:
            return value
        channel = input_channel(value)
        if not channel or data.get(f"{channel}.Enable") != 1:
            return None
        unit = f"FreeSensorUnit[{FREE_INPUTS.index(point) + 1}]"
        if unit in self.known and unit not in data:
            return None
        return data.get(f"{channel}.RealVal")
