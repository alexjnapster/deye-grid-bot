#!/bin/bash
# Builds tvapp/dom-energia.apk without Gradle (Android SDK command-line tools).
#   bash tvapp/build-tv.sh            build only
#   bash tvapp/build-tv.sh install    build, then adb install -r on the connected TV
set -euo pipefail
cd "$(dirname "$0")"
APP="$(pwd)"; BOT="$(cd .. && pwd)"
export JAVA_HOME="${JAVA_HOME:-/opt/homebrew/opt/openjdk@17}"
export PATH="$JAVA_HOME/bin:$PATH"
SDK="${ANDROID_HOME:-/opt/homebrew/share/android-commandlinetools}"
BT="$SDK/build-tools/34.0.0"; JAR="$SDK/platforms/android-34/android.jar"
[[ -x "$BT/aapt2" && -f "$JAR" ]] || { echo "Missing SDK. Run: sdkmanager \"build-tools;34.0.0\" \"platforms;android-34\""; exit 1; }
KS="$HOME/.android/dom-energia.keystore"; PASSF="$HOME/.android/dom-energia.pass"

# dashboard address (with its private key) + tv=1 for the TV layout; never printed
URL="$("$BOT/.venv/bin/python" "$BOT/hubcast.py" --url 2>/dev/null | tail -1)&tv=1"
[[ "$URL" == http* ]] || { echo "Could not get the dashboard URL"; exit 1; }

B="$APP/build"; rm -rf "$B"; mkdir -p "$B/res" "$B/gen" "$B/classes" "$B/dex" "$B/flat"
cp -R "$APP/res/." "$B/res/"
# the same page from the cloud server first (the Mac stays the fallback); never printed
CLOUD=""
if [[ -s "$BOT/cloud/web_host.txt" && -s "$BOT/server_web_token.txt" ]]; then CLOUD="https://$(head -n1 "$BOT/cloud/web_host.txt" | tr -d '[:space:]')/?k=$(tr -d '[:space:]' < "$BOT/server_web_token.txt")&tv=1"; fi
ESC="$(printf '%s' "$URL" | sed -e 's/&/\&amp;/g')"
CESC="$(printf '%s' "$CLOUD" | sed -e 's/&/\&amp;/g')"
python3 - "$B/res/values/strings.xml" "$ESC" "$CESC" <<'PY'
import sys; p, v, c = sys.argv[1], sys.argv[2], sys.argv[3]
s = open(p, encoding="utf-8").read().replace("__DASHBOARD_URL__", v).replace("__DASHBOARD_CLOUD__", c); open(p, "w", encoding="utf-8").write(s)
PY
"$BT/aapt2" compile --dir "$B/res" -o "$B/flat/res.zip"
# shared release number (./release.sh writes deye-grid-bot/VERSION) appended to the app's own version name
REL_V="$(tr -d '[:space:]' < "$(cd "$(dirname "${BASH_SOURCE[0]}")" && git rev-parse --show-toplevel 2>/dev/null || echo /nonexistent)/VERSION" 2>/dev/null || true)"
APP_VN="$(sed -n 's/.*android:versionName="\([^"]*\)".*/\1/p' "$APP/AndroidManifest.xml" | head -1)"
"$BT/aapt2" link -I "$JAR" --manifest "$APP/AndroidManifest.xml" ${REL_V:+--version-name "$APP_VN+$REL_V" --replace-version} --java "$B/gen" \
  --min-sdk-version 24 --target-sdk-version 34 -o "$B/unsigned.apk" "$B/flat/res.zip"
javac -nowarn -Xlint:-options -source 8 -target 8 -bootclasspath "$JAR" -classpath "$JAR" -d "$B/classes" \
  $(find "$APP/src" "$B/gen" -name '*.java')
ls "$B/classes/com/deye/tvdash/MainActivity.class" >/dev/null
"$BT/d8" --min-api 24 --release --lib "$JAR" --output "$B/dex" $(find "$B/classes" -name '*.class')
[[ -s "$B/dex/classes.dex" ]] || { echo "d8 produced no classes.dex"; exit 1; }
(cd "$B/dex" && zip -q -j "$B/unsigned.apk" classes.dex)
"$BT/zipalign" -f -p 4 "$B/unsigned.apk" "$B/aligned.apk"
if [[ ! -f "$KS" ]]; then
  mkdir -p "$HOME/.android"; umask 077
  [[ -f "$PASSF" ]] || openssl rand -hex 16 > "$PASSF"
  keytool -genkeypair -keystore "$KS" -storepass "$(cat "$PASSF")" -keypass "$(cat "$PASSF")" -alias dom \
    -keyalg RSA -keysize 2048 -validity 10000 -dname "CN=Dim Energia" >/dev/null 2>&1
fi
"$BT/apksigner" sign --ks "$KS" --ks-pass "file:$PASSF" --ks-key-alias dom --out "$APP/dom-energia.apk" "$B/aligned.apk"
"$BT/apksigner" verify "$APP/dom-energia.apk"
rm -rf "$B"
echo "✓ Built $APP/dom-energia.apk ($(du -h "$APP/dom-energia.apk" | cut -f1))"
if [[ "${1:-}" == install ]]; then adb install -r "$APP/dom-energia.apk"; fi
