#!/bin/bash
# Nest Hub dashboard: serve the page on your Wi-Fi and keep it cast on the Hub.
#   bash hub-setup.sh          install and start (starts at login, restarts if it crashes)
#   bash hub-setup.sh list     show the cast devices this Mac can see
#   bash hub-setup.sh url      print the dashboard address (open it on any device at home)
#   bash hub-setup.sh stop     stop and remove the background service
set -euo pipefail
cd "$(dirname "$0")"
DIR="$(pwd)"
LABEL="com.deye-hubcast"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PY="$DIR/.venv/bin/python"

case "${1:-}" in
  stop)
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"; echo "Stopped and removed."; exit 0 ;;
  list) exec "$PY" hubcast.py --list ;;
  url)  exec "$PY" hubcast.py --url ;;
esac

[[ -x "$PY" ]] || { echo "Run mac-setup.sh for the bot first (it creates .venv)."; exit 1; }
echo "Installing pychromecast into the bot's .venv..."
"$PY" -m pip install -q "pychromecast" "httpx"

if grep -q '^HUB_CAMERAS=.\+' .env 2>/dev/null && ! command -v ffmpeg >/dev/null && [[ ! -x /opt/homebrew/bin/ffmpeg ]]; then
  echo "⚠︎ HUB_CAMERAS is set but ffmpeg is missing: run  brew install ffmpeg"
fi

echo "Looking for cast devices..."
"$PY" hubcast.py --list || true

# crash output only (normal logging rotates itself in hubcast.log); keep it small
[[ -f hubcast.out.log && $(wc -c < hubcast.out.log) -gt 1000000 ]] && tail -c 200000 hubcast.out.log > hubcast.out.log.tmp && mv hubcast.out.log.tmp hubcast.out.log
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>$DIR/hubcast.py</string><string>--log-file</string><string>$DIR/hubcast.log</string></array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$DIR/hubcast.out.log</string>
  <key>StandardErrorPath</key><string>$DIR/hubcast.out.log</string>
  <key>LowPriorityIO</key><true/>
  <key>SoftResourceLimits</key><dict><key>NumberOfFiles</key><integer>1024</integer></dict>
</dict></plist>
PL
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
for i in $(seq 1 20); do launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || break; sleep 0.5; done
for i in 1 2 3 4 5; do
  if launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null; then break; fi
  echo "launchd not ready yet, retrying ($i)..."; sleep 2
done
sleep 4
if launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null | grep -q "state = running"; then
  echo "✓ Hub dashboard is running. Log: $DIR/hubcast.log"
  echo "  Open it on any device at home: $("$PY" hubcast.py --url)"
else
  echo "✗ It did not start. Last log lines:"; tail -20 "$DIR/hubcast.log" 2>/dev/null; tail -20 "$DIR/hubcast.out.log" 2>/dev/null; exit 1
fi
