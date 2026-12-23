"""Test globe.py against a small local stand-in for the API and Discord. Skips if python3-pil or cairo is missing."""
import json, os, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import globe
except ImportError as e:
    print("skipped:", e); sys.exit(0)

SEEN, GONE = [], [False]
LIVE = {"ready": True, "columns": ["call", "lat", "lon", "kind"],
        "stations": [["A", 40.4, -74.5, "igate"], ["B", 52.0, 5.0, "moving"], ["C", -23.0, -46.0, "new-kind"]]}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def answer(self, code, obj):
        self.send_response(code); self.end_headers(); self.wfile.write(json.dumps(obj).encode())

    def do_GET(self): self.answer(200, LIVE)

    def do_POST(self):
        SEEN.append((self.command, self.path, self.rfile.read(int(self.headers["Content-Length"]))))
        if self.command == "PATCH" and GONE[0]:
            return self.answer(404, {})
        self.answer(200, {"id": "111"})

    do_PATCH = do_POST


srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_address[1]}"
with tempfile.TemporaryDirectory() as d:
    gif = os.path.join(d, "g.gif")
    globe.build(globe.fetch_stations(base + "/v1/live"), gif, "test")
    data = open(gif, "rb").read()
    assert data[:6] == b"GIF89a" and len(data) < 8_000_000
    hook, state = base + "/api/webhooks/1/tok", os.path.join(d, "message")
    assert globe.post(hook, data, state) == "posted"
    assert SEEN[-1][0] == "POST" and b'"flags": 4096' in SEEN[-1][2]
    assert globe.post(hook, data, state) == "edited"
    assert SEEN[-1][:2] == ("PATCH", "/api/webhooks/1/tok/messages/111") and b"flags" not in SEEN[-1][2].split(b"filename=")[0]
    other = base + "/api/webhooks/2/tok"                      # a second channel gets a message of its own, the first keeps its one
    assert globe.post(other, data, state) == "posted" and globe.post(other, data, state) == "edited" and globe.post(hook, data, state) == "edited"
    GONE[0] = True
    assert globe.post(hook, data, state) == "posted"
srv.shutdown()
print("globe tests passed")
