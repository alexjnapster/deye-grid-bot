#!/bin/bash
# One release for the whole home system. See release.py for the commands (status, rollback, list, --tv ...).
cd "$(dirname "$0")" || exit 1
PY=.venv/bin/python; [[ -x "$PY" ]] || PY=python3
exec "$PY" release.py "$@"
