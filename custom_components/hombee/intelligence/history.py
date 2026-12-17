"""Private on-disk FIFO for Air history. All I/O runs in HA's executor."""

from __future__ import annotations

import json
import sqlite3
import threading
import zlib
from contextlib import closing, contextmanager
from pathlib import Path


class History:
    """Compress individual snapshots so a long outage never rewrites the backlog."""

    def __init__(self, hass, entry):
        directory = Path(hass.config.path(".storage", "hombee.air-history"))
        self.path = directory / f"{entry.entry_id}.sqlite3"
        self._lock = threading.Lock()

    @contextmanager
    def _transaction(self):
        # A cancelled HA task may still have work running in an executor.
        with self._lock:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS queue (seq INTEGER PRIMARY KEY,"
                    " owner TEXT NOT NULL, payload BLOB NOT NULL)"
                )
                yield db

    def append(self, owner, record):
        payload = json.dumps(record, separators=(",", ":"), allow_nan=False).encode()
        with self._transaction() as db:
            db.execute(
                "INSERT INTO queue (owner, payload) VALUES (?, ?)",
                (owner, zlib.compress(payload)),
            )

    def count(self):
        if not self.path.exists():
            return 0
        with self._transaction() as db:
            return db.execute("SELECT COUNT(*) FROM queue").fetchone()[0]

    def batch(self, owner, initial):
        """Read a prefix fitting the 512 KiB request, leaving room for headers."""
        records = []
        size = 0
        with self._transaction() as db:
            rows = db.execute(
                "SELECT seq, payload FROM queue WHERE owner IN (?, ?) "
                "ORDER BY seq LIMIT 64",
                (owner, initial),
            )
            for seq, payload in rows:
                raw = zlib.decompress(payload)
                size += len(raw) + 1
                if size > 511 * 1024:
                    if not records:
                        raise ValueError("Air history record exceeds batch limit")
                    break
                records.append((seq, json.loads(raw)))
        return records

    def acknowledge(self, ids):
        with self._transaction() as db:
            db.executemany("DELETE FROM queue WHERE seq = ?", ((seq,) for seq in ids))

    def remove(self):
        with self._lock:
            self.path.unlink(missing_ok=True)
            self.path.with_suffix(".sqlite3-journal").unlink(missing_ok=True)
