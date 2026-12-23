#!/usr/bin/env python3
"""LoRa APRS Wardriver: repair job. Runs as root every 2 minutes and restarts what the services cannot restart by themselves.

  the public API does not answer but the local one does    restart cloudflared (the tunnel)
  the local API does not answer                            restart the API
  no packet stored for 15 minutes                          restart the listener
  one of the three is in the state "failed"                start it again

A fault has to be seen on 2 runs in a row, and a service is restarted at most once per 20 minutes and 5 times per day, so a fault that a
restart does not cure (APRS-IS or Cloudflare down) does not turn into a restart loop. Each restart is written to the journal and to
the infrastructure-alerts channel (DISCORD_ALERTS_WEBHOOK). A service you stopped yourself (state "inactive") is left alone.
Settings come from /etc/loraaprs-wardriver.env. Python 3 standard library only.
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

API, LISTENER, TUNNEL = "loraaprs-wardriver-api", "loraaprs-wardriver-listener", "cloudflared"
STATE = os.path.join(os.environ.get("STATE_DIRECTORY", "/var/lib/loraaprs-wardriver-heal"), "state.json")
RUNS, GAP_S, PER_DAY = 2, 20 * 60, 5
NO_PACKETS_S = 15 * 60


def ask(url):
    """(HTTP status or None, answer)"""
    if not url:
        return None, {}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "loraaprs-wardriver-heal"}), timeout=15) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except (OSError, ValueError):
            return e.code, {}
    except (OSError, ValueError):
        return None, {}


def unit_state(name):
    try:
        return subprocess.run(["systemctl", "is-active", name], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def age_s(iso, now):
    from datetime import datetime
    try:
        return now - datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return 0


def faults(units, local, public, has_public, now):
    """{service: reason} for what a restart may cure. local and public are the answers of ask()."""
    out = {n: "it had failed" for n, st in units.items() if st == "failed"}
    answered = local[0] in (200, 503) and "ok" in local[1]                 # 503 with a body: the API works, packets are missing
    if units.get(API) == "active" and not answered:
        out[API] = "it did not answer on this machine"
    if answered and units.get(LISTENER) == "active" and age_s(local[1].get("last_packet"), now) > NO_PACKETS_S:
        out[LISTENER] = "no packets for over 15 minutes"
    if answered and has_public and units.get(TUNNEL) == "active" and "ok" not in public[1]:
        out[TUNNEL] = "api.loraaprs.io did not answer while the API itself did"
    return out


def decide(st, found, now):
    """Which services to restart now. st is the saved state: {"seen": {service: runs in a row}, "done": {service: [times]}}."""
    seen, done = st.setdefault("seen", {}), st.setdefault("done", {})
    st["seen"] = seen = {n: seen.get(n, 0) + 1 for n in found}
    go = []
    for n in found:
        times = done[n] = [t for t in done.get(n, []) if now - t < 86400]
        if seen[n] >= RUNS and len(times) < PER_DAY and (not times or now - times[-1] >= GAP_S):
            times.append(now)
            go.append(n)
    return go


def tell(text):
    print(text, flush=True)
    hook = os.environ.get("DISCORD_ALERTS_WEBHOOK", "").strip()
    if not hook:
        return
    body = {"embeds": [{"title": "Wardriver server: automatic repair", "description": text, "color": 0xE08C1A}], "allowed_mentions": {"parse": []}}
    req = urllib.request.Request(hook, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "User-Agent": "loraaprs-wardriver-heal"})
    try:
        urllib.request.urlopen(req, timeout=15).close()
    except OSError as e:
        print("discord:", type(e).__name__, file=sys.stderr)


def main():
    dry = "--dry-run" in sys.argv
    try:
        with open(STATE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    now, pub = time.time(), os.environ.get("PUBLIC_HEALTH_URL")
    units = {n: unit_state(n) for n in (API, LISTENER, TUNNEL)}
    local = ask("http://127.0.0.1:" + os.environ.get("API_PORT", "8787") + "/v1/health")
    found = faults(units, local, ask(pub), bool(pub), now)
    if dry:
        print("services:", units, "\nwould repair:", found or "nothing")
        return
    go = decide(st, found, now)
    with open(STATE, "w") as f:
        json.dump(st, f)
    for n in go:
        r = subprocess.run(["systemctl", "restart", n], capture_output=True, text=True, timeout=90)
        tell(f"Restarted {n}: {found[n]}." + ("" if r.returncode == 0 else f" The restart did not work: {r.stderr.strip()[:300]}"))


if __name__ == "__main__":
    main()
