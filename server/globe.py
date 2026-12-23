#!/usr/bin/env python3
"""LoRa APRS Wardriver: keep a turning globe of the stations heard in the last 24 hours in a Discord channel.

  globe.py gif      draws globe.gif here, sends nothing
  globe.py post     draws it and puts it in the Discord channel: one message, then edited in place, so nobody is notified

Settings come from /etc/loraaprs-wardriver.env:
  DISCORD_GLOBE_WEBHOOK  the webhook URL of the channel, or several with commas between them (required for post)
The webhook URL is a secret: it lives only in that file, never in this repository.
Needs python3-pil and python3-cairo. The land outlines in globe_land.json are from Natural Earth (public domain).
"""
import argparse, json, math, os, random, sys, time, urllib.error, urllib.request, uuid

try:
    import cairo
except ImportError:
    import cairocffi as cairo
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
SIZE, FRAMES, MS, TILT = 480, 90, 110, 28
KINDS = [("fixed", "Fixed", "#4fb06d"), ("moving", "Moving", "#e08c1a"), ("igate", "iGates", "#5aa3e0"),
         ("digi", "Digipeaters", "#b98be0"), ("air", "In the air", "#f3ead9")]


def rgb(h):
    return tuple(int(h[i:i + 2], 16) / 255 for i in (1, 3, 5))


def vec(lon, lat):
    la, lo = math.radians(lat), math.radians(lon)
    return math.cos(la) * math.sin(lo), math.sin(la), math.cos(la) * math.cos(lo)


def turn(v, lon0):
    """Turn the globe so lon0 faces the viewer, then tip it by TILT. z above 0 is the near side."""
    x, y, z = v
    a, t = math.radians(lon0), math.radians(TILT)
    x, z = x * math.cos(a) - z * math.sin(a), x * math.sin(a) + z * math.cos(a)
    return x, y * math.cos(t) - z * math.sin(t), y * math.sin(t) + z * math.cos(t)


def frame(land, dots, lon0, caption):
    s = cairo.ImageSurface(cairo.FORMAT_ARGB32, SIZE, SIZE)
    c = cairo.Context(s)
    c.set_source_rgb(*rgb("#111012")); c.paint()
    cx, cy, r = SIZE / 2, SIZE / 2 + 2, SIZE * 0.40
    c.arc(cx, cy, r, 0, 2 * math.pi); c.set_source_rgb(*rgb("#1b262e")); c.fill_preserve()
    c.save(); c.clip()
    for ring in land:
        pts = [turn(v, lon0) for v in ring]
        if all(p[2] <= 0 for p in pts):
            continue
        for i, (x, y, z) in enumerate(pts):
            if z <= 0:                      # behind the globe: hold the point on the edge
                n = math.hypot(x, y) or 1
                x, y = x / n, y / n
            (c.line_to if i else c.move_to)(cx + r * x, cy - r * y)
        c.close_path()
    c.set_source_rgb(*rgb("#46423b")); c.fill()
    c.restore()
    c.set_line_width(1.2)
    for v, color in dots:
        x, y, z = turn(v, lon0)
        if z > 0.03:
            c.arc(cx + r * x, cy - r * y, 2.3, 0, 2 * math.pi)
            c.set_source_rgb(*rgb(color)); c.fill()
    c.select_font_face("DejaVu Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    c.set_font_size(19); c.set_source_rgb(*rgb("#f1e8d8"))
    c.move_to(12, 26); c.show_text("LoRa APRS, last 24 hours")
    c.select_font_face("DejaVu Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
    c.set_font_size(12.5); c.set_source_rgb(*rgb("#a39b8f"))
    c.move_to(12, 44); c.show_text(caption)
    x = 12
    for _, name, color in KINDS:
        c.arc(x + 4, SIZE - 14, 4, 0, 2 * math.pi); c.set_source_rgb(*rgb(color)); c.fill()
        c.set_source_rgb(*rgb("#f1e8d8")); c.move_to(x + 12, SIZE - 10); c.show_text(name)
        x += 22 + c.text_extents(name)[4]
    s.flush()
    return Image.frombuffer("RGBA", (SIZE, SIZE), bytes(s.get_data()), "raw", "BGRA", s.get_stride(), 1).convert("RGB")


def fetch_stations(url):
    with urllib.request.urlopen(url, timeout=30) as f:
        a = json.load(f)
    if not a.get("ready"):
        raise SystemExit("live data not ready yet")
    col = {n: i for i, n in enumerate(a["columns"])}
    return [(s[col["lat"]], s[col["lon"]], s[col["kind"]]) for s in a["stations"]]


def build(stations, out, caption):
    land = [[vec(*p) for p in ring] for ring in json.load(open(os.path.join(HERE, "globe_land.json")))]
    colors = {k: c for k, _, c in KINDS}
    order = ["fixed", "moving", "digi", "igate", "air"]
    dots = [(vec(lon, lat), colors.get(k, colors["fixed"])) for lat, lon, k in
            sorted(stations, key=lambda s: order.index(s[2]) if s[2] in order else 0)]
    imgs = [frame(land, dots, -40 + i * 360 / FRAMES, caption) for i in range(FRAMES)]
    pal = imgs[0].quantize(colors=64, method=Image.Quantize.MAXCOVERAGE)
    imgs = [im.quantize(palette=pal, dither=Image.Dither.NONE) for im in imgs]
    imgs[0].save(out, save_all=True, append_images=imgs[1:], duration=MS, loop=0)


def multipart(payload, gif):
    b = uuid.uuid4().hex
    body = (f'--{b}\r\nContent-Disposition: form-data; name="payload_json"\r\nContent-Type: application/json\r\n\r\n'
            f'{json.dumps(payload)}\r\n--{b}\r\nContent-Disposition: form-data; name="files[0]"; filename="lora-aprs-globe.gif"\r\n'
            'Content-Type: image/gif\r\n\r\n').encode() + gif + f"\r\n--{b}--\r\n".encode()
    return body, f"multipart/form-data; boundary={b}"


def call(method, url, payload, gif):
    body, ctype = multipart(payload, gif)
    r = urllib.request.Request(url, data=body, method=method,
                               headers={"Content-Type": ctype, "User-Agent": "loraaprs-wardriver-globe/1.0"})
    with urllib.request.urlopen(r, timeout=60) as x:
        return json.loads(x.read())


def post(hook, gif, state):
    """Edit the message posted before; post a new silent one the first time, or if that message was deleted."""
    payload = {"content": "Live, zoomable map: <https://loraaprs.io/live/>", "attachments": [], "allowed_mentions": {"parse": []}}
    webhook_id = hook.rstrip("/").split("/")[-2]
    try:
        with open(state) as f:                                                   # one line per channel: webhook id, message id
            known = dict(line.split() for line in f if len(line.split()) == 2)
    except OSError:
        known = {}
    if webhook_id in known:
        try:
            call("PATCH", f"{hook}/messages/{known[webhook_id]}", payload, gif)
            return "edited"
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
    known[webhook_id] = call("POST", hook + "?wait=true", dict(payload, flags=4096), gif)["id"]     # 4096: a silent message
    with open(state + ".tmp", "w") as f:
        f.writelines(f"{k} {v}\n" for k, v in known.items())
    os.replace(state + ".tmp", state)
    return "posted"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=("gif", "post"))
    ap.add_argument("--out", default="globe.gif")
    ap.add_argument("--url", default="http://127.0.0.1:8787/v1/live")
    a = ap.parse_args()
    hooks = [h.strip() for h in os.environ.get("DISCORD_GLOBE_WEBHOOK", "").split(",") if h.strip()]
    if a.mode == "post" and not hooks:
        sys.exit("DISCORD_GLOBE_WEBHOOK is not set")
    st = fetch_stations(a.url)
    out = a.out if a.mode == "gif" else os.path.join(os.environ.get("STATE_DIRECTORY", "/tmp"), "globe.gif")
    build(st, out, f"{len(st):,} stations heard, drawn {time.strftime('%H:%M UTC', time.gmtime())}")
    if a.mode == "gif":
        print("wrote", out, "with", len(st), "stations")
        return
    with open(out, "rb") as f:
        gif = f.read()
    failed = 0
    for i, hook in enumerate(hooks, 1):              # one channel's trouble must not keep the globe from the others
        try:
            print(f"channel {i}:", post(hook, gif, os.path.join(os.path.dirname(out), "message")), flush=True)
        except (OSError, ValueError, KeyError, IndexError) as e:
            failed += 1
            print(f"channel {i}: failed,", f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__, flush=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
