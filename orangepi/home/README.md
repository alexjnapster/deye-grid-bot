# Home services on the Orange Pi: Nest Hub caster + Luma TV agent

Staged on 18 Dec 2026 by `orangepi/home/setup.sh --apply` (repeatable; dry run without `--apply`).
The hubcast and TV units are installed on the Pi but **disabled and stopped**; the Mac still runs both.
The Hub data feed (`deye-home-mirror`) is enabled and running.
**Never run two copies at once**: two casters fight over the Hub, and two TV agents double every toast.

| Piece | On the Pi | Stays on the Mac because |
|---|---|---|
| `hubcast.py` (Nest Hub caster + `/api/hub`) | `/opt/deye-home`, `deye-home-hubcast.service`, venv (pychromecast 13.1) | — |
| `tv-agent.py` (TV toasts + adb watchdog) | `/opt/deye-home/luma-tv`, `deye-home-tv.service`, `/usr/bin/adb` | — |
| `livelan.py` | — | it fronts go2rtc, which listens on the Mac's loopback only |
| go2rtc ×3, Scrypted | — | H2+ has no H.264 encoder, 512 MB RAM |
| `cloud/watchdog.py`, `cloud/nightly.py` | — | built on launchctl / the Mac's venv + git; systemd `Restart=always` covers the Pi |
| `cloud/mirror.py` (full loop) | only `mirror.py stream` (data down) | the full loop pushes code, sends requests up and runs the standby bot |

On the Pi: `/opt/deye-home` (owned by `oleksandr`), logs in `/opt/deye-home/logs/`.
apt is forced to IPv4 (`/etc/apt/apt.conf.d/99force-ipv4`): the router answers DNS with IPv6
addresses and the Pi has no IPv6 route, so apt failed with "getaddrinfo (16)".

## Hub data: the Pi pulls it from the server itself (running since 18 Dec 01:09)

`deye-home-mirror.service` runs `cloud/mirror.py stream`: the same read-only down stream the Mac's mirror uses
(live.json, schedule.json, cloud-health.json, history rows every 30 s) written into `/opt/deye-home`, where hubcast
reads it. It sends nothing up, pushes no code, runs no standby bot, so it runs beside the Mac's mirror safely.
Log: `/opt/deye-home/logs/mirror.log`; status: `/opt/deye-home/.cloud-mirror/status.json`.

The Pi has **its own key** (`~/.ssh/deye_orangepi` on the Pi, comment `orangepi-home`), not a copy of the Mac's.
On the server it is limited in `~ubuntu/.ssh/authorized_keys` to
`restrict,command="/usr/bin/python3 /home/ubuntu/.ssh/deye-stream-gate.py deye-grid-bot"`.
The gate (`stream-gate.py` here, copied to `~ubuntu/.ssh/deye-stream-gate.py`) allows only
`snapshot.py --stream [--full | --since JSON]`; a shell, `--up`, scp and everything else is refused.
The server's previous file is kept as `~/.ssh/authorized_keys.bak-20261218-orangepi`.

**Revoke the Pi's server access**
```bash
ssh oleksandr@192.168.86.216 'sudo systemctl disable --now deye-home-mirror'
# on the server (Mac's usual key):
sed -i '/ orangepi-home$/d' ~/.ssh/authorized_keys && rm -f ~/.ssh/deye-stream-gate.py
```

## What the Pi still needs before hubcast cutover

1. Hub data: done (above).
2. **hubcast's settings**: the `HUB_*` / `CHURCH_*` / `STARLING_*` / `LIVELAN_*` lines of the Mac's `.env` (not the
   whole file), plus `hub_token.txt`, `livelan_token.txt`, `server_web_token.txt`, `cloud/web_host.txt`.
   Add `LIVELAN_LOCAL=http://<Mac LAN IP>:8792` so the Hub's live cameras still reach livelan on the Mac.
3. **The TV's adb prompt**: the first `adb connect` from the Pi shows "Allow USB debugging?" on the TV.
   Someone at the TV ticks "Always allow from this computer".

## Cutover: TV agent (can go first, on its own)

Read the Hub from the **server's** `/api/hub` (the same page the TV already uses when the Mac sleeps), so the agent
needs neither the Mac nor hubcast on the Pi. Doorbell toasts (`door.json`, written by hubcast) only come back once
hubcast is on the Pi too.

```bash
PI=oleksandr@192.168.86.216; cd ~/Developer/deye-grid-bot
scp -q server_web_token.txt "$PI:/opt/deye-home/" && ssh "$PI" 'chmod 600 /opt/deye-home/server_web_token.txt'
ssh "$PI" "sudo mkdir -p /etc/systemd/system/deye-home-tv.service.d && printf '[Service]\nEnvironment=TV_AGENT_HUB=https://%s/api/hub?k=\nEnvironment=TV_AGENT_TOKEN=/opt/deye-home/server_web_token.txt\n' '$(cat cloud/web_host.txt)' | sudo tee /etc/systemd/system/deye-home-tv.service.d/server.conf >/dev/null && sudo systemctl daemon-reload"
# Stop the Mac agent; park its plist in a dated folder so login doesn't start it again:
launchctl bootout gui/$UID/com.luma-tv-agent
mkdir -p ~/Library/LaunchAgents.parked-20261218 && mv ~/Library/LaunchAgents/com.luma-tv-agent.plist ~/Library/LaunchAgents.parked-20261218/
# Pair adb from the Pi (accept the prompt on the TV), then start:
ssh "$PI" 'adb connect 192.168.86.81:5555; adb -s 192.168.86.81:5555 get-state'
ssh "$PI" 'sudo systemctl enable --now deye-home-tv && sleep 20 && tail -5 /opt/deye-home/logs/tv-agent.log'
```

The Mac's `cloud/watchdog.py` will then report "TV agent not running" (it checks launchctl); its check needs to
look at the Pi instead (`ssh $PI systemctl is-active deye-home-tv`).

**Rollback**
```bash
ssh oleksandr@192.168.86.216 'sudo systemctl disable --now deye-home-tv'
mv ~/Library/LaunchAgents.parked-20261218/com.luma-tv-agent.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.luma-tv-agent.plist
```

## Cutover: Nest Hub caster

```bash
PI=oleksandr@192.168.86.216
launchctl bootout gui/$UID/com.deye-hubcast
mkdir -p ~/Library/LaunchAgents.parked-20261218 && mv ~/Library/LaunchAgents/com.deye-hubcast.plist ~/Library/LaunchAgents.parked-20261218/
ssh "$PI" 'sudo systemctl enable --now deye-home-hubcast && sleep 30 && tail -20 /opt/deye-home/logs/hubcast.log'
```
Then the TV agent can go back to the Pi's own hub: remove `deye-home-tv.service.d/server.conf`, copy
`hub_token.txt`, `daemon-reload`, restart. Anything that opens `http://<Mac>:8790` (bookmarks, `HUB_CAST_URL`)
moves to `http://192.168.86.216:8790`. The Mac watchdog's hubcast/cameras checks need the same change as above.

**Rollback**
```bash
ssh oleksandr@192.168.86.216 'sudo systemctl disable --now deye-home-hubcast'
mv ~/Library/LaunchAgents.parked-20261218/com.deye-hubcast.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$UID ~/Library/LaunchAgents/com.deye-hubcast.plist
```

## Telegram bot standby (set up 18 Dec 2026; watcher DISABLED until the Mac side is released)

The server on Oracle stays the bot. The Pi is the **first standby**, the Mac the second. The Pi runs on the
inverter's backup power, so it can cover a server outage while the home internet is up.

- `/opt/deye-home/bot`: the released bot (v2026.12.18.1, same files `mirror.code_files()` sends the server), its
  own `.env` (mode 600, folder 700) and the standby state (`state.json`, prefs... copied daily from the server).
  venv `bot/.venv` = Debian's matplotlib/aiohttp/Pillow + python-telegram-bot 22.5 from pip.
- `/opt/deye-home/standby.py` + `deye-home-standby.service`: cloud/failover.py's own rules (3 min of silence and
  every check failing, the Pi reaching Telegram), then `bot.py` with `DEYE_FAILOVER=1`: alerts only,
  `charge_mode=test`, never an inverter write, no peak shaving. Steps aside when the server bot is back or on
  Telegram's 409. The bot runs inside that unit: `MemoryHigh=160M`, `MemoryMax=190M`, `OOMScoreAdjust=900`
  (the server's bot uses ~190 MB resident on 64-bit; import alone on the Pi is 34 MB).
- Order: the Pi writes a heartbeat (`bot/.cloud-mirror/pi-standby.json`); the Mac (cloud/failover.py `peer`,
  wired in cloud/mirror.py when `cloud/orangepi.txt` exists) never takes over while it is fresh. If the Mac
  leads (the Pi was down), it keeps `bot/.mac-leading` fresh on the Pi and the Pi only watches.
- The server gate lets the Pi's key run failover's probe and `snapshot.py --state` too (both read only).

**Turn on (after the release with cloud/failover.py + cloud/mirror.py from wt/orangepi-home is out):**
```bash
echo oleksandr@192.168.86.216 > ~/Developer/deye-grid-bot/cloud/orangepi.txt     # Mac: defer to the Pi
ssh oleksandr@192.168.86.216 'sudo systemctl enable --now deye-home-standby && sleep 15 && tail -3 /opt/deye-home/logs/standby.log'
```
**Drill** (fake server and stand-in bot, nothing real touched): `ssh oleksandr@192.168.86.216 'python3 -I /opt/deye-home/standby.py --drill'`
**Off:** `ssh oleksandr@192.168.86.216 'sudo systemctl disable --now deye-home-standby'` (or `touch /opt/deye-home/bot/.no-failover`)
and `rm ~/Developer/deye-grid-bot/cloud/orangepi.txt` so the Mac stops deferring.
**Bot code updates:** each release that changes bot code should refresh `/opt/deye-home/bot` (not automated yet).

## Remove the staging entirely
```bash
ssh oleksandr@192.168.86.216 'sudo systemctl disable --now deye-home-hubcast deye-home-tv deye-home-mirror deye-home-standby; sudo rm -f /etc/systemd/system/deye-home-*.service; sudo rm -rf /etc/systemd/system/deye-home-tv.service.d; sudo systemctl daemon-reload; sudo rm -rf /opt/deye-home'
```

## The Pi's upload (church.json + camera frames), added 18 Dec 2026

With hubcast on the Pi, church.json (the bot's morning brief) and the camera frames / doorbell for the server page
are made on the Pi. The Pi's mirror (`stream` mode, `PiUp`) sends them through the one upload its key may run:
`cd deye-grid-bot && /usr/bin/python3 cloud/snapshot.py --up-pi` (tar on stdin, at most 8 MB; snapshot.py keeps only
`church.json` and `cams/*`). Install order: server first, then the Pi.
1. Release (snapshot.py with `--up-pi` reaches the server).
2. On the server: back up and replace the gate:
   `cp ~/.ssh/deye-stream-gate.py ~/.ssh/deye-stream-gate.py.bak-$(date +%Y%m%d-%H%M)` then copy
   `orangepi/home/stream-gate.py` over it (mode 700).
3. The Pi's mirror (cloud/mirror.py from the release) starts sending; log line `up-pi failed` means the gate is old.
   `DEYE_PI_UP=0` in the unit turns it off.
The Mac's mirror keeps sending frames it fetches from the Pi's hubcast too (harmless duplicates) until its own
CamRelay is retired.

## Nightly backup of the Pi (added 18 Dec 2026)

`pi-backup.sh` (deye-home-backup.timer, 03:30) packs /opt/deye-home (no venvs/logs; sqlite as consistent copies), the
deye units and drop-ins, the hardening and apt/sudoers rules, the Pi's server key and the collector/AirConnect config,
encrypts it ON THE PI with age to the same PUBLIC key as the Mac/server backups (`backup-recipient.txt`), and sends
it through the gate: `snapshot.py --pi-backup` keeps only an age file (64 MB cap) in the server's ~/deye-pi-backup
(newest 3). The server's Drive backup (03:45) uploads those to `gdrive:DeyeBackup/pi`, checks Drive's MD5, deletes
the local copy and keeps 30. No Drive login on the Pi. `DRY=1 bash /opt/deye-home/pi-backup.sh` lists what goes in.
Restore: decrypt on the Mac like the other backups (`age -d -i identity`), then `tar -xzf`; files are under
`deye-pi/state/opt/deye-home` and `deye-pi/system/...` (paths from /).
## Watchdog on the Pi (added 18 Dec 2026)

`cloud/watchdog.py` with `WATCHDOG_ROLE=pi` (deye-home-watchdog.timer, every 2 min; setup.sh enables it only when
hubcast runs on the Pi) checks the server bot and page, the Pi's mirror stream, hubcast, the cameras, the bot
standby and the Pi's memory/disk; a fix is `sudo systemctl restart` of that one deye-home unit; Telegram (same
throttling as on the Mac) uses the standby bot's .env. The Mac's watchdog, once hubcast is on the Pi and
cloud/orangepi.txt exists, keeps only its own parts (mirror, widget, disk, TV agent while it is on the Mac, the C22
go2rtc) and checks the Pi's watchdog heartbeat (`/opt/deye-home/watchdog.json` younger than 10 min) instead.
## Fewer SD-card writes (added 18 Dec 2026)

The stream rewrote `history.db` (0.5 MB, about once a minute) and `live.json` (every ~10 s) in /opt/deye-home:
19 MB/h, ~450 MB a day on the SD card. deye-home-mirror now has `RuntimeDirectory=deye-home` and
`DEYE_VOLATILE_DIR=/run/deye-home`: those two and `cloud-health.json` are written there, and /opt/deye-home holds a
symlink to each. After a reboot the links dangle for the few seconds until the stream resends the files (hubcast
already copes with a missing file). If another program ever writes one of these files on the Pi (for example a local
live feed), take its name out of `mirror.VOLATILE` first, or the two will keep replacing each other's file.
