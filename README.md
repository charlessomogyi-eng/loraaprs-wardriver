# LoRa APRS Wardriver

Coverage mapping and wardriving for **LoRa APRS (433.775 MHz)**, for anyone to use. Live at [loraaprs.io/wardriver](https://loraaprs.io/wardriver/).

Drive around with a LoRa APRS tracker. Every beacon you send gets logged with
your phone's GPS. If a digipeater echoes it back or an iGate gates it to APRS-IS,
that point turns **green**. If nothing heard it, it turns **red**. Over time you
get a real map of where LoRa APRS works in your area, and where an iGate or
digipeater would help most.

> **Status: beta.** Please report bugs, issues and concerns to wardriver@loraaprs.io.
> The phone page has been tested on the bench
> with a T-Deck Plus (F4MLV firmware): Bluetooth link, own beacons, other stations,
> and a green beacon from a real digipeater repeat. It has not been on a real drive yet.

## What's here

| Path | What it is |
|---|---|
| `site/wardriver/index.html` | The wardriver guide |
| `site/wardriver/app/index.html` | Single-file phone page (Chrome on Android, Web Bluetooth). Tabs: Map, Log, History, Connect, Settings. Connects to a tracker over BLE, logs beacons with GPS, matches digi repeats, colors coverage squares on a MapLibre map, exports and replays drives as NDJSON. |
| `test/parser.test.js` | Tests for the pure code inside the page: KISS / AX.25 / RXT parsing, APRS positions, coverage squares, NDJSON. Run `node test/parser.test.js`. |
| `wrangler.jsonc` | Cloudflare Worker config (static files only) |

## How it works (planned)

1. **Phone page** (built, bench-tested with a T-Deck Plus): connects to the tracker over
   Bluetooth, records each beacon with GPS, and shows green/red live from digi echoes.
2. **Server** (running, see [server/](server/)): a read-only APRS-IS listener that records
   which beacons reached the internet through an RF iGate, and an API the phone page asks.
   A public coverage map comes next.
3. **Native Android app** (later): for screen-off, background logging.

## Requirements for the phone page

- A LoRa APRS tracker running **CA2RXU LoRa_APRS_Tracker** firmware or a fork of it
  (for example F4MLV's T-Deck build), with Bluetooth on, **BLE** mode and **KISS** format.
- Chrome on Android. The page must be served over **https** (Web Bluetooth requirement).
- Turn **APRS-IS off on the tracker** while wardriving, or its own uploads will look like RF coverage.
- Close any other app holding the tracker's Bluetooth connection (only one at a time).

The phone screen must stay on: the page holds a Wake Lock, but browsers pause pages when the screen turns off.

## License

MIT. See [LICENSE](LICENSE).
