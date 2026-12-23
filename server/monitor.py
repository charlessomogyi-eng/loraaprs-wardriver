#!/usr/bin/env python3
"""LoRa APRS Wardriver: health monitor.

  monitor.py check    every 5 minutes (systemd timer): checks the services, the
                      packet flow, the disk, the public API, the web pages and more
                      (checks.py); pings Healthchecks.io
                      (HC_PING_URL) with success or failure. If this machine dies,
                      the pings stop and Healthchecks.io emails you.
  monitor.py report   4 times a day: emails a health report (SMTP_* settings).
  monitor.py print    prints the report here, sends nothing.
  monitor.py alert-test  sends one test line to the private infrastructure-alerts channel (DISCORD_ALERTS_WEBHOOK).

Settings come from /etc/loraaprs-wardriver.env:
  HC_PING_URL   https://hc-ping.com/<uuid>   (optional)
  SMTP_HOST, SMTP_PORT (465 = implicit TLS, 587 = STARTTLS), SMTP_USER, SMTP_PASS, MAIL_FROM, MAIL_TO
                (for report; with Cloudflare Email Service: smtp.mx.cloudflare.net, 465,
                 user api_token, password a Cloudflare API token with Email Sending: Edit)
  PUBLIC_HEALTH_URL  https://api.loraaprs.io/v1/health   (optional, checks the tunnel too)
  DISCORD_LEADERBOARD_WEBHOOK  (optional) when set, the check also makes sure the weekly Discord post is healthy: its timer is
                running, its last run did not fail, and Discord still accepts the webhook (a read-only look, nothing is posted)
  DISCORD_STATUS_WEBHOOK  (optional) public "app-health" channel: a quiet "all is well" post every 3 hours, a quiet "technical issues" post
                if the app goes down, and an "all is well" 10 minutes after it is back (see status_step). Posts are sent without
                notifications, so the channel turns bold but nobody is pinged.
  DISCORD_ALERTS_WEBHOOK  (optional) private "infrastructure-alerts" channel: the technical problem list when something is wrong
                (this one does notify) and a line when it is fixed
  STATUS_STATE  where the status posts remember where they are (default /var/lib/loraaprs-wardriver/status-state.json)
  USAGE_IGNORE  your own callsigns, comma separated, without SSID (optional); left out of the
                "app users" part of the report
Python 3 standard library only.
"""
import json
import os
import shutil
import smtplib
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import checks

DB = os.environ.get("WARDRIVER_DB", "/var/lib/loraaprs-wardriver/packets.db")
OPS_DB = os.environ.get("OPS_DB", "/var/lib/loraaprs-wardriver/ops.db")
USAGE_DB = os.environ.get("USAGE_DB", "/var/lib/loraaprs-wardriver/usage.db")
SERVICES = ["loraaprs-wardriver-listener", "loraaprs-wardriver-api", "cloudflared"]
STALE_MIN = 10
DISK_WARN_PCT = 85
SLOW_API_MS = 2000          # the health answer should take milliseconds; this much means the API is struggling
LOAD_PER_CPU = 1.5          # 5 minute load average per CPU core
MEM_FREE_WARN_PCT = 10      # available memory, as a percent of the total


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def service_state(name):
    try:
        return subprocess.run(["systemctl", "is-active", name], capture_output=True, text=True, timeout=10).stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def http_json(url, timeout=10):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "loraaprs-wardriver-monitor"}), timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except ValueError:
            return e.code, {}
    except (OSError, ValueError) as e:
        return None, {"error": str(e)}


DISCORD_TIMER = "loraaprs-wardriver-discord.timer"
DISCORD_SERVICE = "loraaprs-wardriver-discord.service"


def discord_webhook_status(url):
    """Ask Discord about the webhook (a GET only reads it, nothing is posted). Returns (HTTP code or None, error name or None).
    A blip must not raise an alarm, so a temporary failure is tried twice; 401, 403 and 404 mean the webhook is gone."""
    last = (None, "no answer")
    for attempt in range(2):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "loraaprs-wardriver-monitor"}), timeout=10) as r:
                return r.status, None
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404):
                return e.code, None
            last = (e.code, None)
        except OSError as e:
            last = (None, type(e).__name__)
        if attempt == 0:
            time.sleep(3)
    return last


def discord_checks(s, hook):
    """Fills s with the Discord post's state and adds a problem for each thing that is wrong. The webhook URL is a secret,
    so it never goes into a problem line (those end up in emails and pings)."""
    timer = service_state(DISCORD_TIMER)
    s["services"][DISCORD_TIMER] = timer
    if timer != "active":
        s["problems"].append(f"Discord weekly post: its timer is {timer}, so nothing will be posted (sudo systemctl enable --now {DISCORD_TIMER})")
    last = service_state(DISCORD_SERVICE)
    s["discord_last_run"] = "FAILED" if last == "failed" else "ok"
    if last == "failed":
        s["problems"].append("Discord weekly post: the last run failed (sudo journalctl -u " + DISCORD_SERVICE + " -n 20)")
    code, err = discord_webhook_status(hook)
    if code == 200:
        s["discord_webhook"] = "OK (HTTP 200)"
    elif code in (401, 403, 404):
        s["discord_webhook"] = f"REJECTED (HTTP {code})"
        s["problems"].append(f"Discord webhook was rejected (HTTP {code}). It was probably deleted: make a new one in the channel's settings "
                             "and update DISCORD_LEADERBOARD_WEBHOOK in /etc/loraaprs-wardriver.env")
    else:
        s["discord_webhook"] = f"UNREACHABLE ({'HTTP ' + str(code) if code else err})"
        s["problems"].append(f"Discord is not reachable from this server ({'HTTP ' + str(code) if code else err}), so the weekly post would fail")


def app_users(now):
    """Callsigns the phone page has asked the API about (api.py keeps callsign, first and last time, days, count)."""
    if not os.path.exists(USAGE_DB):
        return {"total": 0, "active_24h": [], "new_24h": [], "new_recent": []}
    ignore = {x.strip().upper().split("-")[0] for x in os.environ.get("USAGE_IGNORE", "").split(",") if x.strip()}
    c = sqlite3.connect(f"file:{USAGE_DB}?mode=ro", uri=True, timeout=5)
    try:
        rows = c.execute("SELECT u.call, u.first_seen, u.last_seen, u.requests, "
                         "(SELECT COUNT(*) FROM usage_days d WHERE d.call = u.call) FROM usage u ORDER BY u.last_seen DESC").fetchall()
    finally:
        c.close()
    rows = [r for r in rows if r[0].split("-")[0] not in ignore]
    day, recent = iso(now - timedelta(hours=24)), iso(now - timedelta(hours=6, minutes=30))
    return {"total": len(rows),
            "active_24h": [r for r in rows if r[2] > day],
            "new_24h": [r for r in rows if r[1] > day],
            "new_recent": [r[0] for r in rows if r[1] > recent]}


def gather():
    now = datetime.now(timezone.utc)
    s = {"time": iso(now), "host": socket.gethostname(), "problems": []}
    s["services"] = {n: service_state(n) for n in SERVICES}
    for n, st in s["services"].items():
        if n == "cloudflared" and st == "unknown":
            continue
        if st != "active":
            s["problems"].append(f"service {n} is {st}")
    try:
        c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
        q = lambda sql, *a: c.execute(sql, a).fetchone()[0]
        s["last_packet"] = q("SELECT MAX(rx_utc) FROM packets")
        s["packets_10min"] = q("SELECT COUNT(*) FROM packets WHERE rx_utc > ?", iso(now - timedelta(minutes=STALE_MIN)))
        s["packets_6h"] = q("SELECT COUNT(*) FROM packets WHERE rx_utc > ?", iso(now - timedelta(hours=6)))
        s["rf_6h"] = q("SELECT COUNT(*) FROM packets WHERE rf=1 AND rx_utc > ?", iso(now - timedelta(hours=6)))
        s["stations_6h"] = q("SELECT COUNT(DISTINCT src) FROM packets WHERE rx_utc > ?", iso(now - timedelta(hours=6)))
        s["igates_6h"] = q("SELECT COUNT(DISTINCT igate) FROM packets WHERE rf=1 AND rx_utc > ?", iso(now - timedelta(hours=6)))
        c.close()
        if not s["packets_10min"]:
            s["problems"].append(f"no packets stored in the last {STALE_MIN} minutes")
    except sqlite3.Error as e:
        s["problems"].append(f"database: {e}")
    s["db_mb"] = round(sum(os.path.getsize(DB + x) for x in ("", "-wal") if os.path.exists(DB + x)) / 1e6, 1)
    du = shutil.disk_usage("/")
    s["disk_used_pct"] = round(du.used / du.total * 100, 1)
    s["disk_free_gb"] = round(du.free / 1e9, 1)
    if s["disk_used_pct"] > DISK_WARN_PCT:
        s["problems"].append(f"disk {s['disk_used_pct']}% full")
    s["load"] = os.getloadavg()
    t = time.monotonic()
    code, body = http_json("http://127.0.0.1:" + os.environ.get("API_PORT", "8787") + "/v1/health")
    s["api_local"] = code
    s["api_local_ms"] = round((time.monotonic() - t) * 1000)
    if code != 200:
        s["problems"].append(f"API on this machine answered {code}: {body.get('error', '')}".strip())
    elif s["api_local_ms"] > SLOW_API_MS:
        s["problems"].append(f"API is slow: the local health check took {s['api_local_ms']} ms")
    else:
        s["problems"] += checks.background_jobs(body) + checks.heard_speed("http://127.0.0.1:" + os.environ.get("API_PORT", "8787"), DB)
    s["problems"] += checks.recent_errors(OPS_DB)
    url = os.environ.get("PUBLIC_HEALTH_URL")
    if url:
        found, s["app_page_down"] = checks.pages()
        s["problems"] += found + checks.planner_files() + checks.certificates() + checks.clock()
        s["problems"] += checks.jobs(["heal", "report", "backup"] + (["globe"] if os.environ.get("DISCORD_GLOBE_WEBHOOK") else []), service_state)
        t = time.monotonic()
        code, body = http_json(url)
        s["api_public"] = code
        s["api_public_ms"] = round((time.monotonic() - t) * 1000)
        if code != 200:
            s["problems"].append(f"public API {url} answered {code}")
        elif s["api_public_ms"] > SLOW_API_MS:
            s["problems"].append(f"public API is slow: the health check through the tunnel took {s['api_public_ms']} ms")
    cpus = os.cpu_count() or 1
    if s["load"][1] / cpus > LOAD_PER_CPU:
        s["problems"].append(f"high load: 5 min average {s['load'][1]:.2f} on {cpus} CPU{'s' if cpus != 1 else ''}")
    try:
        mem = dict((l.split(":")[0], int(l.split()[1])) for l in open("/proc/meminfo") if l.split()[1:2])
        s["mem_avail_pct"] = round(mem["MemAvailable"] / mem["MemTotal"] * 100, 1)
        if s["mem_avail_pct"] < MEM_FREE_WARN_PCT:
            s["problems"].append(f"low memory: {s['mem_avail_pct']}% available")
    except (OSError, KeyError, ValueError, ZeroDivisionError):
        pass
    hook = os.environ.get("DISCORD_LEADERBOARD_WEBHOOK", "").strip()
    if hook:
        discord_checks(s, hook)
    try:
        s["app"] = app_users(now)
    except sqlite3.Error as e:      # the usage log is a side feature: note it, but it is not a server problem
        s["app"] = {"error": str(e)}
    return s


# ---------- Discord status posts ----------
STATUS_STATE = os.environ.get("STATUS_STATE", "/var/lib/loraaprs-wardriver/status-state.json")
ALL_WELL_EVERY = timedelta(hours=3) - timedelta(seconds=150)   # the check runs every 5 min, so aim just under 3 h to keep the clock from drifting
BACK_UP_WAIT = timedelta(minutes=10)                           # how long the app must stay healthy after an outage before "all is well" is posted
FAILS_TO_ANNOUNCE = 2                                          # consecutive bad checks (about 5 to 10 min) before anyone is told; a restart is not an outage
SUPPRESS_NOTIFICATIONS = 1 << 12                               # Discord message flag: shows the channel as unread, sends no notification


def app_down(s):
    """True when the app is not working for its users: its page does not load, the API is not answering (here or through the public tunnel), a service it needs
    is stopped, or no packets are arriving. Things like a nearly full disk or a Discord webhook problem are real, but they go to the
    infrastructure channel only."""
    if s.get("api_local") != 200 or s.get("app_page_down"):
        return True
    if "api_public" in s and s["api_public"] != 200:
        return True
    if any(s["services"].get(n) not in ("active", "unknown") for n in SERVICES):
        return True
    return not s.get("packets_10min")


def norm_problems(problems):
    """The problem list with digits removed, so a count that changes ('disk 86% full', '87%') is not a new problem."""
    return sorted("".join(ch for ch in p if not ch.isdigit()) for p in problems)


def status_embed(kind, now):
    stamp = iso(now)
    if kind == "down":
        return {"title": "The Wardriver app is having technical issues",
                "description": "Something is not working right now, so the app may be slow or may not load results. We are on it and this should be resolved soon.",
                "color": 0xE08C1A, "timestamp": stamp}
    desc = "The Wardriver app and its data are running normally."
    if kind == "back":
        desc = "The earlier technical issue is resolved. The Wardriver app and its data are running normally again."
    return {"title": "All is well", "description": desc, "color": 0x4FB06D, "timestamp": stamp}


def post_webhook(url, embed, silent):
    """Posts one embed. Returns True when Discord accepted it. The URL is a secret and is never printed."""
    body = {"embeds": [embed], "allowed_mentions": {"parse": []}}
    if silent:
        body["flags"] = SUPPRESS_NOTIFICATIONS
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "loraaprs-wardriver-monitor"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return 200 <= r.status < 300
    except urllib.error.HTTPError as e:
        print("discord post: HTTP", e.code, file=sys.stderr)
    except OSError as e:
        print("discord post:", type(e).__name__, file=sys.stderr)
    return False


def status_step(st, now, down, problems, send_status, send_alert):
    """One check's worth of the app-health logic. st is the saved state (a dict, changed and returned), now a datetime, down whether the
    app is unhealthy this time, problems the full problem list, send_status(kind) and send_alert(text) post and return True when sent.

    app-health channel (quiet):
      healthy and no outage announced:   "all is well" every 3 hours
      down for FAILS_TO_ANNOUNCE checks: one "technical issues" post (not repeated while it stays down)
      back up and healthy for 10 min:    "all is well" at once, and the 3 hour clock restarts from that post
    infrastructure-alerts channel: the problem list when it changes, and a line when everything is clear again."""
    iso_now = iso(now)
    ts = lambda k: datetime.fromisoformat(st[k]) if st.get(k) else None
    if down:
        st["fails"] = st.get("fails", 0) + 1
        st["healthy_since"] = None
        if st["fails"] >= FAILS_TO_ANNOUNCE and not st.get("announced_down"):
            if send_status("down"):
                st["announced_down"] = True
                st["down_since"] = iso_now
                st["post_failures"] = 0
            else:
                st["post_failures"] = st.get("post_failures", 0) + 1
    else:
        st["fails"] = 0
        if st.get("announced_down"):
            st["healthy_since"] = st.get("healthy_since") or iso_now
            if now - ts("healthy_since") >= BACK_UP_WAIT:
                if send_status("back"):
                    st.update(announced_down=False, healthy_since=None, down_since=None, last_ok_post=iso_now, post_failures=0)
                else:
                    st["post_failures"] = st.get("post_failures", 0) + 1
        else:
            last = ts("last_ok_post")
            if last is None or now - last >= ALL_WELL_EVERY:
                if send_status("ok"):
                    st["last_ok_post"] = iso_now
                    st["post_failures"] = 0
                else:
                    st["post_failures"] = st.get("post_failures", 0) + 1
    # private channel
    if problems:
        st["bad_checks"] = st.get("bad_checks", 0) + 1
        key = norm_problems(problems)
        if st["bad_checks"] >= FAILS_TO_ANNOUNCE and st.get("alerted") != key:
            if send_alert("Problems on the Wardriver server:\n" + "\n".join("- " + p for p in problems)):
                st["alerted"] = key
    else:
        st["bad_checks"] = 0
        if st.get("alerted") is not None:
            if send_alert("All clear: the problems on the Wardriver server are gone."):
                st["alerted"] = None
    return st


def load_state():
    try:
        with open(STATUS_STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(st):
    tmp = STATUS_STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATUS_STATE)


def tech_block(s):
    """The raw numbers for the private infrastructure channel, for someone who reads logs. Never holds a webhook URL."""
    sv = " ".join(f"{n.replace('loraaprs-wardriver-', '')}={st}" for n, st in s["services"].items())
    fields = [("host", s["host"]), ("utc", s["time"]), ("services", sv), ("api local/public", f"{s.get('api_local')}/{s.get('api_public', '-')}"),
              ("api ms local/public", f"{s.get('api_local_ms')}/{s.get('api_public_ms', '-')}"), ("mem available", f"{s.get('mem_avail_pct')}%"),
              ("last packet", s.get("last_packet")), ("packets 10min/6h", f"{s.get('packets_10min')}/{s.get('packets_6h')}"),
              ("disk used/free", f"{s.get('disk_used_pct')}% / {s.get('disk_free_gb')} GB"), ("db MB", s.get("db_mb")),
              ("load", " ".join(f"{x:.2f}" for x in s["load"]))]
    return "\n\n```\n" + "\n".join(f"{k}: {v}" for k, v in fields if v is not None) + "\n```"


def discord_status(s):
    """Runs after every check. Never lets a Discord or file problem break the check itself."""
    status_hook = os.environ.get("DISCORD_STATUS_WEBHOOK", "").strip()
    alerts_hook = os.environ.get("DISCORD_ALERTS_WEBHOOK", "").strip()
    if not status_hook and not alerts_hook:
        return
    now = datetime.now(timezone.utc)
    send_status = (lambda kind: post_webhook(status_hook, status_embed(kind, now), True)) if status_hook else (lambda kind: True)
    send_alert = ((lambda text: post_webhook(alerts_hook, {"title": "Wardriver server", "description": (text + tech_block(s))[:3900],
                                                           "color": 0xD9534F if text.startswith("Problems") else 0x4FB06D, "timestamp": iso(now)}, False))
                  if alerts_hook else (lambda text: True))
    st = status_step(load_state(), now, app_down(s), s["problems"], send_status, send_alert)
    if status_hook and st.get("post_failures", 0) >= 3 and "app-health" not in " ".join(s["problems"]):
        s["problems"].append("the app-health Discord post keeps failing (sudo journalctl -u loraaprs-wardriver-check -n 30; the webhook may be gone)")
    save_state(st)
    s["confirmed"] = st.get("bad_checks", 0) >= FAILS_TO_ANNOUNCE


def text(s):
    lines = [f"LoRa APRS Wardriver server: {'OK' if not s['problems'] else 'PROBLEMS'}", f"{s['time']} UTC on {s['host']}", ""]
    if s["problems"]:
        lines += ["Problems:"] + [f"  - {p}" for p in s["problems"]] + [""]
    lines += ["Services:"] + [f"  {n}: {st}" for n, st in s["services"].items()] + [""]
    for k, label in [("last_packet", "Last packet"), ("packets_10min", "Packets, last 10 min"), ("packets_6h", "Packets, last 6 h"),
                     ("rf_6h", "Heard on RF by an iGate, last 6 h"), ("stations_6h", "Stations, last 6 h"), ("igates_6h", "iGates, last 6 h"),
                     ("db_mb", "Database (MB)"), ("disk_used_pct", "Disk used (%)"), ("disk_free_gb", "Disk free (GB)"),
                     ("api_local", "API on the server (HTTP)"), ("api_local_ms", "API health, local (ms)"), ("api_public", "Public API (HTTP)"),
                     ("api_public_ms", "API health, public (ms)"), ("mem_avail_pct", "Memory available (%)"),
                     ("discord_webhook", "Discord webhook"), ("discord_last_run", "Last weekly Discord post run")]:
        if k in s:
            lines.append(f"{label}: {s[k]}")
    lines.append("Load: " + " ".join(f"{x:.2f}" for x in s["load"]))
    a = s.get("app")
    if a is not None:
        lines += ["", "Wardriver app users (callsigns the app asked about; your own calls are left out if USAGE_IGNORE is set):"]
        if "error" in a:
            lines.append("  usage log unreadable: " + a["error"])
        elif not a["total"]:
            lines.append("  none yet")
        else:
            lines.append(f"  Ever seen: {a['total']}   Active, last 24 h: {len(a['active_24h'])}   New, last 24 h: {len(a['new_24h'])}")
            for call, first, last, reqs, days in a["active_24h"][:15]:
                new = "  NEW" if call in {r[0] for r in a["new_24h"]} else ""
                lines.append(f"    {call}: last {last.replace('T', ' ')[:16]} UTC, {days} day{'s' if days != 1 else ''} seen, {reqs} requests{new}")
            if len(a["active_24h"]) > 15:
                lines.append(f"    and {len(a['active_24h']) - 15} more")
    return "\n".join(lines) + "\n"


def ping_hc(s):
    url = os.environ.get("HC_PING_URL")
    if not url:
        return
    # A lesser problem (a slow page, a map server that is not ours) has to be there twice before it raises an alarm; an outage does not.
    bad = s["problems"] and (app_down(s) or s.get("confirmed", True))
    try:
        urllib.request.urlopen(urllib.request.Request(url + ("/fail" if bad else ""), data=text(s).encode()[:9000]), timeout=10)
    except OSError:
        pass


def send_mail(s):
    need = ["SMTP_HOST", "SMTP_USER", "SMTP_PASS", "MAIL_FROM", "MAIL_TO"]
    missing = [k for k in need if not os.environ.get(k)]
    if missing:
        sys.exit("report: set " + ", ".join(missing) + " in /etc/loraaprs-wardriver.env")
    m = EmailMessage()
    new_users = (s.get("app") or {}).get("new_recent") or []
    m["Subject"] = (f"[loraaprs wardriver] {'OK' if not s['problems'] else 'PROBLEMS: ' + s['problems'][0]}"
                    + (f" | new app user: {', '.join(new_users[:3])}" if new_users else ""))
    m["From"] = os.environ["MAIL_FROM"]
    m["To"] = os.environ["MAIL_TO"]
    m.set_content(text(s))
    port = int(os.environ.get("SMTP_PORT", "465"))
    # Connect over IPv4 only: Cloudflare API tokens are usually limited to the
    # server's IPv4 address, and a dual-stack host would otherwise try IPv6 first
    # and be refused ("451 Temporary failure checking authorization").
    v4 = ("0.0.0.0", 0)
    if port == 465:   # implicit TLS (Cloudflare Email Service accepts only this)
        smtp = smtplib.SMTP_SSL(os.environ["SMTP_HOST"], port, timeout=30, source_address=v4)
    else:             # STARTTLS, usually 587
        smtp = smtplib.SMTP(os.environ["SMTP_HOST"], port, timeout=30, source_address=v4)
        smtp.starttls()
    with smtp:
        smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
        smtp.send_message(m)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "print"
    s = gather()
    if mode == "check":
        try:
            discord_status(s)
        except Exception as e:                      # the check and its Healthchecks ping matter more than the Discord posts
            print("discord status:", type(e).__name__, e, file=sys.stderr)
        ping_hc(s)
        print(text(s).splitlines()[0])
    elif mode == "alert-test":
        hook = os.environ.get("DISCORD_ALERTS_WEBHOOK", "").strip() or sys.exit("alert-test: set DISCORD_ALERTS_WEBHOOK in /etc/loraaprs-wardriver.env")
        ok = post_webhook(hook, {"title": "Wardriver server", "description": "Test: infrastructure alerts are connected.", "color": 0x5AA3E0,
                                 "timestamp": iso(datetime.now(timezone.utc))}, False)
        print("test sent" if ok else "test FAILED (see above)")
    elif mode == "report":
        send_mail(s)
        print("report sent:", "OK" if not s["problems"] else "; ".join(s["problems"]))
    else:
        print(text(s), end="")
