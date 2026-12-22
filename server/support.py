#!/usr/bin/env python3
"""LoRa APRS Wardriver: read the operations log (ops.db) and print a short report that can be pasted into a chat.

  python3 support.py                      last 2 hours
  python3 support.py --since 6h           last 6 hours (m, h or d)
  python3 support.py --call K2GIA-8       also what the app asked about that callsign and what came back
  python3 support.py --journal            also the last lines of each service's journal (needs sudo)

Read-only. Python 3 standard library only.
"""
import argparse
import contextlib
import os
import re
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone

OPS_DB = os.environ.get("OPS_DB", "/var/lib/loraaprs-wardriver/ops.db")
DB = os.environ.get("WARDRIVER_DB", "/var/lib/loraaprs-wardriver/packets.db")
SERVICES = ["loraaprs-wardriver-listener", "loraaprs-wardriver-api", "cloudflared"]


def parse_span(t):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([mhd])", t.strip())
    if not m:
        raise SystemExit("--since must look like 30m, 2h or 1d")
    return timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[m.group(2)]: float(m.group(1))})


def pct(vals, p):
    vals = sorted(vals)
    return vals[min(len(vals) - 1, int(len(vals) * p))] if vals else 0


def extras(folder):
    """Rows in the two side databases, or a plain word when they are not there yet."""
    out = []
    for name, sql, say in (("signals.db", "SELECT COUNT(*), COUNT(DISTINCT igate) FROM signals", "  signal values stored: {} from {} iGate(s)"),
                           ("rollup.db", "SELECT (SELECT v FROM meta WHERE k='last_id'), (SELECT COUNT(*) FROM stations)", "Summary for the boards: counted up to packet {}, {} stations")):
        try:
            with contextlib.closing(sqlite3.connect(f"file:{os.path.join(folder, name)}?mode=ro", uri=True, timeout=5)) as c:
                out.append(say.format(*c.execute(sql).fetchone()))
        except sqlite3.Error:
            out.append(f"  {name}: not there yet")
    return out


def report(since, call=None, db_path=OPS_DB, packets_db=DB, now=None, journal=False):
    """Return the report as a list of lines."""
    now = now or datetime.now(timezone.utc)
    t0 = now - since
    s0, s1 = t0.strftime("%Y-%m-%dT%H:%M:%SZ"), now.strftime("%Y-%m-%dT%H:%M:%SZ")
    out = [f"Wardriver server report, {t0:%Y-%m-%d %H:%M} to {now:%Y-%m-%d %H:%M} UTC ({since})"]
    if not os.path.exists(db_path):
        return out + ["No operations log yet at " + db_path + " (the API and listener create it when they start with this version)."]
    c = sqlite3.connect("file:" + db_path + "?mode=ro", uri=True, timeout=5)
    c.row_factory = sqlite3.Row
    with contextlib.closing(c):
        # --- requests
        rows = c.execute("SELECT path, status, ms FROM requests WHERE ts >= ?", (s0,)).fetchall()
        out.append("")
        out.append(f"API requests: {len(rows)}")
        by = {}
        for r in rows:
            by.setdefault(r["path"], []).append(r)
        for path, rs in sorted(by.items(), key=lambda kv: -len(kv[1])):
            ms = [r["ms"] for r in rs]
            bad = sum(1 for r in rs if r["status"] >= 500)
            cli = sum(1 for r in rs if 400 <= r["status"] < 500)
            out.append(f"  {path:<16} {len(rs):>6}  5xx {bad:<4} 4xx {cli:<4} ms p50 {pct(ms, .5)} p95 {pct(ms, .95)} max {max(ms)}")
        for r in c.execute("SELECT ts, path, status, ms FROM requests WHERE ts >= ? AND (status >= 500 OR ms > 2000) ORDER BY ts DESC LIMIT 8", (s0,)):
            out.append(f"  slow or failed: {r['ts']} {r['path']} -> {r['status']} in {r['ms']} ms")
        # --- events
        ev = c.execute("SELECT ts, src, level, msg FROM events WHERE ts >= ? AND level IN ('warn','error') ORDER BY ts DESC LIMIT 15", (s0,)).fetchall()
        out.append("")
        out.append(f"Warnings and errors: {len(ev)}" + (" (newest first)" if ev else ""))
        for e in ev:
            out.append(f"  {e['ts']} {e['src']} {e['level']}: {e['msg']}")
        starts = c.execute("SELECT ts, src, msg FROM events WHERE ts >= ? AND msg LIKE 'started %' ORDER BY ts", (s0,)).fetchall()
        recon = c.execute("SELECT COUNT(*) FROM events WHERE ts >= ? AND src='listener' AND msg LIKE 'connecting%'", (s0,)).fetchone()[0]
        out.append(f"Service starts in this window: {len(starts)}" + "".join(f"; {x['src']} at {x['ts']}" for x in starts[-4:]) + f". Listener connections: {recon}.")
        # --- listener minutes
        mins = c.execute("SELECT ts, packets, rf FROM minutes WHERE ts >= ? ORDER BY ts", (s0[:16] + "Z",)).fetchall()
        out.append("")
        if mins:
            total = sum(m["packets"] for m in mins)
            have = {m["ts"] for m in mins}
            first = datetime.strptime(mins[0]["ts"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
            last = datetime.strptime(mins[-1]["ts"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)
            missing, run, m, runs = 0, 0, first, []
            while m <= last:
                if m.strftime("%Y-%m-%dT%H:%MZ") not in have:
                    missing += 1; run += 1
                elif run:
                    runs.append((m - timedelta(minutes=run), run)); run = 0
                m += timedelta(minutes=1)
            out.append(f"Listener: {total} packets in {len(mins)} minutes logged (about {total // max(1, len(mins))} a minute), {sum(m['rf'] for m in mins)} heard on RF.")
            out.append(f"  minutes with no row (listener not connected or not running): {missing}")
            for at, n in sorted(runs, key=lambda x: -x[1])[:5]:
                if n >= 2:
                    out.append(f"  gap of {n} min from {at:%H:%M} UTC")
            quiet = [m["ts"] for m in mins if m["packets"] == 0]
            if quiet:
                out.append(f"  connected but no packets in {len(quiet)} minute(s), for example {quiet[0][11:16]} UTC")
        else:
            out.append("Listener: no minutes logged in this window.")
        # --- one callsign
        if call:
            call = call.upper()
            rs = c.execute("SELECT ts, status, ms, n, span_s FROM requests WHERE call = ? AND ts >= ? ORDER BY ts", (call, s0)).fetchall()
            out.append("")
            out.append(f"Asked about {call}: {len(rs)} request(s)" + (f", first {rs[0]['ts']}, last {rs[-1]['ts']}" if rs else ""))
            for r in rs[-8:]:
                out.append(f"  {r['ts']}  {r['status']}  {r['ms']} ms  {r['n']} packets back  range {r['span_s']} s")
            if os.path.exists(packets_db):
                try:
                    p = sqlite3.connect("file:" + packets_db + "?mode=ro", uri=True, timeout=5)
                    with contextlib.closing(p):
                        last5 = p.execute("SELECT rx_utc, igate, rf FROM packets WHERE src = ? ORDER BY rx_utc DESC LIMIT 5", (call,)).fetchall()
                        out.append(f"  newest packets in the database from {call}: " + ("; ".join(f"{a} via {b or '-'}{' RF' if r else ''}" for a, b, r in last5) if last5 else "none"))
                except sqlite3.Error as e:
                    out.append(f"  (could not read the packet database: {e})")
        # --- signal strength (IS2) and the running summary
        sig = c.execute("SELECT ts, msg FROM events WHERE src='signals' ORDER BY ts DESC LIMIT 1").fetchone()
        out.append("")
        out.append("Signal strength feed: " + (f"{sig['msg']} ({sig['ts']})" if sig else "nothing logged yet"))
    out += extras(os.path.dirname(packets_db))
    # --- database size and services
    if os.path.exists(packets_db):
        size = sum(os.path.getsize(packets_db + x) for x in ("", "-wal") if os.path.exists(packets_db + x))
        out.append("")
        out.append(f"Packet database: {size / 1e6:.0f} MB")
        try:
            st = os.statvfs(os.path.dirname(packets_db))
            out.append(f"Disk free: {st.f_bavail * st.f_frsize / 1e9:.1f} GB")
        except OSError:
            pass
    out.append("")
    for svc in SERVICES:
        try:
            r = subprocess.run(["systemctl", "is-active", svc], capture_output=True, text=True, timeout=5)
            out.append(f"service {svc}: {r.stdout.strip() or r.stderr.strip()}")
        except (OSError, subprocess.SubprocessError):
            out.append(f"service {svc}: (systemctl not available)")
    if journal:
        for svc in SERVICES[:2]:
            try:
                r = subprocess.run(["journalctl", "-u", svc, "-n", "15", "--no-pager", "-o", "short-iso"], capture_output=True, text=True, timeout=10)
                out.append("")
                out.append(f"journal {svc}:")
                out += ["  " + x for x in (r.stdout or r.stderr).splitlines()[-15:]]
            except (OSError, subprocess.SubprocessError):
                pass
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default="2h")
    ap.add_argument("--call")
    ap.add_argument("--journal", action="store_true")
    a = ap.parse_args()
    print("\n".join(report(parse_span(a.since), a.call, journal=a.journal)))
