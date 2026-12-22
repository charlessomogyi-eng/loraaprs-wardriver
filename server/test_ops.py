"""Tests for the operations log (opslog.py), its hooks in the API, and the support.py report. Run: python3 server/test_ops.py"""
import json, os, sqlite3, subprocess, sys, tempfile, time, urllib.request
from datetime import datetime, timedelta, timezone
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
d = tempfile.mkdtemp(); ops = os.path.join(d, "ops.db"); dbp = os.path.join(d, "p.db")
os.environ["OPS_DB"] = ops
import listener as L
import opslog, support
assert opslog.OPS_DB == ops

# --- opslog itself
opslog.event("listener", "warn", "connection problem: test")
opslog.event("listener", "info", "connecting to x:1")
opslog.event("api", "info", "started v")
t = time.time()
for k in range(6):                                   # minutes 0..5 of the last ten, minute 3 has no row
    if k != 3: opslog.minute(t - 600 + k * 60, 10 + k, 2)
opslog.minute(t - 600, 5, 1)                         # a second call in the same minute adds up
opslog.request("/v1/heard", 200, 12, "N0TEST-8", 4, 3600)
opslog.request("/v1/heard", 500, 3000, None, None, None)
c = sqlite3.connect(ops)
assert c.execute("SELECT packets, rf FROM minutes ORDER BY ts LIMIT 1").fetchone() == (15, 3)
assert c.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 3
opslog.request("/v1/x", 200, 1); n_before = c.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
# prune: old rows go, new rows stay
old = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
c.execute("INSERT INTO requests VALUES (?,?,?,?,?,?,?)", (old, "/v1/old", 200, 1, None, None, None))
c.execute("INSERT INTO events VALUES (?,?,?,?)", (old, "api", "info", "old")); c.commit()
opslog.prune()
assert c.execute("SELECT COUNT(*) FROM requests WHERE path='/v1/old'").fetchone()[0] == 0
assert c.execute("SELECT COUNT(*) FROM events WHERE msg='old'").fetchone()[0] == 0
assert c.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == n_before
# a broken log path must never raise
opslog._ready = False; opslog.OPS_DB = "/nonexistent/dir/ops.db"
opslog.event("api", "info", "goes nowhere")           # printed and swallowed
opslog.OPS_DB = ops; opslog._ready = False

# --- the API writes request rows (and only for known paths), errors and the start event
db = L.open_db(dbp)
L.store(db, L.parse_tnc2("N0TEST-8>APLRT1,WIDE1-1,qAR,W1GATE-10:!4525.00N/10030.00W>"), now=datetime.now(timezone.utc) - timedelta(minutes=2))
db.commit()
ops2 = os.path.join(d, "ops2.db")
env = dict(os.environ, WARDRIVER_DB=dbp, USAGE_DB=os.path.join(d, "u.db"), API_PORT="8798", OPS_DB=ops2)
p = subprocess.Popen([sys.executable, os.path.join(HERE, "api.py")], env=env, stdout=subprocess.DEVNULL)


def get(path):
    r = urllib.request.Request("http://127.0.0.1:8798" + path)
    try:
        with urllib.request.urlopen(r) as x: return x.status
    except urllib.error.HTTPError as e: return e.code


try:
    for _ in range(40):
        time.sleep(0.25)
        try:
            if get("/v1/health") in (200, 503): break
        except Exception: pass
    assert get("/v1/heard?call=N0TEST-8&since=" + (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")) == 200
    assert get("/v1/heard?call=bad!!") == 400
    assert get("/wp-login.php") == 404                # a scanner: answered, not logged
    time.sleep(0.5)
    c2 = sqlite3.connect(ops2)
    rows = c2.execute("SELECT path, status, call, n FROM requests ORDER BY ts, rowid").fetchall()
    assert ("/v1/heard", 200, "N0TEST-8", 1) in rows, rows
    assert ("/v1/heard", 400, None, None) in rows, rows
    assert not any(r[0] == "/wp-login.php" for r in rows), rows
    assert c2.execute("SELECT COUNT(*) FROM events WHERE msg LIKE 'started %'").fetchone()[0] == 1
    # --- the report reads it
    lines = support.report(timedelta(hours=1), call="N0TEST-8", db_path=ops2, packets_db=dbp)
    text = "\n".join(lines)
    assert "API requests:" in text and "/v1/heard" in text and "4xx 1" in text, text
    assert "Asked about N0TEST-8: 1 request(s)" in text and "1 packets back" in text and "newest packets in the database from N0TEST-8" in text, text
    # the first ops.db has the listener minutes with a gap, errors and warnings
    t1 = "\n".join(support.report(timedelta(hours=1), db_path=ops, packets_db=dbp))
    assert "Warnings and errors: 1" in t1 and "connection problem: test" in t1, t1
    assert "minutes with no row" in t1 and "Listener connections: 1" in t1, t1
    assert "Service starts in this window: 1; api at" in t1, t1
    # an empty window and a missing log are explained, not errors
    assert "No operations log yet" in "\n".join(support.report(timedelta(hours=1), db_path=os.path.join(d, "none.db")))
    assert support.parse_span("90m") == timedelta(minutes=90) and support.parse_span("2d") == timedelta(days=2)
    try: support.parse_span("soon"); raise AssertionError("bad span accepted")
    except SystemExit: pass
finally:
    p.terminate(); p.wait(5)
print("ops tests passed")
