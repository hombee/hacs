"""Config flow for the Hombee integration."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.core import callback
from homeassistant.helpers import selector

from .assist import ASSIST_ENTRY_KIND, ASSIST_NAME
from .autopilot.config_flow import CapabilitySteps, HombeeAutopilotOptions
from .const import (
    CONF_ENTRY_KIND,
    CONF_INSTALLATION_ID,
    CONF_PANEL_DIAGNOSTICS,
    DEFAULT_PORT,
    DOMAIN,
    ENTRY_KIND_AIR,
    ENTRY_KIND_AUTOPILOT,
    ENTRY_KIND_BASE,
    ENTRY_KIND_ENERGY_GROUP,
    ENTRY_KIND_MANAGED_LIGHTING,
    MANAGED_LIGHTING_UNIQUE_ID,
    installation_slug,
)
from .intelligence.components import GROUPS, MAPPED
from .intelligence.plant import RATINGS
from .intelligence.ventilation import BASE_FLOW, fan_curve
from .lighting_options import HombeeLightingOptionsFlow
from .modbus_client import (
    HombeeAirModbusClient,
    HombeeAirModbusError,
    build_read_plan,
)
from .registers import REGISTERS_BY_KEY

_PROBE_KEY = "unit_status"

_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_NAME, default="Hombee Air"): str,
        vol.Required(CONF_INSTALLATION_ID): str,
        vol.Optional(CONF_PORT, default=DEFAULT_PORT): vol.Coerce(int),
    }
)


class HombeeConfigFlow(CapabilitySteps, ConfigFlow, domain=DOMAIN):
    """Configures an entry for a Hombee feature."""

    VERSION = 1

    @classmethod
    @callback
    def async_supports_options_flow(cls, config_entry: ConfigEntry) -> bool:
        return config_entry.data.get(CONF_ENTRY_KIND) not in (
            ENTRY_KIND_BASE,
            ENTRY_KIND_ENERGY_GROUP,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        if config_entry.data.get(CONF_ENTRY_KIND) == ENTRY_KIND_AUTOPILOT:
            return HombeeAutopilotOptions()
        if config_entry.data.get(CONF_ENTRY_KIND) == ASSIST_ENTRY_KIND:
            return HombeeAssistOptionsFlow()
        if config_entry.data.get(CONF_ENTRY_KIND, ENTRY_KIND_AIR) == ENTRY_KIND_AIR:
            return HombeeAirOptionsFlow()
        return HombeeLightingOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Lets the user select the Hombee feature to configure."""
        return self.async_show_menu(
            step_id="user",
            menu_options=[
                ENTRY_KIND_BASE,
                ENTRY_KIND_AIR,
                ENTRY_KIND_MANAGED_LIGHTING,
                ASSIST_ENTRY_KIND,
                ENTRY_KIND_AUTOPILOT,
            ],
        )

    async def async_step_base(self, user_input=None) -> ConfigFlowResult:
        """Load the shared APIs without configuring optional features."""
        await self.async_set_unique_id("hombee_base")
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title="Hombee", data={CONF_ENTRY_KIND: ENTRY_KIND_BASE}
        )

    async def async_step_assist(self, user_input=None) -> ConfigFlowResult:
        """Make cloud association available without owning Hombee hardware."""
        await self.async_set_unique_id(ASSIST_ENTRY_KIND)
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(
                title=ASSIST_NAME, data={CONF_ENTRY_KIND: ASSIST_ENTRY_KIND}
            )
        return self.async_show_form(
            step_id=ASSIST_ENTRY_KIND, data_schema=vol.Schema({})
        )

    async def async_step_import(self, user_input) -> ConfigFlowResult:
        """Accept configuration delivered by the authenticated administrator API."""
        if user_input.get(CONF_ENTRY_KIND) == ENTRY_KIND_ENERGY_GROUP:
            label = user_input["labelId"]
            await self.async_set_unique_id(f"{ENTRY_KIND_ENERGY_GROUP}:{label}")
            self._abort_if_unique_id_configured()
            return self.async_create_entry(
                title=user_input["name"],
                data={CONF_ENTRY_KIND: ENTRY_KIND_ENERGY_GROUP, "labelId": label},
            )
        await self.async_set_unique_id(ASSIST_ENTRY_KIND)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=ASSIST_NAME, data={**user_input, CONF_ENTRY_KIND: ASSIST_ENTRY_KIND}
        )

    async def async_step_air(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collects connection details and probes the air unit."""
        errors: dict[str, str] = {}
        if user_input is not None:
            slug = installation_slug(user_input[CONF_INSTALLATION_ID])
            await self.async_set_unique_id(slug)
            self._abort_if_unique_id_configured()
            if await _probe(user_input[CONF_HOST], user_input[CONF_PORT]):
                return self.async_create_entry(
                    title=user_input[CONF_NAME],
                    data={**user_input, CONF_ENTRY_KIND: ENTRY_KIND_AIR},
                )
            errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="air", data_schema=_USER_SCHEMA, errors=errors
        )

    async def async_step_managed_lighting(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Creates the singleton managed-lighting entry."""
        await self.async_set_unique_id(MANAGED_LIGHTING_UNIQUE_ID)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title="Hombee managed lighting",
            data={CONF_ENTRY_KIND: ENTRY_KIND_MANAGED_LIGHTING},
        )


class HombeeAirOptionsFlow(OptionsFlowWithReload):
    """Enable optional local Smart Controls diagnostics per controller."""

    async def async_step_init(self, user_input=None) -> ConfigFlowResult:
        return await self.async_step_air(user_input)

    async def async_step_air(self, user_input=None) -> ConfigFlowResult:
        sensors = (
            "power_entity",
            "energy_entity",
            "pump_power_entity",
            "pump_energy_entity",
            "temperature_entity",
            "humidity_entity",
            "co2_entity",
            "outdoor_humidity_entity",
            "fresh_air_entity",
            "defrost_entity",
            "supply_flow_entity",
            "price_entity",
            "occupied_entity",
            "window_entity",
            *(name + "_entity" for name in MAPPED),
        )
        backup = {
            "defrost_supply_target": (10, 35),
            "defrost_max_kw": (0, 100),
            **{f"heater_{n}_kw": (0, 100) for n in range(1, 5)},
        }
        options = self.config_entry.options
        curves = ("supply_fan_curve", "return_fan_curve")
        flows = (
            "nominal_air_flow_m3h",
            "minimum_fresh_air_m3h",
            "air_model",
            "use_wet_flow",
        )
        errors = {}
        if user_input is not None and "fans" in user_input.get("direct_outputs", ()):
            errors = {
                key: "invalid_fan_curve"
                for key in curves
                if not fan_curve(user_input.get(key))
            }
        if user_input is not None and not errors:
            data = {
                k: v
                for k, v in options.items()
                if k not in sensors
                and k not in backup
                and k not in ("min_gear", "direct_outputs", *curves, *flows)
            }
            return self.async_create_entry(title="", data={**data, **user_input})
        fields = {
            vol.Required(
                CONF_PANEL_DIAGNOSTICS,
                default=options.get(CONF_PANEL_DIAGNOSTICS, False),
            ): bool,
            vol.Optional(
                "comfort_band", default=options.get("comfort_band", 0.5)
            ): vol.All(vol.Coerce(float), vol.Range(min=0.1, max=2)),
            vol.Optional("co2_target", default=options.get("co2_target", 900)): vol.All(
                vol.Coerce(int), vol.Range(min=400, max=2000)
            ),
            vol.Optional("air_model"): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(RATINGS), mode=selector.SelectSelectorMode.DROPDOWN
                )
            ),
            vol.Optional("use_wet_flow"): bool,
            vol.Optional("nominal_air_flow_m3h"): vol.All(
                vol.Coerce(float), vol.Range(min=1, max=100000)
            ),
            vol.Optional("minimum_fresh_air_m3h"): vol.All(
                vol.Coerce(float), vol.Range(min=1, max=100000)
            ),
            vol.Optional("direct_outputs"): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(GROUPS),
                    multiple=True,
                    translation_key="air_outputs",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            **{vol.Optional(key): str for key in curves},
            vol.Optional("min_gear"): vol.All(vol.Coerce(int), vol.Range(min=1, max=3)),
        }
        for key, (low, high) in backup.items():
            fields[vol.Optional(key)] = vol.All(
                vol.Coerce(float), vol.Range(min=low, max=high)
            )
        for key in sensors:
            domain = (
                "binary_sensor"
                if key in ("window_entity", "occupied_entity", "defrost_entity")
                else "sensor"
            )
            fields[vol.Optional(key)] = selector.EntitySelector(
                selector.EntitySelectorConfig(domain=domain)
            )
        return self.async_show_form(
            step_id="air",
            errors=errors,
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(fields),
                (
                    user_input
                    if errors
                    else {"minimum_fresh_air_m3h": BASE_FLOW, **options}
                ),
            ),
        )


class HombeeAssistOptionsFlow(OptionsFlow):
    """Cloud association is owned by Hombee Pro configuration."""

    async def async_step_init(self, user_input=None) -> ConfigFlowResult:
        return self.async_abort(reason="manage_in_hombee")


async def _probe(host: str, port: int) -> bool:
    """Verifies the unit responds by reading its status register."""
    client = HombeeAirModbusClient(host, port)
    try:
        await client.async_connect()
        await client.async_read(build_read_plan([REGISTERS_BY_KEY[_PROBE_KEY]]))
    except HombeeAirModbusError:
        return False
    finally:
        await client.async_close()
    return True
