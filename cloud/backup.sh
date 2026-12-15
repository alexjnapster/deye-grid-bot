#!/bin/bash
# Daily backup on the server (deye-backup.timer, 03:30 Kyiv): a consistent copy of history.db,
# the bot's state files and .env, kept 14 days in ~/deye-backups. The Mac mirror also pulls the
# newest one to ~/Developer/deye-grid-bot/cloud-backups once a day, so a copy lives off the server.
set -euo pipefail
BOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${BACKUP_DIR:-$(dirname "$BOT")/deye-backups}"
KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
mkdir -p "$OUT"; chmod 700 "$OUT"
STAMP="$(date +%Y%m%d-%H%M)"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
mkdir "$TMP/deye-backup-$STAMP"
D="$TMP/deye-backup-$STAMP"
"$BOT/.venv/bin/python" - "$BOT/history.db" "$D/history.db" <<'PY'
import sqlite3, sys
s = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=30); d = sqlite3.connect(sys.argv[2])
s.backup(d); d.execute("PRAGMA journal_mode=DELETE"); d.commit()
ok = d.execute("PRAGMA integrity_check").fetchone()[0]
d.close(); s.close()
if ok != "ok": sys.exit("integrity_check: " + ok)
PY
cp -p "$BOT"/*.json "$D"/ 2>/dev/null || true
cp -p "$BOT/.env" "$D/.env"
# the screens' key (built into the TV/Luma/projector apps and the Hub's address) and the church keys of the
# server page: without them a rebuilt server would need new app builds
if [[ -d "$BOT/cloud/hub" ]]; then
  mkdir -p "$D/cloud-hub"
  cp -p "$BOT/cloud/hub/hub_token.txt" "$BOT/cloud/hub/church.env" "$D/cloud-hub/" 2>/dev/null || true
fi
tar -C "$TMP" -czf "$OUT/deye-backup-$STAMP.tgz.part" "deye-backup-$STAMP"
mv "$OUT/deye-backup-$STAMP.tgz.part" "$OUT/deye-backup-$STAMP.tgz"
chmod 600 "$OUT/deye-backup-$STAMP.tgz"
find "$OUT" -name 'deye-backup-*.tgz' -mtime +"$KEEP_DAYS" -delete
echo "backup: $OUT/deye-backup-$STAMP.tgz ($(du -h "$OUT/deye-backup-$STAMP.tgz" | cut -f1))"
