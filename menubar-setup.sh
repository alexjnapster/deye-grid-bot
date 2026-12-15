#!/bin/bash
# macOS: install the Deye menu bar app and start it now and at every login.
#   bash menubar-setup.sh          install / update and start
#   bash menubar-setup.sh stop     stop it and remove it from login
# Uses the bot's .env (Deye login) and .venv; never prints secrets.
set -euo pipefail
cd "$(dirname "$0")"
DIR="$(pwd)"
LABEL="com.deye-menubar"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [[ "${1:-}" == "stop" ]]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "Menu bar app stopped and removed from login."
  exit 0
fi

[[ -f .env ]] || { echo "No .env here: set up the bot first (mac-setup.sh)."; exit 1; }
[[ -x .venv/bin/python ]] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt -r requirements-menubar.txt

.venv/bin/python menubar.py --write-login-plist >/dev/null
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Menu bar app is running (look for ⚡ and the voltage at the top right)."
echo "It starts at every login. Log: $DIR/menubar.log"
