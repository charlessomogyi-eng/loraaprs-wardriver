"""Tests for discord_post.py. Run: python3 server/test_discord.py"""
import json, os, sys, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import discord_post as D

def row(i, call, v, **x): return {"rank": i, "call": call, "value": v, **x}
view = {"stations": 3, "explorer": [row(1, "K1AAA-8", 40), row(2, "K1BBB-7", 12)],
        "reach": [row(1, "K1AAA-8", 32.5, reach_igate="W1GATE-10")], "igates": [row(1, "K1AAA-8", 1)]}
data = {"ready": True, "days": 7, "stations": 3, **view, "app": {**view, "stations": 1}}

assert D.build({"ready": False}) is None
assert D.build({"ready": True, "days": 7, "stations": 0, "explorer": [], "reach": [], "igates": [], "app": {"stations": 0}}) is None
p = D.build(data)["embeds"][0]
names = [f["name"] for f in p["fields"]]
assert not any(n.startswith("App drivers") for n in names), names        # fewer than 3 app users: no app board
assert names == ["All stations: Explorer", "All stations: Farthest reach", "All stations: iGates reached"], names
assert "1. **K1AAA-8**: 40 squares" in p["fields"][0]["value"]
assert "32.5 km (20.2 mi) via W1GATE-10" in p["fields"][1]["value"], p["fields"][1]["value"]
assert "1 iGate" in p["fields"][2]["value"] and "1 iGates" not in p["fields"][2]["value"]
data["app"]["stations"] = 3
names = [f["name"] for f in D.build(data)["embeds"][0]["fields"]]
assert names[0] == "App drivers: Explorer" and "All stations: Explorer" in names, names   # app board first
assert all(len(f["value"]) <= 1024 for f in D.build(data)["embeds"][0]["fields"])

got = {}
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        got["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        got["ua"] = self.headers.get("User-Agent")
        self.send_response(204); self.end_headers()
    def log_message(self, *a): pass
s = HTTPServer(("127.0.0.1", 8797), H); threading.Thread(target=s.serve_forever, daemon=True).start()
D.HOOK = "http://127.0.0.1:8797/hook"
assert D.send(D.build(data)) == 204
assert got["body"]["embeds"][0]["title"] == "LoRa APRS Wardriver Leaderboard" and got["ua"].startswith("loraaprs"), got
s.shutdown()
print("all discord_post tests passed")
