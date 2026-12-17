#!/usr/bin/env bash
# PHASE 1 installer - run ON THE BOX as root, only after the Phase-0 boot gate passes
# (see orangepi/STAGING.md). Installs ONLY the read-only collector: stdlib Python, a
# non-root service, no pip, no secrets, no bot, no caster.
#
#   sudo bash install-collector.sh            # show what it would do (dry run)
#   sudo bash install-collector.sh --apply    # actually install
set -euo pipefail

APPLY=0
[ "${1:-}" = "--apply" ] && APPLY=1
DST=/opt/deye-collector
HERE="$(cd "$(dirname "$0")" && pwd)"
run() { echo "+ $*"; [ "$APPLY" = 1 ] && "$@"; }

echo "== Phase-1 collector install (apply=$APPLY) =="
echo "   Source files: $HERE"
echo "   Target:       $DST (served on :8899, read-only)"
echo

# 1) non-root service user
if ! id -u deye >/dev/null 2>&1; then
  run useradd --system --home "$DST" --shell /usr/sbin/nologin deye
else
  echo "+ user 'deye' already exists"
fi

# 2) files (collector + fixture only; NO secrets, NO bot code)
run install -d -o deye -g deye "$DST"
run install -o deye -g deye -m 0644 "$HERE/collect.py" "$DST/collect.py"
run install -o deye -g deye -m 0644 "$HERE/fixtures/live.sample.json" "$DST/live.sample.json"

# 3) systemd unit (non-root, hardened)
run install -m 0644 "$HERE/systemd/deye-collector.service" /etc/systemd/system/deye-collector.service
run systemctl daemon-reload

echo
if [ "$APPLY" = 1 ]; then
  echo "Installed. Start it with:"
  echo "  sudo systemctl enable --now deye-collector.service"
  echo "  curl -s http://localhost:8899/api/collect | python3 -m json.tool"
  echo "Point it at a real read-only source later via COLLECT_SOURCE in the unit, e.g."
  echo "  Environment=COLLECT_SOURCE=http://<cloud-bot-host>/api/live   (read-only GET)"
else
  echo "Dry run only. Re-run with --apply to install (after the Phase-0 gate passes)."
fi
