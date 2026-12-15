#!/bin/bash
# Oracle server (Ubuntu 24.04, ARM or AMD): install everything the bot needs. Safe to re-run.
# The Mac runs this for you (cloud/mac-cloud.sh setup); by hand: bash ~/deye-grid-bot/cloud/server-setup.sh
#
# It does NOT start the bot. The bot starts only at cutover (mac-cloud.sh cutover), which first
# stops the Mac copy: only one copy may ever control charging.
set -euo pipefail
BOT="$(cd "$(dirname "$0")/.." && pwd)"
RUN_USER="$(stat -c %U "$BOT")"
cd "$BOT"

echo "== packages"
export DEBIAN_FRONTEND=noninteractive
sudo apt-get update -qq
sudo apt-get install -y -qq python3-venv python3-pip sqlite3 rsync curl ca-certificates unattended-upgrades >/dev/null
sudo timedatectl set-timezone Europe/Kyiv || true

# Small VMs (the 1 GB AMD micro shape): add swap so pip/matplotlib never run out of memory
if [[ $(awk '/MemTotal/ {print $2}' /proc/meminfo) -lt 2000000 && ! -f /swapfile ]]; then
  echo "== adding 2 GB swap"
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

echo "== cloudflared (Mini App tunnel)"
if ! command -v cloudflared >/dev/null; then
  case "$(dpkg --print-architecture)" in arm64) A=arm64;; amd64) A=amd64;; *) A="";; esac
  if [[ -n "$A" ]]; then
    curl -fsSL -o /tmp/cloudflared.deb "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$A.deb"
    sudo dpkg -i /tmp/cloudflared.deb >/dev/null && rm -f /tmp/cloudflared.deb
  fi
fi
cloudflared --version 2>/dev/null | head -1 || echo "  (cloudflared missing: the Mini App button stays off)"

echo "== python"
[[ -x .venv/bin/python ]] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

echo "== systemd"
PY="$BOT/.venv/bin/python"
sudo tee /etc/systemd/system/deye-grid-bot.service >/dev/null <<UNIT
[Unit]
Description=Deye grid Telegram bot
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
User=$RUN_USER
WorkingDirectory=$BOT
Environment=LOG_FILE=$BOT/bot.log
Environment=PYTHONUNBUFFERED=1
# Only one copy may control charging: refuse to start until the cutover has stopped the Mac copy
ExecStartPre=/usr/bin/test -f $BOT/.cutover-done
ExecStart=$PY $BOT/bot.py
Restart=always
RestartSec=10
TimeoutStopSec=30
MemoryMax=1500M
StandardOutput=append:$BOT/bot.crash.log
StandardError=append:$BOT/bot.crash.log

[Install]
WantedBy=multi-user.target
UNIT

sudo tee /etc/systemd/system/deye-health.service >/dev/null <<UNIT
[Unit]
Description=Deye bot health check
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 $BOT/cloud/health.py
SuccessExitStatus=1
UNIT
sudo tee /etc/systemd/system/deye-health.timer >/dev/null <<UNIT
[Unit]
Description=Deye bot health check every 2 minutes
[Timer]
OnBootSec=3min
OnUnitActiveSec=2min
[Install]
WantedBy=timers.target
UNIT

sudo tee /etc/systemd/system/deye-backup.service >/dev/null <<UNIT
[Unit]
Description=Deye bot daily backup
[Service]
Type=oneshot
User=$RUN_USER
ExecStart=/bin/bash $BOT/cloud/backup.sh
UNIT
sudo tee /etc/systemd/system/deye-backup.timer >/dev/null <<UNIT
[Unit]
Description=Deye bot daily backup at 03:30
[Timer]
OnCalendar=*-*-* 03:30:00
Persistent=true
[Install]
WantedBy=timers.target
UNIT

# journald: keep logs small on the free disk
sudo mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=200M\n' | sudo tee /etc/systemd/journald.conf.d/deye.conf >/dev/null

sudo systemctl daemon-reload
sudo systemctl restart systemd-journald || true
sudo systemctl enable --now deye-health.timer deye-backup.timer >/dev/null 2>&1
if [[ -f "$BOT/.cutover-done" ]]; then
  sudo systemctl enable deye-grid-bot >/dev/null 2>&1
  sudo systemctl restart deye-grid-bot
  echo "✓ bot (re)started (this server is the active copy)"
else
  echo "✓ installed; the bot stays off until cutover"
fi
