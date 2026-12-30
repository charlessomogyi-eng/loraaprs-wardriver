# LoRa APRS Wardriver

Coverage mapping and wardriving for **LoRa APRS (433.775 MHz)**, for anyone to use. Live at [loraaprs.io/wardriver](https://loraaprs.io/wardriver/).

Drive around with a LoRa APRS tracker. Every beacon you send gets logged with
your phone's GPS. If a digipeater echoes it back or an iGate gates it to APRS-IS,
that point turns **green**. If nothing heard it, it turns **red**. Over time you
get a real map of where LoRa APRS works in your area, and where an iGate or
digipeater would help most.

> **Status: beta.** Please report bugs, issues and concerns to wardriver@loraaprs.io,
> or join the [LoRa APRS Wardriver App Discord](https://discord.gg/VEKyqNhhMf) for help and to share your drives.
> The phone page has been on several real drives with a T-Deck Plus (F4MLV firmware) on 433.775 MHz,
> with beacons heard by a digipeater and by an iGate. Other trackers and places are not tested yet.

## What's here

| Path | What it is |
|---|---|
| `site/wardriver/index.html` | The wardriver guide |
| `site/wardriver/app/index.html` | Single-file phone page (Chrome on Android, Web Bluetooth). Tabs: Map, Log, History, Connect, Settings. Connects to a tracker over BLE, logs beacons with GPS, matches digi repeats, colors coverage squares on a MapLibre map, exports and replays drives as NDJSON, CSV and GPX, and compares two drives (for example two antennas on one route). |
| `test/parser.test.js` | Tests for the pure code inside the page: KISS / AX.25 / RXT parsing, APRS positions, coverage squares, NDJSON. Run `node test/parser.test.js`. |
| Stats tab | Network overview from the server (`/v1/stats`): packets, stations, iGates, packets per hour, busiest iGates, digipeaters and stations, software, stations in your own grid square. |
| `site/wardriver/app/sw.js` | Offline copy: saves the page and the map library so the page opens without a connection. The network always comes first, so updates are never held back. |
| `site/wardriver/status.json` | Announcement banner for the phone page (see below) |
| `site/wardriver/og.png` | 1200x630 preview image shown when the page link is shared |
| `wrangler.jsonc` | Cloudflare Worker config (static files only) |

## How it works

1. **Phone page** (built): connects to the tracker over
   Bluetooth, records each beacon with GPS, and shows green/red live from digi echoes.
2. **Server** (running, see [server/](server/)): a read-only APRS-IS listener that records
   which beacons reached the internet through an RF iGate, and an API the phone page asks.
   It also feeds a public [coverage map](https://loraaprs.io/wardriver/coverage/).
3. **Android app** (beta, see below): the same page with recording in the background.

## Announcements

To show a message at the top of the phone page, edit `site/wardriver/status.json` and push to `main`:

```json
{ "message": "Planned maintenance tonight 10 PM to midnight.", "level": "warn", "until": "2026-12-21T05:00:00Z" }
```

`level` is `info` (blue) or `warn` (amber). `until` is optional (UTC); the message hides itself after that time.
Set `message` to an empty string to clear it. Pages already open pick it up within 5 minutes. The red
"technical issues" bar is separate: the page shows it by itself when the server does not answer.

## Requirements for the phone page

- A LoRa APRS tracker running **CE2RXU LoRa_APRS_Tracker** firmware or a fork of it
  (for example F4MLV's T-Deck build), with Bluetooth on, **BLE** mode and **KISS** format.
- Chrome on Android. The page must be served over **https** (Web Bluetooth requirement).
- Turn **APRS-IS off on the tracker** while wardriving, or its own uploads will look like RF coverage.
- Close any other app holding the tracker's Bluetooth connection (only one at a time).

In the browser the phone screen must stay on: the page holds a Wake Lock, but browsers pause pages when the screen turns off. The Android app does not have this limit.

## Credits

- Inspired by [MeshMapper](https://meshmapper.net/), the wardriving app for MeshCore. This project was written from scratch and uses none of its code.
- Tracker firmware by CE2RXU (LoRa APRS Tracker) and F4MLV (the T-Deck build).
- Maps by [OpenFreeMap](https://openfreemap.org/) with data from OpenStreetMap contributors, satellite imagery by Esri, drawn with [MapLibre GL JS](https://maplibre.org/) (BSD-3-Clause, copied into `site/wardriver/vendor/` with its license).
- Packet data for the Stats tab comes from the APRS-IS network.

## License

MIT. See [LICENSE](LICENSE).

## Android app (beta)

`android/` is a small Android app around the same phone page. It loads the page from loraaprs.io and gives it the phone's own Bluetooth and location through a
foreground service, so recording is expected to continue with another app on top or the screen off. GitHub Actions builds it on every change under `android/` and puts it on
the [android-beta release](https://github.com/charlessomogyi-eng/loraaprs-wardriver/releases/tag/android-beta). The build is signed with a key kept in the repository secret
`SIGNING_KEY`; a fork without that secret only compiles the app and publishes nothing.
