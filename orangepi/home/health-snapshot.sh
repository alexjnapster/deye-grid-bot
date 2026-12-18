#!/bin/sh
# Every 5 min (deye-home-health.timer): a few lines on the SD card (/opt, not the RAM /var/log), so a hang that
# needs a power cycle still leaves clues (2026-12-18: SSH stalled after login for hours, logs lost on reboot).
L=/opt/deye-home/logs/health.log
[ -f "$L" ] && [ "$(stat -c %s "$L")" -gt 2000000 ] && mv -f "$L" "$L.1"
{
  echo "== $(date '+%F %T') up $(cut -d' ' -f1 /proc/uptime)s load $(cut -d' ' -f1-3 /proc/loadavg) temp $(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null)"
  free -m | sed -n 2,3p
  cat /proc/pressure/memory /proc/pressure/io 2>/dev/null | sed 's/^/psi /'
  ps -eo rss,pcpu,stat,etime,comm --sort=-rss | head -6
  echo "sessions: $(timeout 10 loginctl list-sessions --no-legend 2>&1 | wc -l) (logind $(timeout 10 loginctl list-sessions >/dev/null 2>&1 && echo ok || echo STUCK))"
  dmesg 2>/dev/null | tail -n 200 | grep -iE 'out of memory|oom-kill|killed process|mmc[0-9]+:.*(error|timeout|retry)|i/o error|hung_task|blocked for more' | tail -4
} >> "$L" 2>&1
sync "$L" 2>/dev/null || sync
