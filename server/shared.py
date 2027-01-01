#!/usr/bin/env python3
"""Squares that app users chose to share: where a beacon was heard (green) or not heard (red). Kept until removed.

Anonymous: only squares and a day are received or kept. No callsign, no track, no time of day, no address.
A drive is named by a random id that only the phone knows, so only that phone can replace or remove it.
"""
import contextlib
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone

DB = os.environ.get("SHARED_DB") or os.path.join(
    os.path.dirname(os.environ.get("WARDRIVER_DB", "/var/lib/loraaprs-wardriver/packets.db")) or ".", "drives.db")
DRIVE_RE = re.compile(r"^[A-Za-z0-9]{16,40}$")
MAX_SQUARES = 3000            # per drive
MAX_ROWS = 5_000_000          # in all: about 400 MB, so junk uploads cannot fill the disk
MAX_BODY = 100_000            # bytes
MAX_ANSWER = 20000            # squares of each color in one answer
POSTS, WINDOW = 60, 600       # uploads per address in this many seconds (kept in memory only)
EARLIEST = 1767225600         # 2026-01-01
_lock = threading.Lock()
_recent = defaultdict(deque)


def _open():
    c = sqlite3.connect(DB, timeout=10)
    c.execute("CREATE TABLE IF NOT EXISTS shared (drive TEXT NOT NULL, x INTEGER NOT NULL, y INTEGER NOT NULL, "
              "heard INTEGER NOT NULL, day INTEGER NOT NULL, PRIMARY KEY (drive, x, y)) WITHOUT ROWID")
    c.execute("CREATE INDEX IF NOT EXISTS shared_xy ON shared (y, x)")
    return c


def too_many(address):
    """True when this address has uploaded too often lately. Addresses are never written anywhere."""
    now = time.time()
    with _lock:
        if len(_recent) > 5000:
            _recent.clear()
        q = _recent[address]
        while q and now - q[0] > WINDOW:
            q.popleft()
        if len(q) >= POSTS:
            return True
        q.append(now)
        return False


def parse_squares(raw):
    """[[x, y, heard 0 or 1, epoch seconds], ...] -> {(x, y): (heard, day)}. Raises ValueError."""
    if not isinstance(raw, list) or len(raw) > MAX_SQUARES:
        raise ValueError(f"squares must be a list of at most {MAX_SQUARES}")
    out, latest = {}, time.time() + 86400
    for r in raw:
        if not (isinstance(r, list) and len(r) == 4 and all(type(v) is int for v in r)):
            raise ValueError("each square is [x, y, heard, time]")
        x, y, heard, t = r
        if not (0 <= x < 65536 and 0 <= y < 65536 and heard in (0, 1) and EARLIEST <= t <= latest):
            raise ValueError("a square is out of range")
        old = out.get((x, y), (0, 0))
        out[(x, y)] = (max(heard, old[0]), max(t - t % 86400, old[1]))
    return out


def save(drive, squares):
    """Replace what is stored for this drive. An empty dict removes it. Returns False when the store is full."""
    with _lock, contextlib.closing(_open()) as c:
        if squares and c.execute("SELECT COUNT(*) FROM shared").fetchone()[0] + len(squares) > MAX_ROWS:
            return False
        c.execute("DELETE FROM shared WHERE drive=?", (drive,))
        c.executemany("INSERT INTO shared VALUES (?,?,?,?,?)", [(drive, x, y, h, d) for (x, y), (h, d) in squares.items()])
        c.commit()
    return True


def squares(since, box, have):
    """(green, red), each a list of [x, y, day]. Green wins: a square heard by anyone is never red, and a square in `have`
    (already green from APRS-IS) is left out of both. box is (x0, y0, x1, y1) or None."""
    if not os.path.exists(DB):
        return [], []
    sql, args = "SELECT x, y, MAX(heard), MAX(day) FROM shared WHERE day >= ?", [since - since % 86400]
    if box:
        sql += " AND x BETWEEN ? AND ? AND y BETWEEN ? AND ?"
        args += [box[0], box[2], box[1], box[3]]
    green, red = [], []
    with contextlib.closing(_open()) as c:
        for x, y, heard, day in c.execute(sql + " GROUP BY y, x ORDER BY MAX(day) DESC", args):
            if (x << 16 | y) in have:
                continue
            out = green if heard else red
            if len(out) < MAX_ANSWER:
                out.append([x, y, day])
    return green, red
