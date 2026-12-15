#!/bin/bash
# macOS: set up the bot and keep it running in the background (starts at login,
# restarts if it crashes, keeps the Mac from idle-sleeping while it runs).
#   ./mac-setup.sh          install and start
#   ./mac-setup.sh stop     stop and remove the background service
set -euo pipefail
cd "$(dirname "$0")"
DIR="$(pwd)"
LABEL="com.deye-grid-bot"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [[ "${1:-}" == "stop" ]]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "Stopped and removed."
  exit 0
fi

# The bot can live on the Oracle server instead (cloud/mac-cloud.sh). Two copies would both
# control charging, so this Mac refuses to start one while the server is the active copy.
if [[ -f .bot-in-cloud && "${FORCE_MAC_BOT:-}" != 1 ]]; then
  echo "The bot runs on the Oracle server now (see: bash cloud/mac-cloud.sh status)."
  echo "To bring it back to this Mac: bash cloud/mac-cloud.sh rollback"
  exit 1
fi

[[ -f .env ]] || { echo "Create .env first: cp .env.example .env, then fill it in."; exit 1; }

if [[ ! -x .venv/bin/python ]]; then
  python3 -m venv .venv
fi
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

echo "Checking the Deye connection..."
.venv/bin/python bot.py --check

mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/caffeinate</string><string>-is</string>
    <string>$DIR/.venv/bin/python</string><string>$DIR/bot.py</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key><dict><key>LOG_FILE</key><string>$DIR/bot.log</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$DIR/bot.crash.log</string>
  <key>StandardErrorPath</key><string>$DIR/bot.crash.log</string>
</dict></plist>
PL
# Stop the old copy and wait until launchd has really let it go
# (bootstrap right after bootout fails with "Input/output error").
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
for i in $(seq 1 20); do
  launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || break
  sleep 0.5
done
for i in 1 2 3 4 5; do
  if launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null; then break; fi
  echo "launchd not ready yet, retrying ($i)..."; sleep 2
done
launchctl kickstart "gui/$(id -u)/$LABEL" 2>/dev/null || true
sleep 3
if launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | grep -q "state = running"; then
  echo "✓ Bot is running in the background. Log: $DIR/bot.log"
else
  echo "✗ The bot did not start. Last log lines:"; tail -20 "$DIR/bot.log"; tail -20 "$DIR/bot.crash.log" 2>/dev/null; exit 1
fi
echo "Now open your bot in Telegram and send /start."
