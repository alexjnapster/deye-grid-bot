# Home services on the Orange Pi: Nest Hub caster + Luma TV agent

Staged on 18 Dec 2026 by `orangepi/home/setup.sh --apply` (repeatable; dry run without `--apply`).
Both units are installed on the Pi but **disabled and stopped**. The Mac still runs both.
**Never run two copies at once**: two casters fight over the Hub, and two TV agents double every toast.

| Piece | On the Pi | Stays on the Mac because |
|---|---|---|
| `hubcast.py` (Nest Hub caster + `/api/hub`) | `/opt/deye-home`, `deye-home-hubcast.service`, venv (pychromecast 13.1) | — |
| `tv-agent.py` (TV toasts + adb watchdog) | `/opt/deye-home/luma-tv`, `deye-home-tv.service`, `/usr/bin/adb` | — |
| `livelan.py` | — | it fronts go2rtc, which listens on the Mac's loopback only |
| go2rtc ×3, Scrypted | — | H2+ has no H.264 encoder, 512 MB RAM |
| `cloud/watchdog.py`, `cloud/nightly.py` | — | built on launchctl / the Mac's venv + git; systemd `Restart=always` covers the Pi |
| `cloud/mirror.py` | — | needs the Oracle SSH key, and its failover runs the whole bot here |

On the Pi: `/opt/deye-home` (owned by `oleksandr`), logs in `/opt/deye-home/logs/`.
apt is forced to IPv4 (`/etc/apt/apt.conf.d/99force-ipv4`): the router answers DNS with IPv6
addresses and the Pi has no IPv6 route, so apt failed with "getaddrinfo (16)".

## What the Pi still needs before cutover (no secrets were copied while staging)

1. **hubcast's data.** hubcast draws the Hub from `live.json`, `schedule.json`, `peaks.json` and `history.db`,
   which `cloud/mirror.py` streams from the server into the Mac's folder. On the Pi nothing feeds them yet.
   Options (owner decides):
   - **A. Pi mirror, data only**: run mirror's stream on the Pi with the Oracle key; needs a "no failover, no push"
     switch in `mirror.py` (it has none today). The Pi is then independent of the Mac.
   - **B. Interim**: copy those files from the Mac to the Pi every 30 s. Simple, but the Hub still needs the Mac.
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

## Cutover: Nest Hub caster (after the data feed above exists)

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

## Remove the staging entirely
```bash
ssh oleksandr@192.168.86.216 'sudo systemctl disable --now deye-home-hubcast deye-home-tv; sudo rm -f /etc/systemd/system/deye-home-*.service; sudo rm -rf /etc/systemd/system/deye-home-tv.service.d; sudo systemctl daemon-reload; sudo rm -rf /opt/deye-home'
```
