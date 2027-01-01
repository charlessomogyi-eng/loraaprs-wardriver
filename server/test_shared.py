"""Tests for permanent squares and shared drives. Run: python3 server/test_shared.py"""
import json, os, subprocess, sys, tempfile, time, urllib.error, urllib.request
from datetime import datetime, timedelta, timezone
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
d = tempfile.mkdtemp(); dbp = os.path.join(d, "p.db")
os.environ.update(WARDRIVER_DB=dbp, OPS_DB=os.path.join(d, "ops.db"), USAGE_DB=os.path.join(d, "usage.db"))
import listener as L, rollup

db = L.open_db(dbp); now = datetime.now(timezone.utc)
store = lambda line, days: L.store(db, L.parse_tnc2(line), now=now - timedelta(days=days))
store("W1GATE-10>APLRG1,TCPIP*,qAC,T2TEST:!4525.00N/10030.00W&", 3)
store("N0MOVE-9>APLRT1,WIDE1-1,qAR,W1GATE-10:!4525.00N/10030.00W>", 3)
db.commit()
rollup.catch_up(dbp)
c = rollup.connect()
assert c.execute("SELECT COUNT(*), SUM(n) FROM ever").fetchone() == (1, 1)
c.execute("DELETE FROM meta WHERE k='ever_filled'"); c.execute("DELETE FROM ever"); c.commit()
rollup.catch_up(dbp)                                  # an existing rollup.db is filled from the days it still has
assert c.execute("SELECT COUNT(*), SUM(n) FROM ever").fetchone() == (1, 1)
c.execute("DELETE FROM hits"); c.commit()             # as after pruning: the square stays
x, y = c.execute("SELECT x, y FROM ever").fetchone(); c.close()

p = subprocess.Popen([sys.executable, os.path.join(HERE, "api.py")], env=dict(os.environ, API_PORT="8798"), stdout=subprocess.DEVNULL)
B = "http://127.0.0.1:8798"; ORIGIN = {"Origin": "https://loraaprs.io"}


def call(path, body=None, headers=ORIGIN):
    r = urllib.request.Request(B + path, data=None if body is None else json.dumps(body).encode(), headers=headers)
    try:
        with urllib.request.urlopen(r) as a: return a.status, json.loads(a.read())
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read())


try:
    for _ in range(60):
        time.sleep(0.5)
        try:
            s, b = call("/v1/coverage?days=all")
            if b.get("ready"): break
        except Exception: pass
    assert s == 200 and b["squares"] == 1 and b["tiles"][0][:2] == [x, y] and b["red"] == [] and "have" not in b, b
    t = int(time.time()); drive = "a" * 24
    body = {"drive": drive, "squares": [[x, y, 0, t], [x + 1, y, 0, t], [x + 2, y, 1, t]]}
    assert call("/v1/drive", body, {})[0] == 403                      # not from the app's page
    assert call("/v1/drive", body) == (200, {"ok": True, "squares": 3})
    b = call("/v1/coverage?days=all")[1]
    assert [r[:2] for r in b["red"]] == [[x + 1, y]] and [r[:2] for r in b["shared_green"]] == [[x + 2, y]], b   # green wins
    a = call("/v1/coverage?days=all&src=app")[1]                      # only what drivers shared, even where APRS-IS is green
    assert a["tiles"] == [] and [r[:2] for r in a["red"]] == [[x, y], [x + 1, y]], a
    assert call("/v1/drive", {**body, "drive": "b" * 24, "squares": [[x + 1, y, 1, t]]})[0] == 200
    assert [x + 1, y] not in [r[:2] for r in call("/v1/coverage?days=7")[1]["red"]]   # heard later: no longer red
    for bad in ([[x, y, 2, t]], [[x, y, 0]], [[-1, y, 0, t]], [[x, y, 0, 5]], "no", [[x, y, 0, t]] * 3001):
        assert call("/v1/drive", {**body, "squares": bad})[0] in (400, 413), bad
    assert call("/v1/drive", {**body, "squares": []})[0] == 200       # removal
    assert call("/v1/drive", {**body, "drive": "b" * 24, "squares": []})[0] == 200
    b = call("/v1/coverage?days=all")[1]
    assert b["red"] == [] and b["shared_green"] == [], b
    print("shared drives: all passed")
finally:
    p.kill()
