"""Small synthetic Recorder export to exercise chronological playback."""

import sqlite3
from contextlib import closing

from custom_components.hombee.intelligence.inputs import OVERRIDES
from custom_components.hombee.registers import REGISTERS_BY_KEY
from scripts.replay_air_optimizer import integration, replay


def test_replay_preserves_missing_guards_and_rejects_ambiguous_mappings():
    values = {
        "program_mode": "manual",
        "current_program": "manual",
        "unit_status": "manual",
        "unit_cool_heat_mode": "on",
        "fans_running": "on",
        "manual_temperature_setpoint": 21,
        "manual_humidity_setpoint": 45,
        "manual_supply_fan_gear": 2,
        "current_temperature_setpoint": 21,
        "current_humidity_setpoint": 45,
        "current_fan_gear": 2,
        "temp_to_regulation": 21,
        "hum_to_regulation": 45,
        "temperature_lead_sensor": "return",
        "humidity_lead_sensor": "return",
        "return_temperature": 21,
        "return_humidity": 45,
        "outdoor_temperature": 5,
        "supply_temperature": 25,
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
        CREATE TABLE entities(id INTEGER, signal TEXT, site TEXT, mapping TEXT,
                              modbus_type TEXT, modbus_address INTEGER);
        CREATE TABLE history(id INTEGER, updated_ms INTEGER,state TEXT,value REAL);
        CREATE TABLE statistics(id INTEGER,end_ms INTEGER,mean REAL,period TEXT);
        """)
        for index, (key, value) in enumerate(values.items()):
            register = REGISTERS_BY_KEY[key]
            db.execute(
                "INSERT INTO entities VALUES (?,?,'site','slug',?,?)",
                (index, key, register.kind, register.address),
            )
            number = value if isinstance(value, int) else None
            db.execute(
                "INSERT INTO history VALUES (?,0,?,?)", (index, str(value), number)
            )
            for timestamp in (300_000, 600_000):
                db.execute(
                    "INSERT INTO statistics VALUES (?,?,?,'5minute')",
                    (index, timestamp, number),
                )
        # Future samples must not affect the current interval.
        db.execute("""INSERT INTO history SELECT id,601000,'off',NULL FROM entities
                   WHERE signal='current_program'""")
        assert replay(db, "site")["paired_5min_predictions"] == 1
        audit = integration(db, "site")
        assert audit["guard_results"] == {"service_override": 2}
        assert audit["missing_override_signals"] == len(OVERRIDES)
        assert audit["offline_only_encodings"] == 2
        db.execute("""UPDATE entities SET mapping='slug+order'
                   WHERE signal='manual_supply_fan_gear'""")
        assert integration(db, "site")["offline_only_encodings"] == 0
