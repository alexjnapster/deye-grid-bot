#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
SDK="${ANDROID_SDK_ROOT:-/opt/homebrew/share/android-commandlinetools}"
JDK="${LUMA_JDK:-/opt/homebrew/opt/openjdk@17}"
BT="$SDK/build-tools/36.0.0"; [ -x "$BT/aapt2" ] || BT="$(ls -d "$SDK"/build-tools/* | sort -V | tail -1)"
ANDROID_JAR="$SDK/platforms/android-34/android.jar"
export JAVA_HOME="$JDK"
export PATH="$JDK/bin:$PATH"
mkdir -p build/classes build/dex dist
rm -rf build/resources.zip build/resources.apk build/unsigned.apk build/overlay build/overlay.zip
# The Home greeting: LUMA_GREETING, else the first line of .local/greeting.txt, else "Hello".
GREETING="${LUMA_GREETING:-$(head -n 1 .local/greeting.txt 2>/dev/null || true)}"
GREETING="${GREETING:-Hello}"
mkdir -p build/overlay/values
python3 - "$GREETING" > build/overlay/values/greeting.xml <<'PY'
import sys, html
text = html.escape(sys.argv[1], quote=False)
for raw, escaped in (("\\", "\\\\"), ("'", "\\'"), ('"', '\\"'), ("@", "\\@"), ("?", "\\?")):
    text = text.replace(raw, escaped)
print('<resources><string name="greeting">' + text + '</string></resources>')
PY
# The home hub page (power, alerts, weather, church) with its private key: LUMA_HUB, else .local/hub_page.txt, else
# the deye-grid-bot hub on this Mac. Written only into build/, never printed.
HUB="${LUMA_HUB:-$(head -n 1 .local/hub_page.txt 2>/dev/null || true)}"
BOT="${LUMA_HUB_BOT:-$HOME/Developer/deye-grid-bot}"
if [ -z "$HUB" ] && [ -x "$BOT/.venv/bin/python" ]; then HUB="$("$BOT/.venv/bin/python" "$BOT/hubcast.py" --url 2>/dev/null | tail -n 1 || true)"; fi
case "$HUB" in http*) echo "hub: built in";; *) HUB=""; echo "hub: none (glance row and hub weather off)";; esac
# The same data from the cloud server first (the Mac stays the fallback): .local/hub_cloud.txt, else built from the
# bot's cloud/web_host.txt + server_web_token.txt. Never printed.
CLOUD="${LUMA_HUB_CLOUD:-$(head -n 1 .local/hub_cloud.txt 2>/dev/null || true)}"
if [ -z "$CLOUD" ] && [ -s "$BOT/cloud/web_host.txt" ] && [ -s "$BOT/server_web_token.txt" ]; then CLOUD="https://$(head -n1 "$BOT/cloud/web_host.txt" | tr -d '[:space:]')/?k=$(tr -d '[:space:]' < "$BOT/server_web_token.txt")"; fi
case "$CLOUD" in https*) echo "hub cloud: built in";; *) CLOUD=""; echo "hub cloud: none";; esac
# Other LAN hubs tried after the Mac (comma-separated host or host:port; same path and key as the Mac page):
# LUMA_HUB_FALLBACK, else .local/hub_fallback.txt, else the Orange Pi. LUMA_HUB_FALLBACK=none turns it off.
FALLBACK="${LUMA_HUB_FALLBACK:-$(head -n 1 .local/hub_fallback.txt 2>/dev/null || true)}"
FALLBACK="${FALLBACK:-192.168.86.216}"; [ "$FALLBACK" = none ] && FALLBACK=""
echo "hub fallback: ${FALLBACK:-none}"
# Church UA's public project address and publishable key (public by design, the same the website ships), for its
# public verse of the day.
CPUB="$(python3 - <<'PY'
import re,os
try:
    t=open(os.path.expanduser('~/Developer/ChurchUA/app/src/lib/env/supabase-public-fallback.ts')).read()
    u=re.search(r"https://[a-z0-9]+\.supabase\.co",t).group(0);k=re.search(r"sb_publishable_[A-Za-z0-9_-]{10,}|eyJ[A-Za-z0-9._-]{40,}",t).group(0);print(u+"|"+k)
except Exception: print("")
PY
)"
python3 - "$HUB" "$CLOUD" "$CPUB" "$FALLBACK" > build/overlay/values/hub.xml <<'PY'
import sys, html
print('<resources><string name="hub_page" translatable="false">' + html.escape(sys.argv[1]) + '</string><string name="hub_cloud" translatable="false">' + html.escape(sys.argv[2]) + '</string><string name="church_public" translatable="false">' + html.escape(sys.argv[3]) + '</string><string name="hub_fallback" translatable="false">' + html.escape(sys.argv[4]) + '</string></resources>')
PY
"$BT/aapt2" compile --dir res -o build/resources.zip
"$BT/aapt2" compile --dir build/overlay -o build/overlay.zip
# shared release number (./release.sh writes deye-grid-bot/VERSION) appended to the app's own version name
REL_V="$(tr -d '[:space:]' < "$(git rev-parse --show-toplevel 2>/dev/null || echo /nonexistent)/VERSION" 2>/dev/null || true)"
APP_VN="$(sed -n 's/.*android:versionName="\([^"]*\)".*/\1/p' AndroidManifest.xml | head -1)"
"$BT/aapt2" link -o build/resources.apk -I "$ANDROID_JAR" --manifest AndroidManifest.xml ${REL_V:+--version-name "$APP_VN+$REL_V" --replace-version} --java build/generated --auto-add-overlay build/resources.zip -R build/overlay.zip
find src build/generated -name '*.java' > build/sources.txt
javac -encoding UTF-8 --release 8 -classpath "$ANDROID_JAR" -d build/classes @build/sources.txt
find build/classes -name '*.class' > build/classes.txt
"$BT/d8" --lib "$ANDROID_JAR" --min-api 26 --output build/dex @build/classes.txt
cp build/resources.apk build/unsigned.apk
(cd build/dex && zip -q -u ../unsigned.apk classes.dex)
"$BT/zipalign" -f -p 4 build/unsigned.apk build/aligned.apk
# LUMA_KEYSTORE picks another signing key, for example a release key: LUMA_KEYSTORE=.signing/release.keystore
KEYSTORE="${LUMA_KEYSTORE:-.signing/local.keystore}"
if [ ! -f .signing/local.keystore ] && [ "$KEYSTORE" = .signing/local.keystore ]; then
    mkdir -p .signing
    keytool -genkeypair -keystore .signing/local.keystore -storepass android -keypass android -alias luma-local -keyalg RSA -keysize 2048 -validity 10000 -dname 'CN=Luma TV, O=Local build'
fi
"$BT/apksigner" sign --ks "$KEYSTORE" --ks-pass pass:android --ks-key-alias luma-local --out dist/luma-tv.apk build/aligned.apk
"$BT/apksigner" verify dist/luma-tv.apk
ls -lh dist/luma-tv.apk
