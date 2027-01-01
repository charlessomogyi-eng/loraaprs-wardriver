#!/usr/bin/env python3
"""LoRa APRS Wardriver: running summary of the packet database, for the leaderboard and the coverage map.

Counting a month of packets again and again would take longer every day and more memory than a small server has. So each
packet is counted once, soon after it arrives, into three small tables in rollup.db (next to the packet database):

  hits      one row per station, day, iGate and map square (web-mercator zoom 16) where that iGate heard that station on RF
  stations  every station: first and last time heard, last position, highest altitude reported
  daily     one row per complete UTC day: packets, stations, iGates and squares (kept forever, so growth can be shown)

  ever      every square an iGate has heard anything in, kept for good (without station callsigns)

Deleting rollup.db loses the squares older than the packets kept; the daily backup holds them. Python 3 standard library only.
"""
import math
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone

ROLLUP_DB = os.environ.get("ROLLUP_DB") or os.path.join(
    os.path.dirname(os.environ.get("WARDRIVER_DB", "/var/lib/loraaprs-wardriver/packets.db")) or ".", "rollup.db")
KEEP_DAYS = float(os.environ.get("WARDRIVER_KEEP_DAYS", "30"))
CHUNK = 20000
AIRBORNE_FT = 16000                 # a station that ever reports more than this altitude is a balloon or aircraft, not a drive
MAX_REACH_KM = 200                  # a longer "direct" hit is ignored as a likely error
MAX_AIR_REACH_KM = 900              # balloons see much farther: about 480 km to the horizon from 44,000 ft
OWN_IGATE_KM = 10                   # farther than this, a direct hit by an iGate with the sender's own callsign is not counted
ALT_RE = re.compile(r"/A=(-?\d{6})")      # altitude in feet, as in /A=044446
# Destination calls ("tocalls") of LoRa APRS iGate and digipeater firmware, from github.com/aprsorg/aprs-deviceid
IGATE_TOCALLS = ("APLRG", "APLDG", "APLHB9", "APLHT1", "APLIF", "APLRS", "APLXY1")
DIGI_TOCALLS = ("APLDI", "APLDL", "APLG", "APLHI", "APLP0", "APLPIK", "APLU0", "APLULD")
NODE_DAYS = 7                       # a node is listed on the planner map if seen in this many days

SCHEMA = """
CREATE TABLE IF NOT EXISTS hits (
  src TEXT NOT NULL, day TEXT NOT NULL, ig TEXT NOT NULL, x INTEGER NOT NULL, y INTEGER NOT NULL,
  n      INTEGER NOT NULL,     -- packets
  direct INTEGER NOT NULL,     -- of those, heard by the iGate with no digipeater in between
  last   INTEGER NOT NULL,     -- newest, epoch seconds
  lat REAL NOT NULL, lon REAL NOT NULL,   -- newest position, of a direct packet if there was one
  PRIMARY KEY (src, day, ig, x, y)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ever (   -- squares heard, kept for good: no station callsign, and older than hits can reach
  x INTEGER NOT NULL, y INTEGER NOT NULL, ig TEXT NOT NULL,
  n INTEGER NOT NULL, direct INTEGER NOT NULL, first INTEGER NOT NULL, last INTEGER NOT NULL,
  PRIMARY KEY (x, y, ig)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS stations (
  src TEXT PRIMARY KEY, first INTEGER NOT NULL, last INTEGER NOT NULL, lat REAL, lon REAL, alt INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS stations_first ON stations (first);
CREATE TABLE IF NOT EXISTS daily (day TEXT PRIMARY KEY, packets INTEGER, rf INTEGER, stations INTEGER, igates INTEGER, squares INTEGER);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS nodes (src TEXT PRIMARY KEY, igate INTEGER NOT NULL, last INTEGER NOT NULL) WITHOUT ROWID;
"""


def tile16(lat, lon):
    """Web-mercator tile at zoom 16: the same map squares the phone page colors."""
    n = 1 << 16
    lr = math.radians(lat)
    return int((lon + 180) / 360 * n), int((1 - math.log(math.tan(lr) + 1 / math.cos(lr)) / math.pi) / 2 * n)


def km_between(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 12742 * math.asin(math.sqrt(a))


def skip_own_igate(c):
    """Add own_far(src, ig, direct, lat, lon) to this connection, for queries on hits.

    An iGate carried along with the tracker would hear every beacon and paint the map green. So a direct hit by an iGate
    with the sender's own callsign counts only near the position that iGate reports (a LoRa iGate usually reports the
    fixed one from its settings, wherever it is). Digipeated packets and other people's iGates are not affected."""
    pos = {}

    def own_far(src, ig, direct, lat, lon):
        if not direct or src.split("-")[0] != ig.split("-")[0]:
            return 0
        if ig not in pos:
            pos[ig] = c.execute("SELECT lat, lon FROM stations WHERE src=?", (ig,)).fetchone()
        g = pos[ig]
        return int(bool(g) and g[0] is not None and km_between(lat, lon, g[0], g[1]) > OWN_IGATE_KM)

    c.create_function("own_far", 5, own_far)


def used_hops(path):
    """Digipeaters that repeated the packet. TCPIP*/TCPXX* mark internet-originated packets, not a digipeater."""
    return [x[:-1] for x in (path or "").split(",") if x.endswith("*") and not x.startswith(("TCPIP", "TCPXX"))]


def connect(readonly=False):
    if readonly:
        c = sqlite3.connect(f"file:{ROLLUP_DB}?mode=ro", uri=True, timeout=10)
    else:
        c = sqlite3.connect(ROLLUP_DB, timeout=10)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.executescript(SCHEMA)
    c.execute("PRAGMA cache_size=-16000")
    return c


def _node(nodes, call, igate, t):
    """Remember an iGate (1) or digipeater (0): an iGate stays an iGate."""
    n = nodes.setdefault(call, [0, 0])
    n[0] = max(n[0], igate)
    n[1] = max(n[1], t)


def _kind(dst):
    """1 for iGate firmware, 0 for digipeater firmware, None for anything else."""
    return 1 if dst.startswith(IGATE_TOCALLS) else 0 if dst.startswith(DIGI_TOCALLS) else None


def _save_nodes(out, nodes):
    out.executemany("INSERT INTO nodes VALUES (?,?,?) ON CONFLICT(src) DO UPDATE SET igate=MAX(igate, excluded.igate), "
                    "last=MAX(last, excluded.last)", [(k, *v) for k, v in nodes.items()])


def _fill_nodes(src, out):
    """Once, when the node list is new: fill it from the packets already kept."""
    if out.execute("SELECT 1 FROM meta WHERE k='nodes_filled'").fetchone():
        return
    since = (datetime.now(timezone.utc) - timedelta(days=NODE_DAYS)).strftime("%Y-%m-%d")
    nodes = {}
    for call, dst, ig, rf, rx in src.execute(
            "SELECT src, dst, CASE WHEN rf THEN igate END, rf, MAX(rx_utc) FROM packets WHERE rx_utc >= ? GROUP BY 1, 2, 3, 4", (since,)):
        t = int(datetime.fromisoformat(rx).timestamp())
        if _kind(dst) is not None:
            _node(nodes, call, _kind(dst), t)
        if ig:
            _node(nodes, ig, 1, t)
    _save_nodes(out, nodes)
    out.execute("INSERT INTO meta VALUES ('nodes_filled', '1')")
    out.commit()


def node_list():
    """LoRa APRS iGates and digipeaters seen lately, at the position each one beacons. Never raises."""
    try:
        c = connect(readonly=True)
        try:
            rows = c.execute("SELECT n.src, n.igate, s.lat, s.lon, n.last FROM nodes n JOIN stations s ON s.src = n.src "
                             "WHERE n.last > ? AND s.lat IS NOT NULL AND ABS(s.lat) <= 85 AND ABS(s.lon) < 180 ORDER BY n.src",
                             (int(time.time() - NODE_DAYS * 86400),)).fetchall()
        finally:
            c.close()
    except sqlite3.Error:
        return []
    return [{"call": call, "type": "igate" if ig else "digi", "lat": round(lat, 4), "lon": round(lon, 4), "last": last}
            for call, ig, lat, lon, last in rows]


EVER_UPSERT = ("ON CONFLICT(x, y, ig) DO UPDATE SET n=n+excluded.n, direct=direct+excluded.direct, "
               "first=MIN(first, excluded.first), last=MAX(last, excluded.last)")


def _fill_ever(out):
    """Once, when the permanent squares are new: fill them from the days still kept. Must run before counting more."""
    if out.execute("SELECT 1 FROM meta WHERE k='ever_filled'").fetchone():
        return
    skip_own_igate(out)
    out.execute("INSERT INTO ever SELECT x, y, ig, SUM(n), SUM(direct), MIN(last), MAX(last) FROM hits "
                "WHERE src NOT IN (SELECT src FROM stations WHERE alt > ?) AND NOT own_far(src, ig, direct, lat, lon) "
                "GROUP BY x, y, ig " + EVER_UPSERT, (AIRBORNE_FT,))
    out.execute("INSERT INTO meta VALUES ('ever_filled', '1')")
    out.commit()


def catch_up(packets_db, pause=0.0):
    """Count the packets that arrived since the last call. Returns how many were read. Safe to stop at any point:
    each chunk and the place reached are saved together."""
    done = 0
    src = sqlite3.connect(f"file:{packets_db}?mode=ro", uri=True, timeout=10)
    out = connect()
    try:
        _fill_ever(out)
        row = out.execute("SELECT v FROM meta WHERE k='last_id'").fetchone()
        last_id = int(row[0]) if row else 0
        top = src.execute("SELECT MAX(id) FROM packets").fetchone()[0] or 0
        if top < last_id:                              # a new packet database: its numbers start again
            last_id = 0
        while True:
            rows = src.execute("SELECT id, rx_utc, src, path, igate, rf, lat, lon, info, dst FROM packets WHERE id > ? ORDER BY id LIMIT ?",
                               (last_id, CHUNK)).fetchall()
            if not rows:
                break
            _count(out, rows)
            last_id = rows[-1][0]
            out.execute("INSERT INTO meta VALUES ('last_id', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (str(last_id),))
            out.commit()
            done += len(rows)
            if len(rows) < CHUNK:
                break
            time.sleep(pause)
        _fill_nodes(src, out)
        _daily(src, out)
        _prune(out)
    finally:
        src.close()
        out.close()
    return done


def _count(out, rows):
    st = {}                                            # src -> [first, last, lat, lon, alt]
    nodes = {}
    for _id, rx, call, _path, ig, rf, lat, lon, info, dst in rows:
        t = int(datetime.fromisoformat(rx).timestamp())
        if _kind(dst) is not None:
            _node(nodes, call, _kind(dst), t)
        if rf and ig:
            _node(nodes, ig, 1, t)
        s = st.get(call)
        if s is None:
            s = st[call] = [t, t, None, None, 0]
        s[0] = min(s[0], t)
        s[1] = max(s[1], t)
        if lat is not None:
            s[2], s[3] = lat, lon
        if info and "/A=" in info:
            m = ALT_RE.search(info)
            if m:
                s[4] = max(s[4], int(m.group(1)))
    out.executemany(
        "INSERT INTO stations VALUES (?,?,?,?,?,?) ON CONFLICT(src) DO UPDATE SET first=MIN(first, excluded.first), "
        "last=MAX(last, excluded.last), lat=COALESCE(excluded.lat, lat), lon=COALESCE(excluded.lon, lon), alt=MAX(alt, excluded.alt)",
        [(k, *v) for k, v in st.items()])
    _save_nodes(out, nodes)
    known = {}

    def station(call):
        if call not in known:
            known[call] = out.execute("SELECT lat, lon, alt FROM stations WHERE src=?", (call,)).fetchone()
        return known[call]

    hits = {}
    for _id, rx, call, path, ig, rf, lat, lon, _info, _dst in rows:
        if not rf or not ig or lat is None or abs(lat) > 85 or abs(lon) >= 180:
            continue
        direct = not used_hops(path)
        if direct:
            g = station(ig)
            if g and g[0] is not None:
                far = MAX_AIR_REACH_KM if (station(call) or (0, 0, 0))[2] > AIRBORNE_FT else MAX_REACH_KM
                if km_between(lat, lon, g[0], g[1]) > far:
                    continue                           # a likely wrong position
        x, y = tile16(lat, lon)
        t = int(datetime.fromisoformat(rx).timestamp())
        k = (call, rx[:10], ig, x, y)
        h = hits.get(k)
        if h is None:
            hits[k] = [1, 1 if direct else 0, t, lat, lon]
        else:
            h[0] += 1
            h[2] = max(h[2], t)
            if direct or not h[1]:
                h[3], h[4] = lat, lon
            h[1] += 1 if direct else 0
    out.executemany(
        "INSERT INTO hits VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(src, day, ig, x, y) DO UPDATE SET n=n+excluded.n, "
        "lat=CASE WHEN excluded.direct > 0 OR direct = 0 THEN excluded.lat ELSE lat END, "
        "lon=CASE WHEN excluded.direct > 0 OR direct = 0 THEN excluded.lon ELSE lon END, "
        "direct=direct+excluded.direct, last=MAX(last, excluded.last)",
        [(*k, *v) for k, v in hits.items()])
    ever = []
    for (call, _day, ig, x, y), (n, direct, t, lat, lon) in hits.items():
        if (station(call) or (0, 0, 0))[2] > AIRBORNE_FT:
            continue
        g = station(ig)
        if direct and call.split("-")[0] == ig.split("-")[0] and g and g[0] is not None and km_between(lat, lon, g[0], g[1]) > OWN_IGATE_KM:
            continue
        ever.append((x, y, ig, n, direct, t, t))
    out.executemany("INSERT INTO ever VALUES (?,?,?,?,?,?,?) " + EVER_UPSERT, ever)


def _daily(src, out):
    """One line for every complete UTC day that does not have one yet."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    oldest = src.execute("SELECT MIN(rx_utc) FROM packets").fetchone()[0]
    if not oldest:
        return
    day = datetime.fromisoformat(oldest[:10]).date() + timedelta(days=1)       # the first day kept is usually only part of a day
    while day.isoformat() < today:
        d, nxt = day.isoformat(), (day + timedelta(days=1)).isoformat()
        if not out.execute("SELECT 1 FROM daily WHERE day=?", (d,)).fetchone():
            r = src.execute("SELECT COUNT(*), COALESCE(SUM(rf), 0), COUNT(DISTINCT src) FROM packets WHERE rx_utc >= ? AND rx_utc < ?", (d, nxt)).fetchone()
            q = out.execute("SELECT COUNT(DISTINCT ig), COUNT(DISTINCT x * 65536 + y) FROM hits WHERE day=?", (d,)).fetchone()
            out.execute("INSERT INTO daily VALUES (?,?,?,?,?,?)", (d, *r, *q))
            out.commit()
        day += timedelta(days=1)


def _prune(out):
    cut = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS + 1)).strftime("%Y-%m-%d")
    r = out.execute("SELECT v FROM meta WHERE k='pruned'").fetchone()
    if r and r[0] == cut:                              # once a day is enough
        return
    out.execute("DELETE FROM hits WHERE day < ?", (cut,))
    out.execute("INSERT INTO meta VALUES ('pruned', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (cut,))
    out.commit()


def positions(calls):
    """Last beaconed position of each callsign that has one: {call: (lat, lon)}. Never raises."""
    out = {}
    try:
        c = connect(readonly=True)
        try:
            for call in calls:
                r = c.execute("SELECT lat, lon FROM stations WHERE src=? AND lat IS NOT NULL", (call,)).fetchone()
                if r:
                    out[call] = (round(r[0], 5), round(r[1], 5))
        finally:
            c.close()
    except sqlite3.Error:
        pass
    return out
