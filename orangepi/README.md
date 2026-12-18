# Running the Deye bot on the Starling box (Orange Pi Zero H2+, 512 MB)

The "Starling Home Hub" turned out to be an **Orange Pi Zero** (Allwinner H2+, 512 MB RAM,
10/100 wired Ethernet). With its own microSD it's a normal Linux board. This folder turns it
into the **always-on, outage-proof node** for the Deye bot — powered from the inverter's backup
5 V, exactly where Starling powered it, and **hooked to the home Ethernet port** (we skip the
flaky onboard Wi-Fi).

It **reuses the project's proven Linux deployment** (`cloud/server-setup.sh`) rather than
reinventing it — so you get the real `deye-grid-bot` / `deye-health` / `deye-backup` services
**with the cutover safety guard** (two copies never clash on the Telegram token). On top it adds
the home-LAN pieces that only make sense here: Nest Hub casting, AirConnect, and two bridges.

> **⚠ Staged rollout — read [`STAGING.md`](STAGING.md) first.** This README is the *full-deployment*
> reference. Do **not** run the full `install.sh` until the phase gates in `STAGING.md` pass. The
> safe order is: **boot only → read-only telemetry collector → audio bridge → separate doorbell**.
> Nothing here is authorization to flash, deploy, stop the Mac, change inverter charging, or pair a
> camera — each step needs explicit go-ahead.

## What runs where

| Piece | Where | Why |
|---|---|---|
| bot core, alerts, local Modbus polling, health, backup | **box** (`server-setup.sh`) | light; must survive blackouts |
| Nest Hub dashboard caster (`hubcast.py`) | **box** | pure Python (pychromecast), LAN-local |
| AirConnect (AirPlay → Google speakers) | **box** | pure relay, light |
| Spoken alerts on Google speakers (bridge B) | **box** (optional) | reads live.json, casts TTS |
| Deye → Apple Home sensors (bridge D) | **box** (optional) | HAP-python, no video |
| **go2rtc camera transcode / HomeKit camera** | **stays on the Mac** | H2+ has no H.264 encode; 512 MB; sealed case |
| macOS menu-bar app | **stays on the Mac** | it's a Mac GUI |

The camera → Apple Home half needs a beefier board (a Pi 4) — see [`BRIDGE.md`](BRIDGE.md).

---

## Step 1 — Flash the 32 GB card (on the Mac)

> **Image: Armbian, board target `orangepizero`** (not DietPi — DietPi's current table does **not**
> list the *original* Zero; and **not** a Zero 2W/3/Plus or any Raspberry Pi image). Support level:
> **community-maintained** (`orangepizero.csc`). Variant: **Debian 13 Trixie, Minimal (CLI)**,
> kernel **6.18.64**. It is a *rolling* build — record the **exact filename + SHA** you actually
> download; do not trust the moving alias.

Use the user's **32 GB** card; **leave the 256 GB untouched**. (No hard 32 GB limit is claimed —
32 GB is just ample here.) The owner must confirm which removable card this is and that its
contents are backed up/erasable. **Never touch SPI flash or unknown media.** Everything on the
chosen card is erased.

1. **Download** the Trixie Minimal image + its checksum + signature:
   ```bash
   curl -L -o armbian-opizero.img.xz   https://dl.armbian.com/orangepizero/Trixie_current_minimal
   curl -L -o armbian-opizero.img.xz.sha https://dl.armbian.com/orangepizero/Trixie_current_minimal.sha
   curl -L -o armbian-opizero.img.xz.asc https://dl.armbian.com/orangepizero/Trixie_current_minimal.asc
   ```
   (As checked 17 Dec 2026 these resolve to
   `Armbian_community_26.11.0-trunk.137_Orangepizero_trixie_current_6.18.64_minimal.img.xz`. Confirm
   the real filename from the redirect and **record it**.)
2. **Verify the checksum**, then the publisher signature (if the `.asc` + Armbian key are available):
   ```bash
   shasum -a 256 -c armbian-opizero.img.xz.sha      # must say: OK
   # signature (optional but preferred): import Armbian's signing key, then
   gpg --verify armbian-opizero.img.xz.asc armbian-opizero.img.xz
   ```
   Record the actual SHA and the signature result before flashing. If either fails, stop.
3. **Flash** with **Balena Etcher** (<https://etcher.balena.io>) or the **Armbian Imager**
   (<https://imager.armbian.com>), to the confirmed 32 GB card only.

## Step 2 — First boot (wired)

1. Card in, **Ethernet cable** in, then power (known-good **5 V** micro-USB at the board's rated
   current). No electrical/inverter wiring changes.
2. ~2–4 min on first boot, then find its IP on the router's client list and SSH in:
   ```bash
   ssh root@<box-ip>          # Armbian Minimal first login: root / 1234
   ```
   Armbian's first run **forces a new root password and creates a user** — do that, then reboot.
   Record **board / architecture (armv7/armhf) / RAM / storage / SoC temperature** and confirm they
   match (H2+, 512 MB) before going further. No port forwarding.
3. **If there's no DHCP lease:** isolate media, power, link and board revision *before* touching
   firmware — do not reflash blindly. (See `STAGING.md` → "If it doesn't boot".)

## Step 3 — Copy the bot onto the box (from the Mac)

```bash
cd ~/Developer/deye-grid-bot
bash orangepi/deploy.sh <box-ip> root
```

Rsyncs code + `cloud/` + your `.env` + `history.db` (stats continue), skipping the Mac-only bits
(venv, go2rtc, logs, backups, menu-bar app, screens/).

## Step 4 — Install (on the box)

```bash
ssh root@<box-ip>
sudo bash /opt/deye-grid-bot/orangepi/install.sh
```

It adds the armv7 runtime libs, sets up **zram**, points pip at **piwheels** (so matplotlib/numpy
install as prebuilt wheels, not slow source builds), runs **`cloud/server-setup.sh`** (the real
bot/health/backup units + swap + the cutover guard), installs pychromecast + HAP-python, fetches
**AirConnect**, and starts AirConnect. **The bot stays off** until cutover.

## Step 5 — Cutover (hand over from the Mac)

Only one bot may use the Telegram token. When the box is ready:

```bash
# on the Mac — stop the Mac copies:
cd ~/Developer/deye-grid-bot
bash mac-setup.sh stop
bash hub-setup.sh stop

# on the box — allow + start the bot and the Nest Hub caster:
sudo touch /opt/deye-grid-bot/.cutover-done
sudo systemctl enable --now deye-grid-bot.service
sudo systemctl enable --now deye-hubcast.service
```

Leave **go2rtc** and the **menu-bar app** on the Mac (see camera note below).

---

## Optional extras

```bash
ssh root@<box-ip>
# Deye data -> Apple Home sensors (grid / battery / air-raid):
systemctl enable --now deye-hk-sensors.service
journalctl -u deye-hk-sensors | grep -i setup     # the HomeKit pairing code

# Spoken alerts on your Google speakers (configure SPEAK_* in .env first):
systemctl enable --now deye-speak.service
journalctl -u deye-speak -f
```

## Checking / operating

```bash
systemctl status deye-grid-bot deye-hubcast deye-airconnect --no-pager
journalctl -u deye-grid-bot -f
free -h                                   # RAM + zram + swap
systemctl list-timers | grep deye         # health / backup
```

Re-deploy after editing code on the Mac: `bash orangepi/deploy.sh <box-ip> root`, then
`ssh root@<box-ip> 'systemctl restart deye-grid-bot'`.

## Camera snapshots on the box's Nest Hub dashboard

`hubcast.py` reads `HUB_CAMERAS` from `.env`. go2rtc on the Mac stays on `127.0.0.1:8554`; the box
reaches C22 through `~/Developer/go2rtc/c22-gate.py` (launchd `com.deye-c22-gate`, port 8654), which
lets only the box in and only for the `c22` path. Box `.env`:
`HUB_CAMERAS=…;Другий поверх=rtsp://<mac-ip>:8654/c22`. While the Mac is off the Hub hides that
camera (a camera with an error and no fresh frame is not shown). (Power/battery/schedule/
weather/church all still show without it.)

> `CHURCH_APP_DIR` defaults to `~/Developer/ChurchUA/app` (not on the box), so the Dnipro
> congregation events may stop refreshing on the box's Hub. Point it at the public key file or
> copy it over if you want live church events — otherwise the rest of the dashboard is unaffected.

## Realistic expectations

- 512 MB RAM is the real limit — zram + a 2 GB swapfile (added by server-setup) cover it; the
  core bot fits comfortably. Don't add heavy services here.
- The H2+ runs warm; a small heatsink on the SoC is worth it.
- Armbian for this board is **community-maintained** (`orangepizero.csc`) — solid, just not
  standard-supported; expect occasional hands-on, and pin the image you verified.

See [`BRIDGE.md`](BRIDGE.md) for how this box connects your Google and Apple worlds.
