#!/usr/bin/env python3
"""Tests for the app-health / infrastructure-alerts Discord logic in monitor.py. No network: posts are recorded, not sent.
Run: python3 server/test_status.py"""
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import monitor as m

T0 = datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc)


class Sim:
    """Runs status_step every 5 minutes with a scripted health and records what would be posted."""
    def __init__(self):
        self.st, self.now, self.status, self.alerts, self.fail_post = {}, T0, [], [], False

    def run(self, minutes, down=False, problems=None):
        for _ in range(minutes // 5):
            self.now += timedelta(minutes=5)
            self.st = m.status_step(self.st, self.now, down, problems if problems is not None else (["api down"] if down else []),
                                    self.send_status, self.send_alert)

    def send_status(self, kind):
        if self.fail_post:
            return False
        self.status.append((int((self.now - T0).total_seconds() // 60), kind)); return True

    def send_alert(self, text):
        self.alerts.append((int((self.now - T0).total_seconds() // 60), text)); return True


class Status(unittest.TestCase):
    def test_all_well_every_three_hours(self):
        s = Sim(); s.run(60 * 10)
        self.assertEqual([k for _, k in s.status], ["ok"] * 4)
        mins = [t for t, _ in s.status]
        self.assertEqual(mins[0], 5)                                   # first check posts at once
        for a, b in zip(mins, mins[1:]):
            self.assertIn(b - a, (175, 180))                           # about every 3 hours, not drifting

    def test_blip_is_not_announced(self):
        s = Sim(); s.run(5); s.run(5, down=True); s.run(60)
        self.assertEqual([k for _, k in s.status], ["ok"])             # one bad check (a restart) says nothing

    def test_outage_one_post_then_back_after_ten_minutes(self):
        s = Sim(); s.run(10)                                           # all is well posted
        s.run(60, down=True)
        self.assertEqual([k for _, k in s.status], ["ok", "down"])     # one issue post, not one per check
        s.run(5); first_healthy = s.now                                # healthy again: the 10 minutes start here
        s.run(5); self.assertEqual(len(s.status), 2)                   # 5 minutes in: not yet
        s.run(5)                                                       # 10 minutes healthy
        self.assertEqual([k for _, k in s.status], ["ok", "down", "back"])
        self.assertEqual(s.now - first_healthy, timedelta(minutes=10))
        back = s.status[2][0]
        s.run(60 * 3)                                                  # the 3 hour clock restarts from the "back" post
        self.assertEqual([k for _, k in s.status][3:], ["ok"])
        self.assertAlmostEqual(s.status[3][0] - back, 180, delta=5)

    def test_back_does_not_wait_for_three_hour_mark(self):
        s = Sim(); s.run(5)                                            # ok posted at minute 5
        s.run(15, down=True); s.run(15)                                # down, then up
        kinds = [k for _, k in s.status]
        self.assertEqual(kinds, ["ok", "down", "back"])
        self.assertLess(s.status[2][0], 60)                            # well before the 3 hour mark

    def test_flapping_during_recovery_waits_again(self):
        s = Sim(); s.run(5); s.run(15, down=True); s.run(5)            # healthy 5 min
        s.run(5, down=True)                                            # down again: no second "down" post
        s.run(5); s.run(5); s.run(5)                                   # healthy again: the 10 minutes start over
        kinds = [k for _, k in s.status]
        self.assertEqual(kinds.count("down"), 1); self.assertEqual(kinds[-1], "back")

    def test_failed_post_is_retried(self):
        s = Sim(); s.fail_post = True; s.run(15)
        self.assertEqual(s.status, []); self.assertGreaterEqual(s.st["post_failures"], 3)
        s.fail_post = False; s.run(5)
        self.assertEqual([k for _, k in s.status], ["ok"])

    def test_alerts_channel(self):
        s = Sim(); s.run(5, problems=["disk 86% full"])               # one bad check: nothing yet
        self.assertEqual(s.alerts, [])
        s.run(10, problems=["disk 86% full"]); self.assertEqual(len(s.alerts), 1)
        s.run(10, problems=["disk 87% full"]); self.assertEqual(len(s.alerts), 1)   # a changed number is not a new problem
        s.run(10, problems=["disk 87% full", "no packets stored in the last 10 minutes"]); self.assertEqual(len(s.alerts), 2)
        s.run(10, problems=[]); self.assertTrue(s.alerts[-1][1].startswith("All clear"))
        self.assertEqual(len(s.alerts), 3)
        self.assertEqual(s.status[-1][1], "ok")                        # disk trouble alone never tells the public anything

    def test_app_down_rules(self):
        ok = {"api_local": 200, "api_public": 200, "services": {n: "active" for n in m.SERVICES}, "packets_10min": 50}
        self.assertFalse(m.app_down(ok))
        self.assertTrue(m.app_down(dict(ok, api_local=None)))
        self.assertTrue(m.app_down(dict(ok, api_public=502)))
        self.assertTrue(m.app_down(dict(ok, packets_10min=0)))
        self.assertTrue(m.app_down(dict(ok, services=dict(ok["services"], **{"loraaprs-wardriver-api": "failed"}))))
        self.assertFalse(m.app_down(dict(ok, services=dict(ok["services"], cloudflared="unknown"))))
        noweb = dict(ok); del noweb["api_public"]; self.assertFalse(m.app_down(noweb))


class Posting(unittest.TestCase):
    def test_post_is_silent_and_pings_nobody(self):
        got = []
        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"])))); self.send_response(204); self.end_headers()
            def log_message(self, *a): pass
        srv = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_port}/hook"
        self.assertTrue(m.post_webhook(url, m.status_embed("ok", T0), True))
        self.assertTrue(m.post_webhook(url, m.status_embed("down", T0), False))
        srv.shutdown()
        self.assertEqual(got[0]["flags"], 4096); self.assertEqual(got[0]["allowed_mentions"], {"parse": []})
        self.assertNotIn("flags", got[1])                              # the private alert channel is allowed to notify
        self.assertEqual(got[0]["embeds"][0]["title"], "All is well")
        self.assertIn("technical issues", got[1]["embeds"][0]["title"])
        self.assertIn("resolved soon", got[1]["embeds"][0]["description"])
        self.assertIn("resolved", m.status_embed("back", T0)["description"])

    def test_unreachable_discord_returns_false(self):
        self.assertFalse(m.post_webhook("http://127.0.0.1:9/hook", m.status_embed("ok", T0), True))

    def test_state_file_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            m.STATUS_STATE = os.path.join(d, "s.json")
            self.assertEqual(m.load_state(), {})
            m.save_state({"fails": 1}); self.assertEqual(m.load_state(), {"fails": 1})
            open(m.STATUS_STATE, "w").write("not json"); self.assertEqual(m.load_state(), {})


if __name__ == "__main__":
    unittest.main()
