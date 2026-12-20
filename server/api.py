#!/usr/bin/env python3
"""LoRa APRS Wardriver: small read-only HTTP API over the listener's database.

Listens on 127.0.0.1 only; the public reaches it through a Cloudflare Tunnel
(api.loraaprs.io). Python 3 standard library only.

  GET /v1/health                    200 if packets arrived in the last 10 minutes, else 503
  GET /v1/heard?call=N0CALL-8&since=ISO&until=ISO
                                    packets from that station, with the iGate that gated each
  GET /v1/stats?hours=24&grid=FN20  network overview for the last 1, 6 or 24 hours; with grid,
                                    also the stations last heard in that 4-character grid square
"""
import json
import os
import re
import sqlite3
import threading
import time
from collections import Counter, defaultdict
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
GRID_RE = re.compile(r"^[A-R]{2}[0-9]{2}$")
STATS_HOURS = (1, 6, 24)
STATS_TTL = 300                      # seconds between background refreshes
_stats_cache, _stats_lock = {}, threading.Lock()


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


def grid4(lat, lon):
    """Maidenhead locator, 4 characters (about 1 x 2 degrees)."""
    if lat is None or lon is None or not (-90 <= lat < 90 and -180 <= lon < 180):
        return None
    lon += 180; lat += 90
    return chr(65 + int(lon // 20)) + chr(65 + int(lat // 10)) + str(int(lon % 20 // 2)) + str(int(lat % 10))


def compute_stats(hours):
    now = datetime.now(timezone.utc)
    start = now - timedelta(hours=hours)
    t0 = time.time()
    per_hour, per_hour_rf = Counter(), Counter()
    by_src, igate_rf, tocall, digis, fields = Counter(), Counter(), Counter(), Counter(), defaultdict(set)
    last = {}                        # src -> (rx_utc, lat, lon, dst)
    n = n_rf = n_pos = n_digi = 0
    with db() as c:
        oldest = c.execute("SELECT MIN(rx_utc) FROM packets").fetchone()[0]
        newest = c.execute("SELECT MAX(rx_utc) FROM packets").fetchone()[0]
        lo, hi = c.execute("SELECT MIN(id), MAX(id) FROM packets").fetchone()
        for rx, src, dst, path, ig, rf, lat, lon in c.execute(
                "SELECT rx_utc, src, dst, path, igate, rf, lat, lon FROM packets WHERE rx_utc > ?", (iso(start),)):
            n += 1
            h = rx[:13]
            per_hour[h] += 1
            by_src[src] += 1
            tocall[dst] += 1
            if rf:
                n_rf += 1; per_hour_rf[h] += 1
                if ig: igate_rf[ig] += 1
            # A used hop ends in *; TCPIP*/TCPXX* mark internet-originated packets, not a digipeater.
            used = [x[:-1] for x in (path or "").split(",") if x.endswith("*") and not x.startswith(("TCPIP", "TCPXX"))]
            if used:
                n_digi += 1
                for d in used:
                    if not d.startswith(("WIDE", "TRACE", "RELAY")): digis[d] += 1
            if lat is not None:
                n_pos += 1
                last[src] = (rx, lat, lon, dst)
            elif src not in last:
                last.setdefault(src, None)
        new = []
        age_h = (now - parse_time(oldest, now)).total_seconds() / 3600 if oldest else 0
        if age_h >= hours + 24:      # only meaningful with at least a day of history before the window
            new = [r[0] for r in c.execute(
                "SELECT src FROM packets GROUP BY src HAVING MIN(rx_utc) > ? ORDER BY MIN(rx_utc) DESC LIMIT 50", (iso(start),))]
    for src, v in last.items():
        if v:
            g = grid4(v[1], v[2])
            if g: fields[g[:2]].add(src)
    igates = set(igate_rf)
    hrs = [(start + timedelta(hours=i + 1)).strftime("%Y-%m-%dT%H") for i in range(hours)]
    out = {
        "hours": hours, "now": iso(now), "took_s": None,
        "db": {"oldest": oldest, "newest": newest, "packets_about": (hi - lo + 1) if lo else 0,
               "mb": round(sum(os.path.getsize(DB + x) for x in ("", "-wal") if os.path.exists(DB + x)) / 1e6, 1)},
        "totals": {"packets": n, "rf_gated": n_rf, "internet_only": n - n_rf, "with_position": n_pos,
                   "digipeated": n_digi, "stations": len(by_src), "igates": len(igates),
                   "stations_with_position": sum(1 for v in last.values() if v)},
        "per_hour": [{"hour": h + ":00Z", "packets": per_hour.get(h, 0), "rf": per_hour_rf.get(h, 0)} for h in hrs],
        "top_igates": [{"call": k, "rf_packets": v} for k, v in igate_rf.most_common(15)],
        "top_stations": [{"call": k, "packets": v, "per_hour": round(v / hours, 1)} for k, v in by_src.most_common(15)],
        "top_digis": [{"call": k, "repeats": v} for k, v in digis.most_common(15)],
        "software": [{"tocall": k, "packets": v} for k, v in tocall.most_common(15)],
        "fields": [{"field": k, "stations": len(v)} for k, v in sorted(fields.items(), key=lambda kv: -len(kv[1]))[:20]],
        "new_stations": new, "new_stations_ready": bool(oldest) and age_h >= hours + 24,
    }
    by_grid = defaultdict(list)      # kept on the server; a request asks for one square
    for src, v in last.items():
        g = v and grid4(v[1], v[2])
        if g:
            by_grid[g].append({"call": src, "last": v[0], "packets": by_src[src], "igate": src in igates,
                               "rf_gated_for_others": igate_rf.get(src, 0), "tocall": v[3]})
    for lst in by_grid.values():
        lst.sort(key=lambda r: (-r["rf_gated_for_others"], -r["packets"]))
    out["took_s"] = round(time.time() - t0, 2)
    return out, dict(by_grid)


def stats(q):
    try:
        hours = int((q.get("hours", ["24"])[0] or "24"))
    except ValueError:
        hours = 0
    if hours not in STATS_HOURS:
        return 400, {"error": "hours must be 1, 6 or 24"}
    grid = (q.get("grid", [""])[0] or "").strip().upper()[:4]
    if grid and not GRID_RE.match(grid):
        return 400, {"error": "grid must be a 4-character locator, like FN20"}
    hit = _stats_cache.get(hours)
    if not hit:                      # only before the background refresher's first pass
        refresh_stats(hours)
        hit = _stats_cache[hours]
    out = dict(hit[1])
    if grid:
        here = hit[2].get(grid, [])
        out["grid"] = {"grid": grid, "stations": here[:100], "count": len(here),
                       "igates": sum(1 for r in here if r["igate"])}
    return 200, out


def refresh_stats(hours):
    with _stats_lock:                # one computation at a time
        hit = _stats_cache.get(hours)
        if hit and time.time() - hit[0] < STATS_TTL - 5:
            return
        val, by_grid = compute_stats(hours)
        _stats_cache[hours] = (time.time(), val, by_grid)


def stats_refresher():
    """Recompute every window every few minutes, so requests never wait."""
    while True:
        for h in STATS_HOURS:
            try:
                refresh_stats(h)
            except Exception as e:   # a locked or missing database must not kill the thread
                print("stats refresh failed:", e, flush=True)
        time.sleep(STATS_TTL - 30)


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
            elif u.path == "/v1/stats":
                self.reply(*stats(parse_qs(u.query)))
            else:
                self.reply(404, {"error": "not found"})
        except sqlite3.Error as e:
            self.reply(503, {"ok": False, "error": f"database: {e}"})

    def log_message(self, fmt, *args):
        pass   # keep the journal quiet; Cloudflare keeps request logs


if __name__ == "__main__":
    print(f"{VERSION} on {HOST}:{PORT}, db {DB}", flush=True)
    threading.Thread(target=stats_refresher, daemon=True).start()
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
