#!/usr/bin/env python3
"""LoRa APRS Wardriver: read-only APRS-IS listener.

Connects to APRS-IS with a read-only login (passcode -1), receives packets
from LoRa APRS stations (destination callsigns starting with APL), and stores
each one in SQLite with the iGate that put it on the internet and how
(qAR/qAO = heard on RF, qAC = sent over the internet).

Python 3 standard library only. It never transmits anything.

Run:     python3 listener.py               (listens until stopped)
Stats:   python3 listener.py --stats       (prints counts and exits)
Config:  environment variables, see CONFIG below.
"""
import os
import re
import socket
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone

import opslog
import sdwatch
import signals

CONFIG = {
    # Login callsign for APRS-IS. Read-only (passcode -1), so it is not used to send.
    # APRS-IS refuses N0CALL, so set your own callsign in the environment file.
    "login": os.environ.get("APRSIS_LOGIN", ""),
    "server": os.environ.get("APRSIS_SERVER", "rotate.aprs2.net"),
    "port": int(os.environ.get("APRSIS_PORT", "14580")),
    # u/APL* = every packet whose destination (tocall) starts with APL: the LoRa APRS firmwares.
    "filter": os.environ.get("APRSIS_FILTER", "u/APL*"),
    "db": os.environ.get("WARDRIVER_DB", "/var/lib/loraaprs-wardriver/packets.db"),
    # Packets older than this are deleted once an hour. LoRa APRS worldwide is roughly
    # 700,000 packets a day, so 30 days is several GB.
    "keep_days": float(os.environ.get("WARDRIVER_KEEP_DAYS", "30")),
}
VERSION = "loraaprs-wardriver-listener 0.1"
RF_Q = {"qAR", "qAr", "qAO", "qAo"}   # gated from RF by the station after the q construct

SCHEMA = """
CREATE TABLE IF NOT EXISTS packets (
  id      INTEGER PRIMARY KEY,
  rx_utc  TEXT NOT NULL,     -- when APRS-IS delivered it to us (UTC, ISO 8601)
  src     TEXT NOT NULL,
  dst     TEXT NOT NULL,
  path    TEXT NOT NULL,     -- RF path before the q construct, comma separated
  q       TEXT,              -- q construct (qAR, qAO, qAC ...)
  igate   TEXT,              -- station named after the q construct
  rf      INTEGER NOT NULL,  -- 1 if an iGate heard it on RF
  lat     REAL,
  lon     REAL,
  info    TEXT NOT NULL,
  raw     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS packets_src_time ON packets (src, rx_utc);
CREATE INDEX IF NOT EXISTS packets_igate ON packets (igate);
CREATE INDEX IF NOT EXISTS packets_time ON packets (rx_utc);
"""


# ---------------------------------------------------------------- parsing
def parse_tnc2(line):
    """'SRC>DST,PATH,qAR,IGATE:info' -> dict, or None."""
    m = re.match(r"^([^>]+)>([^:]+):(.*)$", line, re.S)
    if not m:
        return None
    parts = m.group(2).split(",")
    dst, rest = parts[0], parts[1:]
    q = igate = None
    path = rest
    for i, p in enumerate(rest):
        if re.fullmatch(r"q[A-Za-z]{2}", p):
            q = p
            igate = rest[i + 1] if i + 1 < len(rest) else None
            path = rest[:i]
            break
    return {"src": m.group(1).upper(), "dst": dst, "path": path, "q": q, "igate": igate, "info": m.group(3), "raw": line}


def _b91(s):
    v = 0
    for ch in s:
        v = v * 91 + (ord(ch) - 33)
    return v


def parse_position(info):
    """Uncompressed or compressed APRS position -> (lat, lon), or None. Mic-E not yet."""
    if not info:
        return None
    t = info[0]
    if t in "!=":
        s = info[1:]
    elif t in "/@":
        s = info[8:]
    else:
        return None
    m = re.match(r"^(\d{2})([\d ]{2}\.[\d ]{2})([NS]).(\d{3})([\d ]{2}\.[\d ]{2})([EW])", s)
    if m:
        lat = int(m.group(1)) + float(m.group(2).replace(" ", "0")) / 60
        lon = int(m.group(4)) + float(m.group(5).replace(" ", "0")) / 60
        if m.group(3) == "S":
            lat = -lat
        if m.group(6) == "W":
            lon = -lon
        return round(lat, 6), round(lon, 6)
    if len(s) >= 10 and re.match(r"^[/\\A-Za-j][!-{]{8}", s):
        lat = 90 - _b91(s[1:5]) / 380926
        lon = -180 + _b91(s[5:9]) / 190463
        if abs(lat) <= 90 and abs(lon) <= 180:
            return round(lat, 6), round(lon, 6)
    return None


# ---------------------------------------------------------------- storage
def open_db(path):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript(SCHEMA)
    return db


def prune(db, keep_days, now=None):
    """Delete packets older than keep_days. Returns how many were deleted."""
    cutoff = datetime.fromtimestamp((now or time.time()) - keep_days * 86400, timezone.utc).isoformat(timespec="seconds")
    n = db.execute("DELETE FROM packets WHERE rx_utc < ?", (cutoff,)).rowcount
    db.commit()
    return n


def store(db, pkt, now=None):
    pos = parse_position(pkt["info"])
    db.execute(
        "INSERT INTO packets (rx_utc, src, dst, path, q, igate, rf, lat, lon, info, raw) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            (now or datetime.now(timezone.utc)).isoformat(timespec="seconds"),
            pkt["src"], pkt["dst"], ",".join(pkt["path"]), pkt["q"], pkt["igate"],
            1 if pkt["q"] in RF_Q else 0,
            pos[0] if pos else None, pos[1] if pos else None,
            pkt["info"], pkt["raw"],
        ),
    )


# ---------------------------------------------------------------- APRS-IS
sd_notify = sdwatch.notify
NO_PACKETS_S = 180          # worldwide there are several packets a second: this long with only keepalives means a bad server


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def listen(cfg):
    if not cfg["login"] or cfg["login"].upper() in ("N0CALL", "NOCALL"):
        sys.exit("Set APRSIS_LOGIN to your callsign (read-only login, nothing is sent).")
    db = open_db(cfg["db"])
    backoff = 5
    last_prune = 0
    cur_min, m_pk, m_rf = int(time.time() // 60), 0, 0       # packets stored in the current minute, for the operations log
    opslog.event("listener", "info", f"started {VERSION}, {cfg['server']}:{cfg['port']} filter {cfg['filter']}")
    sd_notify("READY=1")
    if signals.HOST:                                         # signal strength from iGates that report it: optional, on its own connection
        threading.Thread(target=signals.run, args=(cfg["login"], cfg["filter"], cfg["keep_days"]), daemon=True).start()
    while True:
        try:
            log(f"connecting to {cfg['server']}:{cfg['port']} filter {cfg['filter']}")
            opslog.event("listener", "info", f"connecting to {cfg['server']}:{cfg['port']}")
            with socket.create_connection((cfg["server"], cfg["port"]), timeout=30) as s:
                s.settimeout(90)   # servers send a keepalive comment about every 20 s
                f = s.makefile("r", encoding="utf-8", errors="replace", newline="\n")
                s.sendall(f"user {cfg['login']} pass -1 vers {VERSION} filter {cfg['filter']}\r\n".encode())
                n, last_commit, last_packet = 0, time.time(), time.time()
                for line in f:
                    line = line.rstrip("\r\n")
                    sd_notify("WATCHDOG=1")   # anything from the server, keepalives included
                    if time.time() - last_packet > NO_PACKETS_S and line.startswith("#"):
                        raise OSError(f"connected, but no packets for {NO_PACKETS_S} s")      # reconnect: the name gives another server
                    if not line:
                        continue
                    if line.startswith("#"):
                        if "logresp" in line:
                            log(line)
                            opslog.event("listener", "info", line[:200])
                            backoff = 5
                        continue
                    pkt = parse_tnc2(line)
                    if pkt:
                        last_packet = time.time()
                        try:
                            store(db, pkt)
                        except sqlite3.Error as e:           # say what happened before the service stops and systemd restarts it
                            opslog.event("listener", "error", f"database write failed: {e}")
                            raise
                        n += 1
                        m_pk += 1
                        m_rf += 1 if pkt["q"] in RF_Q else 0
                    now_min = int(time.time() // 60)
                    if now_min != cur_min:                   # a quiet minute is written too: no row at all means no connection
                        opslog.minute(cur_min * 60, m_pk, m_rf)
                        cur_min, m_pk, m_rf = now_min, 0, 0
                    if time.time() - last_commit > 5:
                        db.commit()
                        last_commit = time.time()
                    if time.time() - last_prune > 3600:
                        last_prune = time.time()
                        gone = prune(db, cfg["keep_days"])
                        if gone:
                            log(f"deleted {gone} packets older than {cfg['keep_days']:g} days")
                            opslog.event("listener", "info", f"deleted {gone} packets older than {cfg['keep_days']:g} days")
                    if n and n % 1000 == 0:
                        log(f"{n} packets stored this connection")
                db.commit()
                log("server closed the connection")
                opslog.event("listener", "warn", f"server closed the connection after {n} packets")
        except (OSError, socket.timeout) as e:
            log(f"connection problem: {e}")
            opslog.event("listener", "warn", f"connection problem: {e}")
        try:
            db.commit()
        except sqlite3.Error:
            pass
        log(f"reconnecting in {backoff} s")
        opslog.event("listener", "info", f"reconnecting in {backoff} s")
        time.sleep(backoff)
        backoff = min(backoff * 2, 120)


def stats(cfg):
    db = open_db(cfg["db"])
    q = lambda sql, *a: db.execute(sql, a).fetchall()
    total, = q("SELECT COUNT(*) FROM packets")[0]
    if not total:
        print("No packets stored yet.")
        return
    first, last = q("SELECT MIN(rx_utc), MAX(rx_utc) FROM packets")[0]
    rf, = q("SELECT COUNT(*) FROM packets WHERE rf=1")[0]
    print(f"{total} packets from {first} to {last} (UTC); {rf} heard on RF by an iGate")
    size = sum(os.path.getsize(cfg["db"] + x) for x in ("", "-wal") if os.path.exists(cfg["db"] + x))
    print(f"database size: {size / 1e6:.1f} MB (packets kept {cfg['keep_days']:g} days)")
    print(f"stations: {q('SELECT COUNT(DISTINCT src) FROM packets')[0][0]}   iGates: {q('SELECT COUNT(DISTINCT igate) FROM packets WHERE rf=1')[0][0]}")
    print("last hour, busiest iGates:")
    for ig, n in q("SELECT igate, COUNT(*) c FROM packets WHERE rf=1 AND rx_utc > ? GROUP BY igate ORDER BY c DESC LIMIT 10",
                   datetime.fromtimestamp(time.time() - 3600, timezone.utc).isoformat(timespec="seconds")):
        print(f"  {ig:<12} {n}")
    call = os.environ.get("STATS_CALL")
    if call:
        print(f"last 10 from {call.upper()}:")
        for r in q("SELECT rx_utc, q, igate FROM packets WHERE src=? ORDER BY id DESC LIMIT 10", call.upper()):
            print("  ", *r)


if __name__ == "__main__":
    if "--stats" in sys.argv:
        stats(CONFIG)
    else:
        listen(CONFIG)
