#!/usr/bin/env python3
"""LoRa APRS Wardriver: post the weekly leaderboard to a Discord channel.

  discord_post.py print   shows the post here, sends nothing
  discord_post.py post    sends it to the Discord webhook

Settings come from /etc/loraaprs-wardriver.env:
  DISCORD_LEADERBOARD_WEBHOOK  the webhook URL of the channel to post in (required for post)
  LEADERBOARD_URL              default http://127.0.0.1:8787/v1/leaderboard?days=7
  APP_BOARD_MIN                the app board is shown once this many people have used the app (default 3)
The webhook URL is a secret: it lives only in that file, never in this repository.
Python 3 standard library only.
"""
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone

URL = os.environ.get("LEADERBOARD_URL", "http://127.0.0.1:8787/v1/leaderboard?days=7")
HOOK = os.environ.get("DISCORD_LEADERBOARD_WEBHOOK", "").strip()
APP_MIN = int(os.environ.get("APP_BOARD_MIN", "3"))
APP_LINK = "https://loraaprs.io/wardriver/app/"
AMBER = 0xE08C1A
TOP = 5


def fetch():
    r = urllib.request.Request(URL, headers={"User-Agent": "loraaprs-wardriver-post/1.0"})
    with urllib.request.urlopen(r, timeout=15) as x:
        return json.loads(x.read())


def km_mi(km):
    return f"{km:g} km ({km * 0.621371:.1f} mi)"


def lines(rows, kind):
    out = []
    for r in rows[:TOP]:
        v = r["value"]
        if kind == "squares":
            val = f"{v} squares"
        elif kind == "igates":
            val = f"{v} iGate" + ("" if v == 1 else "s")
        else:
            val = km_mi(v)
            if r.get("reach_igate"):
                val += f" via {r['reach_igate']}"
        out.append(f"{r['rank']}. **{r['call']}**: {val}")
    return "\n".join(out)


def section(view, label):
    """Three fields for one board, or none when it has no rows."""
    fields = []
    for key, title, kind in (("explorer", "Explorer", "squares"), ("reach", "Farthest reach", "km"), ("igates", "iGates reached", "igates")):
        if view.get(key):
            fields.append({"name": f"{label}: {title}", "value": lines(view[key], kind), "inline": False})
    return fields


def build(data):
    """The Discord payload, or None when there is nothing worth posting."""
    if not data.get("ready"):
        return None
    days = data.get("days", 7)
    fields = []
    app = data.get("app") or {}
    if app.get("stations", 0) >= APP_MIN:
        fields += section(app, "App drivers")
    fields += section(data, "All stations")
    if not fields:
        return None
    return {"embeds": [{
        "title": "LoRa APRS Wardriver Leaderboard",
        "description": f"Last {days} days, {data.get('stations', 0)} station" + ("" if data.get("stations", 0) == 1 else "s") + " ranked.",
        "color": AMBER,
        "fields": fields,
        "footer": {"text": "Drive with the app: loraaprs.io/wardriver/app (Stats tab)"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }]}


def send(payload):
    body = json.dumps(payload).encode()
    r = urllib.request.Request(HOOK, data=body, method="POST",
                               headers={"Content-Type": "application/json", "User-Agent": "loraaprs-wardriver-post/1.0"})
    with urllib.request.urlopen(r, timeout=15) as x:
        return x.status


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "print"
    if mode not in ("print", "post"):
        sys.exit("usage: discord_post.py print|post")
    payload = build(fetch())
    if payload is None:
        print("nothing to post (the leaderboard is not ready or is empty)")
        sys.exit(1 if mode == "post" else 0)
    if mode == "print":
        e = payload["embeds"][0]
        print(e["title"]); print(e["description"]); print()
        for f in e["fields"]:
            print(f["name"]); print(f["value"]); print()
        print(e["footer"]["text"])
        return
    if not HOOK:
        sys.exit("DISCORD_LEADERBOARD_WEBHOOK is not set")
    status = send(payload)
    print("posted, Discord answered", status)


if __name__ == "__main__":
    main()
