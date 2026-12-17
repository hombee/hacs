"""HA administrator commands for Air configuration, separate from publisher pairing."""

import hashlib
import json

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.exceptions import HomeAssistantError

from . import defrost
from .inputs import TARGET_LIMITS
from .options import (
    BMS_TIMERS,
    CURVES,
    OPTION_KEYS,
    SENSORS,
    bms_enabled,
    curve_errors,
    option_schema,
    sensor_domain,
)
from .ventilation import PEOPLE, fan_curve

_PERMISSIONS = {f"heater_{n}_allowed": n for n in range(1, 5)}


def register(hass):
    for command in (_get, _update):
        websocket_api.async_register_command(hass, command)


def _snapshot(unit):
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
    return {
        **settings,
        "revision": hashlib.sha256(
            json.dumps(settings, sort_keys=True).encode()
        ).hexdigest(),
        "name": entry.title,
        "autopilot": bool(unit.advice()),
        "reason": unit.reason,
        "controlStatus": unit.control_status,
        "bms": unit.bms.snapshot(),
        "ownedOutputs": sorted(unit.owned),
    }


@websocket_api.websocket_command({vol.Required("type"): "hombee/air/options/get"})
@websocket_api.require_admin
@websocket_api.async_response
async def _get(hass, connection, msg):
    units = hass.data.get("hombee_air_intelligence", {})
    connection.send_result(
        msg["id"],
        {
            "api_version": 1,
            "units": [_snapshot(unit) for unit in units.values() if not unit.closed],
        },
    )


def _validate_patch(options):
    for key, value in options.items():
        if key in SENSORS and (
            not isinstance(value, str) or not value.startswith(sensor_domain(key) + ".")
        ):
            raise vol.Invalid(f"Invalid entity domain for {key}")
        if key in CURVES and not fan_curve(value):
            raise vol.Invalid(f"Invalid fan curve for {key}")
        if key in ("min_gear", "co2_target", *BMS_TIMERS) and type(value) is not int:
            raise vol.Invalid(f"Expected an integer for {key}")
        if key not in (
            *SENSORS,
            *CURVES,
            "air_model",
            "bms_coil_mode",
            "direct_outputs",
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
    if "direct_outputs" in patch and (
        not isinstance(patch["direct_outputs"], list)
        or not all(isinstance(item, str) for item in patch["direct_outputs"])
    ):
        raise vol.Invalid("Direct outputs must be a list of group names")
    _validate_patch(patch)
    merged = {k: v for k, v in current.items() if k in OPTION_KEYS and k not in keys}
    merged.update(patch)
    parsed = option_schema({})(merged)
    outputs = parsed.get("direct_outputs", [])
    if len(set(outputs)) != len(outputs) or curve_errors(parsed):
        raise vol.Invalid("Select unique outputs and supply both curves for fans")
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
    elif key in _PERMISSIONS and type(value) is bool:
        await unit.async_set_heater_permission(_PERMISSIONS[key], value, check=check)
    elif key in defrost.TYPE_OPTIONS and isinstance(value, str):
        await unit.async_set_heater_type(key, value, check=check)
    elif key in TARGET_LIMITS or (key == "profile" and value in (*PEOPLE, "auto")):
        await unit.async_set_target(
            key, None if value == "auto" else value, check=check, allow_inactive=True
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
        if bms_enabled(options) and (
            "heating_cooling" not in options.get("direct_outputs", ())
            or unit.heater_types.get(defrost.COIL) not in defrost.PUMPS
        ):
            raise vol.Invalid(
                "Select a reversible heat pump and direct coil control first"
            )
        keys = set(msg.get("options", {})) | set(msg.get("resetOptions", []))
        if not hass.config_entries.async_update_entry(entry, options=options):
            return unit
        if all(key.startswith("bms_") for key in keys):
            # A reload would hand HR425 to the PLC between two policies.
            if unit.enabled:
                await unit._process(True)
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
    connection.send_result(msg["id"], {"api_version": 1, "units": [_snapshot(updated)]})
