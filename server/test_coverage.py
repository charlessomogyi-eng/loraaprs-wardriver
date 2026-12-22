"""Tests for the coverage map data in api.py. Run: python3 server/test_coverage.py"""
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


# two iGates beaconing their own positions over the internet
store("W1GATE-10>APLRG1,TCPIP*,qAC,T2TEST:!4525.00N/10030.00W&", 3000)
store("W2GATE-10>APLRG1,TCPIP*,qAC,T2TEST:!4527.00N/10032.00W&", 3000)
# a mover heard directly by W1GATE-10 at 7 places, and once by W2GATE-10 at the first place
for k in range(7):
    store(f"N0MOVE-9>APLRT1,WIDE1-1,WIDE2-1,qAR,W1GATE-10:{pos(k)}", 2000 - k * 10)
store(f"N0MOVE-9>APLRT1,WIDE1-1,WIDE2-1,qAR,W2GATE-10:{pos(0)}", 1900)
# a second station at the same first place, through a digipeater
store(f"N0DIGI-9>APLRT1,K1DIG-10*,WIDE2-1,qAR,W1GATE-10:{pos(0)}", 1800)
# the same mover again at the first place much later: more packets, same square, same station
store(f"N0MOVE-9>APLRT1,WIDE1-1,qAR,W1GATE-10:{pos(0)}", 100)
# internet-only packet, never heard on RF: no square
store(f"N0NET-9>APLRT1,TCPIP*,qAC,T2TEST:{pos(0, 29.00)}", 900)
# a balloon heard directly: not ground coverage
for k in range(3):
    store(f"N0BALL-11>APLAIX,qAR,W1GATE-10:!45{25.00 + 0.6 * k:05.2f}N/100{40.00 + 0.6 * k:05.2f}W>090/083/A=044446", 800 - k * 10)
# a direct hit 1000 km from the iGate that heard it: a likely bad position
store("N0BAD-9>APLRT1,qAR,W1GATE-10:!5500.00N/10030.00W>", 700)
# too old for the 7-day window
store(f"N0OLD-9>APLRT1,WIDE1-1,qAR,W1GATE-10:{pos(30, 26.00)}", 60 * 24 * 10)
db.commit()
env = dict(os.environ, OPS_DB=os.path.join(d, "ops.db"), WARDRIVER_DB=dbp, USAGE_DB=os.path.join(d, "usage.db"), API_PORT="8799")
p = subprocess.Popen([sys.executable, os.path.join(HERE, "api.py")], env=env, stdout=subprocess.DEVNULL)


def get(path):
    r = urllib.request.Request("http://127.0.0.1:8799" + path)
    try:
        with urllib.request.urlopen(r) as x: return x.status, json.loads(x.read())
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read())


try:
    for _ in range(40):                      # the first computation runs in the background
        time.sleep(0.5)
        try:
            c, b = get("/v1/coverage?days=7")
            if b.get("ready"): break
        except Exception: pass
    assert c == 200 and b["ready"] and b["days"] == 7 and b["zoom"] == 16, b
    cols = b["columns"]
    rows = [dict(zip(cols, r)) for r in b["tiles"]]
    import api as A
    first = A.tile16(45 + 25.00 / 60, -(100 + 30.00 / 60))
    by = {(r["x"], r["y"]): r for r in rows}
    assert b["squares"] == len(rows) == 7, (b["squares"], rows)                       # 7 places, nothing else
    r0 = by[first]
    assert r0["stations"] == 2 and r0["igates"] == 2 and r0["direct"] == 3, r0          # MOVE (3 packets, 2 iGates), DIGI via a digipeater
    assert all(r["stations"] == 1 and r["igates"] == 1 and r["direct"] == 1 for k, r in by.items() if k != first), rows
    assert b["stations"] == 2 and abs(r0["last"] - (now - timedelta(minutes=100)).timestamp()) < 120, (b["stations"], r0)
    assert "N0MOVE-9" not in json.dumps(b["tiles"]), "no callsigns in the squares"
    ig = {g["call"]: g for g in b["igates"]}
    assert set(ig) == {"W1GATE-10", "W2GATE-10"} and ig["W1GATE-10"]["squares"] == 7 and ig["W2GATE-10"]["squares"] == 1, ig
    assert abs(ig["W1GATE-10"]["lat"] - 45.4167) < 0.001 and abs(ig["W1GATE-10"]["lon"] + 100.5) < 0.001, ig
    # 30 days adds the old station
    for _ in range(40):
        c, b30 = get("/v1/coverage?days=30")
        if b30.get("ready"): break
        time.sleep(0.5)
    assert b30["ready"] and b30["squares"] == 8 and b30["stations"] == 3, b30
    # bbox: a box around the first place only
    c, bx = get("/v1/coverage?days=7&bbox=-100.52,45.40,-100.49,45.43")
    assert c == 200 and bx["in_view"] >= 1 and (first[0], first[1]) in {(r[0], r[1]) for r in bx["tiles"]} and bx["in_view"] < 7 and not bx["truncated"], bx
    assert [g["call"] for g in bx["igates"]] == ["W1GATE-10"], bx["igates"]            # W2GATE-10 is outside the box
    c, bx = get("/v1/coverage?days=7&bbox=10,10,11,11")
    assert c == 200 and bx["tiles"] == [] and bx["igates"] == [] and bx["in_view"] == 0, bx
    for bad in ("days=5", "bbox=1,2,3", "bbox=a,b,c,d", "bbox=10,10,5,11", "bbox=-200,0,10,10", "bbox=0,-90,10,10"):
        assert get("/v1/coverage?" + bad)[0] == 400, bad
finally:
    p.terminate()

# truncation, in this process with the same data
os.environ["WARDRIVER_DB"] = dbp
import importlib, api as A3
A3.rollup.ROLLUP_DB = os.path.join(d, "rollup.db")
A3.DB = dbp
A3.refresh_coverage(7)
A3.COVERAGE_MAX_TILES = 3
code, o = A3.coverage({"days": ["7"]})
assert code == 200 and o["truncated"] and len(o["tiles"]) == 3 and o["in_view"] == 7 and o["squares"] == 7, o
assert any(r[0:2] == list(first) for r in o["tiles"]), "the busiest square is kept"
assert [r[1] for r in o["tiles"]] == sorted(r[1] for r in o["tiles"]), "in map order"
print("all coverage tests passed")
