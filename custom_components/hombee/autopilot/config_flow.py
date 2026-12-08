"""Discover and locally confirm capabilities through Home Assistant selectors."""

from __future__ import annotations

import json
from urllib.parse import urlsplit
from uuid import uuid4

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import selector
from homeassistant.helpers.storage import Store

from ..const import CONF_ENTRY_KIND, ENTRY_KIND_AUTOPILOT
from .adapter import climate_capabilities
from .engine import Mapping, RejectedError, number

LEGACY_DOMAIN = "hombee_autopilot"
CONF_LEGACY_ENTRY_ID = "legacy_entry_id"


def validate_origin(endpoint):
    endpoint = endpoint.rstrip("/")
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
    ):
        raise RejectedError("The server must be an HTTPS origin")
    return endpoint


def validate_tariff(meter):
    source = meter.get("tariff_source", "sensor")
    if source not in {"sensor", "fixed"}:
        raise RejectedError("Choose an actual tariff source")
    if source == "fixed":
        for key in ("fixed_import_price", "fixed_export_price"):
            number(meter.get(key))
        if (
            not isinstance(meter.get("currency"), str)
            or not 0 < len(meter["currency"]) <= 10
        ):
            raise RejectedError("A fixed contract requires its actual currency")


def validate_settings(data):
    endpoint = validate_origin(data["endpoint"])
    if not data.get("confirm_control"):
        raise RejectedError("Explicit local control confirmation is required")
    if (
        not data.get("installation_id")
        or not data.get("executor_id")
        or not data.get("token")
    ):
        raise RejectedError("Installation, executor and scoped credential are required")
    meter = json.loads(data["meter_json"])
    mappings = json.loads(data["mappings_json"])
    if (
        not isinstance(meter, dict)
        or not isinstance(mappings, list)
        or not mappings
        or len(mappings) > 64
    ):
        raise RejectedError("Provide a meter and confirmed device mappings")
    validate_tariff(meter)
    ids = set()
    for item in mappings:
        mapping = Mapping(**item)
        mapping.validate()
        if mapping.device_id in ids:
            raise RejectedError("Device IDs must be unique")
        ids.add(mapping.device_id)
    if (
        number(meter.get("import_limit_kw")) <= 0
        or number(meter.get("reserve_kw", 0.5)) < 0
    ):
        raise RejectedError("A local import limit and reserve are required")
    phases = meter.get("phase_current_entities", [])
    limits = meter.get("phase_limit_amps", [])
    if (
        len(phases) not in (1, 3)
        or len(phases) != len(limits)
        or any(number(limit) <= 0 for limit in limits)
    ):
        raise RejectedError("Map every phase current sensor and breaker limit")
    if any(
        max(item.get("settings", {}).get("phases", [0])) >= len(phases)
        for item in mappings
    ):
        raise RejectedError("A device uses an unmapped phase")
    _validate_independent_mappings(mappings)
    return dict(data, endpoint=endpoint, meter=meter, mappings=mappings)


def _validate_independent_mappings(mappings):
    plants = {}
    controls = set()
    heat_meters = set()
    for item in mappings:
        settings = item.get("settings", {})
        plant = settings.get("plant_id", item["device_id"])
        signature = (
            settings.get("power_entity"),
            tuple(settings.get("phases", [0])),
            settings.get("volts", 230),
        )
        if plant in plants and plants[plant] != signature:
            raise RejectedError(
                "Shared plant mappings must use the same meter and phases"
            )
        if item["entity_id"] in controls:
            raise RejectedError("A control entity can belong to only one mapping")
        heat = settings.get("delivered_heat_energy_entity")
        if heat and heat in heat_meters:
            raise RejectedError(
                "A measured zone heat meter cannot be attributed to multiple zones"
            )
        if heat:
            heat_meters.add(heat)
        plants[plant] = signature
        controls.add(item["entity_id"])


def entity(domains, multiple=False):
    return selector.EntitySelector(
        selector.EntitySelectorConfig(domain=domains, multiple=multiple)
    )


def select(options):
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options, mode=selector.SelectSelectorMode.DROPDOWN
        )
    )


def csv_numbers(value, integer=False):
    items = [
        int(item.strip()) if integer else float(item.strip())
        for item in value.split(",")
    ]
    if not items:
        raise RejectedError("An explicit phase mapping is required")
    return items


class CapabilitySteps:
    async def async_step_autopilot(self, user_input=None):
        defaults = (
            {**self.config_entry.data, **self.config_entry.options}
            if isinstance(self, config_entries.OptionsFlow)
            else {}
        )
        errors = {}
        if user_input is not None:
            try:
                user_input["endpoint"] = validate_origin(user_input["endpoint"])
                if any(
                    not user_input.get(key)
                    for key in ("installation_id", "executor_id", "token")
                ):
                    raise RejectedError("Credentials are required")
                if isinstance(self, config_entries.OptionsFlow):
                    if any(
                        user_input[key] != self.config_entry.data[key]
                        for key in ("installation_id", "executor_id")
                    ):
                        raise RejectedError("Executor identity is immutable")
                else:
                    await self.async_set_unique_id(
                        f'{ENTRY_KIND_AUTOPILOT}:{user_input["installation_id"]}'
                    )
                    self._abort_if_unique_id_configured()
                    legacy = next(
                        (
                            entry
                            for entry in self.hass.config_entries.async_entries(
                                LEGACY_DOMAIN
                            )
                            if entry.data.get("installation_id")
                            == user_input["installation_id"]
                        ),
                        None,
                    )
                    if legacy is not None:
                        return await self._async_prepare_legacy(legacy, user_input)
                self._config = dict(user_input)
                self._mappings = []
                self._meter_defaults = defaults.get("meter", {})
                return await self.async_step_autopilot_meter()
            except RejectedError, ValueError, TypeError, KeyError:
                errors["base"] = "invalid_mapping"
        defaults = user_input or defaults
        schema = vol.Schema(
            {
                vol.Required(
                    "endpoint",
                    default=defaults.get("endpoint", "https://api.hombee.app"),
                ): str,
                vol.Required(
                    "installation_id", default=defaults.get("installation_id", "")
                ): str,
                vol.Required(
                    "executor_id", default=defaults.get("executor_id", str(uuid4()))
                ): str,
                vol.Required(
                    "token", default=defaults.get("token", "")
                ): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
            }
        )
        return self.async_show_form(
            step_id="autopilot", data_schema=schema, errors=errors
        )

    async def _async_prepare_legacy(self, legacy, credentials):
        if (
            legacy.disabled_by is None
            or legacy.state is not config_entries.ConfigEntryState.NOT_LOADED
        ):
            return self.async_abort(reason="autopilot_disable_legacy")
        store = Store(self.hass, 1, f"{LEGACY_DOMAIN}.{legacy.entry_id}")
        journal = await store.async_load()
        if not journal or journal.get("owned") != {}:
            return self.async_abort(reason="autopilot_legacy_handback")
        previous = {**legacy.data, **legacy.options}
        if (
            previous["executor_id"] != credentials["executor_id"]
            or validate_origin(previous["endpoint"]) != credentials["endpoint"]
        ):
            return self.async_abort(reason="autopilot_legacy_identity")
        self._legacy_entry = legacy
        self._config = {
            **credentials,
            "meter_json": json.dumps(previous["meter"]),
            "mappings_json": json.dumps(previous["mappings"]),
        }
        return await self.async_step_autopilot_migrate()

    async def async_step_autopilot_migrate(self, user_input=None):
        legacy = self._legacy_entry
        if (
            self.hass.config_entries.async_get_entry(legacy.entry_id) is not legacy
            or legacy.disabled_by is None
            or legacy.state is not config_entries.ConfigEntryState.NOT_LOADED
        ):
            return self.async_abort(reason="autopilot_disable_legacy")
        if user_input is not None and user_input.get("confirm_control"):
            try:
                data = validate_settings({**self._config, "confirm_control": True})
            except RejectedError, ValueError, TypeError, KeyError:
                return self.async_abort(reason="autopilot_legacy_mapping")
            return self.async_create_entry(
                title="Hombee household Autopilot",
                data={
                    **data,
                    CONF_ENTRY_KIND: ENTRY_KIND_AUTOPILOT,
                    CONF_LEGACY_ENTRY_ID: legacy.entry_id,
                },
            )
        return self.async_show_form(
            step_id="autopilot_migrate",
            data_schema=vol.Schema(
                {vol.Required("confirm_control", default=False): bool}
            ),
            errors={"base": "invalid_mapping"} if user_input is not None else {},
            description_placeholders={
                "devices": ", ".join(
                    f'{mapping["device_id"]} ({mapping["entity_id"]})'
                    for mapping in json.loads(self._config["mappings_json"])
                ),
            },
        )

    async def async_step_autopilot_meter(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                meter = dict(user_input)
                meter["phase_limit_amps"] = csv_numbers(meter.pop("phase_limits"))
                meter["price_slot_minutes"] = int(meter.get("price_slot_minutes", 15))
                validate_tariff(meter)
                phases = meter["phase_current_entities"]
                if len(phases) not in (1, 3) or len(phases) != len(
                    meter["phase_limit_amps"]
                ):
                    raise RejectedError("Map one or three phase sensors in phase order")
                if number(meter["import_limit_kw"]) <= 0 or any(
                    number(v) <= 0 for v in meter["phase_limit_amps"]
                ):
                    raise RejectedError("Limits must be positive")
                self._meter = meter
                return await self.async_step_autopilot_device()
            except RejectedError, ValueError, TypeError, KeyError:
                errors["base"] = "invalid_mapping"
        defaults = user_input or self._meter_defaults
        schema = {
            vol.Required(
                "import_entity",
                **(
                    {"default": defaults["import_entity"]}
                    if defaults.get("import_entity")
                    else {}
                ),
            ): entity(["sensor"]),
            vol.Optional(
                "import_energy_entity",
                **(
                    {"default": defaults["import_energy_entity"]}
                    if defaults.get("import_energy_entity")
                    else {}
                ),
            ): entity(["sensor"]),
            vol.Optional(
                "export_energy_entity",
                **(
                    {"default": defaults["export_energy_entity"]}
                    if defaults.get("export_energy_entity")
                    else {}
                ),
            ): entity(["sensor"]),
            vol.Required("currency", default=defaults.get("currency", "PLN")): str,
            vol.Optional(
                "has_storage", default=defaults.get("has_storage", False)
            ): bool,
            vol.Optional(
                "outdoor_temperature_entity",
                **(
                    {"default": defaults["outdoor_temperature_entity"]}
                    if defaults.get("outdoor_temperature_entity")
                    else {}
                ),
            ): entity(["sensor", "weather"]),
            vol.Required(
                "tariff_source", default=defaults.get("tariff_source", "sensor")
            ): select(["sensor", "fixed"]),
            vol.Optional(
                "fixed_import_price",
                **(
                    {"default": defaults["fixed_import_price"]}
                    if "fixed_import_price" in defaults
                    else {}
                ),
            ): vol.Coerce(float),
            vol.Optional(
                "buy_price_entity",
                **(
                    {"default": defaults["buy_price_entity"]}
                    if defaults.get("buy_price_entity")
                    else {}
                ),
            ): entity(["sensor"]),
            vol.Optional(
                "sell_price_entity",
                **(
                    {"default": defaults["sell_price_entity"]}
                    if defaults.get("sell_price_entity")
                    else {}
                ),
            ): entity(["sensor"]),
            vol.Optional(
                "fixed_export_price",
                **(
                    {"default": defaults["fixed_export_price"]}
                    if "fixed_export_price" in defaults
                    else {}
                ),
            ): vol.Coerce(float),
            vol.Required(
                "price_unit", default=defaults.get("price_unit", "currency_per_kwh")
            ): select(["currency_per_kwh", "currency_per_mwh", "cents_per_kwh"]),
            vol.Required(
                "price_slot_minutes",
                default=str(defaults.get("price_slot_minutes", 15)),
            ): select(["15", "30", "60"]),
            vol.Optional(
                "pv_forecast_entity",
                **(
                    {"default": defaults["pv_forecast_entity"]}
                    if defaults.get("pv_forecast_entity")
                    else {}
                ),
            ): entity(["sensor"]),
            vol.Optional(
                "export_entity",
                **(
                    {"default": defaults["export_entity"]}
                    if defaults.get("export_entity")
                    else {}
                ),
            ): entity(["sensor"]),
            vol.Required(
                "import_limit_kw", default=defaults.get("import_limit_kw", 10)
            ): vol.Coerce(float),
            vol.Required(
                "reserve_kw", default=defaults.get("reserve_kw", 0.5)
            ): vol.Coerce(float),
            vol.Required(
                "phase_current_entities",
                default=defaults.get("phase_current_entities", []),
            ): entity(["sensor"], multiple=True),
            vol.Required(
                "phase_limits",
                default=defaults.get(
                    "phase_limits",
                    ",".join(str(v) for v in defaults.get("phase_limit_amps", [25])),
                ),
            ): str,
            vol.Optional(
                "pv_entity",
                **(
                    {"default": defaults["pv_entity"]}
                    if defaults.get("pv_entity")
                    else {}
                ),
            ): entity(["sensor"]),
            vol.Optional(
                "base_load_entity",
                **(
                    {"default": defaults["base_load_entity"]}
                    if defaults.get("base_load_entity")
                    else {}
                ),
            ): entity(["sensor"]),
            vol.Optional("no_pv", default=defaults.get("no_pv", False)): bool,
            vol.Optional(
                "forecast_entity",
                **(
                    {"default": defaults["forecast_entity"]}
                    if defaults.get("forecast_entity")
                    else {}
                ),
            ): entity(["sensor"]),
            vol.Optional(
                "forecast_attribute",
                default=defaults.get("forecast_attribute", "forecast"),
            ): str,
        }
        return self.async_show_form(
            step_id="autopilot_meter", data_schema=vol.Schema(schema), errors=errors
        )

    async def async_step_autopilot_device(self, user_input=None):
        errors = {}
        if user_input is not None:
            state = self.hass.states.get(user_input["entity_id"])
            domain = user_input["entity_id"].split(".")[0]
            domains = {
                "climate": {"climate"},
                "ev": {"switch"},
                "air_register": {"sensor", "number"},
                "air_coil": {"binary_sensor", "switch"},
            }
            if state and domain in domains[user_input["kind"]]:
                self._device = user_input
                return await self.async_step_autopilot_mapping()
            errors["base"] = "invalid_mapping"
        return self.async_show_form(
            step_id="autopilot_device",
            data_schema=vol.Schema(
                {
                    vol.Required("kind", default="climate"): select(
                        ["climate", "ev", "air_register", "air_coil"]
                    ),
                    vol.Required("entity_id"): entity(
                        ["climate", "switch", "sensor", "number", "binary_sensor"]
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_autopilot_mapping(self, user_input=None):
        state = self.hass.states.get(self._device["entity_id"])
        kind = self._device["kind"]
        attrs = (
            climate_capabilities(self.hass, state)
            if kind == "climate"
            else state.attributes
        )
        errors = {}
        if user_input is not None:
            try:
                settings = dict(user_input)
                device_id = settings.pop("device_id")
                settings["phases"] = csv_numbers(
                    settings.pop("phases_csv"), integer=True
                )
                if kind == "climate":
                    settings.update(
                        temperature_step=attrs.get("target_temp_step", 0.5),
                        temperature_origin=attrs.get("min_temp", 5),
                        hvac_modes=attrs.get("hvac_modes", []),
                        fan_modes=attrs.get("fan_modes", []),
                    )
                    if (
                        not attrs.get("min_temp", 5)
                        <= settings["min_temperature"]
                        <= settings["max_temperature"]
                        <= attrs.get("max_temp", 35)
                    ):
                        raise RejectedError(
                            "Comfort limits must fit native device bounds"
                        )
                if kind.startswith("air_"):
                    settings["address"] = int(settings["address"])
                mapping = Mapping(device_id, kind, state.entity_id, True, settings)
                mapping.validate()
                if any(
                    item["device_id"] == device_id
                    or item["entity_id"] == state.entity_id
                    for item in self._mappings
                ):
                    raise RejectedError("Duplicate device mapping")
                self._mappings.append(
                    {
                        "device_id": device_id,
                        "kind": kind,
                        "entity_id": state.entity_id,
                        "confirmed": True,
                        "settings": settings,
                    }
                )
                return await self.async_step_autopilot_confirm()
            except RejectedError, ValueError, TypeError, KeyError:
                errors["base"] = "invalid_mapping"
        schema = {
            vol.Required("device_id", default=self._device["entity_id"]): str,
            vol.Required("power_entity"): entity(["sensor"]),
            vol.Required("phases_csv", default="0"): str,
            vol.Optional("plant_id", default=self._device["entity_id"]): str,
            vol.Optional("protection_entities", default=[]): entity(
                ["binary_sensor"], multiple=True
            ),
        }
        if kind == "ev":
            schema.update(
                {
                    vol.Required("adapter", default="generic"): select(
                        ["generic", "tesla_fleet", "victron_evcs"]
                    ),
                    vol.Required("current_entity"): entity(["number"]),
                    vol.Required("min_amps", default=6): vol.Coerce(float),
                    vol.Required("max_amps", default=16): vol.Coerce(float),
                    vol.Optional("mode_entity"): entity(["select"]),
                    vol.Optional("manual_option", default="Manual"): str,
                    vol.Optional("soc_entity"): entity(["sensor"]),
                    vol.Optional("energy_entity"): entity(["sensor"]),
                    vol.Optional("vehicle_energy_entity"): entity(["sensor"]),
                    vol.Required("connected_entity"): entity(["binary_sensor"]),
                }
            )
        else:
            schema[vol.Required("max_power_kw", default=2)] = vol.Coerce(float)
        if kind == "climate":
            schema.update(
                {
                    vol.Optional("room_temperature_entity"): entity(["sensor"]),
                    vol.Optional("delivered_heat_energy_entity"): entity(["sensor"]),
                    vol.Optional("electrical_energy_entity"): entity(["sensor"]),
                }
            )
            schema[
                vol.Required(
                    "min_temperature", default=max(16, attrs.get("min_temp", 16))
                )
            ] = vol.Coerce(float)
            schema[
                vol.Required(
                    "max_temperature", default=min(28, attrs.get("max_temp", 28))
                )
            ] = vol.Coerce(float)
        if kind == "air_register":
            schema.update(
                {
                    vol.Required("room_temperature_entity"): entity(["sensor"]),
                    vol.Optional("delivered_heat_energy_entity"): entity(["sensor"]),
                    vol.Optional("electrical_energy_entity"): entity(["sensor"]),
                    vol.Required("program_entity"): entity(["sensor"]),
                    vol.Required("unit_status_entity"): entity(["sensor"]),
                    vol.Required("season_entity"): entity(["binary_sensor"]),
                    vol.Required("fans_running_entity"): entity(["binary_sensor"]),
                    vol.Required("air_quality_entity"): entity(["binary_sensor"]),
                    vol.Required("min_temperature", default=16): vol.Coerce(float),
                    vol.Required("max_temperature", default=28): vol.Coerce(float),
                }
            )
        if kind.startswith("air_"):
            addresses = ["20", "21", "22", "45"] if kind == "air_register" else ["1007"]
            schema.update(
                {
                    vol.Required("hub"): str,
                    vol.Required("slave", default=1): vol.Coerce(int),
                    vol.Required("address", default=addresses[0]): select(addresses),
                }
            )
        return self.async_show_form(
            step_id="autopilot_mapping",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={
                "capabilities": json.dumps(dict(attrs), default=str)
            },
        )

    async def async_step_autopilot_confirm(self, user_input=None):
        errors = {}
        if user_input is not None:
            if user_input.get("add_another"):
                return await self.async_step_autopilot_device()
            try:
                data = validate_settings(
                    {
                        **self._config,
                        "meter_json": json.dumps(self._meter),
                        "mappings_json": json.dumps(self._mappings),
                        "confirm_control": user_input.get("confirm_control"),
                    }
                )
                if isinstance(self, config_entries.OptionsFlow):
                    return self.async_create_entry(title="", data=data)
                return self.async_create_entry(
                    title="Hombee household Autopilot",
                    data={**data, CONF_ENTRY_KIND: ENTRY_KIND_AUTOPILOT},
                )
            except RejectedError, ValueError, TypeError, KeyError:
                errors["base"] = "invalid_mapping"
        return self.async_show_form(
            step_id="autopilot_confirm",
            data_schema=vol.Schema(
                {
                    vol.Optional("add_another", default=False): bool,
                    vol.Required("confirm_control", default=False): bool,
                }
            ),
            errors=errors,
            description_placeholders={
                "devices": ", ".join(m["device_id"] for m in self._mappings)
            },
        )


class HombeeAutopilotOptions(CapabilitySteps, config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        return await self.async_step_autopilot(user_input)
