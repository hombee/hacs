"""Local Air condition monitoring, independent of control, pairing and telemetry."""

from __future__ import annotations

import logging

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..probes import probe_value
from . import defrost
from .air_performance import OUTPUT_KEYS, Outputs, PumpPerformance, recovery
from .auxiliary import read_roles
from .filter_condition import FilterCondition
from .filter_flow import filter_stream, meter, paths
from .filters import FILTER_KEYS, observe_filter
from .inputs import external_value
from .model import valid

_STORE = "hombee.air.maintenance."
_LOGGER = logging.getLogger(__name__)
_TEMPS = {"outdoor": "ext", "supply": "supply", "exhaust": "exh", "return": "ret"}


async def async_remove_maintenance(hass, entry):
    """Delete local counters and condition history on device removal."""
    await Store(hass, 1, _STORE + entry.entry_id).async_remove()


def _restore(saved):
    """Validate compact counters and daily summaries before any arithmetic."""
    if not isinstance(saved, dict):
        return {}
    result = {}
    scan = saved.get("scan")
    if isinstance(scan, dict) and valid(scan.get("started"), 1, 1e12):
        result["scan"] = {"started": scan["started"]}
    for key in (*FILTER_KEYS, *OUTPUT_KEYS, "pump"):
        data = saved.get(key)
        if not isinstance(data, dict):
            continue
        row = {
            k: v
            for k, v in data.items()
            if k
            in ("seconds", "switch_changes", "starts", "changes", "volume", "covered")
            and valid(v, 0, 1e12)
        }
        for name in ("source", "replacement", "last_alarm"):
            if name in data and isinstance(
                data[name], list if name == "source" else str
            ):
                row[name] = data[name]
        if key in FILTER_KEYS:
            _restore_filter(data, row)
        if key == "pump" and isinstance(data.get("bins"), dict):
            row["bins"] = {
                name: days
                for name, items in list(data["bins"].items())[:32]
                if (days := _days(items, 14))
            }
        result[key] = row
    return result


def _restore_filter(data, row):
    if isinstance(data.get("evidence_source"), str):
        row["evidence_source"] = data["evidence_source"]
    if valid(data.get("baseline"), 1, 100000):
        row["baseline"] = data["baseline"]
    row["days"] = _days(data.get("days"), 28)
    row["trips"] = _days(data.get("trips"), 28)
    for name in ("path", "switch_basis", "meters"):
        if isinstance(data.get(name), list):
            row[name] = data[name]
    for name in ("clear", "trip", "release"):
        edge = data.get(name)
        if (
            isinstance(edge, list)
            and len(edge) == (2 if name == "clear" else 3)
            and valid(edge[0], 1, 3652059)
            and all(valid(v, 1, 100000) for v in edge[1:])
            and (len(edge) == 2 or edge[1] < edge[2])
        ):
            row[name] = edge


def _days(items, limit):
    if not isinstance(items, list):
        return []
    rows = {
        item[0]: item
        for item in items[-limit:]
        if isinstance(item, list)
        and len(item) == 3
        and valid(item[0], 1, 3652059)
        and valid(item[1], 0, 100000)
        and valid(item[2], 0, 10000)
    }
    return sorted(rows.values())


def _power(hass, options, now):
    """Only a separately mapped circuit, never the whole AHU or a forecast."""
    if options.get("pump_power_entity") == options.get("power_entity"):
        return None
    for unit, scale in (("W", 0.001), ("kW", 1)):
        value = external_value(hass, options, now, "pump_power", unit, max_age=60)
        if value is not None and valid(value * scale, 0, 1000):
            return value * scale
    return None


def _recommendations(filters, outputs, pump, options, temps):
    if any(item["status"] in ("alarm", "service_due") for item in filters.values()):
        yield "inspect_filters"
    if any(item["enabled"] and not item["service_on"] for item in filters.values()):
        yield "configure_filter_service"
    if any(
        item["pressure_pa"] is not None
        and item["loading_pct"] is None
        and item["running"]
        for item in filters.values()
    ):
        yield "calibrate_filter_pressure"
    if any(item["tracking_fault"] for item in outputs.values()):
        yield "check_output_tracking"
    if options.get("recovery_efficiency_pct") and (
        temps["wet_inlet"] is None or temps["exhaust"] is None
    ):
        yield "check_recovery_probes"
    if pump["direction"]:
        if temps["coil_inlet"] is None:
            yield "measure_coil_inlet"
        if pump["measured_power_kw"] is None:
            yield "meter_pump"
        if (pump["degradation_pct"] or 0) >= 15:
            yield "inspect_pump"


class AirMaintenance:
    """Observe shared snapshots only. No transport, model or register writes."""

    def __init__(self, hass, entry, runtime):
        self.hass = hass
        self.entry = entry
        self.runtime = runtime
        self.store = Store(
            hass, 1, _STORE + entry.entry_id, private=True, atomic_writes=True
        )
        self._data = {}
        self._history = {}
        self._listeners = set()
        self._unsubscribe = []
        self._conditions = {key: FilterCondition() for key in FILTER_KEYS}
        self._outputs = Outputs()
        self._pump = PumpPerformance()
        self._observed = self._last_fast = 0
        self._pending = False

    async def async_start(self):
        try:
            self._history = _restore(await self.store.async_load())
        except HomeAssistantError, OSError, ValueError:
            _LOGGER.warning("Unable to load Air maintenance history")
        self._unsubscribe.append(self.runtime.fast.async_add_listener(self._fast))
        if self.runtime.panel:
            self._unsubscribe.append(
                self.runtime.panel.async_add_listener(self._observe)
            )
        self._fast()

    async def async_close(self):
        if not self._unsubscribe:
            return
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe.clear()
        await self.store.async_save(self._history)

    @callback
    def async_add_listener(self, listener):
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    def scan_history(self):
        return self._history.setdefault("scan", {})

    def snapshot(self):
        """Cached sensor values. Never expose the local store or entity mappings."""
        return self._data

    @callback
    def _fast(self):
        self._last_fast = (
            dt_util.utcnow().timestamp() if self.runtime.fast.last_update_success else 0
        )
        self._observe()

    def _history_for_save(self):
        self._pending = False
        return self._history

    @callback
    def _observe(self):
        moment = dt_util.now()
        now = moment.timestamp()
        elapsed = now - self._observed if 0 < now - self._observed <= 25 else 0
        self._observed = now
        raw = self.runtime.fast.data if 0 <= now - self._last_fast <= 25 else {}
        panel = self.runtime.panel
        data = panel.data if panel else {}
        known = panel.known if panel else ()
        options = self.entry.options

        def probe(name):
            return probe_value(name, raw.get(name), data, known)

        temps = {
            k: (
                probe(f"{k}_temperature")
                if raw.get(f"alarm_{v}_temp_prb") == 0
                else None
            )
            for k, v in _TEMPS.items()
        }
        for k in ("coil_inlet", "wet_inlet"):
            value = external_value(
                self.hass, options, now, f"{k}_temperature", "°C", max_age=60
            )
            temps[k] = value if valid(value, -60, 80) else None

        roles = read_roles(
            {**raw, **{"panel_" + key: value for key, value in data.items()}}, options
        )
        flows = {
            "fresh": external_value(
                self.hass,
                options,
                now,
                "fresh_air",
                "m³/h",
                default=roles.get("fresh_air"),
                max_age=60,
            ),
            "supply": external_value(
                self.hass,
                options,
                now,
                "supply_flow",
                "m³/h",
                default=roles.get("supply_flow", probe("supply_air_flow_val_mdb")),
                max_age=60,
            ),
            "return": (
                probe("return_air_flow_val_mdb")
                if options.get("use_wet_flow")
                else None
            ),
        }
        control = self.runtime.intelligence
        types = control.heater_types if control else {}
        defrosting = defrost.signal(self.hass, options, now, raw, types)
        filters = self._filters(
            raw, data, flows, moment, elapsed, safe=defrosting is False
        )
        stamp = panel.groups["outputs"].updated_at if panel else None
        outputs = self._outputs.observe(
            self._history,
            raw,
            data,
            stamp=stamp.timestamp() if stamp else None,
            now=self._last_fast,
            elapsed=elapsed,
        )
        pump = self._pump.observe(
            self._history.setdefault("pump", {}),
            raw,
            temps,
            flow=flows["supply"],
            power=_power(self.hass, options, now),
            channel=control.bms.channel if control else "coil",
            kind=types.get(defrost.COIL),
            defrosting=defrosting,
            options=options,
            day=moment.date().toordinal(),
            elapsed=elapsed,
        )
        advice = list(_recommendations(filters, outputs, pump, options, temps))
        if raw.get("fans_running") and not valid(flows["supply"], 1, 100000):
            advice.append("calibrate_airflow")
        result = {
            "filters": filters,
            "outputs": outputs,
            "recovery": recovery(raw, temps, options),
            "pump": pump,
            "recommendations": advice,
        }
        if not self._pending:
            self._pending = True
            self.store.async_delay_save(self._history_for_save, 300)
        if self._data != result:
            self._data = result
            for listener in tuple(self._listeners):
                listener()

    def _filters(self, raw, panel, flows, moment, elapsed, *, safe):
        result = {}
        options = self.entry.options
        streams = paths(raw, options, flows)
        path_source = [
            options.get(key)
            for key in (
                "supply_flow_entity",
                "fresh_air_entity",
                "use_wet_flow",
                "probe_roles",
                "fan_topology",
            )
        ]
        now = moment.timestamp()
        for key, condition in self._conditions.items():
            config = options.get("filters", {}).get(key, {})
            stream = filter_stream(key, config, options)
            reading = streams[stream]
            if config.get("flow_entity"):
                reading = meter(
                    external_value(self.hass, config, now, "flow", "m³/h", max_age=60)
                )
            pressure = external_value(
                self.hass, config, now, "pressure", "Pa", max_age=60
            )
            group = "hepa" if key.startswith("hepa_") else "filters"
            stamp = (
                self.runtime.panel.groups[group].updated_at
                if self.runtime.panel
                else None
            )
            previous = self._data.get("filters", {}).get(key, {})
            history = self._history.setdefault(key, {})
            # A derived path alone cannot establish that a filter exists.
            if config:
                config = {**config, "stream": stream}
            if history.get("meters") != path_source:
                history.pop("days", None)
                history["meters"] = path_source
            row = observe_filter(
                key,
                config,
                history,
                previous,
                raw=raw,
                panel=panel,
                pressure=pressure if valid(pressure, 0, 10000) else None,
                flow=reading.measured,
                today=moment.date(),
                elapsed=elapsed,
            )
            condition.observe(
                row,
                previous,
                history,
                config,
                stream=stream,
                flow=reading,
                basis=[
                    *path_source,
                    options.get("supply_fan_curve"),
                    options.get("exhaust_fan_curve"),
                    options.get("nominal_air_flow_m3h"),
                    options.get("rated_wet_flow_m3h"),
                ],
                now=now,
                stamp=stamp.timestamp() if stamp else None,
                elapsed=elapsed,
                day=moment.date().toordinal(),
                safe=safe,
                stopped=raw.get("fans_running") == 0,
            )
            result[key] = row
        return result
