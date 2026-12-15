#!/bin/bash
# Stress test for Deye Energy. Runs a second, test copy of the app against a TEMPORARY copy of the
# bot folder (DEYE_BOT_DIR): the real bot, its live.json, schedule.json and history.db are never touched.
#   bash macapp/stress.sh            build, run every test, print a summary
# Each test checks: the app is alive, it answers (a state dump within 3 s), and its memory.
set -uo pipefail
cd "$(dirname "$0")"
BOT="$(cd .. && pwd)"
WORK="$(mktemp -d /tmp/deye-stress.XXXXXX)"
T="$WORK/bot"; mkdir -p "$T"
LOG="$WORK/app.log"
trap 'kill $PID 2>/dev/null; rm -rf "$WORK"' EXIT

swift build -c release >/dev/null 2>&1 || { echo "build failed"; exit 1; }
BIN="$(swift build -c release --show-bin-path)/DeyeEnergy"

# tiny helper to post the app's debug notifications (wake, dump)
cat > "$WORK/post.swift" <<'EOF'
import Foundation
DistributedNotificationCenter.default().postNotificationName(Notification.Name(CommandLine.arguments[1]), object: CommandLine.arguments[2], userInfo: nil, deliverImmediately: true)
EOF
swiftc -O "$WORK/post.swift" -o "$WORK/post" 2>/dev/null
post() { "$WORK/post" "com.deye.energy.test.$1" "$T"; }   # only the test copy listens on this folder

cp "$BOT/live.json" "$BOT/schedule.json" "$T/"
sqlite3 "$BOT/history.db" ".backup '$T/history.db'"      # consistent copy, read-only on the original
ln -s "$BOT/.venv" "$T/.venv"; ln -s "$BOT/deye_ctl.py" "$T/deye_ctl.py"

fresh() { python3 - "$BOT/live.json" "$T/live.json" <<'EOF'
import json, sys, time
d = json.load(open(sys.argv[1])); t = time.time(); d["written"] = t; d["collected_at"] = t
json.dump(d, open(sys.argv[2], "w"))
EOF
}
fresh
DEYE_BOT_DIR="$T" "$BIN" 2>>"$LOG" & PID=$!
sleep 4

rss() { ps -o rss= -p $PID | tr -d ' '; }
answers() {   # the app is alive and its main thread replies to a dump within 3 s
  local n; n=$(grep -c '^state ' "$LOG"); post dump
  for _ in $(seq 1 30); do sleep 0.1; [ "$(grep -c '^state ' "$LOG")" -gt "$n" ] && { echo yes; return; }; done
  echo NO
}
BASE=$(rss); FAIL=0
report() {   # name, rss before
  sleep 2
  local alive=yes; kill -0 $PID 2>/dev/null || { alive=NO; FAIL=1; }
  local a; a=$( [ $alive = yes ] && answers || echo NO ); [ "$a" = yes ] || FAIL=1
  printf "%-44s alive=%-3s answers=%-3s rss %6s → %6s KB  %s\n" "$1" "$alive" "$a" "$2" "$(rss)" \
    "$(grep '^state ' "$LOG" | tail -1 | grep -o 'source=[a-z]* grid=[a-z]* .*samples=[0-9]*' | cut -c1-80)"
}

# 1. live.json rewritten 20x/s for 60 s: valid / truncated / garbage, atomic and in place
R=$(rss)
python3 - "$T/live.json" <<'EOF'
import json, os, sys, time, random
p = sys.argv[1]; good = open(p).read(); end = time.time() + 60; i = 0
while time.time() < end:
    i += 1
    d = json.loads(good); d["written"] = time.time(); s = json.dumps(d)
    body = [s, s[: random.randint(1, len(s) - 1)], "\x00garbage{{" * 50][i % 3]
    if i % 2:
        open(p + ".tmp", "w").write(body); os.replace(p + ".tmp", p)
    else:
        open(p, "w").write(body)
    time.sleep(0.05)
EOF
fresh; report "1 live.json 20x/s for 60 s (mixed)" "$R"

# 2. a 50 MB garbage live.json
R=$(rss); head -c 52428800 /dev/urandom > "$T/live.json"; sleep 3; report "2 50 MB garbage live.json" "$R"; fresh

# 3. schedule.json with 10k ranges
R=$(rss)
python3 - "$T/schedule.json" <<'EOF'
import json, sys, datetime
today = datetime.date.today()
days = {str(today + datetime.timedelta(d)): [[m * 0.4, m * 0.4 + 0.2] for m in range(3500)] for d in range(3)}   # 10 500 ranges
json.dump({"days": days}, open(sys.argv[1], "w"))
EOF
report "3 schedule.json with 10k ranges" "$R"; cp "$BOT/schedule.json" "$T/"

# 4. history.db with 1M synthetic rows (in the copy)
R=$(rss)
sqlite3 "$T/history.db" "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i < 1000000)
  INSERT OR IGNORE INTO samples (ts, voltage, soc, load, battery, grid)
  SELECT strftime('%s','now') - i * 0.25, 200 + (i % 40), 50 + (i % 50), 1000, 0, CASE WHEN i % 5000 < 900 THEN 'off' ELSE 'on' END FROM n;"
ROWS=$(sqlite3 "$T/history.db" "SELECT COUNT(*) FROM samples")
MS=$("$BIN" --history-json "$T/history.db" 72 | python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('ms'), 'ms,', d.get('samples'), 'chart points')")
post wake; sleep 4
report "4 history.db $ROWS rows (read: $MS)" "$R"

# 5. 50 sleep/wake cycles
R=$(rss); for _ in $(seq 1 50); do post wake; sleep 0.1; done; sleep 5; report "5 50 wake cycles" "$R"

# 6. helper failing, then hanging (killed at its timeout)
R=$(rss)
rm "$T/deye_ctl.py"; printf 'import json,sys\nprint(json.dumps({"error":"Deye: network unreachable"}))\nsys.exit(1)\n' > "$T/deye_ctl.py"
rm "$T/live.json"; post wake; sleep 40; report "6a helper fails (bot silent, Deye down)" "$R"
printf 'import time\ntime.sleep(200)\n' > "$T/deye_ctl.py"; post wake; sleep 70
PY=$(pgrep -f "$T/deye_ctl.py" | wc -l | tr -d ' ')
report "6b helper hangs (python left running: $PY)" "$R"; [ "$PY" = 0 ] || FAIL=1
rm "$T/deye_ctl.py"; ln -s "$BOT/deye_ctl.py" "$T/deye_ctl.py"; fresh

# 7. back to normal: memory should settle near the start
post wake; sleep 20; report "7 recovered (start RSS $BASE KB)" "$BASE"
grep -c "DeyeEnergy " "$LOG" | xargs echo "error lines logged (each distinct error once):"
[ $FAIL = 0 ] && echo "ALL PASSED" || echo "FAILURES ABOVE"
exit $FAIL
