#!/usr/bin/env bash
# Run ON THE MAC. Copies the FULL bot to the Orange Pi Zero over SSH (wired Ethernet).
#
# !! PHASE 2+ ONLY. This sends the whole project INCLUDING .env (secrets) and history.db,
# !! and is the precursor to running the full bot on the box. For the phase-1 read-only
# !! collector use collector/deploy-collector.sh instead (no secrets). See STAGING.md.
#
# Safe by default: DRY RUN unless you pass --apply. Never uses --delete (removes nothing
# on the box). Review what it would copy before applying.
#
#   bash orangepi/deploy.sh <box-ip> [ssh-user]            # dry run
#   bash orangepi/deploy.sh <box-ip> [ssh-user] --apply    # actually copy
set -euo pipefail

HOST="${1:?usage: deploy.sh <box-ip> [ssh-user] [--apply]}"
SSH_USER="${2:-root}"
APPLY=0
for a in "$@"; do [ "$a" = "--apply" ] && APPLY=1; done
DRY="--dry-run"; [ "$APPLY" = 1 ] && DRY=""
SRC="$(cd "$(dirname "$0")/.." && pwd)/"     # the deye-grid-bot dir, with trailing slash
DEST="/opt/deye-grid-bot"
TARGET="$SSH_USER@$HOST"

if [ "$APPLY" = 1 ]; then
  echo "==> Creating $DEST on $TARGET"
  ssh "$TARGET" "mkdir -p $DEST"
fi

echo "==> rsync code -> $TARGET:$DEST  (dry-run=$([ "$APPLY" = 1 ] && echo no || echo YES), no --delete)"
rsync -avz $DRY \
  --exclude '.venv/' \
  --exclude '.git/' \
  --exclude '__pycache__/' \
  --exclude '.pytest_cache/' \
  --exclude '*.pyc' \
  --exclude '*.log' \
  --exclude '*.out.log' \
  --exclude '*.crash.log' \
  --exclude 'cloud-backups/' \
  --exclude 'backup-stations/' \
  --exclude 'drive-outbox/' \
  --exclude 'macapp-backup-*' \
  --exclude 'menubar*' \
  --exclude '_ttest_*' \
  --exclude '.state/' \
  --exclude '.release/' \
  --exclude 'screens/' \
  --exclude '.cloud-mirror/' \
  --exclude 'hk_sensors.state' \
  --exclude 'speak_alerts.state' \
  "$SRC" "$TARGET:$DEST/"

echo
if [ "$APPLY" = 1 ]; then
  echo "Done (full copy incl. .env + history.db). Next, on the box (phase 2+, after gates):"
  echo "  ssh $TARGET"
  echo "  sudo bash $DEST/orangepi/install.sh     # see the phase-2 warnings in its header"
  echo
  echo "Cutover (one bot per Telegram token) stays a separate, approved step."
else
  echo "Dry run only (nothing copied). Re-run with --apply when phase 2 is agreed."
fi
