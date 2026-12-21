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
assert D.build({"ready": True, "days": 7, "stations": 900, **view, "app": {"stations": 0, "explorer": [], "reach": [], "igates": []}}) is None   # whole network only: nothing to post
p = D.build(data)["embeds"][0]
names = [f["name"] for f in p["fields"]]
assert names == ["Explorer", "Farthest reach", "iGates reached"], names
assert "1. **K1AAA-8**: 40 squares" in p["fields"][0]["value"]
assert "32.5 km (20.2 mi) via W1GATE-10" in p["fields"][1]["value"], p["fields"][1]["value"]
assert "1 iGate" in p["fields"][2]["value"] and "1 iGates" not in p["fields"][2]["value"]
assert "3 ranked" not in p["description"] and "1 ranked" in p["description"], p["description"]
assert not any("All stations" in f["name"] for f in p["fields"])         # nothing from the whole network is posted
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
assert D.send(D.build(data)) == 204
assert got["body"]["embeds"][0]["title"] == "LoRa APRS Wardriver Leaderboard" and got["ua"].startswith("loraaprs"), got
s.shutdown()
print("all discord_post tests passed")
