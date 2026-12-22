#!/usr/bin/env python3
"""LoRa APRS Wardriver: small read-only HTTP API over the listener's database.

Listens on 127.0.0.1 only; the public reaches it through a Cloudflare Tunnel
(api.loraaprs.io). Python 3 standard library only.

  GET /v1/health                    200 if packets arrived in the last 10 minutes, else 503
  GET /v1/heard?call=N0CALL-8&since=ISO&until=ISO
                                    packets from that station, with the iGate that gated each
  GET /v1/stats?hours=24&grid=FN20  network overview for the last 1, 6 or 24 hours; with grid,
                                    also the stations last heard in that 4-character grid square
  GET /v1/leaderboard?days=7&grid=FN20&call=N0CALL-8
                                    who has been heard in the most map squares, farthest from an iGate and
                                    by the most iGates, over the last 7 or 30 days (optionally one grid square;
                                    with call, also that station's rank)
  GET /v1/coverage?days=7&bbox=W,S,E,N
                                    map squares (zoom 16) where an iGate heard a station on RF, over the last 7 or 30
                                    days, and the iGates that did the hearing; bbox is optional
"""
import contextlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import opslog

DB = os.environ.get("WARDRIVER_DB", "/var/lib/loraaprs-wardriver/packets.db")
USAGE_DB = os.environ.get("USAGE_DB", "/var/lib/loraaprs-wardriver/usage.db")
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
BOARD_DAYS = (7, 30)
BOARD_TTL = {7: 1800, 30: 10800}     # seconds between background refreshes
BOARD_TOP = 20
MIN_SQUARES = 2                      # a station needs this many map squares to be ranked
AIRBORNE_FT = 16000                 # a station that ever reports more than this altitude is a balloon or aircraft, not a drive
MAX_AIR_REACH_KM = 900              # balloons see much farther: about 480 km to the horizon from 44,000 ft
MAX_REACH_KM = 200                   # a longer "direct" hit is ignored as a likely error
_board_cache, _board_lock = {}, threading.Lock()
COVERAGE_TTL = {7: 900, 30: 3600}    # seconds between background refreshes of the coverage map data
COVERAGE_MAX_TILES = 20000           # squares in one response; a request can narrow with bbox
COVERAGE_MAX_IGATES = 500
_cov_cache = {}
_usage_lock = threading.Lock()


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


def record_usage(call):
    """Note that the app asked about this callsign: first and last time seen, days seen and a request count.
    No IP address and no position is kept. A failure here must never break the request."""
    now = iso(datetime.now(timezone.utc))
    try:
        with _usage_lock, contextlib.closing(sqlite3.connect(USAGE_DB, timeout=5)) as u:
            u.execute("CREATE TABLE IF NOT EXISTS usage (call TEXT PRIMARY KEY, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, requests INTEGER NOT NULL)")
            u.execute("CREATE TABLE IF NOT EXISTS usage_days (call TEXT NOT NULL, day TEXT NOT NULL, PRIMARY KEY (call, day))")
            u.execute("INSERT INTO usage VALUES (?, ?, ?, 1) ON CONFLICT(call) DO UPDATE SET last_seen = excluded.last_seen, requests = requests + 1",
                      (call, now, now))
            u.execute("INSERT OR IGNORE INTO usage_days VALUES (?, ?)", (call, now[:10]))
            u.commit()
    except sqlite3.Error as e:
        print("usage log failed:", e, flush=True)


def app_calls():
    """Callsigns that have used the phone app (from the usage log). Only these are ranked on the drive boards."""
    try:
        with contextlib.closing(sqlite3.connect("file:" + USAGE_DB + "?mode=ro", uri=True, timeout=5)) as u:
            return {r[0] for r in u.execute("SELECT call FROM usage")}
    except sqlite3.Error:
        return set()                                # no usage log yet: nobody is ranked yet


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


SLOW_REFRESH_S = 5


def _timed(what, which, fn, arg):
    """Run one refresh. A failure must not kill the thread; a failure or a slow run goes in the operations log."""
    t0 = time.time()
    try:
        fn(arg)
    except Exception as e:   # a locked or missing database, or one bad row
        print(f"{what} refresh failed:", e, flush=True)
        opslog.event("refresh", "error", f"{what} {which}: {type(e).__name__}: {e}")
        return
    took = time.time() - t0
    if took > SLOW_REFRESH_S:                         # a cached answer returns at once and is not logged
        opslog.event("refresh", "info", f"{what} {which} took {took:.1f} s")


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
            _timed("stats", f"{h} h", refresh_stats, h)
        time.sleep(STATS_TTL - 30)


# ---------------------------------------------------------------- leaderboard
def tile16(lat, lon):
    """Web-mercator tile at zoom 16: the same map squares the phone page colors."""
    n = 1 << 16
    lr = math.radians(lat)
    return int((lon + 180) / 360 * n), int((1 - math.log(math.tan(lr) + 1 / math.cos(lr)) / math.pi) / 2 * n)


def km_between(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 12742 * math.asin(math.sqrt(a))


def _rank(rows, key, minimum):
    """Sorted copy: best first, ties broken by callsign so the order is stable."""
    return sorted((r for r in rows if r[key] >= minimum), key=lambda r: (-r[key], r["call"]))


def _board_view(acc):
    rows = []
    for c, a in acc.items():
        # One odd position (a GPS jump, a wrong iGate location) must not win: an iGate has to have heard the station
        # directly at least twice, and the second-longest of those hits counts.
        best = max(((h[1], ig) for ig, h in a["hits"].items() if len(h) >= 2), default=(0.0, None))
        rows.append({"call": c, "squares": len(a["tiles"]), "igates": len(a["igates"]),
                     "reach_km": round(best[0], 1), "reach_igate": best[1]})
    return {"stations": len(rows),
            "explorer": _rank(rows, "squares", MIN_SQUARES),
            "reach": _rank(rows, "reach_km", 0.1),
            "igates": _rank(rows, "igates", 2)}


def _air_view(acc):
    """Balloons and aircraft: farthest direct hit only. Same rule as for cars: one iGate, heard directly twice."""
    rows = []
    for c, a in acc.items():
        best = max(((h[1], ig) for ig, h in a["hits"].items() if len(h) >= 2), default=(0.0, None))
        rows.append({"call": c, "reach_km": round(best[0], 1), "reach_igate": best[1], "alt_ft": a["alt"]})
    return _rank(rows, "reach_km", 0.1)


ALT_RE = re.compile(r"/A=(-?\d{6})")      # altitude in feet, as in /A=044446


def compute_board(days):
    """Over the last `days`, for stations that moved: map squares heard, farthest direct hit, iGates reached.

    Only packets an iGate heard on RF (and so put on APRS-IS with a position) can be counted. Stations that never moved more
    than about 500 m are left out, which removes iGates and fixed stations. The app users' board (callsigns in the
    usage log) uses the same numbers but ranks only people who have used the phone app. Stations that reported an
    altitude above AIRBORNE_FT are balloons or aircraft: they get their own board (farthest direct hit)."""
    now = datetime.now(timezone.utc)
    start = iso(now - timedelta(days=days))
    t0 = time.time()
    all_acc, grid_acc = {}, defaultdict(dict)
    air_all, air_grid = {}, defaultdict(dict)
    apps = app_calls()                                 # callsigns that have used the phone app
    app_acc, app_grid = {}, defaultdict(dict)
    igpos = {}

    def ig_position(call):
        if call not in igpos:
            r = c.execute("SELECT lat, lon FROM packets WHERE src=? AND lat IS NOT NULL ORDER BY rx_utc DESC LIMIT 1", (call,)).fetchone()
            igpos[call] = (r[0], r[1]) if r else None
        return igpos[call]

    def add(acc, src, tile, ig, dist):
        a = acc.get(src)
        if a is None:
            a = acc[src] = {"tiles": set(), "igates": set(), "hits": {}}
        a["tiles"].add(tile); a["igates"].add(ig)
        if dist is not None:
            h = a["hits"].setdefault(ig, [])          # the two longest direct hits per iGate
            h.append(dist); h.sort(reverse=True); del h[2:]

    def add_air(acc, src, ig, dist, alt):
        a = acc.get(src)
        if a is None:
            a = acc[src] = {"hits": {}, "alt": 0}
        a["alt"] = max(a["alt"], alt)
        if dist is not None:
            h = a["hits"].setdefault(ig, [])
            h.append(dist); h.sort(reverse=True); del h[2:]

    with db() as c:
        oldest = c.execute("SELECT MIN(rx_utc) FROM packets").fetchone()[0]
        movers = [r[0] for r in c.execute(
            "SELECT src FROM packets WHERE rx_utc > ? AND rf=1 AND lat IS NOT NULL AND igate IS NOT NULL "
            "GROUP BY src HAVING MAX(lat)-MIN(lat) > 0.004 OR MAX(lon)-MIN(lon) > 0.005", (start,))]
        for src in movers:
            rows = c.execute(
                "SELECT path, igate, lat, lon, info FROM packets WHERE src=? AND rx_utc > ? AND rf=1 AND lat IS NOT NULL AND igate IS NOT NULL",
                (src, start)).fetchall()
            alts = [int(m.group(1)) for r in rows if (m := ALT_RE.search(r[4] or ""))]
            alt = max(alts, default=0)
            air = alt > AIRBORNE_FT                # a balloon or aircraft: own board, not part of the drive boards
            for path, ig, lat, lon, _info in rows:
                if abs(lat) > 85 or abs(lon) >= 180:
                    continue
                dist = None
                used = [x for x in (path or "").split(",") if x.endswith("*") and not x.startswith(("TCPIP", "TCPXX"))]
                if not used:                       # heard by the iGate directly, no digipeater in between
                    pos = ig_position(ig)
                    if pos:
                        d = km_between(lat, lon, pos[0], pos[1])
                        if d <= (MAX_AIR_REACH_KM if air else MAX_REACH_KM):
                            dist = d
                g = grid4(lat, lon)
                if air:
                    add_air(air_all, src, ig, dist, alt)
                    if g:
                        add_air(air_grid[g], src, ig, dist, alt)
                    continue
                tile = tile16(lat, lon)
                add(all_acc, src, tile, ig, dist)
                if g:
                    add(grid_acc[g], src, tile, ig, dist)
                if src in apps:                    # the same numbers again, for the app users' own board
                    add(app_acc, src, tile, ig, dist)
                    if g:
                        add(app_grid[g], src, tile, ig, dist)
    age_days = (now - parse_time(oldest, now)).total_seconds() / 86400 if oldest else 0
    out = {"days": days, "updated": iso(now), "history_days": round(min(age_days, days), 1),
           "took_s": round(time.time() - t0, 2), "all": _board_view(all_acc),
           "grids": {g: _board_view(a) for g, a in grid_acc.items()},
           "app": _board_view(app_acc), "app_grids": {g: _board_view(a) for g, a in app_grid.items()},
           "air": _air_view(air_all), "air_grids": {g: _air_view(a) for g, a in air_grid.items()}}
    return out


def refresh_board(days):
    with _board_lock:                # one computation at a time, the server is small
        hit = _board_cache.get(days)
        if hit and time.time() - hit[0] < BOARD_TTL[days] - 5:
            return
        _board_cache[days] = (time.time(), compute_board(days))


def board_refresher():
    while True:
        for d in BOARD_DAYS:
            _timed("leaderboard", f"{d} d", refresh_board, d)
            time.sleep(5)
        time.sleep(60)


# ---------------------------------------------------------------- coverage map
def compute_coverage(days):
    """Map squares (web-mercator zoom 16, about 600 m) where an iGate heard a station on RF, over the last `days`.

    This is what APRS-IS shows, nothing more: a square exists only if a station was heard there and an iGate put it
    on the internet with a position. A missing square means nothing was reported, not that there is no coverage.
    Balloons and aircraft (altitude above AIRBORNE_FT) are left out, and so is a direct hit more than MAX_REACH_KM
    from the iGate that heard it (a likely bad position). Callsigns of the stations heard are not published, only
    counts; the iGates are listed with the position they beacon."""
    now = datetime.now(timezone.utc)
    start = iso(now - timedelta(days=days))
    t0 = time.time()
    tiles = {}                         # (x, y) -> [stations, iGates, direct hits, newest rx_utc]
    ig_tiles, ig_packets = defaultdict(set), Counter()
    stations = set()
    igpos = {}
    with db() as c:
        oldest = c.execute("SELECT MIN(rx_utc) FROM packets").fetchone()[0]

        def ig_position(call):
            if call not in igpos:
                r = c.execute("SELECT lat, lon FROM packets WHERE src=? AND lat IS NOT NULL ORDER BY rx_utc DESC LIMIT 1", (call,)).fetchone()
                igpos[call] = (r[0], r[1]) if r else None
            return igpos[call]

        air = set()
        for src, info in c.execute(
                "SELECT src, info FROM packets WHERE rx_utc > ? AND rf=1 AND lat IS NOT NULL AND igate IS NOT NULL AND info LIKE '%/A=%'", (start,)):
            m = ALT_RE.search(info or "")
            if m and int(m.group(1)) > AIRBORNE_FT:
                air.add(src)
        for rx, src, path, ig, lat, lon in c.execute(
                "SELECT rx_utc, src, path, igate, lat, lon FROM packets WHERE rx_utc > ? AND rf=1 AND lat IS NOT NULL AND igate IS NOT NULL", (start,)):
            if src in air or abs(lat) > 85 or abs(lon) >= 180:
                continue
            used = [x for x in (path or "").split(",") if x.endswith("*") and not x.startswith(("TCPIP", "TCPXX"))]
            if not used:                   # heard by the iGate directly
                pos = ig_position(ig)
                if pos and km_between(lat, lon, pos[0], pos[1]) > MAX_REACH_KM:
                    continue
            key = tile16(lat, lon)
            t = tiles.get(key)
            if t is None:
                t = tiles[key] = [set(), set(), 0, rx]
            t[0].add(src); t[1].add(ig)
            if not used:
                t[2] += 1
            if rx > t[3]:
                t[3] = rx
            stations.add(src)
            ig_tiles[ig].add(key); ig_packets[ig] += 1
        igates = []
        for ig, ts in sorted(ig_tiles.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:COVERAGE_MAX_IGATES]:
            pos = ig_position(ig)
            if pos and abs(pos[0]) <= 85 and abs(pos[1]) < 180:
                igates.append({"call": ig, "lat": round(pos[0], 4), "lon": round(pos[1], 4),
                               "squares": len(ts), "packets": ig_packets[ig]})
    rows = [[x, y, len(v[0]), len(v[1]), v[2], int(parse_time(v[3], now).timestamp())] for (x, y), v in tiles.items()]
    rows.sort(key=lambda r: (r[1], r[0]))
    age_days = (now - parse_time(oldest, now)).total_seconds() / 86400 if oldest else 0
    return {"days": days, "updated": iso(now), "history_days": round(min(age_days, days), 1), "zoom": 16,
            "took_s": round(time.time() - t0, 2), "stations": len(stations), "squares": len(rows),
            "columns": ["x", "y", "stations", "igates", "direct", "last"], "tiles": rows, "igates": igates}


def refresh_coverage(days):
    with _board_lock:                # shares the leaderboard's lock: one heavy computation at a time
        hit = _cov_cache.get(days)
        if hit and time.time() - hit[0] < COVERAGE_TTL[days] - 5:
            return
        _cov_cache[days] = (time.time(), compute_coverage(days))


def coverage_refresher():
    while True:
        for d in BOARD_DAYS:
            _timed("coverage", f"{d} d", refresh_coverage, d)
            time.sleep(5)
        time.sleep(60)


def coverage(q):
    try:
        days = int((q.get("days", ["7"])[0] or "7"))
    except ValueError:
        days = 0
    if days not in BOARD_DAYS:
        return 400, {"error": "days must be 7 or 30"}
    box = None
    raw = (q.get("bbox", [""])[0] or "").strip()
    if raw:
        try:
            w, s, e, n = (float(v) for v in raw.split(","))
        except ValueError:
            return 400, {"error": "bbox must be four numbers: west,south,east,north"}
        if not (-180 <= w < e <= 180 and -85 <= s < n <= 85):
            return 400, {"error": "bbox must be inside -180..180 and -85..85, west before east, south before north"}
        x0, y1 = tile16(s, w)
        x1, y0 = tile16(n, e)
        box = (x0, y0, x1, y1)
    hit = _cov_cache.get(days)
    if not hit:
        return 200, {"ready": False, "days": days}
    data = hit[1]
    tiles = data["tiles"]
    if box:
        tiles = [r for r in tiles if box[0] <= r[0] <= box[2] and box[1] <= r[1] <= box[3]]
    shown = len(tiles)
    truncated = shown > COVERAGE_MAX_TILES
    if truncated:                    # keep the squares seen by the most stations, in map order
        tiles = sorted(sorted(tiles, key=lambda r: (-r[2], -r[3], r[1], r[0]))[:COVERAGE_MAX_TILES], key=lambda r: (r[1], r[0]))
    out = {k: v for k, v in data.items() if k != "tiles"}
    out.update({"ready": True, "tiles": tiles, "in_view": shown, "truncated": truncated})
    if box:
        w, s, e, n = (float(v) for v in raw.split(","))
        out["igates"] = [g for g in data["igates"] if w <= g["lon"] <= e and s <= g["lat"] <= n]
    return 200, out


def top_of(view, key, field, extra=None):
    rows = []
    for i, r in enumerate(view[key][:BOARD_TOP], 1):
        row = {"rank": i, "call": r["call"], "value": r[field]}
        if extra and r.get(extra): row[extra] = r[extra]
        rows.append(row)
    return rows


def you_in(view, call):
    """This callsign's rank on each of the three lists, or None when no callsign was given."""
    if not call:
        return None
    you = {"call": call}
    for key, field in (("explorer", "squares"), ("reach", "reach_km"), ("igates", "igates")):
        for i, r in enumerate(view[key], 1):
            if r["call"] == call:
                you[key] = {"rank": i, "of": len(view[key]), "value": r[field]}
                break
    return you


def leaderboard(q):
    try:
        days = int((q.get("days", ["7"])[0] or "7"))
    except ValueError:
        days = 0
    if days not in BOARD_DAYS:
        return 400, {"error": "days must be 7 or 30"}
    grid = (q.get("grid", [""])[0] or "").strip().upper()[:4]
    if grid and not GRID_RE.match(grid):
        return 400, {"error": "grid must be a 4-character locator, like FN20"}
    call = (q.get("call", [""])[0] or "").strip().upper()
    if call and not CALL_RE.match(call):
        return 400, {"error": "call must be a callsign with optional SSID, like N0CALL-8"}
    hit = _board_cache.get(days)
    if not hit:
        return 200, {"ready": False, "days": days}
    data = hit[1]
    empty = {"stations": 0, "explorer": [], "reach": [], "igates": []}
    view = data["grids"].get(grid, empty) if grid else data["all"]
    you = you_in(view, call)
    aview = data["app_grids"].get(grid, empty) if grid else data["app"]
    app_out = {"stations": aview["stations"], "explorer": top_of(aview, "explorer", "squares"),
               "reach": top_of(aview, "reach", "reach_km", "reach_igate"), "igates": top_of(aview, "igates", "igates"),
               "you": you_in(aview, call)}
    air_rows = data["air_grids"].get(grid, []) if grid else data["air"]
    air = [{"rank": i, "call": r["call"], "value": r["reach_km"], "reach_igate": r["reach_igate"], "alt_ft": r["alt_ft"]}
           for i, r in enumerate(air_rows[:BOARD_TOP], 1)]
    return 200, {"ready": True, "days": days, "scope": grid or "all", "updated": data["updated"], "air": air, "app": app_out,
                 "history_days": data["history_days"], "stations": view["stations"],
                 "explorer": top_of(view, "explorer", "squares"), "reach": top_of(view, "reach", "reach_km", "reach_igate"),
                 "igates": top_of(view, "igates", "igates"), "you": you}


KNOWN_PATHS = {"/v1/health", "/v1/heard", "/v1/stats", "/v1/leaderboard", "/v1/coverage"}


def parse_iso(t):
    return datetime.fromisoformat(t)


class Handler(BaseHTTPRequestHandler):
    server_version = VERSION
    sys_version = ""

    def cors(self):
        origin = self.headers.get("Origin", "")
        if origin in ORIGINS or origin.startswith("http://127.0.0.1") or origin.startswith("http://localhost"):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def reply(self, code, obj):
        self._status = code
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
        t0 = time.time()
        self._status, self._call, self._n, self._span = 500, None, None, None
        try:
            if u.path == "/v1/health":
                self.reply(*health())
            elif u.path == "/v1/heard":
                q = parse_qs(u.query)
                code, body = heard(q)
                self.reply(code, body)
                if code == 200:
                    self._call, self._n = body["call"], len(body["packets"])
                    self._span = int((parse_iso(body["until"]) - parse_iso(body["since"])).total_seconds())
                    if self.headers.get("Origin", "") in ORIGINS:   # asked by the app on loraaprs.io
                        record_usage(body["call"])
            elif u.path == "/v1/stats":
                self.reply(*stats(parse_qs(u.query)))
            elif u.path == "/v1/leaderboard":
                self.reply(*leaderboard(parse_qs(u.query)))
            elif u.path == "/v1/coverage":
                self.reply(*coverage(parse_qs(u.query)))
            else:
                self.reply(404, {"error": "not found"})
        except sqlite3.Error as e:
            self.reply(503, {"ok": False, "error": f"database: {e}"})
            opslog.event("api", "error", f"{u.path}: database: {e}")
        except Exception as e:                        # a bug: say so in the log, tell the caller plainly
            self.reply(500, {"ok": False, "error": "internal error"})
            opslog.event("api", "error", f"{u.path}: {type(e).__name__}: {e}")
        finally:
            if u.path in KNOWN_PATHS:                 # unknown paths (scanners) are not worth a row
                opslog.request(u.path, self._status, (time.time() - t0) * 1000, self._call, self._n, self._span)

    def log_message(self, fmt, *args):
        pass   # keep the journal quiet; Cloudflare keeps request logs


if __name__ == "__main__":
    print(f"{VERSION} on {HOST}:{PORT}, db {DB}", flush=True)
    threading.Thread(target=stats_refresher, daemon=True).start()
    threading.Thread(target=board_refresher, daemon=True).start()
    threading.Thread(target=coverage_refresher, daemon=True).start()
    threading.Thread(target=opslog.pruner, daemon=True).start()
    opslog.event("api", "info", f"started {VERSION}")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
