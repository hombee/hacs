"""Feed simulated Air sensors back to the real HAI planner and actuator logic."""

import argparse
import csv
import sys
from dataclasses import dataclass, replace
from math import exp

from custom_components.hombee.const import FAST_SCAN_INTERVAL
from custom_components.hombee.intelligence import components
from custom_components.hombee.intelligence.controller import _validate_plan
from custom_components.hombee.intelligence.inputs import (
    ALARMS,
    DEFAULT_TARGETS,
    OVERRIDES,
    guard,
    make_sample,
)
from custom_components.hombee.intelligence.legacy_ratings import (
    LEGACY_RATINGS,
    rating_options,
)
from custom_components.hombee.intelligence.optimizer import decide, sample_fault
from custom_components.hombee.intelligence.plant import Air, Commands, operate
from custom_components.hombee.intelligence.pump import LAG_SECONDS
from custom_components.hombee.intelligence.ventilation import (
    PLAN_SECONDS,
    ventilation_changed,
)
from custom_components.hombee.registers import REGISTERS_BY_KEY

from .air_plant import Zone

STEP = int(FAST_SCAN_INTERVAL.total_seconds())
GROUPS = (
    "fans",
    "mix_damper",
    "heat_exchanger",
    "on_off_damper",
    "heating_cooling",
    "humidifier",
)
KEYS = (
    "supply_fan",
    "return_fan",
    "mix_damper",
    "heat_exchanger",
    "on_off_damper",
    "heating_cooling",
    "humidifier",
)


@dataclass(frozen=True)
class Case:
    outside: float
    rh: float | None
    room: float
    heating: bool = True
    humidity: float = 40
    profile: str = "comfort"
    ppm: int = 650
    co2_gap: tuple[int, int | None] | None = None
    gear: int = 2
    wet_factor: float = 1
    shower: bool = False
    reverse: bool = False
    exponent: float = 1
    initial_recovery: int = 100
    alarm_at: int | None = None


CASES = {
    "winter": Case(-10, 80, 21),
    "winter-start-bypass": Case(-10, 80, 21, initial_recovery=0),
    "winter-reversed": Case(-10, 80, 21, reverse=True),
    "winter-slow-mixer": Case(-10, 80, 21, exponent=2),
    "winter-fast-mixer": Case(-10, 80, 21, exponent=0.5),
    "away": Case(2, 70, 22, profile="economy", gear=1),
    "guests": Case(2, 70, 22, profile="comfort_plus", gear=1),
    "co2": Case(4, 70, 22, ppm=1500),
    "free-heat": Case(29, 35, 20),
    "free-cooling": Case(14, 65, 25, heating=False),
    "hot-humid": Case(34, 75, 25, heating=False, initial_recovery=0),
    "cool-humid": Case(19, 100, 24, heating=False),
    "unknown-rh": Case(16, None, 24, heating=False),
    "shower": Case(-10, 80, 21, shower=True),
    "restricted-wet": Case(-10, 80, 21, wet_factor=0.15),
    "no-wet": Case(-10, 80, 21, wet_factor=0),
    "dry": Case(-5, 70, 22, humidity=29),
    "flow-alarm": Case(-10, 80, 21, alarm_at=120),
    "no-co2-away": Case(2, 70, 22, profile="economy", gear=1, co2_gap=(0, None)),
    "no-co2-comfort": Case(2, 70, 22, co2_gap=(0, None)),
    "no-co2-guests": Case(2, 70, 22, profile="comfort_plus", gear=1, co2_gap=(0, None)),
    "co2-dropout": Case(4, 70, 22, ppm=1500, co2_gap=(120, 600)),
}


def sensors(case, zone, command, out, elapsed):
    """Native view with our own overrides masked, as seen by guard()."""
    raw = {
        **dict.fromkeys(ALARMS, 0),
        **dict.fromkeys(OVERRIDES, 101),
        "unit_status": 13,
        "unit_cool_heat_mode": int(case.heating),
        "fans_running": 1,
        "do_run_dout_val": 1,
        "winter_min_duct_temperature": 150,
        "winter_max_duct_temperature": 360,
        "summer_min_duct_temperature": 120,
        "summer_max_duct_temperature": 400,
        "winter_max_duct_humidity": 800,
        "summer_max_duct_humidity": 800,
        "msk_heat_img": case.heating,
        "msk_cool_img": not case.heating,
        "do_heat_cool_com_dout_val": 1,
        "do_heat_cool_heat_dout_val": case.heating,
        "do_heat_cool_cool_dout_val": not case.heating,
        "do_on_off_damp_do1_val": 1,
        "en_heat_exchg": 1,
        "do_heat_exchg_do1_val": 1,
        "en_mix_damp": 1,
        "en_humidification": 1,
        "en_hum_reg_msk": 1,
        "temperature_lead_sensor": 0,
        "humidity_lead_sensor": 0,
        "panel_DIN_ReturnAirFlwSw.Enabled": 1,
        "panel_DIN_ReturnAirFlwSw.Val": int(
            case.alarm_at is not None and elapsed >= case.alarm_at
        ),
    }
    for side in ("supply_fan", "return_fan"):
        raw.update(
            {
                f"en_{side}": 1,
                f"do_{side}_do1_val": 1,
                f"{side}_speed_regulation_active": 1,
                f"min_{side}_set_value": 30,
                f"max_{side}_set_value": 100,
            }
        )
    values = {
        "supply_temperature": out.supply.t,
        "supply_humidity": out.supply.rh,
        "return_temperature": zone.room.t,
        "return_humidity": zone.room.rh,
        "hum_to_regulation": zone.room.rh,
        "outdoor_temperature": case.outside,
        "ain_ext_hum_val": case.rh or 0,
        "ret_air_co2_lev_mdb": round(zone.ppm),
        "supply_air_flow_val_mdb": out.flow.supply,
        "return_air_flow_val_mdb": out.flow.wet,
        "supply_fan_request": command.supply,
        "return_fan_request": command.wet,
        "ao_heat_cool_aout_val": command.coil,
        "humidifier_request": command.steam,
        "mix_damper_request": command.mixer,
        "heat_exchg_req_final": command.recovery,
    }
    raw.update(
        {
            key: REGISTERS_BY_KEY[key].encode_numeric(value)
            for key, value in values.items()
        }
    )
    if case.co2_gap:
        start, end = case.co2_gap
        if elapsed >= start and (end is None or elapsed < end):
            raw.pop("ret_air_co2_lev_mdb")
    return raw


def dispatch(options, raw, sample, plan, water):
    _validate_plan(sample, plan)
    direct = components.targets(
        None, options, raw, sample, plan, water={0} if water else set()
    )
    if direct.keys() & components.HEATERS.keys():
        raise ValueError("Unexpected heater output")
    if not direct:
        return None, False
    # When HAI releases the humidifier, assume no native steam demand.
    native_steam = "humidifier_manual_override" not in direct
    direct.setdefault("humidifier_manual_override", 0)
    return Commands(*(direct[key + "_manual_override"] for key in KEYS)), native_steam


def simulate(name, case, minutes):
    rating = LEGACY_RATINGS[name]
    water = name.endswith("-water")
    kind = "air_to_water" if water else "air_to_air"
    options = {
        **rating_options(rating),
        "use_wet_flow": case.wet_factor != 1,
        "direct_outputs": GROUPS,
        "supply_fan_curve": "40,75,100",
        "return_fan_curve": "30,75,100",
    }
    targets = {**DEFAULT_TARGETS, "fan_gear": case.gear}
    zone = Zone(Air.from_rh(case.room, case.humidity), case.ppm)
    outside = Air.from_rh(case.outside, case.rh if case.rh is not None else 70)
    command = Commands(75, 75, 9, case.initial_recovery)
    model, plan = {}, {}
    output_pct = 0

    def step():
        wet = Air.from_rh(26, 90) if case.shower else zone.room
        return operate(
            rating,
            replace(command, coil=output_pct),
            outside,
            zone.room,
            wet,
            heating=case.heating,
            wet_factor=case.wet_factor,
            reverse=case.reverse,
            exponent=case.exponent,
        )

    out = step()
    next_plan = 0
    for elapsed in range(0, minutes * 60, STEP):
        raw = sensors(case, zone, command, out, elapsed)
        sample = make_sample(
            None,
            options,
            1797465600 + elapsed,
            raw,
            targets,
            previous=plan,
            coil_type=kind,
            profile=case.profile,
            meters={},
            hint={},
            forecast=[],
        )
        if reason := guard(raw) or sample_fault(sample):
            yield {"seconds": elapsed, "stop": reason}
            return
        if elapsed >= next_plan or ventilation_changed(sample, plan):
            next_plan = elapsed + PLAN_SECONDS
            plan, model = decide(sample, model)
        if plan.get("hold"):
            yield {"seconds": elapsed, "stop": plan["reason"]}
            return
        command, native_steam = dispatch(options, raw, sample, plan, water)
        if command is None:
            yield {"seconds": elapsed, "stop": "no_permit"}
            return
        output_pct += (command.coil - output_pct) * (1 - exp(-STEP / LAG_SECONDS[kind]))
        out = step()
        zone = zone.advance(out, outside, sample["people"], STEP)
        yield {
            "seconds": elapsed + STEP,
            "stop": "",
            "gear": plan["fan_gear"],
            "people": sample["people"],
            "measured_ppm": sample["co2"],
            "co2_available": plan["diagnostics"]["co2_available"],
            "ventilation_mode": plan["diagnostics"]["mode"],
            "outside_c": case.outside,
            "required": sample["required_fresh_air_m3h"],
            "target": plan["temperature"],
            "hr414": command.mixer,
            "hr415": command.recovery,
            "hr416": command.supply,
            "hr417": command.wet,
            "hr418": components.AUTO if native_steam else command.steam,
            "hr425": command.coil,
            "hr427": command.isolation,
            "supply": out.flow.supply,
            "wet": out.flow.wet,
            "recirc": out.flow.recirculated,
            "intake": out.flow.intake,
            "core": out.flow.core,
            "bypass": out.flow.bypass,
            "balance": out.flow.imbalance,
            "hx_kw": out.hx.kw,
            "fan_kw": out.fan_kw,
            "plan_fan_kw": plan["diagnostics"]["estimated_fan_kw"],
            "coil_kw": out.coil_kw,
            "steam_kw": out.steam_kw,
            "drain_kg_h": out.drain_kg_h,
            "mixed_c": out.hx.mixed.t,
            "exhaust_c": out.hx.exhaust.t,
            "supply_c": out.supply.t,
            "supply_rh": out.supply.rh,
            "zone_c": zone.room.t,
            "zone_rh": zone.room.rh,
            "ppm": zone.ppm,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=LEGACY_RATINGS, action="append")
    parser.add_argument("--case", choices=CASES, action="append")
    parser.add_argument("--minutes", default=30, type=int)
    args = parser.parse_args()
    if args.minutes < 1:
        parser.error("Expected positive duration")
    writer = None
    for model in args.model or LEGACY_RATINGS:
        for label in args.case or CASES:
            for row in simulate(model, CASES[label], args.minutes):
                if not writer:
                    writer = csv.DictWriter(
                        sys.stdout, fieldnames=["model", "case", *row]
                    )
                    writer.writeheader()
                writer.writerow({"model": model, "case": label, **row})


if __name__ == "__main__":
    main()
