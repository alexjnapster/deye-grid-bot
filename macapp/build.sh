#!/bin/bash
# Build "Deye Energy.app" (native SwiftUI menu bar app), install it to ~/Applications,
# start it now and at every login, and retire the older Python menu (menubar.py).
#   bash macapp/build.sh          build, install, start
#   bash macapp/build.sh stop     stop it and remove it from login
set -euo pipefail
cd "$(dirname "$0")"
BOT_DIR="${DEYE_BOT_DIR_OVERRIDE:-$(cd .. && pwd)}"   # release.sh may build a clean copy elsewhere
APP="$HOME/Applications/Deye Energy.app"
LABEL="com.deye-energy"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
UIDN="$(id -u)"

if [[ "${1:-}" == "stop" ]]; then
  launchctl bootout "gui/$UIDN/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "Deye Energy stopped and removed from login."
  exit 0
fi

# the shared release number (./release.sh writes VERSION), shown in the ⋯ menu
REL="$(tr -d '[:space:]' < "$BOT_DIR/VERSION" 2>/dev/null || echo dev)"
echo "Building…"
swift build -c release 2>&1 | tail -20
BIN="$(swift build -c release --show-bin-path)/DeyeEnergy"

mkdir -p "$HOME/Applications"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN" "$APP/Contents/MacOS/DeyeEnergy"
strip -x "$APP/Contents/MacOS/DeyeEnergy" 2>/dev/null || true   # local symbols only: smaller, crash logs keep frames
cat > "$APP/Contents/Info.plist" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleIdentifier</key><string>com.deye.energy</string>
  <key>CFBundleName</key><string>Deye Energy</string>
  <key>CFBundleDisplayName</key><string>Deye Energy</string>
  <key>CFBundleExecutable</key><string>DeyeEnergy</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$REL</string>
  <key>CFBundleVersion</key><string>$(date +%Y%m%d%H%M)</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>LSUIElement</key><true/>
  <key>NSHighResolutionCapable</key><true/>
</dict></plist>
PL
codesign --force --sign - "$APP" >/dev/null 2>&1 || true
defaults write com.deye.energy botDir "$BOT_DIR"

# the native app replaces the Python menu
launchctl bootout "gui/$UIDN/com.deye-menubar" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/com.deye-menubar.plist"

cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$APP/Contents/MacOS/DeyeEnergy</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>LimitLoadToSessionType</key><string>Aqua</string>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>$BOT_DIR/deye-energy.log</string>
  <key>StandardErrorPath</key><string>$BOT_DIR/deye-energy.log</string>
</dict></plist>
PL
launchctl bootout "gui/$UIDN/$LABEL" 2>/dev/null || true
# bootout finishes asynchronously: retry until launchd accepts the agent again
for i in 1 2 3 4 5 6 7 8 9 10; do
  launchctl bootstrap "gui/$UIDN" "$PLIST" 2>/dev/null && break
  sleep 1
done
launchctl print "gui/$UIDN/$LABEL" >/dev/null 2>&1 || { echo "Could not start $LABEL"; exit 1; }
echo "Deye Energy is running (top right of the screen) and starts at every login."
echo "To go back to the Python menu: bash macapp/build.sh stop && bash menubar-setup.sh"
