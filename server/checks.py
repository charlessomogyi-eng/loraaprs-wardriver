"""LoRa APRS Wardriver: the wider checks of monitor.py, beyond "are the services up".

Each function takes the settings it needs and returns a list of problem lines (empty when all is well). None of them raises: a check that
cannot run says nothing or says so in its line. No secret goes into a line, because the lines end up in emails, pings and Discord.
"""
import contextlib
import json
import os
import re
import socket
import sqlite3
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

SITE = "https://loraaprs.io"
# name, address, a text that has to be in the answer, whether the app is down for its users without it
PAGES = [
    ("Wardriver app page", SITE + "/wardriver/app/", "LoRa APRS Wardriver", True),
    ("Wardriver app offline file", SITE + "/wardriver/app/sw.js", "wardriver-app-v", False),
    ("Wardriver guide", SITE + "/wardriver/", "Wardriver", False),
    ("Coverage map page", SITE + "/wardriver/coverage/", "coverage map", False),
    ("Live map page", SITE + "/live/", "live map", False),
    ("Home page", SITE + "/", "LoRa APRS", False),
    ("RF planner page", SITE + "/rfplanner/", "RF Planner", False),
    ("RF planner terrain (AWS, not ours)", "https://elevation-tiles-prod.s3.amazonaws.com/skadi/N39/N39W105.hgt.gz", None, False),
    ("RF planner place search (OpenStreetMap, not ours)", "https://nominatim.openstreetmap.org/status", "OK", False),
    ("Android download", "https://github.com/charlessomogyi-eng/loraaprs-wardriver/releases/download/android-beta/wardriver.apk", None, False),
    ("Map drawing library (jsDelivr, not ours)", "https://cdn.jsdelivr.net/npm/maplibre-gl@5.24.2/dist/maplibre-gl.js", None, False),
    ("Map background (OpenFreeMap, not ours)", "https://tiles.openfreemap.org/styles/dark", '"layers"', False),
]
SLOW_PAGE_S = 5
CERT_HOSTS = ("loraaprs.io", "api.loraaprs.io")
CERT_DAYS = 10
# seconds since a background job of the API last finished; each is several times its normal pace
MAX_AGE = {"live": 600, "stats": 1800, "leaderboard_7d": 7200, "leaderboard_30d": 32400, "coverage_7d": 5400, "coverage_30d": 10800}
SLOW_HEARD_MS = 2000
UA = {"User-Agent": "loraaprs-wardriver-monitor"}


def fetch_page(url, need, timeout=12):
    """(problem or None, seconds). A failure is tried twice, so one lost connection is not a problem."""
    problem, took = "no answer", 0.0
    for attempt in range(2):
        t = time.monotonic()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                body = r.read() if need else r.read(2000)
            took = time.monotonic() - t
            if not body or (need and need.lower() not in body.decode("utf-8", "replace").lower()):
                problem = "answered, but the page is not the right one"
            else:
                return None, took
        except urllib.error.HTTPError as e:
            problem = f"HTTP {e.code}"
        except OSError as e:
            problem = f"no answer ({type(e).__name__})"
        if attempt == 0:
            time.sleep(3)
    return problem, took


def pages(items=PAGES):
    """(problems, True when a page the app cannot do without is down)"""
    out, down = [], False
    with ThreadPoolExecutor(4) as ex:
        for (name, _, _, vital), (problem, took) in zip(items, ex.map(lambda i: fetch_page(i[1], i[2]), items)):
            if problem:
                out.append(f"{name}: {problem}")
                down = down or vital
            elif took > SLOW_PAGE_S:
                out.append(f"{name} is slow: {took:.1f} s")
    return out, down


def planner_files(base=SITE + "/rfplanner/"):
    """The planner's page can answer while the program files it names do not (a half-finished publish). Fetch each one it names."""
    try:
        with urllib.request.urlopen(urllib.request.Request(base, headers=UA), timeout=12) as r:
            html = r.read().decode("utf-8", "replace")
    except OSError:
        return []                               # pages() already reports a page that does not answer
    files = sorted(set(re.findall(r'(?:src|href)="\./(assets/[^"]+)"', html)))
    if not files:
        return ["RF planner: the page names no program files"]
    out = []
    for f in files:
        problem, _ = fetch_page(base + f, None)
        if problem:
            out.append(f"RF planner program file {f.split('/')[-1]}: {problem}")
    return out


def background_jobs(health):
    """The API says how long ago each of its background jobs finished."""
    ages = health.get("refresh_age_s") or {}
    return [f"{k.replace('_', ' ')} data has not been refreshed for {ages[k] // 60} minutes" for k, limit in MAX_AGE.items() if ages.get(k, 0) > limit]


def heard_speed(base, db):
    """The request the app depends on, asked for the station heard last, and timed."""
    try:
        with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)) as c:
            row = c.execute("SELECT src FROM packets ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return []
        t = time.monotonic()
        with urllib.request.urlopen(urllib.request.Request(f"{base}/v1/heard?call={row[0]}", headers=UA), timeout=15) as r:
            json.loads(r.read())
        ms = round((time.monotonic() - t) * 1000)
        return [f"the \"who heard me\" answer is slow: {ms} ms"] if ms > SLOW_HEARD_MS else []
    except urllib.error.HTTPError as e:
        return [] if e.code == 400 else [f"the \"who heard me\" request failed: HTTP {e.code}"]      # 400: an odd callsign on the air
    except (OSError, ValueError, sqlite3.Error) as e:
        return [f"the \"who heard me\" request failed: {type(e).__name__}"]


def recent_errors(ops_db, now=None, minutes=15):
    """What users ran into lately, from the operations log: failed requests, slow answers, errors, a service that keeps restarting."""
    now = now or datetime.now(timezone.utc)
    ago = lambda m: (now - timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        with contextlib.closing(sqlite3.connect(f"file:{ops_db}?mode=ro", uri=True, timeout=5)) as c:
            bad = c.execute("SELECT COUNT(*) FROM requests WHERE ts > ? AND status >= 500 AND path != '/v1/health'", (ago(minutes),)).fetchone()[0]
            ms = [r[0] for r in c.execute("SELECT ms FROM requests WHERE ts > ? AND path = '/v1/heard' ORDER BY ms", (ago(minutes),))]
            err = c.execute("SELECT COUNT(*) FROM events WHERE ts > ? AND level = 'error'", (ago(minutes),)).fetchone()[0]
            starts = c.execute("SELECT src, COUNT(*) FROM events WHERE ts > ? AND msg LIKE 'started %' GROUP BY src", (ago(60),)).fetchall()
    except sqlite3.Error:
        return []                    # the log is a help, not a service
    out = []
    if bad >= 3:
        out.append(f"{bad} requests failed in the last {minutes} minutes (HTTP 5xx)")
    if err >= 3:
        out.append(f"{err} errors in the operations log in the last {minutes} minutes (server/support.py shows them)")
    if len(ms) >= 5 and ms[int(len(ms) * 0.95) - 1] > SLOW_HEARD_MS:
        out.append(f"answers to the app are slow: 1 in 20 took over {ms[int(len(ms) * 0.95) - 1]} ms")
    return out + [f"the {src} started {n} times in the last hour" for src, n in starts if n >= 4]


def certificates(hosts=CERT_HOSTS):
    out = []
    for h in hosts:
        try:
            with socket.create_connection((h, 443), timeout=10) as s, ssl.create_default_context().wrap_socket(s, server_hostname=h) as t:
                days = (ssl.cert_time_to_seconds(t.getpeercert()["notAfter"]) - time.time()) / 86400
            if days < CERT_DAYS:
                out.append(f"the HTTPS certificate of {h} ends in {int(days)} days and should have been renewed by now")
        except ssl.SSLCertVerificationError as e:
            out.append(f"the HTTPS certificate of {h} is not valid: {e.verify_message}")
        except OSError:
            pass                     # not reachable: the page checks say so
    return out


def clock():
    """A wrong clock breaks HTTPS and matching a beacon to its packet."""
    try:
        r = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], capture_output=True, text=True, timeout=10)
        return ["the server's clock is not synchronized"] if r.stdout.strip() == "no" else []
    except (OSError, subprocess.SubprocessError):
        return []


def jobs(names, state):
    """Timers that must be running and whose last run must not have failed. state(unit) gives the systemd state."""
    out = []
    for n in names:
        t = state(f"loraaprs-wardriver-{n}.timer")
        if t not in ("active", "unknown"):
            out.append(f"the {n} timer is {t} (sudo systemctl enable --now loraaprs-wardriver-{n}.timer)")
        if state(f"loraaprs-wardriver-{n}.service") == "failed":
            out.append(f"the last {n} run failed (sudo journalctl -u loraaprs-wardriver-{n} -n 20)")
    return out
