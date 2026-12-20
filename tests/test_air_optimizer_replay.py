"""Small synthetic Recorder export to exercise chronological playback."""

import sqlite3
from contextlib import closing

from custom_components.hombee.intelligence.inputs import OVERRIDES
from custom_components.hombee.registers import REGISTERS_BY_KEY
from scripts.replay_air_optimizer import integration, replay


def test_replay_preserves_missing_guards_and_rejects_ambiguous_mappings():
    values = {
        "unit_status": "manual",
        "unit_cool_heat_mode": "on",
        "fans_running": "on",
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
                   WHERE signal='unit_status'""")
        assert replay(db, "site")["paired_5min_predictions"] == 1
        audit = integration(db, "site")
        assert audit["guard_results"] == {"service_override": 2}
        assert audit["missing_override_signals"] == len(OVERRIDES)
        assert audit["offline_direct_intervals"] == 0 and not audit["skipped_plans"]
        db.execute("""UPDATE entities SET mapping='slug+order'
                   WHERE signal='temp_to_regulation'""")
        # Duct regulation falls back to the independently mapped return probe.
        assert not integration(db, "site")["skipped_plans"]
        db.execute("""UPDATE entities SET mapping='slug+order'
                   WHERE signal='return_temperature'""")
        assert integration(db, "site")["skipped_plans"] == {"invalid_temperature": 2}
