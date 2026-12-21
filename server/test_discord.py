"""Tests for discord_post.py. Run: python3 server/test_discord.py"""
import json, os, sys, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import discord_post as D

def row(i, call, v, **x): return {"rank": i, "call": call, "value": v, **x}
view = {"stations": 3, "explorer": [row(1, "K1AAA-8", 40), row(2, "K1BBB-7", 12)],
        "reach": [row(1, "K1AAA-8", 32.5, reach_igate="W1GATE-10")], "igates": [row(1, "K1AAA-8", 1)]}
data = {"ready": True, "days": 7, "stations": 3, **view, "app": {**view, "stations": 1},
        "air": [row(1, "N0BAL-11", 480.2, reach_igate="W1GATE-10", alt_ft=44000)]}
stats = {"totals": {"packets": 12345, "stations": 678, "igates": 90},
         "top_igates": [{"call": "W1GATE-10", "rf_packets": 1500}], "top_digis": [{"call": "K1DIG-10", "repeats": 321}]}

assert D.build({"ready": False}) is None
assert D.build({"ready": True, "days": 7, "stations": 900, **view, "app": {"stations": 0, "explorer": [], "reach": [], "igates": []}}) is None   # whole network only: nothing to post
p = D.build(data)["embeds"][0]
names = [f["name"] for f in p["fields"]]
assert names == ["Explorer", "Farthest reach", "iGates reached"], names
assert "1. **K1AAA-8**: 40 squares" in p["fields"][0]["value"]
assert "32.5 km (20.2 mi) via W1GATE-10" in p["fields"][1]["value"], p["fields"][1]["value"]
assert "1 iGate" in p["fields"][2]["value"] and "1 iGates" not in p["fields"][2]["value"]
assert "3 ranked" not in p["description"] and "1 ranked" in p["description"], p["description"]
assert len(D.build(data)["embeds"]) == 2 and len(D.build(data, stats)["embeds"]) == 2          # the extra section needs only the leaderboard data
assert "Last 24 hours" not in D.build(data)["embeds"][1]["description"]                        # no stats call: no totals line
pp = D.build(data, stats)["embeds"]
assert pp[0]["fields"][0]["name"] == "Explorer" and pp[0]["title"] == "LoRa APRS Wardriver Leaderboard"
assert pp[1]["title"] == "Interesting LoRa APRS stats"
assert pp[1]["description"].startswith("Not from the Wardriver app."), pp[1]["description"]     # clearly not the app
assert "12,345 packets from 678 stations through 90 iGates" in pp[1]["description"], pp[1]["description"]
xn = [f["name"] for f in pp[1]["fields"]]
assert xn == ["Farthest direct hit, last 7 days", "Most map squares, last 7 days", "Most iGates reached, last 7 days",
              "Balloons and aircraft, last 7 days", "Busiest iGates, last 24 hours", "Busiest digipeaters, last 24 hours"], xn
xv = {f["name"]: f["value"] for f in pp[1]["fields"]}
assert "480.2 km (298.4 mi) via W1GATE-10, up to 44,000 ft" in xv["Balloons and aircraft, last 7 days"], xv
assert "1,500 packets heard on RF" in xv["Busiest iGates, last 24 hours"] and "321 repeats" in xv["Busiest digipeaters, last 24 hours"], xv
assert D.extra({}, None) is None
assert sum(len(f["name"]) + len(f["value"]) for e in pp for f in e["fields"]) < 5000   # Discord allows 6000 characters in one message
D.APP_MIN = 3
assert D.build(data) is None                                           # APP_BOARD_MIN not reached
D.APP_MIN = 1
assert all(len(f["value"]) <= 1024 for f in p["fields"])

got = {}
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        got["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        got["ua"] = self.headers.get("User-Agent")
        self.send_response(204); self.end_headers()
    def log_message(self, *a): pass
s = HTTPServer(("127.0.0.1", 8797), H); threading.Thread(target=s.serve_forever, daemon=True).start()
D.HOOK = "http://127.0.0.1:8797/hook"
assert D.send(D.build(data, stats)) == 204
assert got["body"]["embeds"][0]["title"] == "LoRa APRS Wardriver Leaderboard" and len(got["body"]["embeds"]) == 2 and got["ua"].startswith("loraaprs"), got
s.shutdown()
print("all discord_post tests passed")

# ---- monitor.py: the Discord checks (a fake Discord answers; systemctl is faked)
import monitor as M
M.time.sleep = lambda x: None                       # no waiting between the two tries
answers = []
class W(BaseHTTPRequestHandler):
    def do_GET(self):
        code = answers.pop(0) if answers else 200
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(b'{"id":"1","name":"leaderboard"}')
    def log_message(self, *a): pass
w = HTTPServer(("127.0.0.1", 8794), W); threading.Thread(target=w.serve_forever, daemon=True).start()
HOOKURL = "http://127.0.0.1:8794/api/webhooks/123/SECRETTOKEN"
def run(states, replies):
    M.service_state = lambda name: states[name]
    answers[:] = replies
    s = {"services": {}, "problems": []}
    M.discord_checks(s, HOOKURL)
    return s
ok = {M.DISCORD_TIMER: "active", M.DISCORD_SERVICE: "inactive"}
s = run(ok, [200]); assert s["problems"] == [] and s["discord_webhook"].startswith("OK") and s["discord_last_run"] == "ok", s
s = run(dict(ok, **{M.DISCORD_SERVICE: "activating"}), [200]); assert s["problems"] == [], s        # waiting to retry: not an alarm yet
s = run(dict(ok, **{M.DISCORD_TIMER: "inactive"}), [200]); assert len(s["problems"]) == 1 and "timer is inactive" in s["problems"][0], s
s = run(dict(ok, **{M.DISCORD_SERVICE: "failed"}), [200]); assert "last run failed" in s["problems"][0] and s["discord_last_run"] == "FAILED", s
s = run(ok, [404]); assert len(s["problems"]) == 1 and "rejected (HTTP 404)" in s["problems"][0] and "deleted" in s["problems"][0], s
assert answers == []                                 # a deleted webhook is definite: one look, no retry
s = run(ok, [503, 200]); assert s["problems"] == [], s                                           # one blip is forgiven
s = run(ok, [503, 502]); assert len(s["problems"]) == 1 and "not reachable" in s["problems"][0] and "HTTP 502" in s["problems"][0], s
for x in run(ok, [404])["problems"] + run(ok, [503, 503])["problems"]:
    assert "SECRETTOKEN" not in x and "http" not in x.lower().replace("(http ", ""), x               # the URL never reaches an email or ping
w.shutdown()
print("all monitor Discord tests passed")

# ---- exit codes: "not ready" fails (so systemd retries), "no app drivers yet" does not
def code(mode, data):
    D.fetch = lambda url=None: data if url is None else {}
    sys.argv = ["discord_post.py", mode]
    try: D.main(); return 0
    except SystemExit as e: return e.code
assert code("post", {"ready": False}) == 1 and code("print", {"ready": False}) == 0
assert code("post", {"ready": True, "days": 7, "app": {"stations": 0}}) == 0           # nothing to post is not a failure
print("all exit code tests passed")
