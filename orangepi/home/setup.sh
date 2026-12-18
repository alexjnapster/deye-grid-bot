#!/usr/bin/env bash
# Stage the Nest Hub caster (hubcast.py) and the Luma TV agent on the Orange Pi. Run on the Mac.
# Safe by design:
#   * copies code + cloud/cloud.conf (server address); no .env, no *token*.txt (those go over at cutover)
#   * the Pi's server key (~/.ssh/deye_orangepi) and the server's stream gate are set up once by hand: README.md
#   * no --delete: never removes anything on the Pi
#   * installs the systemd units; hubcast, TV and the bot standby stay DISABLED, deye-home-mirror is enabled
#   * the standby's bot code + .env go over separately (README.md, "Telegram bot standby")
#   * dry run by default; pass --apply to do it
#
#   bash orangepi/home/setup.sh                 # dry run
#   bash orangepi/home/setup.sh --apply         # stage
#   PI=oleksandr@192.168.86.216 bash orangepi/home/setup.sh --apply
set -euo pipefail

PI="${PI:-oleksandr@192.168.86.216}"
APPLY=0; [ "${1:-}" = "--apply" ] && APPLY=1
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
DEST=/opt/deye-home
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=8 "$PI")
DRY="--dry-run"; [ "$APPLY" = 1 ] && DRY=""
PYDEPS="pychromecast==13.1.0 httpx==0.28.1 zeroconf"

say() { printf '\n== %s\n' "$*"; }
run() { if [ "$APPLY" = 1 ]; then "${SSH[@]}" "$1"; else echo "would run on Pi: $1"; fi; }

say "Pi: $PI  dest: $DEST  apply=$APPLY"
"${SSH[@]}" 'sudo -n true' || { echo "passwordless sudo is not set up on the Pi"; exit 1; }

say "apt (IPv4 only: the router hands out IPv6 DNS answers but the Pi has no IPv6 route)"
run 'echo "Acquire::ForceIPv4 \"true\";" | sudo tee /etc/apt/apt.conf.d/99force-ipv4 >/dev/null &&
     sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq &&
     sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends adb ffmpeg git python3-venv python3-pip'

say "folders"
run "sudo install -d -o \$(id -un) -g \$(id -gn) $DEST $DEST/luma-tv $DEST/logs $DEST/.state"

say "code (no secrets)"
rsync -av $DRY --exclude '__pycache__/' --exclude '*.pyc' \
  "$REPO/hubcast.py" "$REPO/hub.html" "$REPO/anker_wanted.py" "$REPO/VERSION" "$REPO/radio" \
  "$PI:$DEST/"
rsync -av $DRY "$REPO/screens/luma-tv/tv-agent.py" "$REPO/screens/luma-tv/tv-connect.sh" "$PI:$DEST/luma-tv/"
run "mkdir -p $DEST/cloud"
rsync -av $DRY "$REPO/cloud/mirror.py" "$REPO/cloud/watchdog.py" "$PI:$DEST/cloud/"
rsync -av $DRY "$REPO/orangepi/home/standby.py" "$PI:$DEST/"     # the bot standby watcher (unit stays disabled)
# cloud.conf (the server's address) comes from the Mac's live folder; the Pi's own key replaces KEY (unit env).
LIVE_CONF="${LIVE_CONF:-$HOME/Developer/deye-grid-bot/cloud/cloud.conf}"
if [ "$APPLY" = 1 ]; then scp -q "$LIVE_CONF" "$PI:$DEST/cloud/cloud.conf" && "${SSH[@]}" "chmod 600 $DEST/cloud/cloud.conf"
else echo "would copy $LIVE_CONF to $DEST/cloud/cloud.conf"; fi

say "venv for hubcast ($PYDEPS)"
run "[ -x $DEST/.venv/bin/python ] || python3 -m venv $DEST/.venv; $DEST/.venv/bin/pip install -q --disable-pip-version-check $PYDEPS"

say "systemd units (hubcast + TV installed but disabled; mirror enabled)"
rsync -av $DRY "$REPO/orangepi/home/systemd/" "$PI:$DEST/systemd/"
run "sudo install -m 644 $DEST/systemd/deye-home-*.service /etc/systemd/system/ && sudo systemctl daemon-reload &&
     { [ -f ~/.ssh/deye_orangepi ] && sudo systemctl enable --now deye-home-mirror && sudo systemctl restart deye-home-mirror || echo 'no ~/.ssh/deye_orangepi yet: mirror not started'; }"

say "system: ssh + logind never OOM-killed; health snapshot to the SD card every 5 min"
rsync -av $DRY "$REPO/orangepi/home/system/" "$PI:$DEST/system/"
rsync -av $DRY "$REPO/orangepi/home/health-snapshot.sh" "$PI:$DEST/"
run "for d in ssh.service.d systemd-logind.service.d; do sudo install -d /etc/systemd/system/\$d &&
       sudo install -m 644 $DEST/system/\$d/90-deye-keep.conf /etc/systemd/system/\$d/; done &&
     sudo install -m 644 $DEST/systemd/deye-home-health.service $DEST/systemd/deye-home-health.timer /etc/systemd/system/ &&
     sudo systemctl daemon-reload && sudo systemctl enable --now deye-home-health.timer"

say "nightly backup: age-encrypted here, sent to the server through the gate (snapshot.py --pi-backup)"
rsync -av $DRY "$REPO/orangepi/home/pi-backup.sh" "$PI:$DEST/"
RECIP="$(grep -Eo 'age1[0-9a-z]+' "$HOME/.config/deye-backup/backup.conf" 2>/dev/null | head -1 || true)"   # PUBLIC key only
if [ -n "$RECIP" ]; then run "echo $RECIP > $DEST/backup-recipient.txt && chmod 644 $DEST/backup-recipient.txt"
else echo "no age public key in ~/.config/deye-backup/backup.conf: copy recipient.txt by hand"; fi
run "command -v age >/dev/null || sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq age;
     sudo install -m 644 $DEST/systemd/deye-home-backup.service $DEST/systemd/deye-home-backup.timer /etc/systemd/system/ &&
     sudo systemctl daemon-reload && sudo systemctl enable --now deye-home-backup.timer"
say "watchdog (WATCHDOG_ROLE=pi, every 2 min): only once hubcast runs here (the Mac then hands those checks over)"
run "sudo install -m 644 $DEST/systemd/deye-home-watchdog.service $DEST/systemd/deye-home-watchdog.timer /etc/systemd/system/ &&
     sudo systemctl daemon-reload &&
     if systemctl is-enabled -q deye-home-hubcast; then sudo systemctl enable --now deye-home-watchdog.timer; else echo 'hubcast not on the Pi: watchdog timer left off'; fi"

say "checks"
run "$DEST/.venv/bin/python -c 'import pychromecast, httpx, zeroconf; print(\"imports ok\")';
     cd $DEST && timeout 60 $DEST/.venv/bin/python hubcast.py --list;
     python3 -I -c 'import ast,sys; ast.parse(open(\"$DEST/luma-tv/tv-agent.py\").read()); print(\"tv-agent parses\")';
     systemctl is-enabled deye-home-hubcast deye-home-tv deye-home-mirror deye-home-standby || true;
     systemctl show deye-collector -p NRestarts -p MemoryCurrent; free -m | sed -n 2p"
say "done (apply=$APPLY). Cutover steps: orangepi/home/README.md"
