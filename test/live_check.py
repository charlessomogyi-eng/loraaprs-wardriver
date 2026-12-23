#!/usr/bin/env python3
"""Use the live site the way a visitor does, in a real browser, and fail loudly when something does not work.

Runs on GitHub every half hour and a few minutes after each change to the pages (.github/workflows/watch.yml), so it does not depend on
our server or on Cloudflare to notice trouble. A failed step is tried a second time after a minute and a half.

  python3 test/live_check.py                 checks https://loraaprs.io
  SITE=http://127.0.0.1:8000 python3 ...     checks a local copy (the API steps still use the live API)

DISCORD_ALERTS_WEBHOOK, when set, gets one message with what failed. The address is never printed.
"""
import json
import os
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

SITE = os.environ.get("SITE", "https://loraaprs.io")
API = os.environ.get("API", "https://api.loraaprs.io")
PHONE = dict(viewport={"width": 412, "height": 915}, device_scale_factor=1, is_mobile=True, has_touch=True)


def get(url):
    t = time.time()
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "loraaprs-wardriver-watch"}), timeout=20) as r:
        return json.loads(r.read()), time.time() - t


def api_health(_):
    body, took = get(API + "/v1/health")
    assert body.get("ok"), "the API says it is not healthy"
    assert took < 5, f"the API took {took:.1f} s to answer"


def api_heard(_):
    body, took = get(API + "/v1/heard?call=N0CALL-8")
    assert "packets" in body, "no packet list in the answer"
    assert took < 5, f"the answer took {took:.1f} s"


def app_demo(browser):
    ctx = browser.new_context(**PHONE)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)[:200]))
    t = time.time()
    page.goto(SITE + "/wardriver/app/", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_function("typeof showDemo === 'function' || document.getElementById('bHowtoDemo')", timeout=15000)
    assert time.time() - t < 15, f"the app took {time.time() - t:.0f} s to open"
    page.evaluate("document.getElementById('bHowtoDemo').click()")
    page.wait_for_selector(".maplibregl-canvas", state="attached", timeout=30000)
    page.wait_for_function("window.maplibregl && document.body.innerText.match(/demo/i)", timeout=15000)
    page.wait_for_timeout(3000)
    ctx.close()
    assert not errors, "script error in the app: " + "; ".join(errors[:3])


def live_map(browser):
    ctx = browser.new_context(**PHONE)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)[:200]))
    page.goto(SITE + "/live/", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_selector(".maplibregl-canvas", state="attached", timeout=30000)
    page.wait_for_function("typeof stations !== 'undefined' && stations.size > 100", timeout=40000)
    ctx.close()
    assert not errors, "script error on the live map: " + "; ".join(errors[:3])


STEPS = [("API health", api_health), ("API who heard me", api_heard), ("Wardriver app opens and plays the demo drive", app_demo),
         ("Live map shows stations", live_map)]


def run(steps):
    failed = []
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"],
                                    executable_path=os.environ.get("CHROME") or None)
        for name, fn in steps:
            try:
                fn(browser)
                print("ok   ", name, flush=True)
            except Exception as e:
                msg = str(e).splitlines()[0][:300] if str(e) else type(e).__name__
                print("FAIL ", name, "-", msg, flush=True)
                failed.append((name, fn, msg))
        browser.close()
    return failed


def main():
    failed = run(STEPS)
    if failed:
        time.sleep(float(os.environ.get("RETRY_S", "90")))
        failed = run([(n, f) for n, f, _ in failed])
    if not failed:
        print("LIVE CHECK OK")
        return
    text = "\n".join(f"- {n}: {m}" for n, _, m in failed)
    print("LIVE CHECK FAILED\n" + text)
    hook = os.environ.get("DISCORD_ALERTS_WEBHOOK", "").strip()
    if hook:
        body = {"embeds": [{"title": "Outside check: the site has a problem", "description": text[:3500], "color": 0xD9534F}], "allowed_mentions": {"parse": []}}
        try:
            urllib.request.urlopen(urllib.request.Request(hook, data=json.dumps(body).encode(), headers={
                "Content-Type": "application/json", "User-Agent": "loraaprs-wardriver-watch"}), timeout=15).close()
        except OSError as e:
            print("discord:", type(e).__name__)
    sys.exit(1)


if __name__ == "__main__":
    main()
