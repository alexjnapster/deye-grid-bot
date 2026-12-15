#!/bin/bash
# Anker SOLIX stations: install the reader and keep it running in the background.
#   bash anker-setup.sh          install and start
#   bash anker-setup.sh stop     stop and remove the background service
# Needs ANKER_EMAIL and ANKER_PASSWORD in .env, and Python 3.12 or newer
# (brew install python@3.13, or brew install uv).
set -euo pipefail
cd "$(dirname "$0")"
DIR="$(pwd)"
LABEL="com.deye-anker-reader"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
# the community library, pinned to a tested version (update the hash to upgrade)
LIB="git+https://github.com/thomluther/anker-solix-api.git@546cf73b70dd152d1894dcdef83f81268ee67a5e"

if [[ "${1:-}" == "stop" ]]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST" anker.json
  echo "Stopped and removed."
  exit 0
fi

grep -q '^ANKER_EMAIL=.\+' .env 2>/dev/null || { echo "Add ANKER_EMAIL and ANKER_PASSWORD to .env first."; exit 1; }

if [[ ! -x .venv-anker/bin/python ]]; then
  PY=""
  for p in python3.14 python3.13 python3.12 /opt/homebrew/bin/python3.14 /opt/homebrew/bin/python3.13 \
           /opt/homebrew/bin/python3.12 /usr/local/bin/python3.13 /usr/local/bin/python3.12 python3; do
    if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null; then
      PY="$p"; break
    fi
  done
  if [[ -n "$PY" ]]; then
    "$PY" -m venv .venv-anker
  elif command -v uv >/dev/null 2>&1; then
    uv venv --python 3.13 .venv-anker && uv pip install --python .venv-anker/bin/python pip
  else
    echo "Python 3.12+ is needed for the Anker library. Run: brew install python@3.13   then run this again."
    exit 1
  fi
fi
.venv-anker/bin/python -m pip install -q --upgrade pip
.venv-anker/bin/python -m pip install -q "$LIB" python-dotenv

echo "Checking the Anker login (up to a minute)..."
.venv-anker/bin/python anker_reader.py --once | head -60 || { echo "✗ Anker check failed, see the message above."; exit 1; }

mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>$DIR/.venv-anker/bin/python</string><string>$DIR/anker_reader.py</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key><dict><key>LOG_FILE</key><string>$DIR/anker.log</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>60</integer>
  <key>StandardOutPath</key><string>$DIR/anker.crash.log</string>
  <key>StandardErrorPath</key><string>$DIR/anker.crash.log</string>
</dict></plist>
PL
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
for i in $(seq 1 20); do
  launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || break
  sleep 0.5
done
for i in 1 2 3 4 5; do
  if launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null; then break; fi
  sleep 2
done
launchctl kickstart "gui/$(id -u)/$LABEL" 2>/dev/null || true
echo "✓ Anker reader is running. Log: $DIR/anker.log. The bot picks up anker.json within a minute."
