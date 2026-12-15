#!/bin/bash
# Put a backup back:  bash restore.sh                         (newest: settings, state, history)
#                     bash restore.sh 2026-12-12              (that day)
#                     bash restore.sh 2026-12-12 --with-code  (also the program files: for a new Mac)
# Stops the bot and the Nest Hub service, keeps a copy of the current files in backups/before-restore-<time>,
# restores state, settings, history and setup files, then starts the services again.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"
WITH_CODE=""
DAY=""
for a in "$@"; do if [ "$a" = "--with-code" ]; then WITH_CODE=1; else DAY="$a"; fi; done
[ -n "$DAY" ] || DAY="$(ls -1 backups | grep '^20' | sort | tail -1)"
SRC="backups/$DAY"
[ -d "$SRC" ] || { echo "No backup $SRC. Available:"; ls -1 backups | grep '^20'; exit 1; }
echo "Restoring from $SRC"
UID_NUM=$(id -u)
for svc in com.deye-grid-bot com.deye-hubcast; do
  launchctl bootout "gui/$UID_NUM/$svc" 2>/dev/null && echo "  stopped $svc" || true
done
SAFE="backups/before-restore-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$SAFE"
for f in history.db history.db-wal history.db-shm *.json .env hub_token.txt; do
  [ -e "$f" ] && cp -p "$f" "$SAFE/" || true
done
rm -f history.db-wal history.db-shm
for f in "$SRC"/*; do
  name="$(basename "$f")"
  case "$name" in BACKUP.txt|LaunchAgents|hub) continue ;; esac
  case "$name" in *.py|*.html|*.sh|*.md|*.toml) [ -n "$WITH_CODE" ] || continue ;; esac
  cp -p "$f" "./$name"
done
for f in "$SRC"/.env*; do [ -e "$f" ] && cp -p "$f" ./ || true; done
[ -d "$SRC/hub" ] && cp -Rp "$SRC/hub/." ./hub/ || true
if [ -d "$SRC/LaunchAgents" ]; then
  mkdir -p "$HOME/Library/LaunchAgents"
  cp -p "$SRC"/LaunchAgents/*.plist "$HOME/Library/LaunchAgents/" 2>/dev/null || true
fi
for svc in com.deye-grid-bot com.deye-hubcast; do
  p="$HOME/Library/LaunchAgents/$svc.plist"
  [ -f "$p" ] && launchctl bootstrap "gui/$UID_NUM" "$p" && echo "  started $svc" || true
done
echo "✓ Restored $DAY. The files from just before are in $SAFE"
