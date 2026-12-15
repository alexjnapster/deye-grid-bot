#!/bin/bash
# Luma on the Chromecast: start times, D-pad jank, memory, Home cycles. Usage: measure.sh <label>
# Writes ~/Developer/luma-tv/measure/<label>-*.txt and prints a summary.
set -u
export PATH=/opt/homebrew/bin:$PATH
P=dev.luma.tv.local; L=${1:-run}; O=~/Developer/luma-tv/measure; mkdir -p "$O"
key(){ adb shell input keyevent "$@"; }
med(){ sort -n | awk '{a[NR]=$1} END{if(NR==0){print "-";exit} m=(NR%2)?a[(NR+1)/2]:(a[NR/2]+a[NR/2+1])/2; printf "%d (min %d, max %d, n=%d)", m, a[1], a[NR], NR}'; }

adb logcat -c 2>/dev/null
# Cold start x10
: > "$O/$L-cold.txt"
for i in $(seq 1 10); do adb shell am force-stop $P; sleep 2; adb shell am start -W -n $P/.MainActivity 2>/dev/null | awk '/TotalTime/{print $2}' >> "$O/$L-cold.txt"; sleep 5; done
# Warm start x10: Home is Luma; leave to Settings, come back
: > "$O/$L-warm.txt"
for i in $(seq 1 10); do adb shell am start -n com.android.tv.settings/.MainSettings >/dev/null 2>&1; sleep 2; adb shell am start -W -n $P/.MainActivity 2>/dev/null | awk '/TotalTime/{print $2}' >> "$O/$L-warm.txt"; sleep 3; done
sleep 4
# Idle memory on Home
adb shell dumpsys meminfo $P > "$O/$L-mem-idle.txt"
# D-pad jank: 200 moves across favourites, widgets, tabs
adb shell dumpsys gfxinfo $P reset >/dev/null
for r in $(seq 1 10); do
  key 22 22 22 22 22 21 21 21 21 21 19 22 22 21 21 20 20 22 21 19
done
sleep 1
adb shell dumpsys gfxinfo $P > "$O/$L-gfx.txt"
# 50 Home presses from an app
for i in $(seq 1 50); do adb shell am start -n com.android.tv.settings/.MainSettings >/dev/null 2>&1; sleep 0.6; key 3; sleep 0.9; done
sleep 3
adb shell dumpsys meminfo $P > "$O/$L-mem-after-cycles.txt"
adb logcat -b crash -d > "$O/$L-crash.txt" 2>&1
adb logcat -d | grep -E "ANR in $P|FATAL EXCEPTION|$P.*Exception|Process $P .*has died" > "$O/$L-errors.txt"
PID=$(adb shell pidof $P)

pss(){ awk '/TOTAL PSS/{print $3}' "$1"; }
echo "== $L =="
echo "cold start ms: $(med < "$O/$L-cold.txt")"
echo "warm start ms: $(med < "$O/$L-warm.txt")"
grep -E "Total frames rendered|Janky frames:|50th percentile|90th percentile|95th percentile|99th percentile" "$O/$L-gfx.txt" | head -6 | sed 's/^ */  /'
echo "PSS idle KB: $(pss "$O/$L-mem-idle.txt"), after 50 Home cycles: $(pss "$O/$L-mem-after-cycles.txt")"
echo "crash-buffer lines: $(grep -c . "$O/$L-crash.txt"), Luma errors/ANRs: $(grep -c . "$O/$L-errors.txt"), pid now: ${PID:-none}"
