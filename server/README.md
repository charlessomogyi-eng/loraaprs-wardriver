# Wardriver server

Server side of the LoRa APRS Wardriver:

- `listener.py`: a **read-only APRS-IS listener** that stores every packet from LoRa APRS stations
(tocall `APL*`) in SQLite, with the iGate that gated it and whether it was heard
on RF (`qAR`/`qAO`) or arrived over the internet (`qAC`). It logs in with
passcode `-1` and never sends anything. systemd restarts it if APRS-IS goes
quiet for 5 minutes (watchdog).
- `api.py`: a small read-only HTTP API on `127.0.0.1:8787`, published as
  `https://api.loraaprs.io` through a Cloudflare Tunnel. `GET /v1/health`,
  `GET /v1/heard?call=N0CALL-8&since=...&until=...` (ISO times, at most 7 days).
- `monitor.py`: a health check every 5 minutes that pings Healthchecks.io (so you
  hear about it even if the whole machine dies), and an emailed report 4 times a day.

The public coverage map is built from the same packets.

Python 3 standard library only, no packages to install.

## Install (Ubuntu or Debian, as a user with sudo)

```
sudo git clone https://github.com/charlessomogyi-eng/loraaprs-wardriver /opt/loraaprs-wardriver
sudo useradd --system --home /var/lib/loraaprs-wardriver --create-home --shell /usr/sbin/nologin wardriver
echo 'APRSIS_LOGIN=YOURCALL-13' | sudo tee /etc/loraaprs-wardriver.env
sudo cp /opt/loraaprs-wardriver/server/loraaprs-wardriver-listener.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now loraaprs-wardriver-listener
```

Use your own callsign with an SSID none of your other APRS-IS clients use:
APRS-IS may drop one of two connections that log in with the same callsign.

Other settings (in the same env file): `APRSIS_SERVER` (default
`rotate.aprs2.net`), `APRSIS_PORT` (14580), `APRSIS_FILTER` (`u/APL*`),
`WARDRIVER_DB` (`/var/lib/loraaprs-wardriver/packets.db`), `WARDRIVER_KEEP_DAYS` (30:
packets older than this are deleted once an hour; the worldwide LoRa APRS feed is
roughly 700,000 packets a day).

## API, monitor and reports

```
sudo cp /opt/loraaprs-wardriver/server/*.service /opt/loraaprs-wardriver/server/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now loraaprs-wardriver-api loraaprs-wardriver-check.timer loraaprs-wardriver-report.timer
```

Mail goes out through Cloudflare Email Service (free when the recipient is a
verified Email Routing destination). Any SMTP server works; port 587 uses STARTTLS.

Add to `/etc/loraaprs-wardriver.env` (then `sudo chown root:wardriver` and
`sudo chmod 640` it, since it holds a mail password):

```
HC_PING_URL=https://hc-ping.com/your-check-uuid
PUBLIC_HEALTH_URL=https://api.loraaprs.io/v1/health
SMTP_HOST=smtp.mx.cloudflare.net
SMTP_PORT=465
SMTP_USER=api_token
SMTP_PASS=your-cloudflare-api-token
MAIL_FROM=alerts@yourdomain
MAIL_TO=you@example.com
USAGE_IGNORE=N0CALL
```

`USAGE_IGNORE` (optional) lists your own callsigns without SSID, comma separated. The API keeps a small
usage log (`usage.db` next to the packet database) of the callsigns the phone page asks about: callsign,
first and last time seen, days seen and a request count, with no IP address and no position (the operations log below also keeps each request for 14 days). The emailed
report lists the callsigns active in the last 24 hours, marks new ones, and puts "new app user" in the
subject when one appears. Your own callsigns, if listed in `USAGE_IGNORE`, are left out.

## Check it

```
journalctl -u loraaprs-wardriver-listener -f
sudo -u wardriver env STATS_CALL=YOURCALL-8 python3 /opt/loraaprs-wardriver/server/listener.py --stats
```

## Update

```
sudo git -C /opt/loraaprs-wardriver pull
sudo systemctl restart loraaprs-wardriver-listener
```

## Tests

```
python3 server/test_listener.py
python3 server/test_api.py
python3 server/test_board.py
python3 server/test_rollup.py
python3 server/test_signals.py
```

## Stats

`GET /v1/stats?hours=1|6|24&grid=FN20` returns a network overview for the phone page's Stats tab.
The API recomputes it in the background every 5 minutes, so requests never wait on the database.
The optional `grid` (4-character Maidenhead locator) adds the stations last heard in that square;
the phone sends only the grid, never its position.

## Node list

`GET /v1/nodes` lists LoRa APRS iGates and digipeaters seen in the last 7 days (callsign, type, beaconed position, last
seen), for the RF planner's map. A station is listed if it runs known iGate or digipeater firmware or has passed on a
packet it heard on the air.

## Leaderboard

`GET /v1/leaderboard?days=7|30&grid=FN20&call=N0CALL-8` ranks stations that moved, from the packets the
listener already stores, as one list for all stations and a separate `app` list that ranks only callsigns that
have used the phone app (the usage log; their recent drives count retroactively, up to the 30 days kept): map squares heard (the same zoom-16 squares the phone page colors), farthest
direct hit from an iGate (no digipeater in between; the same iGate must have heard the station at least
twice, the second-longest counts, and anything over 200 km is ignored as an error), and iGates reached. Stations that report an altitude above 16,000 ft (balloons, aircraft) are kept off those boards and get their own, in the `air` list: farthest direct hit (up to 900 km) and the highest altitude reported. Only packets
an iGate heard on RF are counted, and fixed stations are left out. `grid` limits it to one grid square;
`call` also returns that station's rank. The 7-day board refreshes every 30 minutes and the 30-day board every
3 hours, in the background. The database keeps 30 days, so a board is only as long as the history.

## Coverage map

On the map and the leaderboard, a direct hit by an iGate with the sender's own callsign (any SSID) counts only within
10 km of the position that iGate reports, so an iGate carried in the car cannot paint the map. The app's own drive view
is not affected. A car iGate still counts near that position, and one that reports its live position is not caught.

`GET /v1/live` returns every station heard with a position in the last 24 hours, for the live map at loraaprs.io/live/. Each answer has a `next`
number; `GET /v1/live?since=<next>` returns only the stations heard after it. The list is kept in memory and built from the packets at start.

`GET /v1/coverage?days=7|30&bbox=W,S,E,N` returns the zoom-16 map squares where an iGate heard a station on RF,
from the same stored packets, for the community map at `/wardriver/coverage/`. Each square has the number of distinct
stations heard there, the number of iGates that heard them, how many packets were heard by an iGate directly (no
digipeater in between) and when one was last heard. Callsigns of the stations are not returned; the iGates are, with
the position each one beacons. Balloons and aircraft (altitude above 16,000 ft) and direct hits more than 200 km from
the iGate that heard them are left out. A square exists only where something was reported, so a missing square is not
evidence of no coverage. `bbox` is optional and narrows the answer to a view; one answer holds at most 20,000 squares
(the ones with the most stations) and says `truncated` when it was cut. The 7-day data refreshes every 15 minutes and
the 30-day data every hour, in the background, under the leaderboard's lock so only one heavy job runs at a time.
Tests: `python3 server/test_coverage.py`.

## Operations log (for troubleshooting)

`opslog.py` keeps what the API and the listener did in `ops.db` next to the packet database, for 14 days (`OPS_KEEP_DAYS`).
No IP addresses and no positions. Tables: `requests` (time, path, status, milliseconds; for `/v1/heard` also the callsign
asked about, how many packets came back and the time range), `events` (listener connects, reconnects and closes, database
errors, slow or failed refreshes, errors inside a request) and `minutes` (packets the listener stored in each minute, so a
stall shows as a gap). Writing it never breaks the service: a failure is printed and skipped.

Read it with one command; the output is short enough to paste into a chat:

    python3 /opt/loraaprs-wardriver/server/support.py                    # last 2 hours
    python3 /opt/loraaprs-wardriver/server/support.py --since 1d --call N0CALL-8
    sudo python3 /opt/loraaprs-wardriver/server/support.py --journal     # adds the last journal lines of each service

It shows request counts per path with 5xx, 4xx and p50/p95/max milliseconds, the slowest or failed requests, warnings and
errors, service starts, listener connections, packet rate, minutes with no row (listener not connected or not running),
the packet database size, free disk, and the state of the services. With `--call` it also shows what the phone page asked
about that callsign, what came back, and the newest packets in the database from it. The phone page keeps a matching
diagnostic log (hidden, frozen, GPS and tracker gaps, link, errors, battery) that goes into every drive export.

Test: `python3 server/test_ops.py`.

## Weekly Discord post

`discord_post.py` posts the 7-day app leaderboard to a Discord channel through a webhook: the top five among people who used the
phone app, on each of the three lists (explorer, farthest reach, iGates reached). Below it, a second box titled "Interesting LoRa APRS
stats" shows top-five lists for the whole network, clearly marked as not from the app: farthest direct hit, most map squares, most iGates
reached, balloons and aircraft, and the busiest iGates and digipeaters of the last 24 hours. Nothing is posted until `APP_BOARD_MIN`
people (default 1) have used the app. Add the channel's webhook URL
to `/etc/loraaprs-wardriver.env` (the URL is a secret, so it lives only there):

```
DISCORD_LEADERBOARD_WEBHOOK=https://discord.com/api/webhooks/your-webhook-id/your-webhook-token
```

Look at the post without sending it, send it once, then switch on the Monday timer:

```
python3 /opt/loraaprs-wardriver/server/discord_post.py print
sudo systemctl start loraaprs-wardriver-discord.service
sudo systemctl enable --now loraaprs-wardriver-discord.timer
```

If it fails (Discord down, the API still starting), systemd retries it every 15 minutes, up to 3 more times. With
`DISCORD_LEADERBOARD_WEBHOOK` set, the 5-minute health check (`monitor.py check`) also reports a problem, by email and
Healthchecks.io, when the timer is not running, the last run failed, Discord cannot be reached from the server, or Discord rejects the
webhook (for example because it was deleted). The webhook check only reads the webhook, it never posts, and the URL is never
written into a report.

Test: `python3 server/test_discord.py`.

## Globe in a Discord channel

`globe.py` draws a turning globe of the stations heard in the last 24 hours and keeps it in one Discord message, redrawn every
15 minutes. The first post is silent and later updates are edits, so nobody is notified. Put the channel's webhook in
`/etc/loraaprs-wardriver.env` as `DISCORD_GLOBE_WEBHOOK=...` (for several channels, put commas between the URLs), then:

```
sudo apt install -y python3-pil python3-cairo
sudo cp /opt/loraaprs-wardriver/server/loraaprs-wardriver-globe.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start loraaprs-wardriver-globe.service
sudo systemctl enable --now loraaprs-wardriver-globe.timer
```

Test: `python3 server/test_globe.py`.

## Database copies for the server backup

A disk backup of a running server can catch a database halfway through a write. `backup.py` uses SQLite's backup call to
put a clean, checked copy of each database in `/var/lib/loraaprs-wardriver/backup/` once a day at 05:40 UTC. Set the
disk backup to run after that (in Linode: the server's Backups tab, the 06:00 to 08:00 UTC window).

```
sudo cp /opt/loraaprs-wardriver/server/loraaprs-wardriver-backup.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now loraaprs-wardriver-backup.timer
sudo systemctl start loraaprs-wardriver-backup.service
sudo journalctl -u loraaprs-wardriver-backup -n 10 --no-pager
```

To restore: stop the listener and API, copy the file from `backup/` over the live one, delete the live file's `-wal` and
`-shm` files, and start the services again.

## Watchdogs

Four layers, so that one of them failing does not hide a problem:

1. **systemd** restarts the API when it stops answering itself for 2 minutes, and the listener when APRS-IS is silent for 5 minutes. The
   listener also reconnects to another APRS-IS server when it is connected but gets no packets for 3 minutes.
2. **`heal.py`** (as root, every 2 minutes) restarts what is stuck in a way systemd cannot see, for example the tunnel when
   `api.loraaprs.io` does not answer but the API itself does. At most once per 20 minutes and 5 times a day per service, and each
   repair is announced in the infrastructure-alerts channel.
3. **`monitor.py check`** (every 5 minutes, `checks.py`) looks at the services and timers, packets, database, disk, memory, load, clock,
   API answers and their speed, failed requests, background jobs that stopped, restart loops, the web pages, the Android download, the
   HTTPS certificates and the two outside map services. Alerts go to Discord and Healthchecks.io.
4. **Outside the server:** Healthchecks.io alerts when the checks stop coming (the machine is off), and the GitHub workflow
   `watch.yml` opens the app, plays the demo drive and opens the live map in a real browser every half hour and after each page
   change. Set the repository secret `DISCORD_ALERTS_WEBHOOK` to get its failures in Discord as well as by email. GitHub may start it late, and
   switches scheduled workflows off after 60 days without a commit.

```
sudo cp /opt/loraaprs-wardriver/server/*.service /opt/loraaprs-wardriver/server/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart loraaprs-wardriver-api loraaprs-wardriver-listener
sudo systemctl enable --now loraaprs-wardriver-heal.timer
```

See what the repair job thinks, without repairing: `sudo systemd-run --pipe -p EnvironmentFile=/etc/loraaprs-wardriver.env python3
/opt/loraaprs-wardriver/server/heal.py --dry-run`. Test: `python3 server/test_watch.py`.

## App-health and infrastructure-alerts in Discord

Two more settings in `/etc/loraaprs-wardriver.env` (webhook URLs are secrets: they live only in that file, never in the repo):

```
DISCORD_STATUS_WEBHOOK=https://discord.com/api/webhooks/your-webhook-id/your-webhook-token
DISCORD_ALERTS_WEBHOOK=https://discord.com/api/webhooks/your-webhook-id/your-webhook-token
```

Both are optional and both are used by the 5-minute check (`monitor.py check`), which remembers where it is in
`/var/lib/loraaprs-wardriver/status-state.json`.

- `DISCORD_STATUS_WEBHOOK` is the public app-health channel. Every post is sent as a silent message (the channel turns bold, nobody is
  notified, nobody is mentioned):
  - "All is well" every 3 hours while the app is healthy (the first one goes out at the first check).
  - If the app is down for 2 checks in a row (5 to 10 minutes, so a restart is not announced), one "technical issues, should be
    resolved soon" post. It is not repeated while the outage lasts.
  - When the app is back and has stayed healthy for 10 minutes, "All is well" is posted at once (it does not wait for the 3 hour mark),
    and the 3 hour clock restarts from that post.
  - "Down" means the API does not answer here or through the public tunnel, a service it needs is stopped, or no packets have arrived for
    10 minutes. A nearly full disk, slowness and Discord trouble are not announced to the public.
- `DISCORD_ALERTS_WEBHOOK` is the private technical channel. It gets the problem list plus raw numbers (service states, HTTP codes,
  response times, packets, disk, memory, load) when a problem has lasted 2 checks or changes, and an "All clear" line when it is gone.
  This one does notify. Problems include: a service down, database unreadable, no packets, API or tunnel not answering, API slow
  (health check over 2 s), load over 1.5 per CPU, memory under 10% free, disk over 85%.
- If this whole machine is off, it cannot post anything. Healthchecks.io notices the missing pings and emails.
- `python3 /opt/loraaprs-wardriver/server/monitor.py alert-test` sends one test line to the private channel only.

Test: `python3 server/test_status.py`.

## Running summary (rollup.db)

`rollup.py` counts each packet once into small tables, so the leaderboard and the coverage map stay fast and small in memory however
much history there is. The API process keeps it up to date. The first start after an update reads all stored packets, which can take a few
minutes; until then the leaderboard and the coverage map answer "not ready". The file can be deleted at any time and is rebuilt
(only the `daily` totals of days no longer stored are lost).

## Signal strength (experimental)

Some LoRa iGates can send RSSI and SNR to APRS-IS with each packet, in the CA2RXU iGate firmware with the setting "Send IS2 Metadata
(RSSI/SNR) to APRS-IS". Only servers and clients that speak IS2, the new protocol in aprsc, carry these values. `signals.py` makes a second read-only
connection to receive them (`IS2_SERVER`, default `is2.aprs2.net`; set it to nothing to switch it off) and `/v1/heard` adds `rssi` and `snr` to
the packets that have them. IS2 is marked as work in progress by its authors. This reader was tested against a stand-in server written from the
published protocol. If it cannot connect, nothing else is affected; its events are in the operations log under `signals`.
