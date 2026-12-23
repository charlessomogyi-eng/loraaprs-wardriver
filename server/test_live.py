"""Tests for the live map data. Run: python3 server/test_live.py"""
import gzip, json, os, subprocess, sys, tempfile, time, urllib.request
from datetime import datetime, timedelta, timezone
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import listener as L
import live

d = tempfile.mkdtemp(); dbp = os.path.join(d, "p.db")
db = L.open_db(dbp)


def store(line, minutes_ago=0):
    L.store(db, L.parse_tnc2(line), now=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))
    db.commit()


store("N0OLD-9>APLRT1,WIDE1-1,qAR,W1GATE-10:!4500.00N/10030.00W>", 60 * 25)                 # more than a day ago
store("W1GATE-10>APLRG1,TCPIP*,qAC,T2TEST:!4525.00N/10030.00W&", 600)                       # an iGate: it hears others below
store("K1DIG-10>APLRG1,qAR,W1GATE-10:!4526.00N/10030.00W#", 500)
store("N0MOVE-9>APLRT1,WIDE1-1,qAR,W1GATE-10:!4527.00N/10030.00W>", 60)
store("N0MOVE-9>APLRT1,K1DIG-10*,qAR,W1GATE-10:!4530.00N/10030.00W>", 30)                   # 5.5 km further, through the digipeater
store("N0FIX-1>APLRT1,WIDE1-1,qAR,W1GATE-10:!4520.00N/10030.00W-", 50)
store("N0FIX-1>APLRT1,WIDE1-1,qAR,W1GATE-10:>status without a position", 20)                # still on the air, at its last position
store("N0NET-1>APLRT1,TCPIP*,qAC,T2TEST:!4521.00N/10030.00W-", 10)                          # never heard on RF
store("N0BALL-11>APLRT1,qAR,W1GATE-10:!4522.00N/10030.00W>090/083/A=044446", 10)
store("N0TWO-1>APLM01,qAR,W1GATE-10:!4522.00N/10030.00W>", 10)                              # software that is not LoRa
store("N0NOPOS-1>APLRT1,qAR,W1GATE-10:>no position", 10)
store("N0ZERO-1>APLRT1,qAR,W1GATE-10:!0000.00N/00000.00E>", 10)                             # no GPS fix yet
v = live.Live(dbp)
assert v.answer() == {"ready": False}
v.update()
a = v.answer(); S = {r[0]: dict(zip(a["columns"], r)) for r in a["stations"]}
assert set(S) == {"W1GATE-10", "K1DIG-10", "N0MOVE-9", "N0FIX-1", "N0NET-1", "N0BALL-11"} and a["total"] == 6, S.keys()
assert {k: s["kind"] for k, s in S.items()} == {"W1GATE-10": "igate", "K1DIG-10": "digi", "N0MOVE-9": "moving", "N0FIX-1": "fixed", "N0NET-1": "fixed", "N0BALL-11": "air"}
assert S["N0MOVE-9"]["lat"] == 45.5 and S["N0MOVE-9"]["direct"] == 0 and S["N0MOVE-9"]["igate"] == "W1GATE-10"
assert S["N0FIX-1"]["direct"] == 1 and abs(S["N0FIX-1"]["last"] - (time.time() - 1200)) < 5
assert S["N0NET-1"]["igate"] is None and S["N0BALL-11"]["alt_ft"] == 44446
assert v.answer(a["next"])["stations"] == []
time.sleep(1.1)
store("N0NEW-7>APLRT1,WIDE1-1,qAR,W1GATE-10:!4524.00N/10030.00W>")
v.update()
b = v.answer(a["next"])
assert [r[0] for r in b["stations"]] == ["N0NEW-7"] and b["total"] == 7 and b["next"] > a["next"], b
v.st["N0FIX-1"]["last"] -= 90000                                                            # a station not heard for a day leaves
v.update()
assert "N0FIX-1" not in v.st

for i in range(400):
    store(f"N{i}AAA-1>APLRT1,WIDE1-1,qAR,W1GATE-10:!{10 + i % 60}24.00N/10030.00W>")
env = dict(os.environ, OPS_DB=os.path.join(d, "ops.db"), WARDRIVER_DB=dbp, USAGE_DB=os.path.join(d, "usage.db"), API_PORT="8798")
p = subprocess.Popen([sys.executable, os.path.join(HERE, "api.py")], env=env, stdout=subprocess.DEVNULL)
try:
    for _ in range(40):
        time.sleep(0.5)
        try:
            with urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8798/v1/live", headers={"Accept-Encoding": "gzip", "Origin": "https://loraaprs.io"})) as x:
                raw, h = x.read(), x.headers
            out = json.loads(gzip.decompress(raw) if h.get("Content-Encoding") == "gzip" else raw)
            if out["ready"]: break
        except OSError: pass
    assert out["total"] == 407 and h["Content-Encoding"] == "gzip" and int(h["Content-Length"]) == len(raw), (out["total"], h)
    assert h["Access-Control-Allow-Origin"] == "https://loraaprs.io"
    with urllib.request.urlopen(f"http://127.0.0.1:8798/v1/live?since={out['next']}") as x: assert json.loads(x.read())["stations"] == []
    try: urllib.request.urlopen("http://127.0.0.1:8798/v1/live?since=x"); raise SystemExit("bad since was accepted")
    except urllib.error.HTTPError as e: assert e.code == 400
finally:
    p.terminate(); p.wait()
print("live: all tests passed")
