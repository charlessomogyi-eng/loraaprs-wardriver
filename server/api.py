#!/usr/bin/env python3
"""LoRa APRS Wardriver: small read-only HTTP API over the listener's database.

Listens on 127.0.0.1 only; the public reaches it through a Cloudflare Tunnel
(api.loraaprs.io). Python 3 standard library only.

  GET /v1/health                    200 if packets arrived in the last 10 minutes, else 503
  GET /v1/heard?call=N0CALL-8&since=ISO&until=ISO
                                    packets from that station, with the iGate that gated each
"""
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB = os.environ.get("WARDRIVER_DB", "/var/lib/loraaprs-wardriver/packets.db")
HOST = os.environ.get("API_HOST", "127.0.0.1")
PORT = int(os.environ.get("API_PORT", "8787"))
ORIGINS = [o.strip() for o in os.environ.get("API_ORIGINS", "https://loraaprs.io,https://www.loraaprs.io").split(",") if o.strip()]
STALE_MIN = 10
MAX_RANGE = timedelta(days=7)
MAX_ROWS = 2000
VERSION = "loraaprs-wardriver-api 0.1"
CALL_RE = re.compile(r"^[A-Z0-9]{1,7}(-[A-Z0-9]{1,2})?$")


def db():
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
    c.row_factory = sqlite3.Row
    return c


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_time(s, default):
    if not s:
        return default
    try:
        dt = datetime.fromisoformat(s.strip().replace(" ", "+").replace("Z", "+00:00"))  # an unencoded + arrives as a space
    except ValueError:
        raise ValueError(f"bad time: {s}")
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def health():
    now = datetime.now(timezone.utc)
    with db() as c:
        last = c.execute("SELECT MAX(rx_utc) FROM packets").fetchone()[0]
        recent = c.execute("SELECT COUNT(*) FROM packets WHERE rx_utc > ?", (iso(now - timedelta(minutes=STALE_MIN)),)).fetchone()[0]
    size = sum(os.path.getsize(DB + x) for x in ("", "-wal") if os.path.exists(DB + x))
    ok = recent > 0
    return (200 if ok else 503), {"ok": ok, "version": VERSION, "now": iso(now), "last_packet": last,
                                  f"packets_last_{STALE_MIN}_min": recent, "db_mb": round(size / 1e6, 1)}


def heard(q):
    call = (q.get("call", [""])[0] or "").strip().upper()
    if not CALL_RE.match(call):
        return 400, {"error": "call must be a callsign with optional SSID, like N0CALL-8"}
    now = datetime.now(timezone.utc)
    try:
        until = parse_time(q.get("until", [None])[0], now)
        since = parse_time(q.get("since", [None])[0], until - timedelta(hours=1))
    except ValueError as e:
        return 400, {"error": str(e)}
    if since > until or until - since > MAX_RANGE:
        return 400, {"error": "since must be before until, at most 7 days apart"}
    with db() as c:
        rows = c.execute(
            "SELECT rx_utc, q, igate, rf, lat, lon, info FROM packets WHERE src=? AND rx_utc BETWEEN ? AND ? ORDER BY rx_utc LIMIT ?",
            (call, iso(since), iso(until), MAX_ROWS)).fetchall()
    return 200, {"call": call, "since": iso(since), "until": iso(until), "packets": [dict(r) for r in rows]}


class Handler(BaseHTTPRequestHandler):
    server_version = VERSION
    sys_version = ""

    def cors(self):
        origin = self.headers.get("Origin", "")
        if origin in ORIGINS or origin.startswith("http://127.0.0.1") or origin.startswith("http://localhost"):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def reply(self, code, obj):
        body = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.cors()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.send_header("Access-Control-Allow-Methods", "GET")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        try:
            if u.path == "/v1/health":
                self.reply(*health())
            elif u.path == "/v1/heard":
                self.reply(*heard(parse_qs(u.query)))
            else:
                self.reply(404, {"error": "not found"})
        except sqlite3.Error as e:
            self.reply(503, {"ok": False, "error": f"database: {e}"})

    def log_message(self, fmt, *args):
        pass   # keep the journal quiet; Cloudflare keeps request logs


if __name__ == "__main__":
    print(f"{VERSION} on {HOST}:{PORT}, db {DB}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
