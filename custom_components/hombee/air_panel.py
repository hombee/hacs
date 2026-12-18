"""Optional, read-only Smart Controls panel diagnostics for Hombee Air."""

from __future__ import annotations

import asyncio
import csv
import logging
from dataclasses import dataclass
from io import StringIO
from itertools import batched
from math import isfinite

from aiohttp import ClientError, ClientSession
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from yarl import URL

from .const import SLOW_SCAN_INTERVAL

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
        "Panel on/off heat pump alarm",
        "Panel: alarm pompy ciepła on/off",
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


async def _read_variables(
    session: ClientSession, url: URL, names: tuple[str, ...]
) -> dict[str, float]:
    """Only request known names. An empty query would return the entire PLC."""
    values: dict[str, float] = {}
    for batch in batched(names, 12, strict=False):
        async with session.get(
            url, params=[("name", name) for name in batch], allow_redirects=False
        ) as response:
            if response.status != 200:
                raise UpdateFailed(f"Smart Controls HTTP {response.status}")
            content = bytearray()
            async for chunk in response.content.iter_chunked(4096):
                content.extend(chunk)
                if len(content) > 32768:
                    raise UpdateFailed("Oversized Smart Controls response")
        # Descriptions can use a legacy encoding. Names and values are ASCII.
        for row in csv.DictReader(StringIO(content.decode("utf-8-sig", "replace"))):
            name = row.get("name")
            if name not in batch or not row.get("val"):
                continue
            try:
                value = float(row["val"])
            except ValueError:
                continue
            if isfinite(value):
                values[name] = value
    return values


def input_channel(index: float | None) -> str | None:
    """Index zero means unassigned. Never request arbitrary panel variables."""
    if index is None or not 1 <= index <= 15 or index != int(index):
        return None
    return f"BIn[{int(index)}]"


class AirPanelCoordinator(DataUpdateCoordinator[dict[str, float]]):
    """Poll independently of Modbus, including when the panel is offline."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name="hombee_air_panel",
            update_interval=SLOW_SCAN_INTERVAL,
            always_update=False,
        )
        self._url = URL.build(
            scheme="http", host=entry.data[CONF_HOST], path="/getvar.csv"
        )
        self.data = {}

    async def _async_update_data(self) -> dict[str, float]:
        session = async_get_clientsession(self.hass)
        try:
            async with asyncio.timeout(5):
                data = await _read_variables(session, self._url, _VARIABLES)
                if not data:
                    raise UpdateFailed("No recognized Smart Controls variables")
                channels = {
                    channel
                    for point in FREE_INPUTS
                    if (channel := input_channel(data.get(point.variable)))
                }
                names = tuple(
                    f"{channel}.{suffix}"
                    for channel in sorted(channels)
                    for suffix in ("Enable", "RealVal")
                )
                data.update(await _read_variables(session, self._url, names))
                return data
        except (ClientError, TimeoutError, csv.Error) as err:
            raise UpdateFailed("Cannot read Smart Controls panel") from err

    def value(self, point: PanelPoint) -> float | None:
        """Ignore disabled inputs even if the PLC returns a zero value."""
        if point.enabled_by and self.data.get(point.enabled_by) != 1:
            return None
        value = self.data.get(point.variable)
        if point not in FREE_INPUTS:
            return value
        channel = input_channel(value)
        if not channel or self.data.get(f"{channel}.Enable") != 1:
            return None
        reading = self.data.get(f"{channel}.RealVal")
        return None if reading in (-3276.8, -999.9) else reading
