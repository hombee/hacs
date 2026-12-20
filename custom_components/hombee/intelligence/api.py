"""HA administrator commands for Air configuration, separate from publisher pairing."""

import hashlib
import json

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.exceptions import HomeAssistantError

from ..const import CONF_PANEL_DIAGNOSTICS, HAI_FAN_MODES, HAI_HVAC_MODES
from . import defrost
from .inputs import TARGET_LIMITS
from .options import (
    BMS_TIMERS,
    OPTION_KEYS,
    SENSORS,
    airflow_errors,
    option_schema,
    sensor_domain,
)
from .ratings import FIELDS
from .ventilation import PEOPLE

_PERMISSIONS = {f"heater_{n}_allowed": n for n in range(1, 5)}


def register(hass):
    for command in (_get, _update):
        websocket_api.async_register_command(hass, command)


def _snapshot(unit, *, include_ratings=False, include_channel=False):
    control = {
        "enabled": unit.enabled,
        "profile": unit.profile or "auto",
        **unit.targets,
        **{
            key: unit.heater_types.get(key, "unconfigured")
            for key in defrost.TYPE_OPTIONS
        },
        **{key: n in unit.heaters for key, n in _PERMISSIONS.items()},
    }
    entry = unit.entry
    settings = {
        "entryId": entry.entry_id,
        "unit": unit.runtime.slug,
        "control": control,
        "options": {k: v for k, v in entry.options.items() if k in OPTION_KEYS},
    }
    # The v1 MCP client rejects unknown keys. Hash all options even for older readers.
    visible = settings["options"]
    if not include_ratings:
        visible = {k: v for k, v in visible.items() if k not in FIELDS}
    return {
        **settings,
        "control": (
            {**control, "pump_channel": unit.bms.channel}
            if include_channel
            else control
        ),
        "options": visible,
        "revision": hashlib.sha256(
            json.dumps(
                {**settings, "pump_channel": unit.bms.channel}, sort_keys=True
            ).encode()
        ).hexdigest(),
        "name": entry.title,
        "autopilot": bool(unit.advice()),
        "reason": unit.reason,
        "controlStatus": unit.control_status,
        "bms": unit.bms.snapshot(),
        "ownedOutputs": sorted(unit.owned),
    }


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/air/options/get",
        vol.Optional("includeRatings"): bool,
        vol.Optional("includePumpChannel"): bool,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _get(hass, connection, msg):
    units = hass.data.get("hombee_air_intelligence", {})
    connection.send_result(
        msg["id"],
        {
            "api_version": 1,
            "units": [
                _snapshot(
                    unit,
                    include_ratings=msg.get("includeRatings", False),
                    include_channel=msg.get("includePumpChannel", False),
                )
                for unit in units.values()
                if not unit.closed
            ],
        },
    )


def _validate_patch(options):
    for key, value in options.items():
        if key in SENSORS and (
            not isinstance(value, str) or not value.startswith(sensor_domain(key) + ".")
        ):
            raise vol.Invalid(f"Invalid entity domain for {key}")
        if key in ("min_gear", "co2_target", *BMS_TIMERS) and type(value) is not int:
            raise vol.Invalid(f"Expected an integer for {key}")
        if key not in (
            *SENSORS,
            "bms_coil_mode",
            "panel_diagnostics",
            "use_wet_flow",
        ) and type(value) not in (int, float):
            raise vol.Invalid(f"Expected a number for {key}")


def _patch(current, patch, reset):
    keys = set(reset)
    if not (patch or reset) or not (keys | patch.keys()) <= OPTION_KEYS:
        raise vol.Invalid("Empty patch or unknown Air option")
    if len(keys) != len(reset) or keys.intersection(patch):
        raise vol.Invalid("Conflicting Air options")
    _validate_patch(patch)
    merged = {k: v for k, v in current.items() if k in OPTION_KEYS and k not in keys}
    merged.update(patch)
    parsed = option_schema({})(merged)
    if airflow_errors(parsed):
        raise vol.Invalid("Maximum airflow cannot exceed nominal airflow")
    # Keep explicit options distinct from defaults, and preserve unrelated entry data.
    return {
        **{k: v for k, v in current.items() if k not in keys},
        **{k: parsed[k] for k in patch},
    }


async def _control(unit, data, check, user_id):
    if len(data) != 1:
        raise vol.Invalid("Change one Air control at a time")
    key, value = next(iter(data.items()))
    if key == "enabled" and type(value) is bool:
        await unit.async_set_enabled(value, user_id=user_id, check=check)
    elif key == "pump_channel" and isinstance(value, str):
        await unit.async_set_pump_channel(value, check=check)
    elif key in _PERMISSIONS and type(value) is bool:
        await unit.async_set_heater_permission(_PERMISSIONS[key], value, check=check)
    elif key in defrost.TYPE_OPTIONS and isinstance(value, str):
        await unit.async_set_heater_type(key, value, check=check)
    elif (
        key in TARGET_LIMITS
        or (key == "fan_mode" and value in HAI_FAN_MODES)
        or (key == "hvac_mode" and value in HAI_HVAC_MODES)
        or (key == "profile" and value in (*PEOPLE, "auto"))
    ):
        await unit.async_set_target(
            key,
            None if key == "profile" and value == "auto" else value,
            check=check,
            allow_inactive=True,
        )
    else:
        raise vol.Invalid("Unknown Air control or invalid value")


async def _apply(hass, unit, msg, user_id):
    def check():
        if unit.closed or _snapshot(unit)["revision"] != msg["expectedRevision"]:
            raise HomeAssistantError("Air configuration changed. Read the unit again.")

    if "control" in msg:
        if "options" in msg or "resetOptions" in msg:
            raise vol.Invalid("Change options and controls separately")
        await _control(unit, msg["control"], check, user_id)
        return unit
    async with unit.edit(check):
        entry = unit.entry
        options = _patch(
            entry.options, msg.get("options", {}), msg.get("resetOptions", [])
        )
        keys = set(msg.get("options", {})) | set(msg.get("resetOptions", []))
        if not hass.config_entries.async_update_entry(entry, options=options):
            return unit
        if CONF_PANEL_DIAGNOSTICS not in keys:
            # Update live without handing HR425 back to the PLC.
            if unit.enabled:
                unit.next_cycle = 0
                await unit._process(True)
                unit.notify()
            else:
                unit.notify()
            return unit
    if await hass.config_entries.async_reload(entry.entry_id):
        return hass.data["hombee_air_intelligence"][entry.entry_id]
    raise HomeAssistantError(
        "Options saved but Air reload failed. Check HA before retrying."
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): "hombee/air/options/update",
        vol.Optional("includeRatings"): bool,
        vol.Optional("includePumpChannel"): bool,
        vol.Required("entryId"): str,
        vol.Required("expectedRevision"): str,
        vol.Optional("options"): dict,
        vol.Optional("resetOptions"): [str],
        vol.Optional("control"): dict,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def _update(hass, connection, msg):
    unit = hass.data.get("hombee_air_intelligence", {}).get(msg["entryId"])
    if unit is None or unit.closed:
        connection.send_error(
            msg["id"], "hombee_air_not_loaded", "Air unit is not loaded"
        )
        return
    try:
        updated = await _apply(hass, unit, msg, connection.user.id)
    except (HomeAssistantError, vol.Invalid) as err:
        connection.send_error(msg["id"], "hombee_air_configuration", str(err))
        return
    connection.send_result(
        msg["id"],
        {
            "api_version": 1,
            "units": [
                _snapshot(
                    updated,
                    include_ratings=msg.get("includeRatings", False),
                    include_channel=msg.get("includePumpChannel", False),
                )
            ],
        },
    )
