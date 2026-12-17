"""Persistent local execution of authenticated household plans."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from uuid import uuid4

from aiohttp import ClientError
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_custom_components

from ..backend import HOUSEHOLD
from . import linked
from .adapter import HaPort
from .config_flow import CONF_LEGACY_ENTRY_ID, LEGACY_DOMAIN
from .engine import Executor, Mapping, RejectedError
from .evidence import EvidenceCollector, identity, validate_evidence_config
from .forecast import normalized_forecast
from .sources import build_forecast, fixed_tariff, prices, solar

# Preserve the existing storage namespace.
RUNTIME_KEY = LEGACY_DOMAIN
PLATFORMS = ["sensor"]


async def async_setup_entry(hass, entry):
    if hass.config_entries.async_entries(
        LEGACY_DOMAIN
    ) or LEGACY_DOMAIN in await async_get_custom_components(hass):
        raise ConfigEntryNotReady(
            "Remove the standalone Autopilot entry and component, then "
            "restart Home Assistant"
        )
    config = {**entry.data, **entry.options}
    legacy_entry_id = entry.data.get(CONF_LEGACY_ENTRY_ID)
    store = Store(hass, 1, f"{RUNTIME_KEY}.{entry.entry_id}")
    try:
        state = await store.async_load()
        if legacy_entry_id:
            if state is None:
                legacy_store = Store(hass, 1, f"{LEGACY_DOMAIN}.{legacy_entry_id}")
                state = await legacy_store.async_load()
                if not state or state["owned"]:
                    raise ConfigEntryNotReady(
                        "The standalone journal is missing or equipment handback "
                        "is unverified"
                    )
                await store.async_save(state)
            # Clearing the marker after saving also makes a crash between
            # these writes safe. The next startup uses the saved new journal.
            hass.config_entries.async_update_entry(
                entry,
                data={
                    key: value
                    for key, value in entry.data.items()
                    if key != CONF_LEGACY_ENTRY_ID
                },
            )
        port = HaPort(hass, store, config["meter"])
        engine = Executor(
            port,
            config["installation_id"],
            config["executor_id"],
            [Mapping(**value) for value in config["mappings"]],
            state,
        )
        engine.last_expires = engine.state.get("expires_at", 0)
    except (ValueError, TypeError, KeyError) as error:
        raise ConfigEntryNotReady(
            "Invalid executor state or locally confirmed mappings"
        ) from error
    runner = Runner(hass, entry, config, engine, port)
    port.guard = runner.guard
    port.connection_reader = runner.connection
    entry.async_on_unload(hass.bus.async_listen("state_changed", runner.state_changed))
    entry.async_on_unload(hass.bus.async_listen("call_service", runner.service_called))
    hass.data.setdefault(RUNTIME_KEY, {})[entry.entry_id] = runner
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(
        async_track_time_interval(hass, runner.tick, timedelta(seconds=5))
    )
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    # Reconnect does not replay a cached plan. The authenticated lease must be
    # fetched again before any new load can be enabled.
    await runner.tick()
    return True


async def async_reload_entry(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass, entry):
    runner = hass.data[RUNTIME_KEY][entry.entry_id]
    # Revoking local ownership is an explicit stop request. Verify fallback
    # before removing listeners; unreachable controls remain reported failed.
    runner.active = False
    async with runner.lock:
        runner.restoring = True
        await runner.release_air()
        runner.health["fallback"] = await runner.engine.fallback()
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[RUNTIME_KEY].pop(entry.entry_id)
        return True
    return False


class Runner:
    def __init__(self, hass, entry, config, engine, port):
        self.hass, self.entry, self.config, self.engine, self.port = (
            hass,
            entry,
            config,
            engine,
            port,
        )
        self.lock = asyncio.Lock()
        self.fetch_lock = asyncio.Lock()
        self.active = True
        self.restoring = False
        self.health = {
            "state": "starting",
            "last_contact": None,
            "results": [],
            "fallback": [],
        }
        self.next_fetch = 0
        self.current_forecast = []
        self.engine.local_controller = self.air_control
        self.evidence = EvidenceCollector(engine.state, config["installation_id"])
        # A physical swap during HA downtime cannot be disproved by restored
        # switch state. Require a new association after local executor restart.
        self.engine.state["connections"] = {}
        origin = urlsplit(config["endpoint"])
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.username
            or origin.password
            or origin.query
            or origin.fragment
            or origin.path not in ("", "/")
        ):
            raise RejectedError("Executor endpoint must be a secure origin")

    def air_controls(self):
        return (
            getattr(self.hass, "data", {}).get("hombee_air_intelligence", {}).values()
        )

    def air_control(self, mapping):
        if mapping.kind == "ev":
            return None
        return next(
            (control for control in self.air_controls() if control.matches(mapping)),
            None,
        )

    async def release_air(self, actions=()):
        for control in list(self.air_controls()):
            await control.withdraw(self.engine, actions)

    def connection(self, mapping):
        sample = self.port.sample(mapping.settings.get("connected_entity", ""))
        fresh = sample.available and 0 <= self.port.now() - sample.updated_at <= 90
        connected = fresh and sample.value == "on"
        records = self.engine.state["connections"]
        record = records.get(mapping.device_id)
        if not connected:
            records[mapping.device_id] = {"connected": False, "id": None}
            return None
        if not record or not record["connected"]:
            record = {"connected": True, "id": str(uuid4())}
            records[mapping.device_id] = record
        return record["id"]

    def guard(self, mapping):
        if not self.active and not self.restoring:
            raise RejectedError("Executor has been unloaded")
        if self.engine.state["manual"].get(mapping.device_id, 0) > self.port.now():
            raise RejectedError("Local manual override prevents writes")
        if (
            mapping.kind == "ev"
            and isinstance(getattr(self.port, "active_value", None), (int, float))
            and self.port.active_value > 0
        ):
            owned = self.engine.state["owned"].get(
                mapping.device_id + ":ev_current", {}
            )
            if self.connection(mapping) != owned.get("connection_id"):
                raise RejectedError(
                    "Physical plug session changed between service calls"
                )
            for key, target in owned.get("limits", {}).items():
                if key == "stop_soc_percent":
                    sample = self.port.numeric(mapping.settings.get("soc_entity", ""))
                else:
                    sample = self.port.energy(
                        mapping.settings.get(
                            (
                                "energy_entity"
                                if key == "stop_charging_energy_kwh"
                                else "vehicle_energy_entity"
                            ),
                            "",
                        )
                    )
                if (
                    not sample.available
                    or not 0 <= self.port.now() - sample.updated_at <= 30
                    or sample.value >= target
                ):
                    raise RejectedError(
                        "Local vehicle target stop prevents further charging"
                    )
        if self.port.now() >= self.engine.write_deadline:
            raise RejectedError("Executor lease expired between service calls")

    async def service_called(self, event):
        if event.context.id == self.port.context.id:
            return
        controls = {
            "switch": {"turn_on", "turn_off", "toggle"},
            "number": {"set_value"},
            "select": {"select_option"},
            "climate": {
                "set_temperature",
                "set_hvac_mode",
                "set_fan_mode",
                "turn_on",
                "turn_off",
                "toggle",
            },
        }
        if event.data.get("service") not in controls.get(
            event.data.get("domain"), set()
        ):
            return
        entities = event.data.get("service_data", {}).get("entity_id", [])
        if isinstance(entities, str):
            entities = [part.strip() for part in entities.split(",")]
        for mapping in self.engine.mappings.values():
            controlled = {
                mapping.entity_id,
                mapping.settings.get("current_entity"),
                mapping.settings.get("mode_entity"),
            }
            if controlled.intersection(entities) and any(
                key.startswith(mapping.device_id + ":")
                for key in self.engine.state["owned"]
            ):
                await self.engine.manual_override(mapping.device_id)

    async def state_changed(self, event):
        new = event.data.get("new_state")
        if new is None or new.context.id == self.port.context.id:
            return
        for mapping in self.engine.mappings.values():
            if mapping.kind == "ev" and event.data.get(
                "entity_id"
            ) == mapping.settings.get("connected_entity"):
                self.connection(mapping)
                await self.engine.save()
            entities = {
                mapping.entity_id,
                mapping.settings.get("current_entity"),
                mapping.settings.get("mode_entity"),
            }
            if event.data.get("entity_id") not in entities:
                continue
            owned = [
                (key.split(":", 1)[1], item)
                for key, item in self.engine.state["owned"].items()
                if key.startswith(mapping.device_id + ":")
            ]
            if not owned:
                continue
            pending = any(
                item["status"] == "pending"
                and item["action"]["device_id"] == mapping.device_id
                for item in self.engine.state["journal"].values()
            )
            if event.data.get("entity_id") == mapping.settings.get(
                "mode_entity"
            ) and new.state != mapping.settings.get("manual_option", "Manual"):
                await self.engine.manual_override(mapping.device_id)
                continue
            if new.context.user_id:
                await self.engine.manual_override(mapping.device_id)
                continue
            if pending:
                continue
            for kind, item in owned:
                observed = await self.port.read(mapping, kind)
                if observed.available and not self.engine.equal(
                    observed.value, item["value"]
                ):
                    await self.engine.manual_override(mapping.device_id)
                    break

    async def request(self, action, payload=None):
        response = await HOUSEHOLD.request(
            self.hass,
            self.config["endpoint"],
            self.config["installation_id"],
            self.config["token"],
            action=action,
            payload=payload or {},
            deadline_seconds=10,
        )
        if response.status == 204:
            return None
        if response.status != 200:
            raise RejectedError(
                f"Executor endpoint rejected request ({response.status})"
            )
        return response.body

    async def tick(self, _now=None):
        if not self.active:
            return
        # The command lock never covers network I/O. Meter shedding and lease
        # expiry keep running even while an authenticated cloud request stalls.
        await self._check_local_safety()
        if self.fetch_lock.locked() or self.port.now() < self.next_fetch:
            async_dispatcher_send(self.hass, RUNTIME_KEY + "_" + self.entry.entry_id)
            return
        async with self.fetch_lock:
            self.next_fetch = self.port.now() + 15
            try:
                envelope = await self.request("plan")
                if (
                    not isinstance(envelope, dict)
                    or "plan" not in envelope
                    or not (
                        envelope["plan"] is None or isinstance(envelope["plan"], dict)
                    )
                ):
                    raise RejectedError("Invalid executor plan response envelope")
                plan = envelope["plan"]
                if not self.active:
                    return
                self.health["last_contact"] = self.port.now()
                async with self.lock:
                    if "evidence_config" in envelope:
                        metadata = validate_evidence_config(envelope["evidence_config"])
                        self.engine.state["evidence_config"] = metadata
                        await self.engine.save()
                    if not self.active:
                        return
                    if plan is None:
                        await self.release_air()
                        self.health["fallback"] = await self.engine.fallback()
                        self.health["state"] = "idle"
                    else:
                        results = await self.engine.execute(plan)
                        await self.release_air(plan["actions"])
                        self.health.update(
                            state=(
                                "active"
                                if all(r["status"] == "verified" for r in results)
                                else "attention"
                            ),
                            results=results,
                        )
                if plan is not None:
                    await self.request(
                        "ack",
                        {
                            "plan_id": plan["plan_id"],
                            "sequence": plan["sequence"],
                            "lease_id": plan["lease_id"],
                            "results": results,
                            "observed_at": self.port.now(),
                        },
                    )
                await self.telemetry()
                await self._send_pending_evidence()
            except (
                TimeoutError,
                ClientError,
                RejectedError,
                ValueError,
                TypeError,
                KeyError,
                RuntimeError,
            ) as error:
                self.health.update(state="disconnected", error=str(error))
            finally:
                async_dispatcher_send(
                    self.hass, RUNTIME_KEY + "_" + self.entry.entry_id
                )

    async def _check_local_safety(self):
        if not self.lock.locked():
            async with self.lock:
                try:
                    self.health["local_safety"] = (
                        await self.engine.enforce_local_safety()
                    )
                    if self.port.now() >= self.engine.last_expires:
                        await self.release_air()
                    self.current_forecast = await self.forecast_rows()
                    self.collect_evidence()
                    await self.engine.save()
                    if (
                        self.port.now() >= self.engine.state.get("expires_at", 0)
                        and self.engine.state["owned"]
                    ):
                        self.health["fallback"] = await self.engine.fallback()
                        self.health["state"] = "fallback"
                except (
                    RejectedError,
                    ValueError,
                    TypeError,
                    KeyError,
                    RuntimeError,
                ) as error:
                    self.health.update(state="attention", error=str(error))

    async def _send_pending_evidence(self):
        for _ in range(min(4, len(self.evidence.state["pending"]))):
            if not self.active:
                return
            item = self.evidence.state["pending"][0]
            await self.request(item["route"].removeprefix("/"), item["payload"])
            # A concurrent sample may replace a pending daily report.
            if item in self.evidence.state["pending"]:
                self.evidence.state["pending"].remove(item)
            await self.engine.save()

    async def forecast_rows(self):
        try:
            rows = await self.read_forecast_rows()
            self.health.pop("forecast_error", None)
            return rows
        except (RejectedError, ValueError, TypeError, KeyError) as error:
            # Missing tariffs withhold new optimization, while physical
            # telemetry, thermal learning and local protection keep running.
            self.health["forecast_error"] = str(error)
            return []

    async def read_forecast_rows(self):
        meter, now = self.config["meter"], self.port.now()

        def usable(sample, age):
            return sample.available and 0 <= now - sample.updated_at <= age

        if meter.get("forecast_entity"):
            sample = self.port.sample(
                meter["forecast_entity"], meter.get("forecast_attribute", "forecast")
            )
            if usable(sample, 48 * 3600) and isinstance(sample.value, list):
                self.health["forecast_assumptions"] = []
                return normalized_forecast(sample.value, now)
        metadata = self.engine.state.get("evidence_config")
        if not metadata or (
            meter.get("tariff_source", "sensor") != "fixed"
            and not meter.get("buy_price_entity")
        ):
            return []
        currency = metadata.get("currency") or meter.get("currency")
        if not currency:
            return []

        def attributes(key):
            entity = meter.get(key)
            if not entity or not usable(self.port.sample(entity), 48 * 3600):
                return {}
            return dict(self.hass.states.get(entity).attributes)

        if meter.get("tariff_source", "sensor") == "fixed":
            buy, sell = fixed_tariff(
                meter.get("fixed_import_price"), meter.get("fixed_export_price"), now
            )
        else:
            buy = prices(
                attributes("buy_price_entity"),
                currency,
                meter.get("price_unit", "currency_per_kwh"),
                meter.get("price_slot_minutes", 15),
            )
            sell = (
                prices(
                    attributes("sell_price_entity"),
                    currency,
                    meter.get("price_unit", "currency_per_kwh"),
                    meter.get("price_slot_minutes", 15),
                )
                if meter.get("sell_price_entity")
                else []
            )
        estimate = await self._update_base_estimate(meter, metadata, now, usable)
        if not estimate or not 0 <= now - estimate["at"] <= 3600:
            return []
        outdoor = self._outdoor_forecast_sample(meter)
        if outdoor is None or not usable(outdoor, 3600):
            return []
        pv_forecast = (
            solar(attributes("pv_forecast_entity")) if metadata["has_pv"] else []
        )
        rows = build_forecast(
            buy,
            sell,
            pv_forecast,
            base_kw=estimate["kw"],
            outdoor_c=outdoor.value,
            now=now,
            has_pv=metadata["has_pv"],
            fixed_sell=meter.get("fixed_export_price"),
        )
        self.health["forecast_assumptions"] = [
            "Base demand estimated from persisted measured uncontrolled load",
            "Outdoor temperature estimated constant from a measured observation",
        ]
        if metadata["has_pv"] and not pv_forecast:
            self.health["forecast_assumptions"].append(
                "Solar forecast missing; future solar demand is not inferred"
            )
        return rows

    async def _update_base_estimate(self, meter, metadata, now, usable):
        if metadata.get("has_storage") and not meter.get("base_load_entity"):
            raise RejectedError(
                "Battery households require a measured uncontrolled-base sensor "
                "to avoid counting battery flow twice"
            )
        site = await self.port.site()
        base = None
        if meter.get("base_load_entity"):
            sample = self.port.power(meter["base_load_entity"])
            if usable(sample, 30):
                base = sample.value
        elif site.get("safe") and 0 <= now - site["updated_at"] <= 30:
            pv = self.port.power(meter.get("pv_entity", ""))
            if metadata["has_pv"] is False or usable(pv, 30):
                controlled, plants = 0, set()
                complete = True
                for mapping in self.engine.mappings.values():
                    plant = mapping.settings.get("plant_id", mapping.device_id)
                    if plant in plants:
                        continue
                    plants.add(plant)
                    power = self.port.power(mapping.settings.get("power_entity", ""))
                    if not usable(power, 30):
                        complete = False
                        break
                    controlled += max(0, power.value)
                if complete:
                    base = max(
                        0,
                        site["import_kw"]
                        - site["export_kw"]
                        + (pv.value if metadata["has_pv"] else 0)
                        - controlled,
                    )
        estimate = self.engine.state.get("base_forecast")
        if base is not None and (not estimate or now - estimate["at"] >= 15):
            estimate = {
                "kw": (
                    max(0, base)
                    if not estimate
                    else 0.8 * estimate["kw"] + 0.2 * max(0, base)
                ),
                "at": now,
            }
            self.engine.state["base_forecast"] = estimate
        return estimate

    def _outdoor_forecast_sample(self, meter):
        outdoor_entity = meter.get("outdoor_temperature_entity")
        if not outdoor_entity:
            weather = [
                state.entity_id
                for state in self.hass.states.async_all()
                if state.entity_id.startswith("weather.")
            ]
            outdoor_entity = weather[0] if len(weather) == 1 else None
        if not outdoor_entity:
            return None
        return self.port.temperature(
            outdoor_entity,
            "temperature" if outdoor_entity.startswith("weather.") else None,
        )

    def collect_evidence(self):
        meter = self.config["meter"]
        now = self.port.now()
        metadata = self.engine.state.get("evidence_config")
        if metadata is None:
            return

        def fresh(sample, age=90):
            return (
                sample.value
                if sample.available and 0 <= now - sample.updated_at <= age
                else None
            )

        snapshot = {
            "at": now,
            "currency": metadata["currency"] or meter.get("currency"),
            "complete_scope": metadata["complete_scope"],
            "time_zone": metadata["time_zone"],
            "has_pv": metadata["has_pv"],
            "has_storage": metadata["has_storage"],
            "zone_ids": metadata["zone_ids"],
            "vehicle_ids": metadata["vehicle_ids"],
            "comfort_bounds": metadata.get("comfort_bounds", {}),
            "vehicles": {},
            "has_ev": bool(metadata["vehicle_ids"]),
            "has_climate": bool(metadata["zone_ids"]),
            "zones": {},
            "rooms": {},
            "outdoor_c": None,
        }
        for label in ("import", "export"):
            entity = meter.get(label + "_energy_entity")
            snapshot[label + "_meter"] = entity
            snapshot[label + "_kwh"] = (
                fresh(self.port.energy(entity)) if entity else None
            )
        if meter.get("outdoor_temperature_entity"):
            snapshot["outdoor_c"] = fresh(
                self.port.temperature(
                    meter["outdoor_temperature_entity"],
                    (
                        "temperature"
                        if meter["outdoor_temperature_entity"].startswith("weather.")
                        else None
                    ),
                )
            )
        self._collect_zone_evidence(metadata, snapshot, fresh)
        self._collect_vehicle_evidence(metadata, snapshot, fresh)
        for row in self.current_forecast:
            start = datetime.fromisoformat(
                row["start"].replace("Z", "+00:00")
            ).timestamp()
            if start <= now < start + 900:
                snapshot["tariff"] = {
                    "end": start + 900,
                    "buy": row["buyPrice"],
                    "sell": row["sellPrice"],
                    "evidence_id": identity(
                        meter.get("forecast_entity") or meter.get("buy_price_entity"),
                        row["start"],
                        row["buyPrice"],
                        row["sellPrice"],
                    ),
                }
                break
        self.evidence.observe(snapshot)

    def _collect_zone_evidence(self, metadata, snapshot, fresh):
        for mapping in self.engine.mappings.values():
            if mapping.kind != "climate" and not (
                mapping.kind == "air_register" and mapping.settings.get("address") == 20
            ):
                continue
            settings = mapping.settings
            asset_id = metadata["device_assets"].get(mapping.device_id)
            if asset_id not in metadata["zone_ids"]:
                continue
            room = (
                fresh(self.port.temperature(settings["room_temperature_entity"]))
                if settings.get("room_temperature_entity")
                else fresh(
                    self.port.temperature(mapping.entity_id, "current_temperature")
                )
            )
            mode = fresh(self.port.sample(mapping.entity_id))
            if mapping.kind == "air_register":
                season = fresh(self.port.sample(settings["season_entity"]))
                status = fresh(self.port.numeric(settings["unit_status_entity"]))
                mode = (
                    ("heat" if season == "on" else "cool")
                    if season in {"on", "off"} and status in {12, 13, 14, 15}
                    else None
                )
            if mode in {"auto", "heat_cool"}:
                state = self.hass.states.get(mapping.entity_id)
                action = state.attributes.get("hvac_action") if state else None
                if action in {"heating", "cooling"}:
                    mode = "heat" if action == "heating" else "cool"
                elif action in {"idle", "off"}:
                    previous = (
                        self.evidence.state.get("last", {})
                        .get("zones", {})
                        .get(asset_id, {})
                        .get("mode")
                    )
                    mode = {"heating": "heat", "cooling": "cool"}.get(previous, "off")
            if room is not None:
                snapshot["rooms"][asset_id] = room
            if room is None or mode not in {"heat", "cool", "off"}:
                continue
            heat_meter = settings.get("delivered_heat_energy_entity")
            electric_meter = settings.get("electrical_energy_entity")
            snapshot["zones"][asset_id] = {
                "room_c": room,
                "mode": {"heat": "heating", "cool": "cooling", "off": "off"}[mode],
                "heat_meter": heat_meter,
                "heat_kwh": fresh(self.port.energy(heat_meter)) if heat_meter else None,
                "electrical_meter": electric_meter,
                "electrical_kwh": (
                    fresh(self.port.energy(electric_meter)) if electric_meter else None
                ),
            }

    def _collect_vehicle_evidence(self, metadata, snapshot, fresh):
        for session in metadata.get("sessions", []):
            mapping = self.engine.mappings.get(session.get("charger_device_id"))
            if (
                not mapping
                or mapping.kind != "ev"
                or self.connection(mapping) != session.get("connection_id")
            ):
                continue
            settings = mapping.settings
            vehicle = {
                "connection_id": session["connection_id"],
                "departure_at": session.get("departure_at"),
                "target_soc_percent": session.get("target_soc_percent"),
                "target_energy_kwh": session.get("target_energy_kwh"),
            }
            for key, setting in (
                ("charging_kwh", "energy_entity"),
                ("energy_kwh", "vehicle_energy_entity"),
            ):
                if settings.get(setting):
                    vehicle[key] = fresh(self.port.energy(settings[setting]))
            if settings.get("soc_entity"):
                soc = fresh(self.port.numeric(settings["soc_entity"]))
                if soc is not None and 0 <= soc <= 100:
                    vehicle["soc_percent"] = soc
            if (
                session.get("energy_basis") == "chargerDelivered"
                and vehicle.get("charging_kwh") is not None
            ):
                key = session["session_id"] + ":" + session["connection_id"]
                baselines = self.evidence.state.setdefault(
                    "vehicle_meter_baselines", {}
                )
                baseline = baselines.setdefault(key, vehicle["charging_kwh"])
                if vehicle["charging_kwh"] >= baseline:
                    vehicle["energy_kwh"] = vehicle["charging_kwh"] - baseline
            elif (
                vehicle.get("energy_kwh") is None
                and vehicle.get("soc_percent") is not None
                and session.get("capacity_kwh") is not None
            ):
                vehicle["energy_kwh"] = (
                    vehicle["soc_percent"] / 100 * session["capacity_kwh"]
                )
            snapshot["vehicles"][session["vehicle_id"]] = vehicle

    async def telemetry(self):
        devices = []
        for mapping in self.engine.mappings.values():
            sample = self.port.sample(mapping.entity_id)
            device = {
                "device_id": mapping.device_id,
                "available": sample.available
                and 0 <= self.port.now() - sample.updated_at <= 90,
                "manual_override": self.engine.state["manual"].get(mapping.device_id, 0)
                > self.port.now(),
            }
            if mapping.settings.get("power_entity"):
                actual_power = self.port.power(mapping.settings["power_entity"])
                if (
                    actual_power.available
                    and 0 <= self.port.now() - actual_power.updated_at <= 30
                ):
                    device["power_kw"] = actual_power.value
            if mapping.device_id in self.engine.state["manual_since"]:
                device["manual_since"] = self.engine.state["manual_since"][
                    mapping.device_id
                ]
            if mapping.kind == "climate":
                self._add_climate_telemetry(mapping, device)
            if mapping.kind == "air_register" and mapping.settings.get("address") == 20:
                await self._add_air_telemetry(mapping, device)
            if mapping.kind == "ev":
                self._add_vehicle_telemetry(mapping, device)
            devices.append(device)
        capabilities = await self._telemetry_capabilities()
        site = await self.port.site()
        if site.get("safe") and 0 <= self.port.now() - site["updated_at"] <= 30:
            payload = {
                "observed_at": self.port.now(),
                "devices": devices,
                "capabilities": capabilities,
                "site": {
                    "import_kw": site["import_kw"],
                    "export_kw": site["export_kw"],
                },
            }
            self._add_site_telemetry(payload["site"], site)
            self.current_forecast = await self.forecast_rows()
            if self.current_forecast:
                payload["forecast"] = (
                    linked.household_rows(self.hass, self.current_forecast)
                    if self.config["endpoint"].rstrip("/") == "https://hombee.app"
                    else self.current_forecast
                )
            await self.request("telemetry", payload)

    def _add_climate_telemetry(self, mapping, device):
        mode = self.port.sample(mapping.entity_id)
        if mode.available and 0 <= self.port.now() - mode.updated_at <= 90:
            device["hvac_mode"] = mode.value
            if (control := self.air_control(mapping)) is not None:
                if not control.enabled or control.status != "active":
                    device["available"] = False
                elif mode.value == "auto":
                    device["hvac_mode"] = (
                        "heat"
                        if control.runtime.raw_value("unit_cool_heat_mode")
                        else "cool"
                    )
        temperature = self.port.temperature(mapping.entity_id, "current_temperature")
        if (
            temperature.available
            and 0 <= self.port.now() - temperature.updated_at <= 90
        ):
            device["temperature_c"] = temperature.value

    async def _add_air_telemetry(self, mapping, device):
        settings = mapping.settings
        ready = await self.port.read(mapping, "air_ready")
        device["air_ready"] = ready.available and ready.value is True
        device["provider"] = "hombee_air"
        for key, sensor in (
            ("current_program", "program_entity"),
            ("unit_status", "unit_status_entity"),
        ):
            value = self.port.numeric(settings[sensor])
            if value.available and 0 <= self.port.now() - value.updated_at <= 90:
                device[key] = value.value
        room = self.port.temperature(settings["room_temperature_entity"])
        season = self.port.sample(settings["season_entity"])
        target = self.port.numeric(mapping.entity_id)
        if room.available and 0 <= self.port.now() - room.updated_at <= 90:
            device["temperature_c"] = room.value
        if target.available and 0 <= self.port.now() - target.updated_at <= 90:
            device["target_temperature_c"] = target.value
        if (
            season.available
            and 0 <= self.port.now() - season.updated_at <= 90
            and season.value in {"on", "off"}
        ):
            device["hvac_mode"] = "heat" if season.value == "on" else "cool"

    def _add_vehicle_telemetry(self, mapping, device):
        connection = self.connection(mapping)
        if connection:
            device["connection_id"] = connection
        for key, sensor in (
            ("power_kw", "power_entity"),
            ("energy_kwh", "vehicle_energy_entity"),
            ("charging_energy_kwh", "energy_entity"),
            ("soc_percent", "soc_entity"),
        ):
            entity_id = mapping.settings.get(sensor)
            if entity_id:
                sample = (
                    self.port.power(entity_id)
                    if key == "power_kw"
                    else self.port.numeric(entity_id)
                )
                if sample.available and 0 <= self.port.now() - sample.updated_at <= 90:
                    state = self.hass.states.get(entity_id)
                    unit = (
                        state.attributes.get("unit_of_measurement") if state else None
                    )
                    value = sample.value
                    if key in {"energy_kwh", "charging_energy_kwh"}:
                        if unit not in {"Wh", "kWh", "MWh"} or value < 0:
                            continue
                        value *= {"Wh": 0.001, "kWh": 1, "MWh": 1000}[unit]
                    if key == "soc_percent" and (unit != "%" or not 0 <= value <= 100):
                        continue
                    device[key] = value
        if mapping.settings.get("connected_entity"):
            connected = self.port.sample(mapping.settings["connected_entity"])
            if (
                connected.available
                and 0 <= self.port.now() - connected.updated_at <= 90
            ):
                device["connected"] = connected.value == "on"

    async def _telemetry_capabilities(self):
        capabilities = []
        kinds = {
            "ev": ["ev_current"],
            "climate": ["climate_temperature", "climate_mode", "climate_fan"],
            "air_register": ["modbus_register"],
            "air_coil": ["modbus_coil"],
        }
        for mapping in self.engine.mappings.values():
            available = list(kinds[mapping.kind])
            if mapping.kind == "climate":
                state = self.hass.states.get(mapping.entity_id)
                if not state or not state.attributes.get("fan_modes"):
                    available.remove("climate_fan")
                if not state or not state.attributes.get("hvac_modes"):
                    available.remove("climate_mode")
            if mapping.kind == "air_register" and mapping.settings.get("address") == 20:
                ready = await self.port.read(mapping, "air_ready")
                if not ready.available or ready.value is not True:
                    available = []
            if (control := self.air_control(mapping)) is not None:
                available = [
                    kind
                    for kind in available
                    if control.enabled
                    and control.status == "active"
                    and (
                        kind == "climate_temperature"
                        or (
                            kind == "modbus_register"
                            and mapping.settings.get("address") == 20
                        )
                    )
                ]
            capabilities.append(
                {"device_id": mapping.device_id, "kinds": available, "confirmed": True}
            )
        return capabilities

    def _add_site_telemetry(self, site_payload, site):
        meter = self.config["meter"]
        if meter.get("pv_entity"):
            pv = self.port.power(meter["pv_entity"])
            if pv.available and 0 <= self.port.now() - pv.updated_at <= 30:
                site_payload["pv_kw"] = pv.value
        if meter.get("base_load_entity"):
            base = self.port.power(meter["base_load_entity"])
            if base.available and 0 <= self.port.now() - base.updated_at <= 30:
                site_payload["base_load_kw"] = max(0, base.value)
        elif not self.engine.state.get("evidence_config", {}).get("has_storage") and (
            "pv_kw" in site_payload
            or self.engine.state.get("evidence_config", {}).get("has_pv") is False
        ):
            # Never count controllable load twice in optimizer base demand.
            controlled = 0
            complete = True
            plants = set()
            for mapping in self.engine.mappings.values():
                plant = mapping.settings.get("plant_id", mapping.device_id)
                if plant in plants:
                    continue
                plants.add(plant)
                power = self.port.power(mapping.settings.get("power_entity", ""))
                if (
                    not power.available
                    or not 0 <= self.port.now() - power.updated_at <= 30
                ):
                    complete = False
                    break
                controlled += max(0, power.value)
            if complete:
                site_payload["base_load_kw"] = max(
                    0,
                    site["import_kw"]
                    - site["export_kw"]
                    + site_payload.get("pv_kw", 0)
                    - controlled,
                )
        if "base_load_kw" in site_payload:
            site_payload["base_load_scope"] = "excludesAllMapped"
