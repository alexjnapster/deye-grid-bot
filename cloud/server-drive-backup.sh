#!/bin/bash
# Nightly encrypted server backup straight to Google Drive, so it works with the Mac off.
# Runs ON THE SERVER from deye-drive-backup.timer (03:45 Kyiv); installed by cloud/server-drive-install.sh.
#
#   bash cloud/server-drive-backup.sh          make, encrypt, upload and check one backup
#
# What goes in: a consistent copy of history.db (sqlite backup + integrity_check), .env, every *.json
# state file, the Hub token / church keys (cloud/hub), cloud/server.env if present, the deye-* systemd
# units and drop-ins, the logrotate config, the Caddyfile and ~/.cloudflared if present.
# Encryption: age to the PUBLIC key in ~/.config/deye-backup/recipient.txt. The private key never
# lives on the server; only the Mac (and your passphrase-locked key in Drive) can open these files.
# Upload: rclone to gdrive:DeyeBackup/server/deye-server-YYYYMMDD-HHMM.tar.gz.age (.part, then moveto),
# then the MD5 Drive reports is compared with the local file. Newest 30 are kept.
# On failure: Telegram to the first ALLOWED_CHAT_IDS with the bot's token (never printed).
#
# Also uploads the Orange Pi's bundles waiting in ~/deye-pi-backup (orangepi/home/pi-backup.sh) to DeyeBackup/pi.
# Overrides (for tests on a copy): BOT_DIR, BACKUP_HOME, RECIPIENT_FILE, RCLONE_DEST, STATUS_FILE,
# SYSROOT (where etc/ is read from; a missing dir skips the system part), KEEP, NO_TELEGRAM=1,
# PI_BACKUP_DIR, PI_RCLONE_DEST, PATH_FIRST (a folder searched first: a fake rclone in tests).
# Plain bash; also runs under macOS bash 3.2 for local tests.
set -euo pipefail
export PATH="${PATH_FIRST:+$PATH_FIRST:}/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:$PATH"   # PATH_FIRST: tests (fake rclone)
export RCLONE_LOG_LEVEL="${RCLONE_LOG_LEVEL:-ERROR}"
umask 077

BOT="${BOT_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
HOMEDIR="${BACKUP_HOME:-$HOME}"
RECIP_FILE="${RECIPIENT_FILE:-$HOMEDIR/.config/deye-backup/recipient.txt}"
DEST="${RCLONE_DEST:-gdrive:DeyeBackup/server}"
STATUS="${STATUS_FILE:-$HOMEDIR/deye-drive-backup.json}"
SYSROOT="${SYSROOT:-/}"
KEEP="${KEEP:-30}"
PY="$BOT/.venv/bin/python"; [[ -x "$PY" ]] || PY="$(command -v python3)"
T=""

sha() { if command -v sha256sum >/dev/null; then sha256sum "$@"; else shasum -a 256 "$@"; fi; }
md5f() { if command -v md5sum >/dev/null; then md5sum < "$1" | cut -c1-32; else md5 -q "$1"; fi; }
cleanup() { if [[ -n "$T" && -d "$T" ]]; then rm -rf "$T"; fi; T=""; }

telegram() {
  [[ "${NO_TELEGRAM:-}" == 1 || ! -f "$BOT/.env" ]] && return 0
  local t c
  t="$(grep -E '^TELEGRAM_BOT_TOKEN=' "$BOT/.env" | head -1 | cut -d= -f2- | tr -d '"'"'"' ')"
  c="$(grep -E '^ALLOWED_CHAT_IDS=' "$BOT/.env" | head -1 | cut -d= -f2- | tr -d '"'"'"' ' | cut -d, -f1)"
  [[ -n "$t" && -n "$c" ]] || return 0
  curl -s -m 15 "https://api.telegram.org/bot$t/sendMessage" \
    --data-urlencode "chat_id=$c" --data-urlencode "text=$1" >/dev/null 2>&1 || true
}

fail() {
  local msg="$1"
  trap - ERR
  echo "✗ $msg" >&2
  cleanup
  # keep the last good result, add the error
  "$PY" - "$STATUS" "$msg" <<'PY' || true
import json, sys, time
p, msg = sys.argv[1], sys.argv[2]
try: d = json.load(open(p))
except Exception: d = {}
d.update(last_error=msg, last_error_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
open(p, "w").write(json.dumps(d) + "\n")
PY
  telegram "⚠️ Нічна копія сервера в Google Drive не вдалася: $msg"
  exit 1
}
trap 'fail "step failed at line $LINENO"' ERR
trap cleanup EXIT

command -v age >/dev/null || fail "age is not installed"
command -v rclone >/dev/null || fail "rclone is not installed"
[[ -s "$RECIP_FILE" ]] || fail "no age recipient in $RECIP_FILE"
RECIPIENT="$(grep -E '^age1' "$RECIP_FILE" | head -1)"
[[ -n "$RECIPIENT" ]] || fail "no age1… public key in $RECIP_FILE"
[[ -f "$BOT/.env" ]] || fail "no .env in $BOT"

STAMP="$(date +%Y%m%d-%H%M)"
NAME="deye-server-$STAMP.tar.gz.age"
T="$(mktemp -d "${TMPDIR:-/tmp}/deye-srv-backup.XXXXXX")"
S="$T/deye-server"; mkdir -p "$S/state" "$S/system"

# --- state: same layout as cloud/backup.sh, so restore-all.sh treats both alike
if [[ -f "$BOT/history.db" ]]; then
  "$PY" - "$BOT/history.db" "$S/state/history.db" <<'PY' || fail "history.db copy failed integrity_check"
import sqlite3, sys
s = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=30); d = sqlite3.connect(sys.argv[2])
s.backup(d); d.execute("PRAGMA journal_mode=DELETE"); d.commit()
r = d.execute("PRAGMA integrity_check").fetchone()[0]; d.close(); s.close()
sys.exit(0 if r == "ok" else 1)
PY
fi
cp -p "$BOT/.env" "$S/state/.env"
for f in "$BOT"/*.json; do if [[ -f "$f" ]]; then cp -p "$f" "$S/state/"; fi; done
if [[ -d "$BOT/cloud/hub" ]]; then
  mkdir -p "$S/state/cloud-hub"
  for f in hub_token.txt church.env; do if [[ -f "$BOT/cloud/hub/$f" ]]; then cp -p "$BOT/cloud/hub/$f" "$S/state/cloud-hub/"; fi; done
fi
if [[ -f "$BOT/cloud/server.env" ]]; then cp -p "$BOT/cloud/server.env" "$S/state/server.env"; fi

# --- system files (paths kept relative to /; home ones as home/<user>/...)
if [[ -d "$SYSROOT/etc" ]]; then
  ( cd "$SYSROOT" && for p in etc/systemd/system/deye-* etc/logrotate.d/deye* etc/caddy/Caddyfile; do
      [[ -e "$p" ]] || continue
      mkdir -p "$S/system/$(dirname "$p")"
      cp -Rp "$p" "$S/system/$(dirname "$p")/" 2>/dev/null || echo "warning: could not read /$p" >&2
    done )
fi
if [[ -d "$HOMEDIR/.cloudflared" ]]; then
  H="${HOMEDIR#/}"; mkdir -p "$S/system/$H"; cp -Rp "$HOMEDIR/.cloudflared" "$S/system/$H/"
fi

{ echo "made=$(date -u +%FT%TZ)"; echo "stamp=$STAMP"; echo "host=$(hostname)"; echo "user=$(id -un)"
  echo "bot_dir=$BOT"; echo "os=$(lsb_release -ds 2>/dev/null || uname -sr)"
  echo "env_settings=$(grep -cvE '^[[:space:]]*(#|$)' "$S/state/.env")"
  echo "state_files=$(ls "$S/state"/*.json 2>/dev/null | wc -l | tr -d ' ')"
  echo "units=$(cd "$S/system" 2>/dev/null && ls etc/systemd/system 2>/dev/null | tr '\n' ' ')"
} > "$S/INFO.txt"
( cd "$S" && find . -type f ! -name MANIFEST.sha256 | LC_ALL=C sort | while IFS= read -r f; do sha "$f"; done > MANIFEST.sha256 )

# --- pack, encrypt (public key only), wipe the plaintext
tar -C "$T" -czf "$T/plain.tgz" deye-server
rm -rf "$S"
age -r "$RECIPIENT" -o "$T/$NAME" "$T/plain.tgz"
rm -f "$T/plain.tgz"
[[ "$(head -c 21 "$T/$NAME")" == "age-encryption.org/v1" ]] || fail "encrypted file has no age header"

# --- upload as .part, then rename, then compare Drive's MD5 with ours
rclone copyto "$T/$NAME" "$DEST/$NAME.part" || fail "upload to $DEST failed"
rclone moveto "$DEST/$NAME.part" "$DEST/$NAME" || fail "rename on Drive failed"
LOCAL_MD5="$(md5f "$T/$NAME")"
REMOTE_MD5="$(rclone md5sum "$DEST" --include "$NAME" 2>/dev/null | awk '{print $1}' | head -1)"
[[ -n "$REMOTE_MD5" && "$REMOTE_MD5" == "$LOCAL_MD5" ]] || fail "the copy in Drive differs from the one made here"
SIZE="$(wc -c < "$T/$NAME" | tr -d ' ')"

# --- prune: newest $KEEP, and any leftover .part
LIST="$(rclone lsf --files-only "$DEST" --include 'deye-server-*.tar.gz.age' | LC_ALL=C sort)"
N="$(printf '%s\n' "$LIST" | grep -c . || true)"
if (( N > KEEP )); then
  printf '%s\n' "$LIST" | head -n $(( N - KEEP )) | while IFS= read -r old; do rclone deletefile "$DEST/$old" || true; done
  N="$KEEP"
fi
rclone lsf --files-only "$DEST" --include '*.part' | while IFS= read -r p; do if [[ "$p" != "$NAME.part" ]]; then rclone deletefile "$DEST/$p" || true; fi; done

# --- the Orange Pi's bundles (already age-encrypted on the Pi, sent by its gated key into ~/deye-pi-backup):
# upload each, check Drive's MD5, then delete it here. A problem here never fails the server's own backup.
PI_IN="${PI_BACKUP_DIR:-$HOMEDIR/deye-pi-backup}"; PI_DEST="${PI_RCLONE_DEST:-${DEST%/server}/pi}"; PI_NOTE=""
pi_upload() {
  local f n m r
  for f in "$PI_IN"/deye-pi-*.tar.gz.age; do
    [[ -f "$f" ]] || continue
    n="$(basename "$f")"
    [[ "$(head -c 21 "$f")" == "age-encryption.org/v1" ]] || { PI_NOTE="$n is not an age file"; continue; }
    rclone copyto "$f" "$PI_DEST/$n.part" && rclone moveto "$PI_DEST/$n.part" "$PI_DEST/$n" || { PI_NOTE="upload of $n failed"; continue; }
    m="$(md5f "$f")"; r="$(rclone md5sum "$PI_DEST" --include "$n" 2>/dev/null | awk '{print $1}' | head -1)"
    if [[ -n "$r" && "$r" == "$m" ]]; then rm -f "$f"; else PI_NOTE="Drive copy of $n differs"; fi
  done
  local list cnt
  list="$(rclone lsf --files-only "$PI_DEST" --include 'deye-pi-*.tar.gz.age' 2>/dev/null | LC_ALL=C sort)"
  cnt="$(printf '%s\n' "$list" | grep -c . || true)"
  if (( cnt > KEEP )); then printf '%s\n' "$list" | head -n $(( cnt - KEEP )) | while IFS= read -r old; do rclone deletefile "$PI_DEST/$old" || true; done; fi
}
if [[ -d "$PI_IN" ]]; then
  trap - ERR; set +e; pi_upload; set -e; trap 'fail "step failed at line $LINENO"' ERR
  if [[ -n "$PI_NOTE" ]]; then echo "warning: Pi backup: $PI_NOTE" >&2; telegram "⚠️ Копія Orange Pi в Google Drive: $PI_NOTE"; fi
fi

printf '{"last_ok":"%s","file":"%s","size":%s,"md5":"%s","kept":%s,"dest":"%s"}\n' \
  "$(date -u +%FT%TZ)" "$NAME" "$SIZE" "$LOCAL_MD5" "$N" "$DEST" > "$STATUS"
cleanup; trap - EXIT ERR
echo "✓ $NAME ($SIZE bytes) encrypted, uploaded to $DEST, Drive copy matches"
