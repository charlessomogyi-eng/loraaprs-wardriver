#!/usr/bin/env python3
"""LoRa APRS Wardriver: operations log, for troubleshooting.

What the API and the listener did, kept in one small SQLite file (ops.db next to the packet database) for 14 days:

  requests  one row per API request: time, path, status, milliseconds, and for /v1/heard the callsign asked about,
            how many packets came back and the time range asked for. No IP addresses and no positions.
  events    things that happened: listener connects, reconnects and closes, database errors, slow or failed refreshes,
            errors inside a request, with level info / warn / error.
  minutes   packets stored by the listener in each minute (and how many were heard on RF), so a stall shows as a gap.

Read it with support.py. Writing never breaks the thing being logged: every failure here is printed and swallowed.
Python 3 standard library only.
"""
import contextlib
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

OPS_DB = os.environ.get("OPS_DB", "/var/lib/loraaprs-wardriver/ops.db")
KEEP_DAYS = float(os.environ.get("OPS_KEEP_DAYS", "14"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
  ts     TEXT NOT NULL,      -- UTC, ISO 8601, seconds
  path   TEXT NOT NULL,
  status INTEGER NOT NULL,
  ms     INTEGER NOT NULL,
  call   TEXT,               -- /v1/heard only
  n      INTEGER,            -- /v1/heard only: packets returned
  span_s INTEGER             -- /v1/heard only: seconds between since and until
);
CREATE INDEX IF NOT EXISTS requests_ts ON requests (ts);
CREATE TABLE IF NOT EXISTS events (
  ts    TEXT NOT NULL,
  src   TEXT NOT NULL,       -- api / listener / refresh
  level TEXT NOT NULL,       -- info / warn / error
  msg   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE TABLE IF NOT EXISTS minutes (
  ts      TEXT PRIMARY KEY,  -- the minute, UTC, ISO 8601 up to the minute
  packets INTEGER NOT NULL,
  rf      INTEGER NOT NULL
);
"""
_lock = threading.Lock()
_ready = False


def iso(dt=None):
    return (dt or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _run(sql, args=()):
    """Run one write. Never raises."""
    global _ready
    try:
        with _lock, contextlib.closing(sqlite3.connect(OPS_DB, timeout=3)) as c:
            if not _ready:
                c.execute("PRAGMA journal_mode=WAL")
                c.executescript(SCHEMA)
                _ready = True
            c.execute(sql, args)
            c.commit()
    except Exception as e:            # sqlite errors, a full disk, a missing folder: the log must never break the service
        print("ops log failed:", e, flush=True)


def request(path, status, ms, call=None, n=None, span_s=None):
    _run("INSERT INTO requests VALUES (?,?,?,?,?,?,?)", (iso(), path, int(status), int(ms), call, n, span_s))


def event(src, level, msg):
    _run("INSERT INTO events VALUES (?,?,?,?)", (iso(), src, level, str(msg)[:500]))


def minute(when, packets, rf):
    """Add to the count of the minute that `when` (epoch seconds) falls in."""
    ts = datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    _run("INSERT INTO minutes VALUES (?,?,?) ON CONFLICT(ts) DO UPDATE SET packets = packets + excluded.packets, rf = rf + excluded.rf",
         (ts, int(packets), int(rf)))


def prune(now=None):
    cut = iso((now or datetime.now(timezone.utc)) - timedelta(days=KEEP_DAYS))
    for t in ("requests", "events"):
        _run(f"DELETE FROM {t} WHERE ts < ?", (cut,))
    _run("DELETE FROM minutes WHERE ts < ?", (cut[:16] + "Z",))


def pruner():
    """Hourly clean-up, run from the API process."""
    while True:
        time.sleep(3600)
        prune()
