#!/bin/bash
# Connects adb to the living-room Chromecast: legacy port 5555 first (open until the TV restarts), then the
# Wireless-debugging port announced over mDNS. Prints the serial to use (export ANDROID_SERIAL=...).
export PATH=/opt/homebrew/bin:$PATH
TV=192.168.86.81
if adb connect $TV:5555 2>/dev/null | grep -q "connected to"; then adb -s $TV:5555 get-state >/dev/null 2>&1 && { echo $TV:5555; exit 0; }; fi
for L in $(adb mdns services 2>/dev/null | grep "$TV:" | awk '{print $NF}'); do
  if adb connect "$L" 2>/dev/null | grep -q "connected to"; then echo "$L"; exit 0; fi
done
echo "TV not reachable: turn on Settings → System → Developer options → Wireless debugging (pair again if asked)" >&2; exit 1
