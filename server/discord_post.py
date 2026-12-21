#!/usr/bin/env python3
"""LoRa APRS Wardriver: post the weekly app leaderboard to a Discord channel.
The main board lists only people who used the phone app. A second, clearly labelled section below it shows
other LoRa APRS stats for the whole network (not from the app), the same ones the app's Stats tab publishes.

  discord_post.py print   shows the post here, sends nothing
  discord_post.py post    sends it to the Discord webhook

Settings come from /etc/loraaprs-wardriver.env:
  DISCORD_LEADERBOARD_WEBHOOK  the webhook URL of the channel to post in (required for post)
  LEADERBOARD_URL              default http://127.0.0.1:8787/v1/leaderboard?days=7
  STATS_URL                    default http://127.0.0.1:8787/v1/stats?hours=24
  APP_BOARD_MIN                nothing is posted until this many people have used the app (default 1)
The webhook URL is a secret: it lives only in that file, never in this repository.
Python 3 standard library only.
"""
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone

URL = os.environ.get("LEADERBOARD_URL", "http://127.0.0.1:8787/v1/leaderboard?days=7")
STATS_URL = os.environ.get("STATS_URL", "http://127.0.0.1:8787/v1/stats?hours=24")
HOOK = os.environ.get("DISCORD_LEADERBOARD_WEBHOOK", "").strip()
APP_MIN = int(os.environ.get("APP_BOARD_MIN", "1"))
APP_LINK = "https://loraaprs.io/wardriver/app/"
AMBER = 0xE08C1A
GREY = 0x8A8F98
TOP = 5


def fetch(url=None):
    r = urllib.request.Request(url or URL, headers={"User-Agent": "loraaprs-wardriver-post/1.0"})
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
        elif kind == "rf":
            val = f"{v:,} packets heard on RF"
        elif kind == "repeats":
            val = f"{v:,} repeats"
        else:
            val = km_mi(v)
            if r.get("reach_igate"):
                val += f" via {r['reach_igate']}"
            if r.get("alt_ft"):
                val += f", up to {r['alt_ft']:,} ft"
        out.append(f"{r['rank']}. **{r['call']}**: {val}")
    return "\n".join(out)


def section(view):
    """Three fields for the app board, or none when it has no rows."""
    fields = []
    for key, title, kind in (("explorer", "Explorer", "squares"), ("reach", "Farthest reach", "km"), ("igates", "iGates reached", "igates")):
        if view.get(key):
            fields.append({"name": title, "value": lines(view[key], kind), "inline": False})
    return fields


def ranked(items, field):
    """Rank rows that come without a rank (the stats lists)."""
    return [{"rank": i, "call": r["call"], "value": r[field]} for i, r in enumerate(items or [], 1)]


def extra(data, stats):
    """The "interesting stats" embed: the whole LoRa APRS network, not the app. None when there is nothing to show."""
    fields = []
    for title, rows, kind in (
            ("Farthest direct hit, last 7 days", data.get("reach"), "km"),
            ("Most map squares, last 7 days", data.get("explorer"), "squares"),
            ("Most iGates reached, last 7 days", data.get("igates"), "igates"),
            ("Balloons and aircraft, last 7 days", data.get("air"), "km"),
            ("Busiest iGates, last 24 hours", ranked((stats or {}).get("top_igates"), "rf_packets"), "rf"),
            ("Busiest digipeaters, last 24 hours", ranked((stats or {}).get("top_digis"), "repeats"), "repeats")):
        if rows:
            fields.append({"name": title, "value": lines(rows, kind), "inline": False})
    if not fields:
        return None
    t = (stats or {}).get("totals") or {}
    line = ""
    if t.get("packets"):
        st, ig = t.get("stations", 0), t.get("igates", 0)
        line = (f" Last 24 hours: {t['packets']:,} packets from {st:,} station{'' if st == 1 else 's'}"
                f" through {ig:,} iGate{'' if ig == 1 else 's'}.")
    return {"title": "Interesting LoRa APRS stats",
            "description": "Not from the Wardriver app. This is everyone on LoRa APRS, whether or not they use the app." + line,
            "color": GREY, "fields": fields}


def build(data, stats=None):
    """The Discord payload, or None when there is nothing worth posting."""
    if not data.get("ready"):
        return None
    days = data.get("days", 7)
    app = data.get("app") or {}
    n = app.get("stations", 0)
    if n < max(APP_MIN, 1):
        return None
    fields = section(app)
    if not fields:
        return None
    embeds = [{
        "title": "LoRa APRS Wardriver Leaderboard",
        "description": f"Drivers using the app, last {days} days: {n} ranked.",
        "color": AMBER,
        "fields": fields,
        "footer": {"text": "Join in: loraaprs.io/wardriver/app (Stats tab)"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }]
    more = extra(data, stats)
    if more:
        embeds.append(more)
    return {"embeds": embeds}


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
    try:
        stats = fetch(STATS_URL)
    except Exception as e:           # the extra section is optional: a failed stats call must not stop the post
        print("stats unavailable, posting without them:", e)
        stats = None
    data = fetch()
    if not data.get("ready"):        # the API has just started: a failure, so the service retries in a few minutes
        print("the leaderboard is not ready yet")
        sys.exit(0 if mode == "print" else 1)
    payload = build(data, stats)
    if payload is None:
        print("nothing to post: no app drivers are ranked yet")
        return
    if mode == "print":
        for e in payload["embeds"]:
            print(e["title"]); print(e["description"]); print()
            for f in e["fields"]:
                print(f["name"]); print(f["value"]); print()
            if e.get("footer"):
                print(e["footer"]["text"]); print()
        return
    if not HOOK:
        sys.exit("DISCORD_LEADERBOARD_WEBHOOK is not set")
    status = send(payload)
    print("posted, Discord answered", status)


if __name__ == "__main__":
    main()
