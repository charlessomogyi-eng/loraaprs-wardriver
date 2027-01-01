#!/usr/bin/env python3
"""LoRa APRS Wardriver: write clean copies of the databases for the server's backup to pick up.

A running SQLite file copied by a disk backup can be caught halfway through a write. SQLite's own backup call gives a
copy from one moment in time while the listener and API keep working. The copies go to backup/ next to the databases,
each one checked before it replaces the last good one. To restore, stop the services, copy the file from backup/ over
the live one (remove its -wal and -shm files) and start them again. ops.db is left out: it only holds 14 days of logs.
"""
import contextlib
import os
import shutil
import sqlite3
import sys

DATA = os.path.dirname(os.environ.get("WARDRIVER_DB", "/var/lib/loraaprs-wardriver/packets.db")) or "."
NAMES = ("usage.db", "packets.db", "rollup.db", "signals.db", "drives.db")


def copy(src, dest):
    """One database, copied whole and verified. The previous copy stays if anything goes wrong."""
    tmp = dest + ".tmp"
    size = os.path.getsize(src) + (os.path.getsize(src + "-wal") if os.path.exists(src + "-wal") else 0)
    if shutil.disk_usage(os.path.dirname(dest)).free < 2 * size + 500_000_000:
        raise OSError("not enough free disk space for a copy")
    try:
        with contextlib.closing(sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)) as a, \
             contextlib.closing(sqlite3.connect(tmp)) as b:
            a.backup(b)
            b.execute("PRAGMA journal_mode=DELETE")         # one self-contained file
            ok = b.execute("PRAGMA quick_check").fetchone()[0]
        if ok != "ok":
            raise sqlite3.DatabaseError(f"the copy failed its check: {ok}")
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def run(data=DATA):
    out = os.path.join(data, "backup")
    os.makedirs(out, mode=0o750, exist_ok=True)
    failed = 0
    for name in NAMES:
        src = os.path.join(data, name)
        if not os.path.exists(src):
            continue
        try:
            copy(src, os.path.join(out, name))
            print(f"{name}: copied, {os.path.getsize(os.path.join(out, name)) // 1024} KB")
        except (OSError, sqlite3.Error) as e:
            failed += 1
            print(f"{name}: FAILED, {e}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run())
