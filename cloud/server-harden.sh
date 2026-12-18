#!/bin/bash
# Oracle free micro server (1 GB RAM): tune it so the bot stays up. Safe to re-run.
# The Mac runs it:  bash cloud/mac-cloud.sh harden   (by hand: bash ~/deye-grid-bot/cloud/server-harden.sh)
#
# Keeps: sshd, security updates (unattended-upgrades), time sync, the Oracle cloud agent
# (Oracle uses its metrics; idle Always Free VMs can be reclaimed).
set -euo pipefail
BOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$BOT"

echo "== memory: swap persistent, swappiness 10"
grep -q '^/swapfile ' /etc/fstab || { [[ -f /swapfile ]] && echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null; }
printf 'vm.swappiness=10\nvm.vfs_cache_pressure=100\n' | sudo tee /etc/sysctl.d/90-deye.conf >/dev/null
sudo sysctl -q -p /etc/sysctl.d/90-deye.conf

echo "== network: BBR + fq (steadier on lossy home/mobile links), TCP Fast Open, faster dead-link detection"
sudo modprobe tcp_bbr 2>/dev/null || true
echo tcp_bbr | sudo tee /etc/modules-load.d/deye-bbr.conf >/dev/null
printf 'net.core.default_qdisc=fq\nnet.ipv4.tcp_congestion_control=bbr\nnet.ipv4.tcp_fastopen=3\nnet.ipv4.tcp_keepalive_time=120\nnet.ipv4.tcp_keepalive_intvl=20\nnet.ipv4.tcp_keepalive_probes=4\nnet.ipv4.tcp_slow_start_after_idle=0\n' \
  | sudo tee /etc/sysctl.d/91-deye-net.conf >/dev/null
sudo sysctl -q -p /etc/sysctl.d/91-deye-net.conf

echo "== bot service limits (memory, restart, OOM priority)"
sudo mkdir -p /etc/systemd/system/deye-grid-bot.service.d
sudo tee /etc/systemd/system/deye-grid-bot.service.d/harden.conf >/dev/null <<UNIT
[Unit]
StartLimitIntervalSec=0
[Service]
Restart=always
RestartSec=5
MemoryHigh=600M
MemoryMax=750M
OOMScoreAdjust=-500
Environment=MPLCONFIGDIR=$BOT/.mplconfig
Environment=MPLBACKEND=Agg
# glibc gives each thread its own malloc arena; 2 is plenty here and keeps RSS lower on 1 GB
Environment=MALLOC_ARENA_MAX=2
# the bot wins the CPU and disk over the health check, backups and apt
CPUWeight=200
IOWeight=200
UNIT

echo "== health check and backup: low priority"
for u in deye-health deye-backup; do
  sudo mkdir -p /etc/systemd/system/$u.service.d
  printf '[Service]\nNice=10\nCPUWeight=20\nIOSchedulingClass=idle\n' | sudo tee /etc/systemd/system/$u.service.d/lowprio.conf >/dev/null
done

echo "== services this VM does not need"
for u in ModemManager.service udisks2.service rpcbind.service rpcbind.socket \
         fwupd-refresh.timer motd-news.timer update-notifier-download.timer update-notifier-motd.timer man-db.timer; do
  systemctl list-unit-files "$u" --no-legend 2>/dev/null | grep -q . && sudo systemctl disable --now "$u" >/dev/null 2>&1 && echo "  off: $u" || true
done
# security updates stay on, but download/upgrade at a random time, not all at once with the bot's work
sudo mkdir -p /etc/systemd/system/apt-daily.timer.d /etc/systemd/system/apt-daily-upgrade.timer.d
printf '[Timer]\nRandomizedDelaySec=6h\n' | sudo tee /etc/systemd/system/apt-daily.timer.d/deye.conf >/dev/null
printf '[Timer]\nRandomizedDelaySec=2h\n' | sudo tee /etc/systemd/system/apt-daily-upgrade.timer.d/deye.conf >/dev/null
printf 'Unattended-Upgrade::Automatic-Reboot "false";\nAcquire::http::Dl-Limit "2000";\n' \
  | sudo tee /etc/apt/apt.conf.d/52deye-limits >/dev/null

echo "== apt never restarts the bot (needrestart); planned restarts only (release.sh)"
if [[ -d /etc/needrestart/conf.d ]]; then
  sudo tee /etc/needrestart/conf.d/90-deye.conf >/dev/null <<'NR'
# deye: never restart the bot or its web parts after package updates; release.sh restarts them on purpose
$nrconf{override_rc}{qr(^deye-)} = 0;
$nrconf{override_rc}{qr(^caddy)} = 0;
NR
fi

echo "== DNS: Oracle's resolver first, public ones if it stops answering"
sudo mkdir -p /etc/systemd/resolved.conf.d
printf '[Resolve]\nFallbackDNS=1.1.1.1 9.9.9.9 8.8.8.8\n' | sudo tee /etc/systemd/resolved.conf.d/90-deye.conf >/dev/null
sudo systemctl try-restart systemd-resolved

echo "== ssh: keys only (cloud image default), no root, fewer tries"
printf 'PermitRootLogin no\nMaxAuthTries 3\nLoginGraceTime 20\n' | sudo tee /etc/ssh/sshd_config.d/90-deye.conf >/dev/null
sudo sshd -t && sudo systemctl reload ssh

echo "== time sync"
sudo timedatectl set-ntp true
timedatectl show -p NTPSynchronized --value | sed 's/^/  synchronized: /'

echo "== logs"
# bot.log rotates itself (2 MB x 3); the crash log and backups' log do not
sudo tee /etc/logrotate.d/deye-grid-bot >/dev/null <<ROT
$BOT/bot.crash.log $BOT/cloud/*.log {
  weekly
  rotate 4
  size 1M
  compress
  missingok
  notifempty
  copytruncate
  su $(stat -c %U "$BOT") $(stat -c %G "$BOT")
}
ROT

echo "== faster start: font cache + compiled code"
mkdir -p "$BOT/.mplconfig"
MPLCONFIGDIR="$BOT/.mplconfig" MPLBACKEND=Agg .venv/bin/python -c "import matplotlib.font_manager as f; f._load_fontmanager(try_read_cache=False)" 2>/dev/null \
  || MPLCONFIGDIR="$BOT/.mplconfig" MPLBACKEND=Agg .venv/bin/python -c "import matplotlib.pyplot"
.venv/bin/python -m compileall -q -j 0 "$BOT"/*.py .venv/lib >/dev/null 2>&1 || true

sudo systemctl daemon-reload
if systemctl is-active -q deye-grid-bot; then
  echo "  (bot running: new limits apply at its next restart)"
fi
echo "✓ hardened"
