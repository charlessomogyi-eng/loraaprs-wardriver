"""Tests for api.py and monitor.py. Run: python3 server/test_api.py"""
import json, os, subprocess, sys, tempfile, time, urllib.request
from datetime import datetime, timedelta, timezone
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import listener as L
d = tempfile.mkdtemp(); dbp = os.path.join(d, "p.db")
db = L.open_db(dbp); now = datetime.now(timezone.utc)
L.store(db, L.parse_tnc2("N0CALL-8>APLRT1,WIDE1-1,qAR,W1GATE-10:=/5L!!<*e7>7P["), now=now - timedelta(minutes=2))
L.store(db, L.parse_tnc2("N0CALL-8>APLRT1,WIDE1-1,qAR,W1GATE-10:>old"), now=now - timedelta(hours=3))
L.store(db, L.parse_tnc2("N0CALL-9>APLRT1,TCPIP*,qAC,T2TEST:>net"), now=now - timedelta(hours=2))
L.store(db, L.parse_tnc2("N0CALL-7>APLRT1,K1DIG-10*,WIDE2-1,qAR,W1GATE-10:>digi"), now=now - timedelta(hours=2))
db.commit()
env = dict(os.environ, WARDRIVER_DB=dbp, API_PORT="8799", USAGE_DB=os.path.join(d, "usage.db"))
p = subprocess.Popen([sys.executable, os.path.join(HERE, "api.py")], env=env, stdout=subprocess.DEVNULL)
time.sleep(1)
def get(path, origin=None):
    r = urllib.request.Request("http://127.0.0.1:8799" + path, headers={"Origin": origin} if origin else {})
    try:
        with urllib.request.urlopen(r) as x: return x.status, json.loads(x.read()), x.headers
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read()), e.headers
try:
    c, b, h = get("/v1/health"); assert c == 200 and b["ok"] and b["packets_last_10_min"] == 1, b
    c, b, h = get("/v1/heard?call=n0call-8", "https://loraaprs.io")
    assert c == 200 and len(b["packets"]) == 1 and b["packets"][0]["igate"] == "W1GATE-10" and b["packets"][0]["rf"] == 1, b
    assert h["Access-Control-Allow-Origin"] == "https://loraaprs.io"
    c, b, h = get("/v1/heard?call=N0CALL-8&since=" + (now - timedelta(hours=4)).isoformat()); assert len(b["packets"]) == 2
    c, b, h = get("/v1/heard?call=N0CALL-8", "https://other.example"); assert "Access-Control-Allow-Origin" not in h
    assert get("/v1/heard?call=bad%20call")[0] == 400
    assert get("/v1/heard?call=N0CALL-8&since=2020-01-01T00:00:00Z")[0] == 400   # more than 7 days
    assert get("/nope")[0] == 404
    with urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8799/v1/health", method="HEAD")) as x:
        assert x.status == 200 and x.read() == b""      # uptime monitors ask this way
    import sqlite3
    time.sleep(0.5)                                      # the API logs just after it replies
    u = sqlite3.connect(os.path.join(d, "usage.db"))     # only the request that came from loraaprs.io was logged
    assert u.execute("SELECT call, requests FROM usage").fetchall() == [("N0CALL-8", 1)], u.execute("SELECT * FROM usage").fetchall()
    get("/v1/heard?call=N0CALL-8", "https://loraaprs.io"); get("/v1/heard?call=K1ABC-9", "https://www.loraaprs.io"); get("/v1/heard?call=bad%20call", "https://loraaprs.io")
    time.sleep(0.5)
    assert u.execute("SELECT call, requests FROM usage ORDER BY call").fetchall() == [("K1ABC-9", 1), ("N0CALL-8", 2)]
    assert u.execute("SELECT COUNT(*) FROM usage_days").fetchone()[0] == 2
    u.close()
    c, b, h = get("/v1/stats?hours=24&grid=fn20", "https://loraaprs.io")
    assert c == 200 and b["totals"]["packets"] == 4 and b["totals"]["digipeated"] == 1 and b["top_digis"][0]["call"] == "K1DIG-10" and b["totals"]["igates"] == 1 and b["top_igates"][0]["call"] == "W1GATE-10", b
    assert len(b["per_hour"]) == 24 and sum(x["packets"] for x in b["per_hour"]) == 4, b["per_hour"]
    assert b["grid"]["grid"] == "FN20" and b["new_stations_ready"] is False, b.get("grid")
    assert get("/v1/stats?hours=5")[0] == 400 and get("/v1/stats?grid=ZZ99")[0] == 400
    import api as A
    assert A.grid4(40.4, -74.5) == "FN20" and A.grid4(48.85, 2.35) == "JN18" and A.grid4(-33.9, 151.2) == "QF56"
    out = subprocess.run([sys.executable, os.path.join(HERE, "monitor.py"), "print"], env=env, capture_output=True, text=True).stdout
    assert "Packets, last 10 min: 1" in out and "API on the server (HTTP): 200" in out, out
    assert "Ever seen: 2" in out and "N0CALL-8:" in out and "K1ABC-9:" in out and "NEW" in out, out
    out2 = subprocess.run([sys.executable, os.path.join(HERE, "monitor.py"), "print"], env=dict(env, USAGE_IGNORE="n0call, W1XYZ"), capture_output=True, text=True).stdout
    assert "Ever seen: 1" in out2 and "N0CALL-8:" not in out2 and "K1ABC-9:" in out2, out2
finally:
    p.terminate()
# stale database -> 503
db.execute("UPDATE packets SET rx_utc = ?", ((now - timedelta(hours=1)).isoformat(timespec="seconds"),)); db.commit()
p = subprocess.Popen([sys.executable, os.path.join(HERE, "api.py")], env=env, stdout=subprocess.DEVNULL); time.sleep(1)
try:
    c, b, h = get("/v1/health"); assert c == 503 and not b["ok"]
finally:
    p.terminate()
print("all api tests passed")
