#!/bin/bash
# Stress Luma without changing the owner's settings: random D-pad/Back/Home (no random OK, which could toggle
# Settings), then scripted OK paths. Reports crashes, ANRs, Luma process restarts and memory.
# Usage: stress.sh <label> [random_keys]
set -u
export PATH=/opt/homebrew/bin:$PATH
P=dev.luma.tv.local; L=${1:-stress}; N=${2:-3000}; O=~/Developer/luma-tv/measure; mkdir -p "$O"
adb logcat -c
PID0=$(adb shell pidof $P)
adb shell dumpsys meminfo $P | awk '/TOTAL PSS/{print "PSS start KB:",$3}'
KEYS=(19 19 20 20 20 21 21 21 22 22 22 4 19 20 21 22)
sent=0
while [ $sent -lt $N ]; do
  batch=""
  for j in $(seq 1 25); do batch="$batch ${KEYS[$((RANDOM % ${#KEYS[@]}))]}"; done
  [ $((sent % 500)) -eq 0 ] && batch="$batch 3"   # Home now and then
  adb shell input keyevent $batch
  sent=$((sent+25))
done
echo "random keys: $sent"
# Scripted OK paths: each glance card (opens the dashboard app), back Home; Church tab, into the kiosk, Back.
for c in 0 1 2 3; do
  adb shell input keyevent 3; sleep 2
  adb shell input keyevent 19 19 19 20; sleep 0.5               # tabs, then down to the glance row
  for r in $(seq 1 $c); do adb shell input keyevent 22; done
  adb shell input keyevent 23; sleep 4; adb shell input keyevent 3; sleep 2
done
for i in 1 2 3 4 5; do
  adb shell input keyevent 3; sleep 1.5; adb shell input keyevent 19 19 19 22 23; sleep 5   # Church tab
  adb shell input keyevent 20 20 20 4 4 21; sleep 1                                          # into the kiosk, back out
done
# Open and leave apps from the favourites 10 times
for i in $(seq 1 10); do adb shell input keyevent 3; sleep 1.5; adb shell input keyevent 23; sleep 4; adb shell input keyevent 3; sleep 2; done
sleep 3
PID1=$(adb shell pidof $P)
adb shell dumpsys meminfo $P > "$O/$L-mem.txt"; awk '/TOTAL PSS/{print "PSS end KB:",$3}' "$O/$L-mem.txt"; grep -E "WebViews|Views:" "$O/$L-mem.txt" | head -2
adb logcat -b crash -d > "$O/$L-crash.txt"
adb logcat -d | grep -E "ANR in $P|FATAL EXCEPTION|Process $P .*has died|$P.*(OutOfMemory|StrictMode)" > "$O/$L-errors.txt"
echo "crash buffer lines: $(grep -c . "$O/$L-crash.txt"), Luma errors: $(grep -c . "$O/$L-errors.txt"), pid $PID0 -> ${PID1:-none}"
adb shell dumpsys window | grep -m1 mCurrentFocus
