"""SQLite storage: plugs, readings, energy totals, prices, activity and cached device state."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

SAMPLE_COLS = (
    "on_state", "power_w", "voltage_v", "current_a", "energy_wh",
    "today_wh", "month_wh", "rssi",
)  # fmt: skip

ALL = "*"  # prices.device value for "every plug"
BEGINNING = "0000-01-01"  # price start date meaning "all history"

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    device TEXT NOT NULL, ts REAL NOT NULL,
    on_state INTEGER, power_w REAL, voltage_v REAL, current_a REAL,
    energy_wh REAL, today_wh REAL, month_wh REAL, rssi INTEGER
);
CREATE INDEX IF NOT EXISTS samples_dev_ts ON samples(device, ts);
CREATE TABLE IF NOT EXISTS events (
    device TEXT NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL, detail TEXT
);
CREATE INDEX IF NOT EXISTS events_dev_ts ON events(device, ts);
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY, mac TEXT NOT NULL DEFAULT '', host TEXT NOT NULL, port INTEGER NOT NULL DEFAULT 80,
    account TEXT NOT NULL, name_override TEXT, added_ts REAL NOT NULL, removed_ts REAL,
    confirm_off INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS energy_hourly (
    device TEXT NOT NULL, ts INTEGER NOT NULL, wh REAL NOT NULL, PRIMARY KEY (device, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS energy_daily (
    device TEXT NOT NULL, day TEXT NOT NULL, wh REAL NOT NULL, runtime_min INTEGER, PRIMARY KEY (device, day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS energy_monthly (
    device TEXT NOT NULL, month TEXT NOT NULL, wh REAL NOT NULL, PRIMARY KEY (device, month)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS prices (
    device TEXT NOT NULL, source TEXT NOT NULL, start TEXT NOT NULL, rate REAL, PRIMARY KEY (device, source, start)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS device_cache (
    device TEXT NOT NULL, key TEXT NOT NULL, ts REAL NOT NULL, value TEXT NOT NULL, PRIMARY KEY (device, key)
) WITHOUT ROWID;
"""

# The plug reports 0 both for "nothing used" and "no longer stored", so a saved
# total is only ever raised, never lowered.
_UPSERT_DAY = """
INSERT INTO energy_daily VALUES (?,?,?,?) ON CONFLICT (device, day) DO UPDATE SET
    wh = MAX(wh, excluded.wh),
    runtime_min = MAX(COALESCE(runtime_min, excluded.runtime_min), COALESCE(excluded.runtime_min, runtime_min))
"""


def _marks(items: list) -> str:
    return ",".join("?" * len(items))


class Store:
    def __init__(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        if os.name == "posix" and str(path) != ":memory:":
            os.chmod(path, 0o600)  # holds the session-signing secret and Matter pairing codes
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        if "confirm_off" not in {r["name"] for r in self._db.execute("PRAGMA table_info(devices)")}:  # older database
            self._db.execute("ALTER TABLE devices ADD COLUMN confirm_off INTEGER NOT NULL DEFAULT 0")
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _query(self, sql: str, args: Any = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _write(self, sql: str, args: Any = ()) -> None:
        with self._lock, self._db:
            self._db.execute(sql, args)

    # -------------------------------------------------------------- meta
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        rows = self._query("SELECT value FROM meta WHERE key=?", (key,))
        return rows[0]["value"] if rows else default

    def set_meta(self, key: str, value: str) -> None:
        self._write("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))

    # -------------------------------------------------------------- plugs
    def devices(self, include_removed: bool = False) -> list[dict]:
        where = "" if include_removed else "WHERE removed_ts IS NULL"
        return [dict(r) for r in self._query(f"SELECT * FROM devices {where} ORDER BY added_ts, id")]

    def device(self, device_id: str) -> dict | None:
        rows = self._query("SELECT * FROM devices WHERE id=?", (device_id,))
        return dict(rows[0]) if rows else None

    def device_by_mac(self, mac: str) -> dict | None:
        rows = self._query("SELECT * FROM devices WHERE mac=? AND mac<>'' ORDER BY removed_ts IS NOT NULL", (mac,))
        return dict(rows[0]) if rows else None

    def save_device(self, d: dict) -> None:
        self._write(
            "INSERT OR REPLACE INTO devices (id, mac, host, port, account, name_override, added_ts, removed_ts, confirm_off) "
            "VALUES (:id, :mac, :host, :port, :account, :name_override, :added_ts, :removed_ts, :confirm_off)", {"confirm_off": 0, **d})  # fmt: skip

    # -------------------------------------------------------------- cached device state
    def cache_put(self, device: str, key: str, value: Any, ts: float | None = None) -> None:
        self._write("INSERT OR REPLACE INTO device_cache VALUES (?,?,?,?)",
                    (device, key, ts or time.time(), json.dumps(value)))  # fmt: skip

    def cache_get(self, device: str, key: str) -> tuple[float, Any] | None:
        rows = self._query("SELECT ts, value FROM device_cache WHERE device=? AND key=?", (device, key))
        return (rows[0]["ts"], json.loads(rows[0]["value"])) if rows else None

    # -------------------------------------------------------------- readings
    def add_sample(self, device: str, s: dict[str, Any]) -> None:
        row = (
            device, s["ts"], None if s.get("on") is None else int(s["on"]),
            s.get("power_w"), s.get("voltage_v"), s.get("current_a"), s.get("energy_wh"),
            s.get("today_wh"), s.get("month_wh"), s.get("rssi"),
        )  # fmt: skip
        with self._lock, self._db:
            self._db.execute(f"INSERT INTO samples VALUES ({','.join('?' * len(row))})", row)
            if s.get("day") and s.get("today_wh") is not None:
                self._db.execute(_UPSERT_DAY, (device, s["day"], s["today_wh"], s.get("today_runtime_min")))

    def history(self, device: str, since: float, until: float, bucket: float) -> list[dict]:
        """Bucketed averages (and peak power) between since and until."""
        return [dict(r) for r in self._query(
            """
            SELECT CAST(ts / :b AS INTEGER) * :b AS t,
                   AVG(power_w) AS power_w, MAX(power_w) AS power_max_w,
                   AVG(voltage_v) AS voltage_v, AVG(current_a) AS current_a,
                   MAX(on_state) AS on_state, COUNT(*) AS n
            FROM samples WHERE device=:d AND ts BETWEEN :s AND :u
            GROUP BY t ORDER BY t
            """,
            {"b": max(1.0, bucket), "d": device, "s": since, "u": until},
        )]  # fmt: skip

    def raw(self, device: str, since: float, until: float) -> list[tuple]:
        return [tuple(r) for r in self._query(
            f"SELECT ts, {','.join(SAMPLE_COLS)} FROM samples WHERE device=? AND ts BETWEEN ? AND ? ORDER BY ts",
            (device, since, until),
        )]  # fmt: skip

    def energy_between(self, device: str, since: float, until: float) -> float:
        """Integrate power over time (Wh) from stored samples; gaps > 5 min are skipped."""
        rows = self._query(
            """
            SELECT SUM((p0 + p1) / 2 * (t1 - t0)) / 3600 AS wh FROM (
                SELECT ts AS t1, power_w AS p1, LAG(ts) OVER w AS t0, LAG(power_w) OVER w AS p0
                FROM samples WHERE device=? AND ts BETWEEN ? AND ? WINDOW w AS (ORDER BY ts)
            ) WHERE t1 - t0 > 0 AND t1 - t0 <= 300
            """,
            (device, since, until),
        )
        return rows[0]["wh"] or 0.0

    def prune(self, keep_days: float) -> int:
        """Drop old raw readings. Energy totals, prices and activity are kept for good."""
        with self._lock, self._db:
            return self._db.execute("DELETE FROM samples WHERE ts < ?", (time.time() - keep_days * 86400,)).rowcount

    # -------------------------------------------------------------- activity
    def add_event(self, device: str, kind: str, detail: str = "") -> None:
        self._write("INSERT INTO events VALUES (?,?,?,?)", (device, time.time(), kind, detail))

    def events(self, devices: str | Iterable[str], limit: int = 100) -> list[dict]:
        ids = [devices] if isinstance(devices, str) else list(devices)
        return [dict(r) for r in self._query(
            f"SELECT device, ts, kind, detail FROM events WHERE device IN ({_marks(ids)}) ORDER BY ts DESC LIMIT ?",
            (*ids, max(1, min(limit, 1000))),
        )]  # fmt: skip

    # -------------------------------------------------------------- energy totals
    def save_energy(self, device: str, *, hourly: dict[int, float] | None = None,
                    daily: dict[str, float] | None = None, monthly: dict[str, float] | None = None) -> None:  # fmt: skip
        with self._lock, self._db:
            for table, col, rows in (("energy_hourly", "ts", hourly), ("energy_monthly", "month", monthly)):
                self._db.executemany(
                    f"INSERT INTO {table} VALUES (?,?,?) ON CONFLICT (device, {col}) DO UPDATE SET wh=MAX(wh, excluded.wh)",
                    [(device, k, v) for k, v in (rows or {}).items() if v > 0])  # fmt: skip
            self._db.executemany(_UPSERT_DAY, [(device, k, v, None) for k, v in (daily or {}).items() if v > 0])

    def hourly(self, device: str, since: int, until: int) -> dict[int, float]:
        return {r["ts"]: r["wh"] for r in self._query(
            "SELECT ts, wh FROM energy_hourly WHERE device=? AND ts>=? AND ts<?", (device, since, until))}  # fmt: skip

    def daily(self, device: str, first: str, last: str) -> list[dict]:
        return [dict(r) for r in self._query(
            "SELECT day, wh, runtime_min FROM energy_daily WHERE device=? AND day BETWEEN ? AND ? ORDER BY day",
            (device, first, last))]  # fmt: skip

    def monthly(self, device: str, first: str, last: str) -> dict[str, float]:
        return {r["month"]: r["wh"] for r in self._query(
            "SELECT month, wh FROM energy_monthly WHERE device=? AND month BETWEEN ? AND ?",
            (device, first, last))}  # fmt: skip

    # -------------------------------------------------------------- prices
    def prices(self, device: str, source: str = "app") -> list[tuple[str, float | None]]:
        """(start day, rate per kWh) in date order. A None rate means "no price set here from this day"."""
        return [(r["start"], r["rate"]) for r in self._query(
            "SELECT start, rate FROM prices WHERE device=? AND source=? ORDER BY start", (device, source))]  # fmt: skip

    def set_price(self, device: str, rate: float | None, start: str, source: str = "app") -> None:
        """Apply `rate` from `start` onwards, replacing anything later."""
        with self._lock, self._db:
            self._db.execute("DELETE FROM prices WHERE device=? AND source=? AND start>=?", (device, source, start))
            self._db.execute("INSERT INTO prices VALUES (?,?,?,?)", (device, source, start, rate))
