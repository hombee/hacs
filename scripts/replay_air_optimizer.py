"""Read-only, chronological validation against a local Hombee Air SQLite export.

Run with the project's Python environment and a path to the export. Each site's
model starts cold. No future measurements are used, and proposed actions are
never fed back as observed states. The output cannot establish energy savings.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from itertools import groupby
from pathlib import Path
from statistics import fmean

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.hombee.catalog_translations import OPTION_STATE_KEYS
from custom_components.hombee.intelligence.controller import _proposal
from custom_components.hombee.intelligence.inputs import (
    CURRENT,
    OVERRIDES,
    active_keys,
    guard,
    make_sample,
)
from custom_components.hombee.intelligence.optimizer import decide
from custom_components.hombee.registers import REGISTERS_BY_KEY


def _raw_value(register, state, value):
    if register.is_binary:
        return {"on": 1, "off": 0}.get(state)
    if register.options:
        return next(
            (
                code
                for code, label in register.options
                if OPTION_STATE_KEYS[label] == state
            ),
            None,
        )
    return None if value is None else register.encode_numeric(value)


def _register_history(connection, site):
    """Reconstruct only unambiguous records matching the installed catalog."""
    for ts, key, kind, address, state, value in connection.execute(
        """SELECT updated_ms,signal,modbus_type,modbus_address,state,value
        FROM history JOIN entities USING(id)
        WHERE site = ? AND mapping = 'slug' ORDER BY updated_ms,history.rowid""",
        (site,),
    ):
        register = REGISTERS_BY_KEY.get(key)
        if register and register.kind == kind and register.address == address:
            yield ts, key, _raw_value(register, state, value)


def integration(connection: sqlite3.Connection, site: str) -> dict:
    """Audit the guards separately from offline proposal encoding.

    Missing/ambiguous inputs remain absent. A successful encoding does not
    override a guard or show that a production command would be permitted.
    """
    records = _register_history(connection, site)
    pending = next(records, None)
    values = {}
    guards = Counter()
    skipped = Counter()
    encoded = 0
    model = {}
    overrides = set()
    for row in samples(connection, site):
        now = row["now"]
        while pending is not None and pending[0] <= now * 1000:
            timestamp, key, value = pending
            values[key] = (timestamp, value)
            if key in OVERRIDES and value is not None:
                overrides.add(key)
            pending = next(records, None)
        raw = {
            k: v
            for k, (ts, v) in values.items()
            if now * 1000 - ts <= 86_400_000 and v is not None
        }
        guards[guard(raw) or "clear"] += 1
        keys = active_keys(raw)
        if not keys or any(key not in raw for key in (*keys, *CURRENT)):
            skipped["no_active_setpoints"] += 1
            continue
        if any(raw[k] != raw[c] for k, c in zip(keys, CURRENT, strict=True)):
            skipped["native_regulation"] += 1
            continue
        data = make_sample(
            None,
            {},
            now,
            raw,
            {},
            meters={"power_kw": row["power_kw"]},
            hint={},
            forecast=[],
        )
        decision, model = decide(data, model)
        if decision.get("hold"):
            skipped[decision["reason"]] += 1
            continue
        if set(_proposal(keys, data, decision)) != set(keys):
            raise ValueError("Incomplete offline encoding")
        encoded += 1
    return {
        "guard_results": dict(guards),
        "missing_override_signals": len(set(OVERRIDES) - overrides),
        "offline_only_encodings": encoded,
        "skipped_encodings": dict(skipped),
    }


def samples(connection: sqlite3.Connection, site: str):
    """Align the active program and last known controls to each bucket end."""
    controls = iter(
        connection.execute(
            """SELECT updated_ms, signal, state, value
        FROM history JOIN entities USING(id)
        WHERE site = ? AND signal IN (
          'current_temperature_setpoint','current_humidity_setpoint',
          'current_fan_gear','ret_air_co2_lev_mdb','current_program'
        ) ORDER BY updated_ms, history.rowid""",
            (site,),
        )
    )
    metrics = connection.execute(
        """SELECT end_ms, signal, mean FROM statistics JOIN entities USING(id)
        WHERE site = ? AND period = '5minute' AND signal IN (
          'return_temperature','return_humidity','outdoor_temperature',
          'supply_temperature','supply_humidity','power'
        ) ORDER BY end_ms""",
        (site,),
    )
    pending = next(controls, None)
    values = {}
    for end, rows in groupby(metrics, key=lambda row: row[0]):
        while pending is not None and pending[0] <= end:
            timestamp, key, state, value = pending
            values[key] = (timestamp, state if key == "current_program" else value)
            pending = next(controls, None)
        current = {k: v for k, (ts, v) in values.items() if end - ts <= 86_400_000}
        if current.get("current_program") not in {
            "manual",
            "comfort",
            "comfort_plus",
            "economy",
        }:
            continue
        data = {key: value for _, key, value in rows}
        power = data.get("power")
        yield {
            **data,
            **current,
            "now": end / 1000,
            "temperature": data.get("return_temperature"),
            "humidity": data.get("return_humidity"),
            "target_temperature": current.get("current_temperature_setpoint"),
            "target_humidity": current.get("current_humidity_setpoint"),
            "fan_gear": current.get("current_fan_gear"),
            "co2": current.get("ret_air_co2_lev_mdb"),
            "power_kw": None if power is None else power / 1000,
            "min_gear": current.get("current_fan_gear"),
            "max_gear": 3,
            "comfort_band": 0.5,
        }


def replay(connection: sqlite3.Connection, site: str) -> dict:
    model = {}
    holds = Counter()
    errors = []
    thermal = []
    baseline = []
    buckets = proposals = metered = 0
    for sample in samples(connection, site):
        buckets += 1
        decision, updated = decide(sample, model)
        if (
            updated.get("innovation") is not None
            and sample["now"] - model["now"] == 300
        ):
            errors.append(abs(updated["innovation"]))
            thermal.append(abs(updated["thermal_error"]))
            baseline.append(abs(sample["temperature"] - model["observed"]))
        model = updated
        if decision.get("hold"):
            holds[decision["reason"]] += 1
            continue
        if (
            abs(decision["temperature"] - sample["target_temperature"]) > 0.50001
            or decision["fan_gear"] < sample["min_gear"]
            or not 20 <= decision["humidity"] <= 80
        ):
            raise ValueError("Proposal outside replay constraints")
        metered += sample["power_kw"] is not None
        proposals += (
            decision["temperature"] != sample["target_temperature"]
            or decision["humidity"] != sample["target_humidity"]
            or decision["fan_gear"] != sample["fan_gear"]
        )
    return {
        "active_intervals": buckets,
        "holds": dict(holds),
        "metered_nonheld_intervals": metered,
        "proposed_changes": proposals,
        "paired_5min_predictions": len(errors),
        "model_mae_c": round(fmean(errors), 5) if errors else None,
        "thermal_mae_c": round(fmean(thermal), 5) if thermal else None,
        "persistence_mae_c": round(fmean(baseline), 5) if baseline else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument(
        "--integration",
        action="store_true",
        help="Audit historical register conversion and guards.",
    )
    args = parser.parse_args()
    path = args.database.resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.execute("PRAGMA query_only=ON")
        sites = connection.execute("SELECT site FROM units ORDER BY site")
        run = integration if args.integration else replay
        report = [run(connection, site) for (site,) in sites]
    sys.stdout.write(json.dumps(report, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
