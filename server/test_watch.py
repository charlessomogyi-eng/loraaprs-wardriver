#!/usr/bin/env python3
"""Tests for heal.py, checks.py and the API's own watchdog. Only local stand-ins, no outside network."""
import json, os, socket, sqlite3, subprocess, sys, tempfile, threading, time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import checks, heal

now = time.time()
fresh = datetime.fromtimestamp(now - 5, timezone.utc).isoformat()
old = datetime.fromtimestamp(now - 3600, timezone.utc).isoformat()
UP = {heal.API: "active", heal.LISTENER: "active", heal.TUNNEL: "active"}
OK, STALE, NONE = (200, {"ok": True, "last_packet": fresh}), (503, {"ok": False, "last_packet": old}), (None, {})
F = lambda units=UP, local=OK, public=OK: set(heal.faults(units, local, public, True, now))
assert F() == set()
assert F(public=(530, {})) == {heal.TUNNEL}
assert F(local=NONE, public=(502, {})) == {heal.API}                         # the tunnel is not blamed when the API itself is silent
assert F(local=STALE, public=STALE) == {heal.LISTENER}
assert F(units=dict(UP, cloudflared="failed"), public=(530, {})) == {heal.TUNNEL}
assert F(units=dict(UP, **{heal.LISTENER: "inactive"}), local=STALE, public=STALE) == set()      # stopped by hand: left alone

st, found = {}, {heal.TUNNEL: "x"}
assert heal.decide(st, found, now) == []                                     # once is not enough
assert heal.decide(st, found, now + 120) == [heal.TUNNEL]
assert heal.decide(st, found, now + 240) == []                               # not again so soon
total, t = 1, now + 240
while t < now + 86000:
    t += 120; total += len(heal.decide(st, found, t))
assert total == heal.PER_DAY, total
st = {}; heal.decide(st, found, now); heal.decide(st, {}, now + 120)
assert heal.decide(st, found, now + 240) == []                               # a healthy run in between starts the count again


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        code = 500 if self.path == "/bad" else 404 if self.path.endswith("/gone.js") else 200
        page = b'<script src="./assets/a.js"></script><link href="./assets/gone.js">' if self.path == "/planner/" else b"hello Wardriver"
        self.send_response(code); self.end_headers(); self.wfile.write(page)


srv = ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"
assert checks.pages([("a", base + "/", "wardriver", True)]) == ([], False)
p, down = checks.pages([("a", base + "/bad", "x", False), ("b", base + "/", "other", True)])
assert p == ["a: HTTP 500", "b: answered, but the page is not the right one"] and down
assert checks.planner_files(base + "/planner/") == ["RF planner program file gone.js: HTTP 404"]
assert checks.planner_files(base + "/") == ["RF planner: the page names no program files"]
assert checks.background_jobs({"refresh_age_s": {"live": 5, "stats": 4000}}) == ["stats data has not been refreshed for 66 minutes"]
assert checks.background_jobs({}) == []                                      # an API from before this version
assert checks.jobs(["x"], lambda u: "failed") and not checks.jobs(["x"], lambda u: "active" if u.endswith("timer") else "inactive")

with tempfile.TemporaryDirectory() as d:
    env = dict(os.environ, OPS_DB=d + "/ops.db", WARDRIVER_DB=d + "/p.db", USAGE_DB=d + "/u.db", ROLLUP_DB=d + "/r.db")
    ops = env["OPS_DB"]
    subprocess.run([sys.executable, "-c", "import opslog\nfor i in range(4): opslog.request('/v1/heard',500,5); opslog.event('api','info','started x')"], cwd=HERE, env=env, check=True)
    out = checks.recent_errors(ops)
    assert len(out) == 2 and "4 requests failed" in out[0] and "api started 4 times" in out[1], out
    assert checks.recent_errors(d + "/none.db") == []
    subprocess.run([sys.executable, "-c", f"import listener\ndb=listener.open_db({env['WARDRIVER_DB']!r})\n"
                    "listener.store(db, listener.parse_tnc2('N0CALL-8>APLRT1,qAR,N0CALL-10:=4000.00N/07400.00W>x')); db.commit()"], cwd=HERE, env=env, check=True)
    # the API reports ready, then keeps telling systemd it is alive; frozen, it stops
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM); sock.bind(d + "/n"); sock.settimeout(15)
    port = socket.create_server(("127.0.0.1", 0)); n = port.getsockname()[1]; port.close()
    api = subprocess.Popen([sys.executable, "-c", "import runpy, sys; src = open('api.py').read().replace('WATCH_EVERY_S = 20', 'WATCH_EVERY_S = 1'); exec(compile(src, 'api.py', 'exec'))"],
                           cwd=HERE, env=dict(env, NOTIFY_SOCKET=d + "/n", API_PORT=str(n)), stdout=subprocess.DEVNULL)
    try:
        assert sock.recv(100) == b"READY=1" and sock.recv(100) == b"WATCHDOG=1" and sock.recv(100) == b"WATCHDOG=1"
        code, body = heal.ask(f"http://127.0.0.1:{n}/v1/health")
        assert code == 200 and set(body["refresh_age_s"]) == set(checks.MAX_AGE), body
        assert checks.heard_speed(f"http://127.0.0.1:{n}", env["WARDRIVER_DB"]) == []
    finally:
        api.kill(); api.wait()
srv.shutdown()
print("watch tests passed")
