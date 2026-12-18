#!/bin/bash
# Server: publish the screens' page and the read-only data feed over HTTPS, so the TV, projector, Hub and
# menu bar can read straight from the server (the Mac mirror stays as their fallback). Safe to re-run.
# The Mac runs it:  bash cloud/mac-cloud.sh web
#
#   deye-hubweb   cloud/hubweb.py: hubcast.py --no-cast from cloud/hub/ (same page + /api/hub as on the Mac),
#                 camera frames sent up by the Mac mirror while a screen looks, :8790
#   deye-dataapi  cloud/dataapi.py, read-only JSON + SSE, 127.0.0.1:8791
#   Caddy         https://$WEB_HOST (Let's Encrypt), /v1/* -> dataapi, everything else -> hubweb
#   iptables      TCP 80 + 443 open (Oracle also needs the VCN security-list rule: ingress TCP 80,443)
# Undo: sudo systemctl disable --now caddy deye-hubweb deye-dataapi deye-hubweb-reload.path, and remove the
# two ACCEPT lines for 80/443 (sudo iptables -D INPUT -p tcp --dport 80 -j ACCEPT; same for 443; then
# sudo netfilter-persistent save).
set -euo pipefail
BOT="$(cd "$(dirname "$0")/.." && pwd)"
HUB="$BOT/cloud/hub"
U="$(stat -c %U "$BOT")"
IP="$(curl -s -4 --max-time 5 https://ifconfig.me || hostname -I | awk '{print $1}')"
WEB_HOST="${WEB_HOST:-${IP//./-}.sslip.io}"

echo "== screens' page folder ($HUB)"
mkdir -p "$HUB/data" "$HUB/cams"; chmod 700 "$HUB/cams"
# the page reads live.json, schedule.json, history.db: links to the bot's files, so its own church.json and
# cache stay apart and the bot's folder gets no second writer
for f in live.json schedule.json history.db settings.json peaks.json; do ln -sfn "$BOT/$f" "$HUB/data/$f"; done
# settings the page needs from the bot's .env (no secrets), plus church keys pushed by the Mac (church.env)
{ grep -E '^(SCHEDULE_QUEUE|SCHEDULE_CITY|QUIET_HOURS|TZ)=' "$BOT/.env" 2>/dev/null || true
  [[ -f "$HUB/church.env" ]] && cat "$HUB/church.env"
  echo "HUB_DATA_DIR=$HUB/data"; echo "HUB_MODE=off"; } > "$HUB/.env.new"
chmod 600 "$HUB/.env.new"; mv "$HUB/.env.new" "$HUB/.env"
[[ -s "$HUB/hub_token.txt" ]] || { umask 077; "$BOT/.venv/bin/python" -c "import secrets;print(secrets.token_urlsafe(24))" > "$HUB/hub_token.txt"; }
chmod 600 "$HUB/hub_token.txt"
chown -R "$U:$U" "$HUB"

echo "== services"
sudo tee /etc/systemd/system/deye-hubweb.service >/dev/null <<UNIT
[Unit]
Description=Deye screens page (hubcast --no-cast) for TV, projector, Hub
After=network-online.target
[Service]
User=$U
WorkingDirectory=$HUB
Environment=HUB_PORT=8790
Environment=HUB_BIND=127.0.0.1
Environment=HUB_CHURCH_PAIR=1
ExecStart=$BOT/.venv/bin/python $BOT/cloud/hubweb.py --no-cast --log-file $HUB/hubweb.log
Restart=always
RestartSec=5
MemoryHigh=110M
MemoryMax=150M
CPUWeight=50
Nice=5
[Install]
WantedBy=multi-user.target
UNIT
# a new hubcast.py from the Mac restarts the page server (hub.html reloads by itself)
sudo tee /etc/systemd/system/deye-hubweb-reload.path >/dev/null <<UNIT
[Path]
PathChanged=$HUB/hubcast.py
PathChanged=$BOT/cloud/hubweb.py
[Install]
WantedBy=multi-user.target
UNIT
sudo tee /etc/systemd/system/deye-hubweb-reload.service >/dev/null <<UNIT
[Service]
Type=oneshot
ExecStartPre=/bin/sleep 3
ExecStart=/bin/systemctl try-restart deye-hubweb.service
UNIT
sudo tee /etc/systemd/system/deye-dataapi.service >/dev/null <<UNIT
[Unit]
Description=Deye read-only data feed (127.0.0.1:8791)
After=network-online.target
[Service]
User=$U
WorkingDirectory=$BOT
ExecStart=$BOT/.venv/bin/python $BOT/cloud/dataapi.py
Restart=always
RestartSec=5
MemoryHigh=90M
MemoryMax=120M
CPUWeight=50
Nice=5
[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable -q deye-hubweb deye-dataapi deye-hubweb-reload.path
sudo systemctl restart deye-hubweb deye-dataapi
sudo systemctl start deye-hubweb-reload.path

echo "== firewall: TCP 80, 443"
for p in 80 443; do
  sudo iptables -C INPUT -p tcp -m state --state NEW --dport $p -j ACCEPT 2>/dev/null \
    || sudo iptables -I INPUT "$(sudo iptables -L INPUT --line-numbers -n | awk '/REJECT/ {print $1; exit}')" \
         -p tcp -m state --state NEW --dport $p -j ACCEPT
done
# UDP 443 for HTTP/3 (Caddy offers it; it only works once Oracle's security list also allows UDP 443)
sudo iptables -C INPUT -p udp --dport 443 -j ACCEPT 2>/dev/null \
  || sudo iptables -I INPUT "$(sudo iptables -L INPUT --line-numbers -n | awk '/REJECT/ {print $1; exit}')" -p udp --dport 443 -j ACCEPT
sudo netfilter-persistent save >/dev/null 2>&1 || true

echo "== Caddy (HTTPS for $WEB_HOST)"
if ! command -v caddy >/dev/null; then
  sudo apt-get install -y -q debian-keyring debian-archive-keyring apt-transport-https curl gnupg >/dev/null
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  sudo apt-get update -q >/dev/null
  sudo apt-get install -y -q caddy >/dev/null
fi
sudo tee /etc/caddy/Caddyfile >/dev/null <<CADDY
{
	admin off
}
$WEB_HOST {
	encode zstd gzip
	header {
		-Server
		Strict-Transport-Security "max-age=31536000"
		X-Content-Type-Options nosniff
		Referrer-Policy no-referrer
	}
	handle /v1/* {
		reverse_proxy 127.0.0.1:8791 {
			flush_interval -1
		}
	}
	handle /healthz {
		reverse_proxy 127.0.0.1:8791
	}
	handle {
		reverse_proxy 127.0.0.1:8790 {
			flush_interval -1
		}
	}
	log {
		output discard
	}
}
# the Telegram Mini App on a fixed address (the bot uses it when MINIAPP_URL is set; no quick tunnel needed)
app.$WEB_HOST {
	encode zstd gzip
	header {
		-Server
		Strict-Transport-Security "max-age=31536000"
		X-Content-Type-Options nosniff
		Referrer-Policy no-referrer
	}
	reverse_proxy 127.0.0.1:8787
	log {
		output discard
	}
}
CADDY
sudo mkdir -p /etc/systemd/system/caddy.service.d
printf '[Service]\nMemoryHigh=80M\nMemoryMax=120M\nCPUWeight=50\n' | sudo tee /etc/systemd/system/caddy.service.d/deye.conf >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable -q caddy
sudo systemctl restart caddy
echo "$WEB_HOST" > "$BOT/cloud/web_host.txt"
sleep 2
for s in deye-hubweb deye-dataapi caddy; do printf '  %-13s %s\n' "$s" "$(systemctl is-active $s)"; done
echo "✓ web: https://$WEB_HOST/?k=… (key in cloud/hub/hub_token.txt, never printed)"
