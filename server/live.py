"""LoRa APRS Wardriver: who is on the air right now, for the live map.

Keeps one short record in memory for every station heard with a position in the last 24 hours, and brings it up to date every few
seconds from the packets that arrived since. Nothing is written to disk. Python 3 standard library only.
"""
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone

from rollup import AIRBORNE_FT, ALT_RE, km_between, used_hops

WINDOW_S = 24 * 3600
EVERY_S = 5
CHUNK = 5000
MOVED_KM = 0.5
# APL... tocalls whose entry in the APRS device registry (aprsorg/aprs-deviceid) does not say LoRa. The phone page has the same list.
NOT_LORA = re.compile(r"^(APLC..|APLETK|APLFM.|APLIG.|APLLO.|APLM..|APLS..|APLUL[^DT])$")
COLS = ["call", "lat", "lon", "last", "kind", "igate", "direct", "software", "alt_ft"]
GENERIC = ("WIDE", "TRACE", "RELAY")


class Live:
    def __init__(self, packets_db):
        self.db = packets_db
        self.last_id = None
        self.st = {}            # call -> dict, see _one
        self.gates = {}         # iGate -> newest time it put something heard on RF on the internet
        self.digis = {}         # digipeater -> newest time it repeated something
        self.ready = False
        self.done = 0           # time of the last finished update
        self.lock = threading.Lock()

    def _one(self, rx, src, dst, path, ig, rf, lat, lon, info, now):
        if NOT_LORA.match(dst.split("-")[0]):
            return
        t = int(datetime.fromisoformat(rx).timestamp())
        used = used_hops(path)
        if rf and ig:
            self.gates[ig] = t
        for d in used:
            if not d.startswith(GENERIC):
                self.digis[d] = t
        s = self.st.get(src)
        good = lat is not None and abs(lat) <= 85 and abs(lon) <= 180 and (abs(lat) > 0.01 or abs(lon) > 0.01)
        if s is None:
            if not good:
                return                                  # nothing to draw until it sends a position
            s = self.st[src] = {"home": (lat, lon), "moved": False, "alt": None, "ig": None, "direct": 0}
        if good:
            s["lat"], s["lon"] = lat, lon
            if not s["moved"] and km_between(lat, lon, *s["home"]) > MOVED_KM:
                s["moved"] = True
            m = ALT_RE.search(info or "")
            s["alt"] = int(m.group(1)) if m else None
        s["last"], s["dst"], s["seen"] = t, dst, now
        s["ig"], s["direct"] = (ig, 0 if used else 1) if rf and ig else (None, 0)

    def update(self):
        """Read what arrived since the last call. The first call reads the last 24 hours."""
        now = int(time.time())
        c = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=10)
        try:
            top = c.execute("SELECT MAX(id) FROM packets").fetchone()[0] or 0
            if self.last_id is not None and top < self.last_id:
                self.last_id = None                     # a new packet database: its numbers start again
            if self.last_id is None:
                cut = datetime.fromtimestamp(now - WINDOW_S, timezone.utc).isoformat(timespec="seconds")
                first = c.execute("SELECT id FROM packets WHERE rx_utc > ? ORDER BY rx_utc LIMIT 1", (cut,)).fetchone()
                self.last_id = first[0] - 1 if first else top
            while True:
                rows = c.execute("SELECT id, rx_utc, src, dst, path, igate, rf, lat, lon, info FROM packets WHERE id > ? ORDER BY id LIMIT ?",
                                 (self.last_id, CHUNK)).fetchall()
                with self.lock:
                    for r in rows:
                        self._one(*r[1:], now)
                if rows:
                    self.last_id = rows[-1][0]
                if len(rows) < CHUNK:
                    break
                time.sleep(0.02)                        # the first read is long: leave room for requests
        finally:
            c.close()
        cut = now - WINDOW_S
        with self.lock:
            for d in (self.gates, self.digis):
                for k in [k for k, t in d.items() if t < cut]:
                    del d[k]
            for k in [k for k, s in self.st.items() if s["last"] < cut]:
                del self.st[k]
            self.ready, self.done = True, now

    def _kind(self, call, s):
        if call in self.gates:
            return "igate"
        if call in self.digis:
            return "digi"
        if (s["alt"] or 0) > AIRBORNE_FT:
            return "air"
        return "moving" if s["moved"] else "fixed"

    def answer(self, since=0):
        """All stations, or only those with a packet read at or after `since` (the `next` of an earlier answer)."""
        with self.lock:
            if not self.ready:
                return {"ready": False}
            rows = [[k, round(s["lat"], 5), round(s["lon"], 5), s["last"], self._kind(k, s), s["ig"], s["direct"], s["dst"], s["alt"]]
                    for k, s in self.st.items() if s["seen"] > since]
            return {"ready": True, "now": int(time.time()), "next": self.done, "hours": WINDOW_S // 3600, "total": len(self.st),
                    "columns": COLS, "stations": rows}
