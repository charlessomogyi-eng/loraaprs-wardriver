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
  POST /v1/drive                    squares an app user chose to share (see shared.py)
  GET /v1/coverage?days=7&bbox=W,S,E,N
                                    map squares (zoom 16) where an iGate heard a station on RF, over the last 7 or 30
                                    days (or days=all: since records began), the iGates that did the hearing, and the squares app
                                    users shared (shared_green, red); bbox is optional.
                                    With src=app only the shared squares are returned, as both maps do
  GET /v1/live?since=N              every station heard with a position in the last 24 hours, for the live map; with since
                                    (the "next" of the last answer) only the stations heard after that
"""
import contextlib
import gzip
import heapq
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import live
import opslog
import rollup
import sdwatch
import shared
import signals
from rollup import AIRBORNE_FT, MAX_AIR_REACH_KM, MAX_REACH_KM, km_between, skip_own_igate, tile16, used_hops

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
LOCAL_RE = re.compile(r"^http://(127\.0\.0\.1|localhost)(:\d+)?$")    # a copy of the page running on the developer's own machine
GRID_RE = re.compile(r"^[A-R]{2}[0-9]{2}$")
STATS_HOURS = (1, 6, 24)
STATS_TTL = 300                      # seconds between background refreshes
_stats_cache, _stats_lock = {}, threading.Lock()
BOARD_DAYS = (7, 30)
BOARD_TTL = {7: 1800, 30: 10800}     # seconds between background refreshes
BOARD_TOP = 20
MIN_SQUARES = 2                      # a station needs this many map squares to be ranked
_board_cache, _board_lock = {}, threading.Lock()
COVERAGE_DAYS = (7, 30, "all")
COVERAGE_TTL = {7: 900, 30: 3600, "all": 3600}    # seconds between background refreshes of the coverage map data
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
                                  f"packets_last_{STALE_MIN}_min": recent, "db_mb": round(size / 1e6, 1), "refresh_age_s": refresh_ages()}


STARTED = time.time()


def refresh_ages():
    """Seconds since each background job last finished (since the start, if it never has), so the monitor can see one that is stuck."""
    done = {"live": _live.done, "stats": min((_stats_cache[h][0] if h in _stats_cache else 0) for h in STATS_HOURS)}
    for name, cache in (("leaderboard", _board_cache), ("coverage", _cov_cache)):
        for d in BOARD_DAYS:
            done[f"{name}_{d}d"] = cache[d][0] if d in cache else 0
    return {k: int(time.time() - (v or STARTED)) for k, v in done.items()}


WATCH_EVERY_S = 20


def watchdog(url):
    """Ask this API for its own health and tell systemd when an answer comes. If the API hangs, the messages stop and systemd restarts it
    (WatchdogSec in the unit). Any answer counts, also a 503: a restart does not bring packets back."""
    while True:
        try:
            urllib.request.urlopen(url, timeout=15).close()
            sdwatch.notify("WATCHDOG=1")
        except urllib.error.HTTPError:
            sdwatch.notify("WATCHDOG=1")
        except OSError as e:
            print("watchdog: the API did not answer itself:", e, flush=True)
        time.sleep(WATCH_EVERY_S)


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
            "SELECT rx_utc, q, igate, rf, lat, lon, info, path FROM packets WHERE src=? AND rx_utc BETWEEN ? AND ? ORDER BY rx_utc LIMIT ?",
            (call, iso(since), iso(until), MAX_ROWS)).fetchall()
    packets = [dict(r) for r in rows]
    for p in packets:
        p["direct"] = bool(p["rf"]) and not used_hops(p.pop("path"))
    add_signals(packets, signals.lookup(call, since.timestamp() - 60, until.timestamp() + 60))
    gates = rollup.positions({p["igate"] for p in packets if p["rf"] and p["igate"]})
    return 200, {"call": call, "since": iso(since), "until": iso(until), "packets": packets, "igates": gates}


def add_signals(packets, rows):
    """Put the signal strength on the packet it belongs to: same iGate, same text, within a minute. The two connections can
    see different iGates win the race for one packet, so a signal row that matches nothing is a hearing of its own."""
    when = [datetime.fromisoformat(p["rx_utc"]).timestamp() for p in packets]
    for t, igate, direct, rssi, snr, info in rows:
        near = [(abs(w - t), i) for i, w in enumerate(when)
                if abs(w - t) <= 60 and packets[i]["igate"] == igate and packets[i]["info"] == info and "rssi" not in packets[i]]
        if near:
            packets[min(near)[1]].update(rssi=rssi, snr=snr)
        else:
            packets.append({"rx_utc": iso(datetime.fromtimestamp(t, timezone.utc)), "q": "qAR", "igate": igate, "rf": 1, "lat": None,
                            "lon": None, "info": info, "direct": bool(direct), "rssi": rssi, "snr": snr})
            when.append(t)
    packets.sort(key=lambda p: p["rx_utc"])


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
            used = used_hops(path)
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
            try:
                with contextlib.closing(rollup.connect(readonly=True)) as r:
                    new = [x[0] for x in r.execute("SELECT src FROM stations WHERE first > ? ORDER BY first DESC LIMIT 50", (int(start.timestamp()),))]
            except sqlite3.Error:
                pass                 # the summary is still being built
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
def _rank(rows, key, minimum):
    """Sorted copy: best first, ties broken by callsign so the order is stable."""
    return sorted((r for r in rows if r[key] >= minimum), key=lambda r: (-r[key], r["call"]))


def _board_view(rows):
    return {"stations": len(rows),
            "explorer": _rank(rows, "squares", MIN_SQUARES),
            "reach": _rank(rows, "reach_km", 0.1),
            "igates": _rank(rows, "igates", 2)}


def _best_reach(hits):
    """One odd position (a GPS jump, a wrong iGate location) must not win: an iGate has to have heard the station directly
    at least twice, and the second-longest of those hits counts."""
    return max(((sorted(h)[-2], ig) for ig, h in hits.items() if len(h) >= 2), default=(0.0, None))


def compute_board(days):
    """Over the last `days`, for stations that moved: map squares heard, farthest direct hit, iGates reached.

    Only packets an iGate heard on RF (and so put on APRS-IS with a position) can be counted. Stations that never moved more
    than about 500 m are left out, which removes iGates and fixed stations. The app users' board (callsigns in the
    usage log) uses the same numbers but ranks only people who have used the phone app. Stations that reported an
    altitude above AIRBORNE_FT are balloons or aircraft: they get their own board (farthest direct hit).
    It reads the running summary (rollup.py), one station at a time, so memory stays small however long the history is."""
    rollup.catch_up(DB, pause=0.02)
    now = datetime.now(timezone.utc)
    start = int((now - timedelta(days=days)).timestamp())
    day0 = (now - timedelta(days=days)).strftime("%Y-%m-%d")
    t0 = time.time()
    apps = app_calls()                                 # callsigns that have used the phone app
    all_rows, grid_rows, app_rows, app_grid = [], defaultdict(list), [], defaultdict(list)
    air_all, air_grid = [], defaultdict(list)

    def finish(src, rows):
        """rows: (iGate, x, y, direct packets, lat, lon) of one station"""
        alt = alts.get(src, 0)
        air = alt > AIRBORNE_FT
        whole, by_grid = [set(), set(), {}], defaultdict(lambda: [set(), set(), {}])       # squares, iGates, direct hits per iGate
        for ig, x, y, direct, lat, lon in rows:
            g = grid4(lat, lon)
            parts = [whole] + ([by_grid[g]] if g else [])
            dist = []
            if direct and ig in pos:
                d = km_between(lat, lon, *pos[ig])
                if d <= (MAX_AIR_REACH_KM if air else MAX_REACH_KM):
                    dist = [d] * min(direct, 2)
            for a in parts:
                a[0].add((x, y)); a[1].add(ig)
                if dist:
                    a[2].setdefault(ig, []).extend(dist)

        def row(a):
            reach, ig = _best_reach(a[2])
            r = {"call": src, "reach_km": round(reach, 1), "reach_igate": ig}
            r.update({"alt_ft": alt} if air else {"squares": len(a[0]), "igates": len(a[1])})
            return r

        (air_all if air else all_rows).append(row(whole))
        for g, a in by_grid.items():
            (air_grid if air else grid_rows)[g].append(row(a))
        if src in apps and not air:                    # the same numbers again, for the app users' own board
            app_rows.append(row(whole))
            for g, a in by_grid.items():
                app_grid[g].append(row(a))

    with contextlib.closing(rollup.connect(readonly=True)) as c:
        pos = {r[0]: (r[1], r[2]) for r in c.execute("SELECT src, lat, lon FROM stations WHERE lat IS NOT NULL")}
        alts = {r[0]: r[1] for r in c.execute("SELECT src, alt FROM stations WHERE alt > ?", (AIRBORNE_FT,))}
        skip_own_igate(c)
        cur, rows = None, []
        for src, *r in c.execute(
                "SELECT src, ig, x, y, SUM(direct), lat, lon FROM hits WHERE day >= ? AND last > ? AND NOT own_far(src, ig, direct, lat, lon) AND src IN ("
                "SELECT src FROM hits WHERE day >= ? AND last > ? GROUP BY src HAVING MAX(lat)-MIN(lat) > 0.004 OR MAX(lon)-MIN(lon) > 0.005) "
                "GROUP BY src, ig, x, y ORDER BY src", (day0, start, day0, start)):
            if src != cur:
                if rows:
                    finish(cur, rows)
                cur, rows = src, []
            rows.append(r)
        if rows:
            finish(cur, rows)
    age = history_days(days)
    return {"days": days, "updated": iso(now), "history_days": age, "took_s": round(time.time() - t0, 2), "all": _board_view(all_rows),
            "grids": {g: _board_view(a) for g, a in grid_rows.items()},
            "app": _board_view(app_rows), "app_grids": {g: _board_view(a) for g, a in app_grid.items()},
            "air": _rank(air_all, "reach_km", 0.1), "air_grids": {g: _rank(a, "reach_km", 0.1) for g, a in air_grid.items()}}


def history_days(limit):
    now = datetime.now(timezone.utc)
    with db() as c:
        oldest = c.execute("SELECT MIN(rx_utc) FROM packets").fetchone()[0]
    return round(min((now - parse_time(oldest, now)).total_seconds() / 86400, limit), 1) if oldest else 0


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
COV_COLS = ["x", "y", "stations", "igates", "direct", "last"]


def compute_coverage(days):
    """Map squares (web-mercator zoom 16, about 600 m) where an iGate heard a station on RF, over the last `days`.

    This is what APRS-IS shows, nothing more: a square exists only if a station was heard there and an iGate put it
    on the internet with a position. A missing square means nothing was reported, not that there is no coverage.
    Balloons and aircraft (altitude above AIRBORNE_FT) are left out, and so is a direct hit more than MAX_REACH_KM
    from the iGate that heard it (a likely bad position). Callsigns of the stations heard are not published, only
    counts; the iGates are listed with the position they beacon. The squares are kept as one flat list of numbers,
    in map order (y, then x), which takes a small fraction of the memory of one object per square."""
    rollup.catch_up(DB, pause=0.02)
    now = datetime.now(timezone.utc)
    t0 = time.time()
    if days == "all":
        return _compute_ever(now, t0)
    where = "day >= ? AND last > ? AND src NOT IN (SELECT src FROM stations WHERE alt > ?) AND NOT own_far(src, ig, direct, lat, lon)"
    args = ((now - timedelta(days=days)).strftime("%Y-%m-%d"), int((now - timedelta(days=days)).timestamp()), AIRBORNE_FT)
    flat = array("q")
    with contextlib.closing(rollup.connect(readonly=True)) as c:
        skip_own_igate(c)
        for r in c.execute(f"SELECT x, y, COUNT(DISTINCT src), COUNT(DISTINCT ig), SUM(direct), MAX(last) FROM hits WHERE {where} "
                           "GROUP BY y, x ORDER BY y, x", args):
            flat.extend(r)
        stations = c.execute(f"SELECT COUNT(DISTINCT src) FROM hits WHERE {where}", args).fetchone()[0]
        igates = [{"call": ig, "lat": round(lat, 4), "lon": round(lon, 4), "squares": sq, "packets": n} for ig, sq, n, lat, lon in c.execute(
            f"SELECT g.ig, g.sq, g.n, s.lat, s.lon FROM (SELECT ig, COUNT(DISTINCT x * 65536 + y) sq, SUM(n) n FROM hits WHERE {where} GROUP BY ig) g "
            "JOIN stations s ON s.src = g.ig WHERE s.lat IS NOT NULL AND ABS(s.lat) <= 85 AND ABS(s.lon) < 180 ORDER BY g.sq DESC, g.ig", args)]
    return {"days": days, "updated": iso(now), "history_days": history_days(days), "zoom": 16,
            "took_s": round(time.time() - t0, 2), "stations": stations, "squares": len(flat) // 6,
            "columns": COV_COLS, "tiles": flat, "ys": flat[1::6], "have": _have(flat), "igates": igates}


def _have(flat):
    return {flat[i] << 16 | flat[i + 1] for i in range(0, len(flat), 6)}


def _compute_ever(now, t0):
    """Every square ever heard. Station counts are not kept that long, so that column is 0."""
    flat = array("q")
    with contextlib.closing(rollup.connect(readonly=True)) as c:
        for r in c.execute("SELECT x, y, 0, COUNT(*), SUM(direct), MAX(last) FROM ever GROUP BY y, x ORDER BY y, x"):
            flat.extend(r)
        first = c.execute("SELECT MIN(first) FROM ever").fetchone()[0]
        igates = [{"call": ig, "lat": round(lat, 4), "lon": round(lon, 4), "squares": sq, "packets": n} for ig, sq, n, lat, lon in c.execute(
            "SELECT g.ig, g.sq, g.n, s.lat, s.lon FROM (SELECT ig, COUNT(*) sq, SUM(n) n FROM ever GROUP BY ig) g "
            "JOIN stations s ON s.src = g.ig WHERE s.lat IS NOT NULL AND ABS(s.lat) <= 85 AND ABS(s.lon) < 180 ORDER BY g.sq DESC, g.ig")]
    return {"days": "all", "updated": iso(now), "history_days": round((now.timestamp() - first) / 86400, 1) if first else 0,
            "since": first, "zoom": 16, "took_s": round(time.time() - t0, 2), "stations": None, "squares": len(flat) // 6,
            "columns": COV_COLS, "tiles": flat, "ys": flat[1::6], "have": _have(flat), "igates": igates}


def refresh_coverage(days):
    with _board_lock:                # shares the leaderboard's lock: one heavy computation at a time
        hit = _cov_cache.get(days)
        if hit and time.time() - hit[0] < COVERAGE_TTL[days] - 5:
            return
        _cov_cache[days] = (time.time(), compute_coverage(days))


def coverage_refresher():
    while True:
        for d in COVERAGE_DAYS:
            _timed("coverage", f"{d} d", refresh_coverage, d)
            time.sleep(5)
        time.sleep(60)


def coverage(q):
    raw_days = q.get("days", ["7"])[0] or "7"
    try:
        days = "all" if raw_days == "all" else int(raw_days)
    except ValueError:
        days = 0
    if days not in COVERAGE_DAYS:
        return 400, {"error": "days must be 7, 30 or all"}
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
    flat, ys = data["tiles"], data["ys"]
    lo, hi = (bisect_left(ys, box[1]), bisect_right(ys, box[3])) if box else (0, len(ys))
    idx = [i for i in range(lo, hi) if box[0] <= flat[i * 6] <= box[2]] if box else range(lo, hi)
    shown = len(idx)
    truncated = shown > COVERAGE_MAX_TILES
    if truncated:                    # keep the squares seen by the most stations, in map order
        idx = sorted(heapq.nsmallest(COVERAGE_MAX_TILES, idx, key=lambda i: (-flat[i * 6 + 2], -flat[i * 6 + 5], i)))
    out = {k: v for k, v in data.items() if k not in ("tiles", "ys", "have")}
    out.update({"ready": True, "tiles": [list(flat[i * 6:i * 6 + 6]) for i in idx], "in_view": shown, "truncated": truncated})
    gates = data["igates"]
    if box:                          # first the ones in view, then the limit: otherwise only the world's busiest are ever listed
        w, s, e, n = (float(v) for v in raw.split(","))
        gates = [g for g in gates if w <= g["lon"] <= e and s <= g["lat"] <= n]
    out["igates"] = gates[:COVERAGE_MAX_IGATES]
    since = 0 if days == "all" else int(time.time()) - days * 86400
    app_only = q.get("src", [""])[0] == "app"          # what both maps ask for: only what app drivers shared
    if app_only:
        out.update({"tiles": [], "in_view": 0, "truncated": False})
    out["shared_green"], out["red"] = shared.squares(since, box, set() if app_only else data["have"])
    return 200, out


def share_drive(raw):
    """Body of POST /v1/drive: {"drive": random id, "squares": [[x, y, heard, day], ...]}. Anonymous: no callsign."""
    try:
        d = json.loads(raw)
        drive = str(d["drive"])
        if not shared.DRIVE_RE.match(drive):
            raise ValueError("bad drive id")
        squares = shared.parse_squares(d["squares"])
    except (ValueError, KeyError, TypeError, RecursionError) as e:
        return 400, {"error": f"bad upload: {e}"}
    if not shared.save(drive, squares):
        return 507, {"error": "no room for more shared squares"}
    return 200, {"ok": True, "squares": len(squares)}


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


# ---------------------------------------------------------------- live map
_live = live.Live(DB)


def live_refresher():
    while True:
        _timed("live", "24 h", lambda _: _live.update(), None)
        time.sleep(live.EVERY_S)


def live_map(q):
    try:
        since = int(q.get("since", ["0"])[0] or "0")
    except ValueError:
        return 400, {"error": "since must be a number"}
    return 200, _live.answer(since)


_nodes = [0.0, None]                                 # when it was read, the answer


def nodes():
    """For the RF planner's map: known LoRa APRS iGates and digipeaters. Read at most once a minute."""
    if time.time() - _nodes[0] > 60 or not _nodes[1]["nodes"]:
        _nodes[:] = [time.time(), {"updated": iso(datetime.now(timezone.utc)), "days": rollup.NODE_DAYS, "nodes": rollup.node_list()}]
    return 200, _nodes[1]


KNOWN_PATHS = {"/v1/health", "/v1/heard", "/v1/stats", "/v1/leaderboard", "/v1/coverage", "/v1/live", "/v1/nodes", "/v1/drive"}


def parse_iso(t):
    return datetime.fromisoformat(t)


class Handler(BaseHTTPRequestHandler):
    server_version = VERSION
    sys_version = ""
    timeout = 60                     # a connection that goes silent must not hold a thread for ever

    def cors(self):
        origin = self.headers.get("Origin", "")
        if origin in ORIGINS or LOCAL_RE.match(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def reply(self, code, obj):
        self._status = code
        body = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        if len(body) > 20000 and "gzip" in self.headers.get("Accept-Encoding", ""):
            body = gzip.compress(body, 4)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.cors()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        """Uptime monitors often ask with HEAD: same answer as GET, without the body."""
        self.do_GET()

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_POST(self):
        u = urlparse(self.path)
        t0 = time.time()
        self._status = 500
        try:
            size = int(self.headers.get("Content-Length") or -1)
            address = self.headers.get("CF-Connecting-IP") or self.client_address[0]
            if u.path != "/v1/drive":
                self.reply(404, {"error": "not found"})
            elif self.headers.get("Origin", "") not in ORIGINS and not LOCAL_RE.match(self.headers.get("Origin", "")):
                self.reply(403, {"error": "only the app can share a drive"})
            elif not 0 < size <= shared.MAX_BODY:
                self.reply(413, {"error": "upload too large"})
            elif shared.too_many(address):
                self.reply(429, {"error": "too many uploads, try again later"})
            else:
                self.reply(*share_drive(self.rfile.read(size)))
        except sqlite3.Error as e:
            self.reply(503, {"ok": False, "error": f"database: {e}"})
            opslog.event("api", "error", f"{u.path}: database: {e}")
        except Exception as e:
            self.reply(500, {"ok": False, "error": "internal error"})
            opslog.event("api", "error", f"{u.path}: {type(e).__name__}: {e}")
        finally:
            if u.path == "/v1/drive":
                opslog.request(u.path, self._status, (time.time() - t0) * 1000, None, None, None)

    def do_GET(self):
        u = urlparse(self.path)
        t0 = time.time()
        self._status, self._call, self._n, self._span = 500, None, None, None
        self._quiet = False
        try:
            if u.path == "/v1/health":
                self._quiet = self.headers.get("User-Agent", "").startswith("Python-urllib")      # our own watchdog, every 20 s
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
            elif u.path == "/v1/nodes":
                self.reply(*nodes())
            elif u.path == "/v1/live":
                self.reply(*live_map(parse_qs(u.query)))
            else:
                self.reply(404, {"error": "not found"})
        except sqlite3.Error as e:
            self.reply(503, {"ok": False, "error": f"database: {e}"})
            opslog.event("api", "error", f"{u.path}: database: {e}")
        except Exception as e:                        # a bug: say so in the log, tell the caller plainly
            self.reply(500, {"ok": False, "error": "internal error"})
            opslog.event("api", "error", f"{u.path}: {type(e).__name__}: {e}")
        finally:
            polling = u.path == "/v1/live" and "since=" in u.query and self._status == 200     # an open live map asks every few seconds
            if u.path in KNOWN_PATHS and not polling and not (self._quiet and self._status == 200):                 # unknown paths (scanners) are not worth a row
                opslog.request(u.path, self._status, (time.time() - t0) * 1000, self._call, self._n, self._span)

    def log_message(self, fmt, *args):
        pass   # keep the journal quiet; Cloudflare keeps request logs


if __name__ == "__main__":
    print(f"{VERSION} on {HOST}:{PORT}, db {DB}", flush=True)
    threading.Thread(target=stats_refresher, daemon=True).start()
    threading.Thread(target=board_refresher, daemon=True).start()
    threading.Thread(target=coverage_refresher, daemon=True).start()
    threading.Thread(target=live_refresher, daemon=True).start()
    threading.Thread(target=opslog.pruner, daemon=True).start()
    opslog.event("api", "info", f"started {VERSION}")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    sdwatch.notify("READY=1")
    threading.Thread(target=watchdog, args=(f"http://{HOST}:{PORT}/v1/health",), daemon=True).start()
    server.serve_forever()
