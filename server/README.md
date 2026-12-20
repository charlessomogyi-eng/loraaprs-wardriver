# Wardriver server

Server side of the LoRa APRS Wardriver. Today it is one piece: a **read-only
APRS-IS listener** that stores every packet from LoRa APRS stations
(tocall `APL*`) in SQLite, with the iGate that gated it and whether it was heard
on RF (`qAR`/`qAO`) or arrived over the internet (`qAC`). It logs in with
passcode `-1` and never sends anything.

Next pieces: match a wardriver's beacons to these iGate hearings, an API for the
phone page, and a public coverage map.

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
```
