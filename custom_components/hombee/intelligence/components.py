"""Translate the local plan into commissioned actuator demands in percent."""

from __future__ import annotations

from ..registers import REGISTERS_BY_KEY
from .inputs import external_value
from .pump import command_step, live_demand
from .ventilation import (
    MAX_OPENING,
    fan_commands,
    live_mix,
    steam_fraction,
    supply_flow,
)

AUTO = 101
# Heater permissions are per entry, independent of the reversible coil.
HEATERS = {f"heater_{n}_manual_override": n for n in range(1, 5)}
# Keep the two directions of each reversible unit and the two fans together.
GROUPS = {
    "fans": ("supply_fan", "return_fan"),
    "heating_cooling": ("heating_cooling",),
    "heat_exchanger": ("heat_exchanger",),
    "humidifier": ("humidifier",),
    "mix_damper": ("mix_damper",),
    "on_off_damper": ("on_off_damper",),
    **{f"cooler_{i}": (f"cooler_{i}",) for i in range(1, 5)},
    **{
        f"heat_pump_{i}": (f"heat_pump_{i}_heating", f"heat_pump_{i}_cooling")
        for i in range(1, 4)
    },
}
# These outputs have no universal relationship to temperature or fan speed.
MAPPED = ("air_diffuser", *(f"aux_reg_{i}" for i in range(1, 7)))
DIRECT = frozenset(
    f"{name}_manual_override" for names in (*GROUPS.values(), MAPPED) for name in names
).union(HEATERS)
PERMITS = (
    "do_run_dout_val",
    "msk_heat_img",
    "msk_cool_img",
    "msk_dehum_img",
    "a_freeze_return_water_min_temperature",
    "ain_afreeze_ret_wat_sens_val",
    "supply_temperature",
    "supply_air_flow_val_mdb",
    *(f"cooler{i}_req_final" for i in range(1, 5)),
    "supply_humidity",
    "do_on_off_damp_do1_val",
    "do_heat_exchg_do1_val",
    "en_heat_exchg",
    "en_humidification",
    "en_hum_reg_msk",
    "en_mix_damp",
    "air_quality_fan_regulation_active",
    *(
        f"do_{plant}_{mode}_dout_val"
        for plant in ("heat_cool", "pc1", "pc2", "pc3")
        for mode in ("com", "heat", "cool")
    ),
    *(f"en_pc{i}" for i in range(1, 4)),
    *(f"en_cooler{i}" for i in range(1, 5)),
    "winter_min_duct_temperature",
    "winter_max_duct_temperature",
    "summer_min_duct_temperature",
    "summer_max_duct_temperature",
    "winter_max_duct_humidity",
    "summer_max_duct_humidity",
    *(f"en_heater{i}" for i in HEATERS.values()),
    *(f"heater{i}_req_final" for i in range(1, 5)),
    *(
        k
        for fan in ("supply_fan", "return_fan")
        for k in (
            f"min_{fan}_set_value",
            f"max_{fan}_set_value",
            f"en_{fan}",
            f"do_{fan}_do1_val",
            f"{fan}_speed_regulation_active",
            f"{fan}_pressure_regulation_active",
            f"{fan}_airflow_regulation_active",
        )
    ),
)


def configured(options):
    return bool(options.get("direct_outputs")) or any(
        options.get(name + "_entity") for name in MAPPED
    )


def permitted(raw, heaters):
    """Require a running unit, valid duct limits and permitted heater demand."""
    season = "winter" if raw["unit_cool_heat_mode"] else "summer"
    return (
        raw.get("do_run_dout_val")
        and 0
        < raw.get(f"{season}_min_duct_temperature", 0)
        < raw["supply_temperature"]
        < raw.get(f"{season}_max_duct_temperature", 0)
        and not any(
            raw.get(f"heater{i}_req_final")
            and (i not in heaters or not raw.get(f"en_heater{i}"))
            for i in HEATERS.values()
        )
        and not (raw.get("msk_heat_img") and raw.get("msk_cool_img"))
    )


def permit_changed(key, before, fresh, heaters):
    if key in HEATERS:
        n = HEATERS[key]
        if (
            n not in heaters
            or not fresh[f"en_heater{n}"]
            or not fresh["unit_cool_heat_mode"]
            or not fresh["msk_heat_img"]
            or fresh["msk_dehum_img"]
            or not 0 < fresh[f"heater{n}_req_final"] <= 1000
        ):
            return True
    if not permitted(fresh, heaters):
        return True
    if key == "humidifier_manual_override":
        season = "winter" if fresh["unit_cool_heat_mode"] else "summer"
        if not 0 < fresh["supply_humidity"] < fresh[f"{season}_max_duct_humidity"]:
            return True
    return any(
        before[k] != fresh[k]
        for k in PERMITS
        if k
        not in (
            "supply_temperature",
            "supply_humidity",
            "supply_air_flow_val_mdb",
            "ain_afreeze_ret_wat_sens_val",
        )
    )


def _modulate(raw, feedback, target, step=5):
    """Limit each change to the commissioned step from the observed output."""
    current = REGISTERS_BY_KEY[feedback].decode_numeric(raw[feedback])
    if not 0 <= current <= 100:
        return None
    return round(max(0, current - step, min(100, current + step, target)))


def _thermal(raw, error, heaters, water, coil_demand=None):
    heat = bool(raw["unit_cool_heat_mode"])
    mode, opposite = ("heat", "cool") if heat else ("cool", "heat")
    if raw.get(f"msk_{opposite}_img") or raw.get("msk_dehum_img"):
        return {}
    # Direction and run contacts are physical permissives, never comfort targets.
    demand = min(100, max(0, (error if heat else -error) * 50))
    result = {}
    for i, plant in enumerate(("heat_cool", "pc1", "pc2", "pc3")):
        if (
            (not i or raw.get(f"en_{plant}"))
            and raw.get(f"do_{plant}_com_dout_val")
            and raw.get(f"do_{plant}_{mode}_dout_val")
            and not raw.get(f"do_{plant}_{opposite}_dout_val")
        ):
            name = f"heat_pump_{i}_{mode}ing" if i else "heating_cooling"
            feedback = f"{plant}_{mode}_req_final" if i else "ao_heat_cool_aout_val"
            result[name] = _modulate(
                raw,
                feedback,
                coil_demand if not i and coil_demand is not None else demand,
                command_step(not i and 0 in water),
            )
    if heat and raw.get("msk_heat_img"):
        for i in heaters:
            feedback = f"heater{i}_req_final"
            if raw.get(f"en_heater{i}") and raw.get(feedback, 0) > 0:
                result[f"heater_{i}"] = _modulate(
                    raw, feedback, demand, 1 if i in water else 5
                )
    elif not heat:
        for i in range(1, 5):
            feedback = f"cooler{i}_req_final"
            if raw.get(f"en_cooler{i}") and raw.get(feedback, 0) > 0:
                result[f"cooler_{i}"] = _modulate(raw, feedback, demand)
    return result


def _air(raw, sample, plan, error, outdoor):
    result = {}
    if raw.get("do_on_off_damp_do1_val"):
        result["on_off_damper"] = 100
    if raw.get("en_mix_damp") and outdoor:
        result["mix_damper"] = outdoor.opening
    elif raw.get("en_mix_damp") and sample.get("co2") is not None:
        # Commission only for increasing outdoor-air opening. Release on
        # clearance, so a temporary boost never ratchets the minimum upwards.
        excess = sample["co2"] - sample["co2_target"]
        opening = raw.get("mix_damper_request", 0)
        if excess > 50 and 0 <= opening <= 100:
            result["mix_damper"] = min(
                MAX_OPENING, opening + min(5, round(excess / 25))
            )
    if raw.get("en_heat_exchg") and raw.get("do_heat_exchg_do1_val"):
        delta = sample["temperature"] - sample["outdoor_temperature"]
        if outdoor:
            result["heat_exchanger"] = _modulate(
                raw, "heat_exchg_req_final", outdoor.recovery
            )
        elif abs(delta) >= 1:
            result["heat_exchanger"] = _modulate(
                raw, "heat_exchg_req_final", 100 if error * delta > 0 else 0
            )
    season = "winter" if sample["heating_season"] else "summer"
    steam = steam_fraction(
        sample["humidity"], plan["temperature"], plan["humidity"], outdoor
    )
    if (
        raw.get("en_humidification")
        and raw.get("en_hum_reg_msk")
        and not raw.get("msk_dehum_img")
        and 0 < raw["supply_humidity"] < raw[f"{season}_max_duct_humidity"]
    ):
        result["humidifier"] = _modulate(raw, "humidifier_request", steam * 100)
    return result


def targets(
    hass,
    options,
    raw,
    sample,
    plan,
    *,
    heaters=frozenset(),
    resistive=frozenset(),
    water=frozenset(),
):
    """Omission means release an owned output to its native regulator."""
    if not permitted(raw, heaters | resistive):
        return {}
    selected = {
        name
        for group in options.get("direct_outputs", ())
        for name in GROUPS.get(group, ())
    }
    selected.update(f"heater_{i}" for i in heaters)
    error = plan["temperature"] - sample["temperature"]
    fans = fan_commands(raw, plan["fan_gear"], options)
    outdoor = live_mix(sample, plan) if "mix_damper" in selected else None
    coil_error = error
    if outdoor and error * outdoor.delta_t > 0:
        coil_error = error - max(-abs(error), min(abs(error), outdoor.delta_t))
    values = {
        **fans,
        **_thermal(
            raw,
            coil_error,
            heaters,
            water,
            (
                live_demand(
                    sample, plan, supply_flow(sample, plan["fan_gear"]), outdoor
                )
                if "heating_cooling" in selected
                else None
            ),
        ),
        **_air(raw, sample, plan, error, outdoor),
    }
    result = {k: v for k, v in values.items() if k in selected and v is not None}
    for name in MAPPED:
        value = external_value(hass, options, sample["now"], name, "%")
        if value is not None and 0 <= value <= 100:
            result[name] = round(value)
    return {f"{name}_manual_override": value for name, value in result.items()}
