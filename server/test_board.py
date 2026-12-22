"""Tests for the leaderboard in api.py. Run: python3 server/test_board.py"""
import json, os, subprocess, sys, tempfile, time, urllib.request
from datetime import datetime, timedelta, timezone
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import listener as L

d = tempfile.mkdtemp(); dbp = os.path.join(d, "p.db")
db = L.open_db(dbp); now = datetime.now(timezone.utc)


def store(line, minutes_ago):
    L.store(db, L.parse_tnc2(line), now=now - timedelta(minutes=minutes_ago))


def pos(k, lat0=25.00, lon0=30.00):
    """Uncompressed position near 45 25 N 100 30 W, k * 0.6 minutes further north-west."""
    return f"!45{lat0 + 0.6 * k:05.2f}N/100{lon0 + 0.6 * k:05.2f}W>"


# two iGates with their own beacons (not heard on RF, so they never count as movers)
store("W1GATE-10>APLRG1,TCPIP*,qAC,T2TEST:!4525.00N/10030.00W&", 3000)
store("W2GATE-10>APLRG1,TCPIP*,qAC,T2TEST:!4527.00N/10032.00W&", 3000)
# a mover, heard directly by W1GATE-10 at 7 places, and once by W2GATE-10
for k in range(7):
    store(f"N0MOVE-9>APLRT1,WIDE1-1,WIDE2-1,qAR,W1GATE-10:{pos(k)}", 2000 - k * 10)
store(f"N0MOVE-9>APLRT1,WIDE1-1,WIDE2-1,qAR,W2GATE-10:{pos(8)}", 1900)
# a mover heard directly just once by each of two iGates: squares and iGates count, reach does not
store(f"N0SOLO-9>APLRT1,WIDE1-1,qAR,W1GATE-10:{pos(20, 31.00)}", 1700)
store(f"N0SOLO-9>APLRT1,WIDE1-1,qAR,W2GATE-10:{pos(21, 31.00)}", 1690)
# a mover whose beacons always went through a digipeater: squares count, reach does not
for k in range(5):
    store(f"N0DIGI-9>APLRT1,K1DIG-10*,WIDE2-1,qAR,W1GATE-10:{pos(k, 26.00)}", 1500 - k * 10)
# a high-altitude balloon, heard directly all along its flight: it must not be on any board
for k in range(6):
    store(f"N0BALL-11>APLAIX,qAR,W1GATE-10:!45{25.00 + 0.6 * k:05.2f}N/100{40.00 + 0.6 * k:05.2f}W>090/083/A=044446", 800 - k * 10)
# a second balloon about 500 km north of W1GATE-10, and one about 1000 km away (too far to believe)
for k in range(2):
    store(f"N0FAR-11>APLAIX,qAR,W1GATE-10:!4954.00N/1003{k}.00W>090/083/A=051000", 700 - k * 10)
    store(f"N0BAD-11>APLAIX,qAR,W1GATE-10:!5500.00N/1003{k}.00W>090/083/A=051000", 600 - k * 10)
# a fixed station beaconing from one spot, and a mover that was only on the internet
for k in range(6):
    store(f"N0FIX-1>APLRT1,WIDE1-1,qAR,W1GATE-10:{pos(0, 28.00)}", 1000 - k * 10)
    store(f"N0NET-9>APLRT1,TCPIP*,qAC,T2TEST:{pos(k, 29.00)}", 900 - k * 10)
db.commit()

# a mover that never used the app: heard, moving, but not ranked
for k in range(6):
    store(f"N0STRG-9>APLRT1,WIDE1-1,qAR,W1GATE-10:{pos(k, 27.00)}", 1200 - k * 10)
db.commit()
import sqlite3                                   # the usage log: only these callsigns are ranked
ud = sqlite3.connect(os.path.join(d, "usage.db"))
ud.execute("CREATE TABLE usage (call TEXT PRIMARY KEY, first_seen TEXT, last_seen TEXT, requests INTEGER)")
ud.executemany("INSERT INTO usage VALUES (?, 'x', 'x', 1)", [("N0MOVE-9",), ("N0DIGI-9",), ("N0SOLO-9",), ("N0FIX-1",)])
ud.commit(); ud.close()
env = dict(os.environ, OPS_DB=os.path.join(d, "ops.db"), WARDRIVER_DB=dbp, USAGE_DB=os.path.join(d, "usage.db"), API_PORT="8798")
p = subprocess.Popen([sys.executable, os.path.join(HERE, "api.py")], env=env, stdout=subprocess.DEVNULL)


def get(path):
    r = urllib.request.Request("http://127.0.0.1:8798" + path)
    try:
        with urllib.request.urlopen(r) as x: return x.status, json.loads(x.read())
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read())


try:
    for _ in range(40):                      # the first computation runs in the background
        time.sleep(0.5)
        try:
            c, b = get("/v1/leaderboard?days=7&call=n0move-9")
            if b.get("ready"): break
        except Exception: pass
    assert c == 200 and b["ready"] and b["days"] == 7 and b["scope"] == "all", b
    ex = {r["call"]: r for r in b["explorer"]}
    assert b["explorer"][0]["call"] == "N0MOVE-9" and ex["N0MOVE-9"]["value"] == 8, b["explorer"]   # 8 distinct squares
    assert ex["N0DIGI-9"]["value"] == 5 and ex["N0SOLO-9"]["value"] == 2, b["explorer"]
    assert ex["N0STRG-9"]["value"] == 6, b["explorer"]                                              # everyone's board has the non-app mover
    ap = {r["call"]: r for r in b["app"]["explorer"]}
    assert list(ap) == ["N0MOVE-9", "N0DIGI-9", "N0SOLO-9"] and "N0STRG-9" not in ap and b["app"]["stations"] == 3, b["app"]
    assert [r["call"] for r in b["app"]["reach"]] == ["N0MOVE-9"] and b["app"]["you"]["explorer"]["rank"] == 1, b["app"]
    for gone in ("N0FIX-1", "N0NET-9", "W1GATE-10", "W2GATE-10"):
        assert gone not in ex, (gone, b["explorer"])                                                  # fixed, internet-only, iGates
    assert [r["call"] for r in b["reach"]] == ["N0STRG-9", "N0MOVE-9"], b["reach"]                   # digipeated and single-hit stations have no reach
    r = b["reach"][1]
    assert r["reach_igate"] == "W1GATE-10" and 6 < r["value"] < 7.5, r                                # second-longest of 7 hits, about 6.8 km
    assert [(x["call"], x["value"]) for x in b["igates"]][:2] == [("N0MOVE-9", 2), ("N0SOLO-9", 2)], b["igates"]
    assert b["you"]["explorer"] == {"rank": 1, "of": 4, "value": 8} and b["you"]["igates"]["rank"] == 1, b["you"]
    air = {r["call"]: r for r in b["air"]}                                                            # balloons: own board
    assert list(air) == ["N0FAR-11", "N0BALL-11"], b["air"]
    assert 480 < air["N0FAR-11"]["value"] < 520 and air["N0FAR-11"]["reach_igate"] == "W1GATE-10" and air["N0FAR-11"]["alt_ft"] == 51000, air
    assert air["N0BALL-11"]["alt_ft"] == 44446 and 10 < air["N0BALL-11"]["value"] < 25, air
    assert "N0BAD-11" not in air and "N0BALL-11" not in ex and "N0FAR-11" not in ex                  # 1000 km is ignored; balloons are not on the drive boards
    assert b["stations"] == 4 and 0 < b["history_days"] <= 7
    c, g = get("/v1/leaderboard?days=7&grid=dn95")
    assert c == 200 and g["scope"] == "DN95" and g["explorer"][0]["call"] == "N0MOVE-9", g
    c, g = get("/v1/leaderboard?days=7&grid=FN30")
    assert c == 200 and g["explorer"] == [] and g["stations"] == 0 and g["air"] == [], g
    assert get("/v1/leaderboard?days=5")[0] == 400 and get("/v1/leaderboard?grid=ZZ99")[0] == 400 and get("/v1/leaderboard?call=bad%20call")[0] == 400
    c, b30 = get("/v1/leaderboard?days=30")
    assert c == 200 and (b30.get("ready") is False or b30["explorer"][0]["call"] == "N0MOVE-9"), b30
    import api as A
    assert A.tile16(45.4, -100.5) == A.tile16(45.4001, -100.5001) and A.tile16(45.4, -100.5) != A.tile16(45.41, -100.5)
    assert abs(A.km_between(45.0, -100.0, 46.0, -100.0) - 111.2) < 0.5
finally:
    p.terminate()
print("all leaderboard tests passed")
