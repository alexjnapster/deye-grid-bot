#!/bin/bash
# Projector helper app (dev.luma.proj): focus/keystone tiles, alert/power toasts, hub dashboard.
set -euo pipefail
cd "$(dirname "$0")"
SDK=/opt/homebrew/share/android-commandlinetools; JDK=/opt/homebrew/opt/openjdk@17
BT="$(ls -d "$SDK"/build-tools/* | sort -V | tail -1)"; AJ="$SDK/platforms/android-34/android.jar"
export JAVA_HOME="$JDK" PATH="$JDK/bin:$PATH"
rm -rf build; mkdir -p build/classes build/dex build/overlay/values dist
BOT="$HOME/Developer/deye-grid-bot"
HUB="$("$BOT/.venv/bin/python" "$BOT/hubcast.py" --url 2>/dev/null | tail -n 1 || true)"
case "$HUB" in http*) echo "hub: built in";; *) HUB=""; echo "hub: none";; esac
CLOUD=""
if [ -s "$BOT/cloud/web_host.txt" ] && [ -s "$BOT/server_web_token.txt" ]; then CLOUD="https://$(head -n1 "$BOT/cloud/web_host.txt" | tr -d '[:space:]')/?k=$(tr -d '[:space:]' < "$BOT/server_web_token.txt")"; echo "hub cloud: built in"; fi
python3 - "$HUB" "$CLOUD" > build/overlay/values/hub.xml <<'PY'
import sys, html
print('<resources><string name="hub_page" translatable="false">' + html.escape(sys.argv[1]) + '</string><string name="hub_cloud" translatable="false">' + html.escape(sys.argv[2]) + '</string></resources>')
PY
"$BT/aapt2" compile --dir res -o build/res.zip
"$BT/aapt2" compile --dir build/overlay -o build/overlay.zip
# shared release number (./release.sh writes deye-grid-bot/VERSION) appended to the app's own version name
REL_V="$(tr -d '[:space:]' < "$(cd "$(dirname "${BASH_SOURCE[0]}")" && git rev-parse --show-toplevel 2>/dev/null || echo /nonexistent)/VERSION" 2>/dev/null || true)"
APP_VN="$(sed -n 's/.*android:versionName="\([^"]*\)".*/\1/p' AndroidManifest.xml | head -1)"
"$BT/aapt2" link -o build/res.apk -I "$AJ" --manifest AndroidManifest.xml ${REL_V:+--version-name "$APP_VN+$REL_V" --replace-version} --java build/gen --auto-add-overlay build/res.zip -R build/overlay.zip
find src build/gen -name '*.java' > build/src.txt
javac -encoding UTF-8 --release 8 -classpath "$AJ" -d build/classes @build/src.txt
"$BT/d8" --lib "$AJ" --min-api 26 --output build/dex $(find build/classes -name '*.class')
cp build/res.apk build/unsigned.apk; (cd build/dex && zip -q -u ../unsigned.apk classes.dex)
"$BT/zipalign" -f -p 4 build/unsigned.apk build/aligned.apk
KS=.signing/proj.keystore
[ -f "$KS" ] || { mkdir -p .signing; keytool -genkeypair -keystore "$KS" -storepass android -keypass android -alias proj -keyalg RSA -keysize 2048 -validity 10000 -dname 'CN=Luma Projector, O=Local build' >/dev/null 2>&1; }
"$BT/apksigner" sign --ks "$KS" --ks-pass pass:android --ks-key-alias proj --out dist/luma-proj.apk build/aligned.apk
ls -lh dist/luma-proj.apk
