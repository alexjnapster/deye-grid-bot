#!/usr/bin/env bash
# Stage the Nest Hub caster (hubcast.py) and the Luma TV agent on the Orange Pi. Run on the Mac.
# Safe by design:
#   * copies CODE only: no .env, no *token*.txt, no history.db (those go over at cutover, see README.md)
#   * no --delete: never removes anything on the Pi
#   * installs the systemd units but leaves them DISABLED and STOPPED (the Mac keeps running both)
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

say "venv for hubcast ($PYDEPS)"
run "[ -x $DEST/.venv/bin/python ] || python3 -m venv $DEST/.venv; $DEST/.venv/bin/pip install -q --disable-pip-version-check $PYDEPS"

say "systemd units (installed, NOT enabled, NOT started)"
rsync -av $DRY "$REPO/orangepi/home/systemd/" "$PI:$DEST/systemd/"
run "sudo install -m 644 $DEST/systemd/deye-home-*.service /etc/systemd/system/ && sudo systemctl daemon-reload"

say "checks"
run "$DEST/.venv/bin/python -c 'import pychromecast, httpx, zeroconf; print(\"imports ok\")';
     cd $DEST && timeout 60 $DEST/.venv/bin/python hubcast.py --list;
     python3 -I -c 'import ast,sys; ast.parse(open(\"$DEST/luma-tv/tv-agent.py\").read()); print(\"tv-agent parses\")';
     systemctl is-enabled deye-home-hubcast deye-home-tv || true;
     systemctl show deye-collector -p NRestarts -p MemoryCurrent; free -m | sed -n 2p"
say "done (apply=$APPLY). Cutover steps: orangepi/home/README.md"
