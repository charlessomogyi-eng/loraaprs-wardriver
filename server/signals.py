#!/usr/bin/env python3
"""LoRa APRS Wardriver: signal strength reported by iGates (experimental).

Some LoRa iGates can report how strongly they heard each packet (RSSI and SNR) when they pass it to APRS-IS. The ordinary
text feed has no room for these numbers, so they only reach clients that speak IS2, the newer protocol of the aprsc server
software. This reader makes a second, read-only connection with IS2 and keeps the packets that carry a signal value, in
signals.db next to the packet database. The main listener does not depend on it: if it cannot connect, everything else
works as before and only the signal numbers are missing.

Protocol: IS2.md, IS2UPGRADE.md and aprsis2.proto in https://github.com/hessu/aprsc. It is marked as work in progress there,
so this may need changes. Python 3 standard library only.
"""
import os
import re
import socket
import sqlite3
import struct
import time

import opslog
from rollup import used_hops

HOST = os.environ.get("IS2_SERVER", "is2.aprs2.net")        # set it to nothing to switch this off
PORT = int(os.environ.get("IS2_PORT", "14580"))
SIGNALS_DB = os.environ.get("SIGNALS_DB") or os.path.join(
    os.path.dirname(os.environ.get("WARDRIVER_DB", "/var/lib/loraaprs-wardriver/packets.db")) or ".", "signals.db")
VERSION = "loraaprs-wardriver-signals 0.1"
STX, ETX = 2, 3
SIGNATURE, LOGIN_REQUEST, LOGIN_REPLY, PING, PACKET, PARAMETER = 2, 3, 4, 5, 6, 7
MAX_BACKOFF = 1800
SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
  t      INTEGER NOT NULL,     -- when it reached us, epoch seconds
  src    TEXT NOT NULL,
  igate  TEXT NOT NULL,
  direct INTEGER NOT NULL,     -- 1 if no digipeater was in between, so the signal is the station's own
  rssi   REAL, snr REAL,       -- dBm, dB
  info   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS signals_src ON signals (src, t);
CREATE INDEX IF NOT EXISTS signals_t ON signals (t);
"""


# ---------------------------------------------------------------- the few parts of Protocol Buffers that IS2 needs
def varint(n):
    out = bytearray()
    while True:
        b = n & 127
        n >>= 7
        out.append(b | (128 if n else 0))
        if not n:
            return bytes(out)


def field(num, val):
    """One field: an int as a varint, text or bytes with its length."""
    if isinstance(val, int):
        return varint(num << 3) + varint(val)
    if isinstance(val, str):
        val = val.encode()
    return varint(num << 3 | 2) + varint(len(val)) + val


def fields(buf):
    """Yield (number, value) for each field. Raises ValueError on anything that does not fit in the buffer."""
    i, end = 0, len(buf)

    def num():
        nonlocal i
        shift = val = 0
        while True:
            if i >= end or shift > 63:
                raise ValueError("bad number")
            b = buf[i]
            i += 1
            val |= (b & 127) << shift
            if b < 128:
                return val
            shift += 7

    while i < end:
        key = num()
        kind = key & 7
        if kind == 0:
            yield key >> 3, num()
            continue
        size = {1: 8, 5: 4}.get(kind)
        if kind == 2:
            size = num()
        if size is None or i + size > end:
            raise ValueError("bad field")
        raw = bytes(buf[i:i + size])
        i += size
        yield key >> 3, struct.unpack("<d", raw)[0] if kind == 1 else struct.unpack("<f", raw)[0] if kind == 5 else raw


def frame(kind, num, body):
    msg = field(1, kind) + field(num, body)
    return bytes((STX, 0)) + struct.pack(">H", len(msg)) + msg + bytes((ETX,))


# ---------------------------------------------------------------- packets
def parse(raw, rssi, snr):
    """A packet that an iGate heard on RF with a believable signal value -> the row to store, or None."""
    m = re.match(r"^([^>]+)>([^:]+):(.*)$", raw, re.S)
    if not m or rssi is None or not -160 <= rssi <= 20:
        return None
    parts = m.group(2).split(",")
    for i, p in enumerate(parts):
        if p in ("qAR", "qAr", "qAO", "qAo") and i + 1 < len(parts):
            snr = round(snr, 1) if snr is not None and -40 <= snr <= 40 else None
            return m.group(1).upper(), parts[i + 1], 0 if used_hops(",".join(parts[1:i])) else 1, round(rssi, 1), snr, m.group(3)
    return None


def open_db():
    c = sqlite3.connect(SIGNALS_DB, timeout=10)
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(SCHEMA)
    return c


def lookup(call, t0, t1, limit=2000):
    """Signal rows for one station between two times. Never raises: no file or no rows is an empty list."""
    try:
        c = sqlite3.connect(f"file:{SIGNALS_DB}?mode=ro", uri=True, timeout=5)
        try:
            return c.execute("SELECT t, igate, direct, rssi, snr, info FROM signals WHERE src=? AND t BETWEEN ? AND ? ORDER BY t LIMIT ?",
                             (call, int(t0), int(t1), limit)).fetchall()
        finally:
            c.close()
    except sqlite3.Error:
        return []


class NotOffered(Exception):
    """The server works but does not speak IS2."""


def session(login, filt, keep_days, stop=lambda: False):
    """One connection. Returns or raises when it ends."""
    db = open_db()
    try:
        with socket.create_connection((HOST, PORT), timeout=30) as s:
            s.settimeout(120)
            f = s.makefile("rb")
            s.sendall(f"#is2 hello v=1\r\nuser {login} pass -1 vers {VERSION}\r\n".encode())
            for _ in range(20):
                line = f.readline(1024)
                if not line:
                    raise OSError("closed before the login")
                if line.startswith(b"#is2 hello"):
                    break
                if b"logresp" in line:
                    raise NotOffered(HOST)
            else:
                raise NotOffered(HOST)
            n, last_commit, last_prune = 0, time.time(), 0
            got, tell = 0, time.time() + 120             # packets received at all, and when to say so in the log
            while not stop():
                head = f.read(4)
                if len(head) < 4:
                    raise OSError("server closed the connection")
                size = struct.unpack(">H", head[2:])[0]
                body = f.read(size + 1)
                if head[0] != STX or len(body) != size + 1 or body[-1] != ETX:
                    raise OSError("not an IS2 frame")
                for num, val in fields(body[:-1]):
                    if num == 21:
                        s.sendall(frame(LOGIN_REQUEST, 22, field(1, login) + field(2, "-1") + field(3, "loraaprs-wardriver") + field(4, "0.1")))
                    elif num == 23:
                        reply = dict(fields(val))
                        if reply.get(1) != 1:
                            raise OSError(f"login refused: {reply.get(4, b'')!r}"[:200])
                        s.sendall(frame(PARAMETER, 26, field(1, 2) + field(2, 1) + field(3, filt)))
                        opslog.event("signals", "info", f"IS2 login accepted by {HOST}")
                    elif num == 24:                    # a ping: send it back as a reply
                        p = dict(fields(val))
                        if p.get(1) == 1:
                            s.sendall(frame(PING, 24, field(1, 2) + field(2, p.get(2, 0)) + field(3, p.get(3, b""))))
                    elif num == 26:                    # the answer to our filter
                        p = dict(fields(val))
                        if p.get(1) in (3, 4):
                            ok = p[1] == 3
                            opslog.event("signals", "info" if ok else "warn", f"filter {'active' if ok else 'refused'}: {p.get(3, b'').decode('utf-8', 'replace')}")
                    elif num == 25:
                        got += 1
                        p = dict(fields(val))
                        if p.get(1) == 2 and 21 in p:
                            row = parse(p.get(2, b"").decode("utf-8", "replace"), p[21], p.get(22))
                            if row:
                                db.execute("INSERT INTO signals VALUES (?,?,?,?,?,?,?)", (int(time.time()), *row))
                                n += 1
                                if n == 1:
                                    opslog.event("signals", "info", f"first signal value: {row[0]} heard by {row[1]}")
                if time.time() > tell:
                    tell = time.time() + 1800
                    opslog.event("signals", "info", f"connected, {got} packets received, {n} with a signal value")
                if time.time() - last_commit > 5:
                    db.commit()
                    last_commit = time.time()
                if time.time() - last_prune > 3600:
                    last_prune = time.time()
                    db.execute("DELETE FROM signals WHERE t < ?", (int(time.time() - keep_days * 86400),))
                    db.commit()
    finally:
        try:
            db.commit()
        finally:
            db.close()


def run(login, filt, keep_days):
    """Keep a connection open for ever. Any failure is logged and tried again later; nothing here can stop the listener."""
    login = login.split("-")[0].upper() + "-W2"        # its own name, so it is never taken for a second copy of the listener
    backoff = 30
    while True:
        t0 = time.time()
        try:
            session(login, filt, keep_days)
        except NotOffered:
            opslog.event("signals", "warn", f"{HOST} did not offer IS2, trying again later")
            backoff = MAX_BACKOFF
        except Exception as e:
            opslog.event("signals", "warn", f"IS2 connection ended: {type(e).__name__}: {e}")
        if time.time() - t0 > 600:
            backoff = 30
        time.sleep(backoff)
        backoff = min(backoff * 2, MAX_BACKOFF)
