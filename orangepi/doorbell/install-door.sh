#!/bin/bash
# Install the Pi doorbell brain (deye-home-door), DISABLED. Run on the Mac from the repo root:
#   bash orangepi/doorbell/install-door.sh            copy code + unit, keep its state (enabled or not)
#   bash orangepi/doorbell/install-door.sh --key      also copy the service-account key (600) once
# Enable when the bot's door_card.py is live:  ssh PI 'sudo systemctl enable --now deye-home-door'
set -euo pipefail
PI=${PI:-oleksandr@192.168.86.216}
D=orangepi/doorbell
ssh "$PI" 'mkdir -p /opt/deye-home/door /opt/deye-home/logs'
scp -q "$D/pi_door.py" "$D/ring_adapter.py" "$PI:/opt/deye-home/door/"
if [[ "${1:-}" == "--key" ]]; then
  scp -q ~/.config/ring-adapter/sa-key.json "$PI:/opt/deye-home/door-sa.json"   # never printed
  ssh "$PI" 'chmod 600 /opt/deye-home/door-sa.json'
fi
scp -q "$D/deye-home-door.service" "$PI:/tmp/deye-home-door.service"
ssh "$PI" 'sudo install -m 644 /tmp/deye-home-door.service /etc/systemd/system/ && rm /tmp/deye-home-door.service && sudo systemctl daemon-reload &&
  if systemctl is-active -q deye-home-door; then sudo systemctl restart deye-home-door; fi; systemctl is-enabled deye-home-door || true'
