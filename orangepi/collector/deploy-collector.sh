#!/usr/bin/env bash
# Copy ONLY the phase-1 collector from the Mac to the box. Safe by design:
#   * sends only collect.py + the fixture + the installer (NO .env, NO secrets, NO bot code)
#   * NO --delete (never removes anything on the box)
#   * dry-run by default; pass --apply to actually copy
#   * copies to a staging dir in the login user's home (not a root path)
#
#   bash deploy-collector.sh <box-ip> [ssh-user]            # dry run
#   bash deploy-collector.sh <box-ip> [ssh-user] --apply    # copy
set -euo pipefail

HOST="${1:?usage: deploy-collector.sh <box-ip> [ssh-user] [--apply]}"
SSH_USER="${2:-root}"
APPLY=0
for a in "$@"; do [ "$a" = "--apply" ] && APPLY=1; done
HERE="$(cd "$(dirname "$0")" && pwd)"
STAGE="deye-collector-src"            # under the ssh user's home on the box
DRY="--dry-run"; [ "$APPLY" = 1 ] && DRY=""

echo "== deploy collector to $SSH_USER@$HOST:~/$STAGE (apply=$APPLY) =="
rsync -av $DRY \
  --exclude '__pycache__/' --exclude '*.pyc' --exclude '*.log' \
  "$HERE/collect.py" "$HERE/install-collector.sh" "$HERE/fixtures" "$HERE/systemd" \
  "$SSH_USER@$HOST:~/$STAGE/"

echo
if [ "$APPLY" = 1 ]; then
  echo "Copied. On the box, review then install (dry run first):"
  echo "  ssh $SSH_USER@$HOST"
  echo "  sudo bash ~/$STAGE/install-collector.sh          # dry run"
  echo "  sudo bash ~/$STAGE/install-collector.sh --apply  # install"
else
  echo "Dry run only (nothing copied). Re-run with --apply once the Phase-0 gate passes."
fi
