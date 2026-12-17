#!/usr/bin/env bash
# !! PHASE 2+ ONLY - DO NOT RUN until the STAGING.md gates (boot, read-only collector)
# !! pass AND the owner agrees. This installs the FULL bot incl. CHARGE CONTROL (more than
# !! monitoring) and will later cut over to it. Before using it: pin armhf packages + the
# !! project's existing dependency versions (pip here is unpinned; confirm pychromecast
# !! against the chosen image, don't pull latest), run it under a non-root user, and keep
# !! the one-writer cutover guard (.cutover-done). For phase 1 use collector/ instead.
#
# Run ON THE ORANGE PI ZERO, as root, after the project is in /opt/deye-grid-bot:
#   sudo bash /opt/deye-grid-bot/orangepi/install.sh
#
# This WRAPS the project's proven Linux installer (cloud/server-setup.sh), which creates the
# real deye-grid-bot / deye-health / deye-backup services WITH the cutover safety guard
# (.cutover-done - so two copies never clash on the Telegram token or the inverter). On top of
# that it adds the Orange-Pi-Zero specifics (prebuilt armv7 wheels via piwheels, zram) and the
# home-LAN extras that only make sense here: Nest Hub casting, AirConnect, and the two bridges.
#
# Idempotent: safe to re-run.
set -euo pipefail

APP=/opt/deye-grid-bot
AIRCONNECT_DIR=/opt/airconnect
# This board is 32-bit arm (Allwinner H2+, Cortex-A7). If you ever use a 64-bit board: aarch64.
AIRCONNECT_BIN=airupnp-linux-arm-static

[ -d "$APP" ] || { echo "No $APP - run orangepi/deploy.sh from the Mac first."; exit 1; }

echo "==> [1/7] apt extras (runtime libs for the prebuilt wheels + ffmpeg + zram)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends \
  python3-venv python3-dev python3-pip ffmpeg curl ca-certificates \
  zram-tools libopenjp2-7 libjpeg62-turbo libtiff6 libfreetype6 fonts-dejavu-core

echo "==> [2/7] zram swap (eases the 512 MB RAM; server-setup also adds a 2 GB swapfile)"
cat >/etc/default/zramswap <<'EOF'
ALGO=zstd
PERCENT=150
PRIORITY=100
EOF
systemctl enable --now zramswap.service 2>/dev/null || systemctl restart zramswap.service || true

echo "==> [3/7] venv + piwheels (prebuilt armv7 wheels, so matplotlib/numpy don't compile)"
# Pre-create the venv and point pip at piwheels BEFORE server-setup runs its own
# `pip install -r requirements.txt` into this same venv.
[ -x "$APP/.venv/bin/python" ] || python3 -m venv "$APP/.venv"
cat >"$APP/.venv/pip.conf" <<'EOF'
[global]
extra-index-url = https://www.piwheels.org/simple
EOF
"$APP/.venv/bin/pip" install --upgrade pip wheel >/dev/null

echo "==> [4/7] run the project's Linux installer (bot + health + backup units, cutover guard)"
bash "$APP/cloud/server-setup.sh"

echo "==> [5/7] extra Python deps for the home-LAN features"
"$APP/.venv/bin/pip" install pychromecast
# Optional bridges (Apple Home sensors). If HAP-python fails to build on this board, skip it.
"$APP/.venv/bin/pip" install "HAP-python>=4.9" || \
  echo "!! HAP-python failed - deye-hk-sensors stays off (the rest is fine)."

echo "==> [6/7] AirConnect (AirPlay -> Google/Chromecast speakers)"
mkdir -p "$AIRCONNECT_DIR"
if [ ! -x "$AIRCONNECT_DIR/airupnp" ]; then
  if curl -fsSL "https://raw.githubusercontent.com/philippe44/AirConnect/master/bin/$AIRCONNECT_BIN" \
       -o "$AIRCONNECT_DIR/airupnp"; then
    chmod +x "$AIRCONNECT_DIR/airupnp"
  else
    echo "!! Could not fetch $AIRCONNECT_BIN. Pick the right name for this CPU from"
    echo "   https://github.com/philippe44/AirConnect/tree/master/bin (32-bit arm ->"
    echo "   airupnp-linux-arm-static), then curl it to $AIRCONNECT_DIR/airupnp and chmod +x."
  fi
fi

echo "==> [7/7] install the home-LAN units (not started yet - see cutover below)"
cp "$APP/orangepi/systemd/"*.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable deye-airconnect.service    # safe to run now (read-only relay)
systemctl start  deye-airconnect.service

cat <<EOF

Core install done. The BOT is intentionally NOT started yet - the cutover guard
(.cutover-done) keeps it off so it never clashes with the Mac copy.

CUTOVER (run once the box is reachable and you're ready to hand over):
  # 1) on the Mac - stop the Mac copies:
  #      cd ~/Developer/deye-grid-bot && bash mac-setup.sh stop && bash hub-setup.sh stop
  # 2) on the box - allow and start the bot + Nest Hub caster:
  sudo touch $APP/.cutover-done
  sudo systemctl enable --now deye-grid-bot.service
  sudo systemctl enable --now deye-hubcast.service

OPTIONAL extras (enable when you want them):
  sudo systemctl enable --now deye-hk-sensors.service   # Deye data -> Apple Home sensors
  sudo systemctl enable --now deye-speak.service        # spoken alerts on Google speakers

Check:
  systemctl status deye-grid-bot deye-hubcast deye-airconnect --no-pager
  journalctl -u deye-grid-bot -f
EOF
