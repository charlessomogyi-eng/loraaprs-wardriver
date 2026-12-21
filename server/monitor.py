#!/usr/bin/env python3
"""LoRa APRS Wardriver: health monitor.

  monitor.py check    every 5 minutes (systemd timer): checks the services, the
                      packet flow, the disk and the public API; pings Healthchecks.io
                      (HC_PING_URL) with success or failure. If this machine dies,
                      the pings stop and Healthchecks.io emails you.
  monitor.py report   4 times a day: emails a health report (SMTP_* settings).
  monitor.py print    prints the report here, sends nothing.

Settings come from /etc/loraaprs-wardriver.env:
  HC_PING_URL   https://hc-ping.com/<uuid>   (optional)
  SMTP_HOST, SMTP_PORT (465 = implicit TLS, 587 = STARTTLS), SMTP_USER, SMTP_PASS, MAIL_FROM, MAIL_TO
                (for report; with Cloudflare Email Service: smtp.mx.cloudflare.net, 465,
                 user api_token, password a Cloudflare API token with Email Sending: Edit)
  PUBLIC_HEALTH_URL  https://api.loraaprs.io/v1/health   (optional, checks the tunnel too)
  DISCORD_LEADERBOARD_WEBHOOK  (optional) when set, the check also makes sure the weekly Discord post is healthy: its timer is
                running, its last run did not fail, and Discord still accepts the webhook (a read-only look, nothing is posted)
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

DB = os.environ.get("WARDRIVER_DB", "/var/lib/loraaprs-wardriver/packets.db")
USAGE_DB = os.environ.get("USAGE_DB", "/var/lib/loraaprs-wardriver/usage.db")
SERVICES = ["loraaprs-wardriver-listener", "loraaprs-wardriver-api", "cloudflared"]
STALE_MIN = 10
DISK_WARN_PCT = 85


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
    code, body = http_json("http://127.0.0.1:" + os.environ.get("API_PORT", "8787") + "/v1/health")
    s["api_local"] = code
    if code != 200:
        s["problems"].append(f"API on this machine answered {code}: {body.get('error', '')}".strip())
    url = os.environ.get("PUBLIC_HEALTH_URL")
    if url:
        code, body = http_json(url)
        s["api_public"] = code
        if code != 200:
            s["problems"].append(f"public API {url} answered {code}")
    hook = os.environ.get("DISCORD_LEADERBOARD_WEBHOOK", "").strip()
    if hook:
        discord_checks(s, hook)
    try:
        s["app"] = app_users(now)
    except sqlite3.Error as e:      # the usage log is a side feature: note it, but it is not a server problem
        s["app"] = {"error": str(e)}
    return s


def text(s):
    lines = [f"LoRa APRS Wardriver server: {'OK' if not s['problems'] else 'PROBLEMS'}", f"{s['time']} UTC on {s['host']}", ""]
    if s["problems"]:
        lines += ["Problems:"] + [f"  - {p}" for p in s["problems"]] + [""]
    lines += ["Services:"] + [f"  {n}: {st}" for n, st in s["services"].items()] + [""]
    for k, label in [("last_packet", "Last packet"), ("packets_10min", "Packets, last 10 min"), ("packets_6h", "Packets, last 6 h"),
                     ("rf_6h", "Heard on RF by an iGate, last 6 h"), ("stations_6h", "Stations, last 6 h"), ("igates_6h", "iGates, last 6 h"),
                     ("db_mb", "Database (MB)"), ("disk_used_pct", "Disk used (%)"), ("disk_free_gb", "Disk free (GB)"),
                     ("api_local", "API on the server (HTTP)"), ("api_public", "Public API (HTTP)"),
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
    try:
        urllib.request.urlopen(urllib.request.Request(url + ("/fail" if s["problems"] else ""), data=text(s).encode()[:9000]), timeout=10)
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
        ping_hc(s)
        print(text(s).splitlines()[0])
    elif mode == "report":
        send_mail(s)
        print("report sent:", "OK" if not s["problems"] else "; ".join(s["problems"]))
    else:
        print(text(s), end="")
