#!/bin/bash
# Local Chromecast build: no stock-package disabling and no on-device ADB client.
set -euo pipefail
cd "$(dirname "$0")"
DEVICE="${LUMA_DEVICE:-}"
if [ "${1:-}" = "-s" ]; then DEVICE="$2"; shift 2; fi
ACTION="${1:-status}"
if [ "$ACTION" = build ]; then exec bash build.sh; fi
if [ "$ACTION" = install ] && [ ! -f dist/luma-tv.apk ]; then bash build.sh; fi
ARGS=()
if [ -n "$DEVICE" ]; then ARGS+=(--serial "$DEVICE"); fi
exec python3 tools/local-device.py "${ARGS[@]}" "$ACTION"
