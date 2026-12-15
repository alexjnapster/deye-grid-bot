#!/bin/bash
# Encrypted full backup to Google Drive: everything needed to rebuild the Mac and the server.
#
#   bash cloud/drive-backup.sh init      one time: make the backup key, YOU set its passphrase, schedule nightly
#   bash cloud/drive-backup.sh           make a backup now (launchd runs this every night at 04:15)
#   bash cloud/drive-backup.sh status    last backup, how many are kept, where
#   bash cloud/drive-backup.sh verify    decrypt the newest backup in memory and check every file
#   bash cloud/drive-backup.sh passphrase  set or change the restore passphrase (in Terminal)
#   bash cloud/drive-backup.sh stop      remove the nightly schedule
#
# What goes in (one file, encrypted with age before it leaves this Mac):
#   Mac:    ~/Developer/deye-grid-bot (code, .env, all state, consistent history.db, hub, macapp
#           sources, tvapp + apk), the launchd plists, SSH keys for the server, adb pairing key,
#           ~/.cloudflared, ~/.config/deye-backup (the key itself is NOT in the bundle), Church UA public key file.
#   Server: a fresh server backup (.env, state, history.db), its systemd units, ~/.cloudflared.
# Encryption: age with a public key. Nightly runs need no secret. The private key is stored in
# Drive only wrapped with YOUR passphrase (key/identity.age); restore asks for that passphrase.
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
cd "$(dirname "$0")/.."
BOT="$(pwd)"
CFG="$HOME/.config/deye-backup"
CONF="$CFG/backup.conf"
LABEL="com.deye-drive-backup"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$BOT/drive-backup.log"
KEEP_DEFAULT=30
UIDN="$(id -u)"
PY="$BOT/.venv/bin/python"; [[ -x "$PY" ]] || PY="$(command -v python3)"

ok()  { echo "✓ $*"; }
die() { echo "✗ $*" >&2; [[ -n "${T:-}" ]] && rm -rf "$T"; notify_fail "$*"; exit 1; }
log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG"; }

notify_fail() {
  [[ "${QUIET_FAIL:-}" == 1 ]] && return 0
  osascript -e "display notification \"$(echo "$1" | tr -d '"' | cut -c1-150)\" with title \"Deye backup failed\"" >/dev/null 2>&1 || true
  # Telegram to the first owner, using the bot's own token (never printed)
  if [[ -f "$BOT/.env" ]]; then
    local t c
    t="$(grep -E '^TELEGRAM_BOT_TOKEN=' "$BOT/.env" | head -1 | cut -d= -f2- | tr -d '"'"'"' ')"
    c="$(grep -E '^ALLOWED_CHAT_IDS=' "$BOT/.env" | head -1 | cut -d= -f2- | tr -d '"'"'"' ' | cut -d, -f1)"
    [[ -n "$t" && -n "$c" ]] && curl -s -m 15 "https://api.telegram.org/bot$t/sendMessage" \
      --data-urlencode "chat_id=$c" --data-urlencode "text=⚠️ Резервна копія в Google Drive не вдалася: $1" >/dev/null 2>&1 || true
  fi
}

find_drive() {
  # Google Drive for desktop folder, or DRIVE_DIR from backup.conf / environment
  if [[ -n "${DRIVE_DIR:-}" ]]; then echo "$DRIVE_DIR"; return; fi
  local d
  for d in "$HOME"/Library/CloudStorage/GoogleDrive-*/"My Drive" "$HOME"/Library/CloudStorage/GoogleDrive-*/"Мій диск" "$HOME/Google Drive/My Drive"; do
    [[ -d "$d" ]] && { echo "$d/DeyeBackup"; return; }
  done
  return 1
}

load_conf() {
  [[ -f "$CONF" ]] || die "not set up yet: run  bash cloud/drive-backup.sh init"
  # shellcheck disable=SC1090
  source "$CONF"
  KEEP="${KEEP:-$KEEP_DEFAULT}"
  if [[ -z "${RCLONE_REMOTE:-}" ]]; then DEST="$(find_drive)" || die "Google Drive folder not found (is Google Drive for desktop running and signed in?)"; fi
}

need_age() {
  command -v age >/dev/null && return 0
  command -v brew >/dev/null || die "age is missing and Homebrew is not installed (https://brew.sh)"
  echo "Installing age (encryption tool)…"; brew install age >/dev/null
}

upload() { # $1 local file, $2 name in the backup folder
  if [[ -n "${RCLONE_REMOTE:-}" ]]; then rclone copyto "$1" "$RCLONE_REMOTE/$2"
  else mkdir -p "$DEST/$(dirname "$2")"; cp "$1" "$DEST/$2.part" && mv -f "$DEST/$2.part" "$DEST/$2"; fi
}
remote_list() { # backups, oldest first
  if [[ -n "${RCLONE_REMOTE:-}" ]]; then rclone lsf "$RCLONE_REMOTE" --include 'deye-full-*.tar.gz.age' | sort
  else ls -1 "$DEST" 2>/dev/null | grep -E '^deye-full-.*\.tar\.gz\.age$' | sort; fi
}
remote_rm() { if [[ -n "${RCLONE_REMOTE:-}" ]]; then rclone deletefile "$RCLONE_REMOTE/$1"; else rm -f "$DEST/$1"; fi; }
remote_cat() { if [[ -n "${RCLONE_REMOTE:-}" ]]; then rclone cat "$RCLONE_REMOTE/$1"; else cat "$DEST/$1"; fi; }

install_schedule() {
  mkdir -p "$HOME/Library/LaunchAgents"
  cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>$BOT/cloud/drive-backup.sh</string><string>run</string></array>
  <key>WorkingDirectory</key><string>$BOT</string>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>4</integer><key>Minute</key><integer>15</integer></dict>
  <key>StandardOutPath</key><string>/dev/null</string>
  <key>StandardErrorPath</key><string>$BOT/drive-backup.err.log</string>
  <key>LowPriorityIO</key><true/>
  <key>Nice</key><integer>10</integer>
</dict></plist>
PL
  launchctl bootout "gui/$UIDN/$LABEL" 2>/dev/null || true; sleep 1
  launchctl bootstrap "gui/$UIDN" "$PLIST"
}

stage_mac() { # $1 = staging dir
  local S="$1/mac"; mkdir -p "$S/home" "$S/LaunchAgents"
  rsync -a \
    --exclude '.venv/' --exclude '__pycache__/' --exclude '.pytest_cache/' --exclude '.build/' \
    --exclude '/backups/' --exclude '/backup-*/' --exclude '/macapp-backup-*/' --exclude '/cloud-backups/' \
    --exclude '/screenshots/' --exclude '/.cloud-mirror/' --exclude '/drive-outbox/' --exclude '*.log' --exclude '*.log.*' \
    --exclude 'history.db' --exclude 'history.db-*' --exclude '*.tmp' --exclude '*.part' \
    "$BOT/" "$S/deye-grid-bot/"
  # consistent copy of history.db even while the mirror writes it
  if [[ -f "$BOT/history.db" ]]; then
    "$PY" - "$BOT/history.db" "$S/deye-grid-bot/history.db" <<'PY'
import sqlite3, sys
s = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=30); d = sqlite3.connect(sys.argv[2])
s.backup(d); d.execute("PRAGMA journal_mode=DELETE"); d.commit()
r = d.execute("PRAGMA integrity_check").fetchone()[0]; d.close(); s.close()
sys.exit(0 if r == "ok" else "history.db integrity_check: " + r)
PY
  fi
  cp -p "$HOME"/Library/LaunchAgents/com.deye*.plist "$S/LaunchAgents/" 2>/dev/null || true
  # connections outside the bot folder
  mkdir -p "$S/home/.ssh"
  local f
  for f in "$HOME"/.ssh/oracle_bot* "$HOME/.ssh/config" "$HOME/.ssh/known_hosts"; do
    [[ -f "$f" ]] && cp -p "$f" "$S/home/.ssh/"
  done
  [[ -d "$HOME/.android" ]] && { mkdir -p "$S/home/.android"; cp -p "$HOME"/.android/adbkey* "$S/home/.android/" 2>/dev/null || true; }
  [[ -d "$HOME/.cloudflared" ]] && cp -Rp "$HOME/.cloudflared" "$S/home/.cloudflared"
  f="$HOME/Developer/ChurchUA/app/src/lib/env/supabase-public-fallback.ts"
  [[ -f "$f" ]] && { mkdir -p "$S/home/churchua"; cp -p "$f" "$S/home/churchua/"; }
  [[ -f "$CONF" ]] && { mkdir -p "$S/home/.config/deye-backup"; cp -p "$CONF" "$S/home/.config/deye-backup/"; }
  # what's installed, for the restore checklist
  { echo "made=$(date -u +%FT%TZ)"; echo "mac_user=$(id -un)"; echo "mac_home=$HOME"; echo "bot_dir=$BOT"
    echo "macos=$(sw_vers -productVersion 2>/dev/null)"; echo "bot_in_cloud=$([[ -f "$BOT/.bot-in-cloud" ]] && echo 1 || echo 0)"
    echo "brew=$(brew list --formula 2>/dev/null | grep -xE 'age|ffmpeg|cloudflared|python@3[0-9.]*|android-platform-tools|rclone' | tr '\n' ' ')"
    echo "casks=$(brew list --cask 2>/dev/null | grep -xE 'android-platform-tools|google-drive' | tr '\n' ' ')"
  } > "$1/INFO.txt"
}

stage_server() { # $1 = staging dir; uses cloud.conf
  [[ -f "$BOT/cloud/cloud.conf" ]] || { echo "no server configured" > "$1/SERVER-SKIPPED.txt"; return 0; }
  # shellcheck disable=SC1091
  source "$BOT/cloud/cloud.conf"
  local K="${KEY/#\~/$HOME}" S="$1/server"; mkdir -p "$S"
  local SSHC=(ssh -i "$K" -o BatchMode=yes -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new "$SSH_USER@$HOST")
  if "${SSHC[@]}" "bash $REMOTE_DIR/cloud/backup.sh >/dev/null && ls -1t deye-backups/deye-backup-*.tgz | head -1" > "$S/.name" 2>/dev/null \
     && "${SSHC[@]}" "cat \"\$(ls -1t deye-backups/deye-backup-*.tgz | head -1)\"" > "$S/server-state.tgz"; then
    # systemd units, logrotate, ~/.cloudflared, server.env: all paths relative to / (home ones as home/<user>/...)
    "${SSHC[@]}" "bash -s -- '$REMOTE_DIR'" > "$S/server-system.tgz" 2>/dev/null <<'RS' || { rm -f "$S/server-system.tgz"; log "warning: server system files not saved"; }
set -e; cd /
L="$(ls -d etc/systemd/system/deye-* etc/logrotate.d/deye* 2>/dev/null || true)"
for p in .cloudflared "$1/cloud/server.env"; do [ -e "$HOME/$p" ] && L="$L ${HOME#/}/$p"; done
[ -n "$L" ] && sudo -n tar -C / -czf - $L
RS
    tar -tzf "$S/server-state.tgz" | grep -q '/.env$' || die "server backup has no .env"
    echo "fresh from $HOST ($(cat "$S/.name"))" > "$S/SOURCE.txt"
  else
    local last; last="$(ls -1t "$BOT"/cloud-backups/deye-backup-*.tgz 2>/dev/null | head -1 || true)"
    [[ -n "$last" ]] || die "server $HOST unreachable and no server copy in cloud-backups/"
    cp -p "$last" "$S/server-state.tgz"; rm -f "$S/server-system.tgz"
    echo "SERVER UNREACHABLE at backup time: used $(basename "$last") from the Mac" > "$S/SOURCE.txt"
    log "warning: server unreachable, used $(basename "$last")"
  fi
  rm -f "$S/.name"
  printf 'HOST=%s\nSSH_USER=%s\nKEY=%s\nREMOTE_DIR=%s\n' "$HOST" "$SSH_USER" "$KEY" "$REMOTE_DIR" > "$S/cloud.conf"
}

run_backup() {
  load_conf; need_age
  local STAMP NAME
  # global (not local) so the EXIT trap can still see it and wipe the plaintext staging copy
  T="$(mktemp -d "${TMPDIR:-/tmp}/deye-backup.XXXXXX")"; chmod 700 "$T"
  trap 'rm -rf "${T:-}"' EXIT
  STAMP="$(date +%Y%m%d-%H%M)"; NAME="deye-full-$STAMP.tar.gz.age"
  mkdir "$T/bundle"
  stage_mac "$T/bundle"
  stage_server "$T/bundle"
  ( cd "$T/bundle" && find . -type f ! -name MANIFEST.sha256 -print0 | sort -z | xargs -0 shasum -a 256 > MANIFEST.sha256 )
  tar -C "$T" -czf "$T/plain.tgz" bundle
  local SUM; SUM="$(shasum -a 256 < "$T/plain.tgz" | cut -c1-64)"
  age -r "$RECIPIENT" -o "$T/$NAME" "$T/plain.tgz"
  # verify: decrypt the encrypted file and compare with what we packed, then list it
  age -d -i "$CFG/identity.txt" "$T/$NAME" | shasum -a 256 | cut -c1-64 | grep -qx "$SUM" || die "verification failed: decrypted backup differs"
  age -d -i "$CFG/identity.txt" "$T/$NAME" | tar -tzf - | grep -q 'bundle/mac/deye-grid-bot/.env$' || die "verification failed: .env missing in bundle"
  rm -f "$T/plain.tgz"
  upload "$T/$NAME" "$NAME"
  # verify the copy that landed in Drive
  remote_cat "$NAME" | shasum -a 256 | cut -c1-64 | grep -qx "$(shasum -a 256 < "$T/$NAME" | cut -c1-64)" || die "the copy in Drive differs from the one made here"
  # restore kit next to the backups (no secrets in these)
  upload "$BOT/cloud/restore-all.sh" "restore-all.sh"
  upload "$BOT/cloud/RESTORE.md" "RESTORE.md"
  # prune: keep the newest $KEEP
  local n; n="$(remote_list | wc -l | tr -d ' ')"
  if (( n > KEEP )); then remote_list | head -n $(( n - KEEP )) | while read -r old; do remote_rm "$old"; done; fi
  local SIZE; SIZE="$(du -h "$T/$NAME" | cut -f1 | tr -d ' ')"
  printf '{"last_ok":"%s","file":"%s","size":"%s","kept":%s,"server":"%s"}\n' "$(date -u +%FT%TZ)" "$NAME" "$SIZE" \
    "$(remote_list | wc -l | tr -d ' ')" "$(head -1 "$T/bundle/server/SOURCE.txt" 2>/dev/null | tr -d '"' || echo none)" > "$CFG/last.json"
  rm -rf "$T"; T=""; trap - EXIT   # explicit: bash 3.2 skips EXIT traps in the `run | tee` subshell
  log "ok $NAME $SIZE (verified)"
  ok "backup $NAME ($SIZE) encrypted, verified, in ${RCLONE_REMOTE:-$DEST}"
}

set_passphrase() {
  load_conf; need_age
  [[ -t 0 ]] || die "run this in Terminal yourself: it asks you to type a passphrase"
  echo
  echo "Choose a passphrase for the backup key. You need it ONLY to restore."
  echo "Write it down somewhere safe (not on this Mac). Nobody, including Claude, can recover it."
  local T; T="$(mktemp -d)"
  age -p -o "$T/identity.age" "$CFG/identity.txt"
  echo "Type the passphrase once more to check it:"
  age -d -o /dev/null "$T/identity.age" || { rm -rf "$T"; die "passphrase check failed; nothing saved, run it again"; }
  upload "$T/identity.age" "key/identity.age"; rm -rf "$T"
  ok "passphrase-protected key saved to Drive (key/identity.age)"
}

case "${1:-run}" in
init)
  need_age
  mkdir -p "$CFG"; chmod 700 "$CFG"
  if [[ ! -f "$CFG/identity.txt" ]]; then
    ( umask 077; age-keygen -o "$CFG/identity.txt" 2>/dev/null )
    ok "made a new backup key ($CFG/identity.txt)"
  fi
  RECIPIENT="$(age-keygen -y "$CFG/identity.txt")"
  if [[ -n "${RCLONE_REMOTE:-}" ]]; then DEST=""; else DEST="$(find_drive)" || die "Google Drive for desktop not found. Install it (https://www.google.com/drive/download/), sign in, then run init again. Or set RCLONE_REMOTE=gdrive:DeyeBackup"; fi
  { echo "RECIPIENT=$RECIPIENT"; echo "KEEP=${KEEP:-$KEEP_DEFAULT}"
    [[ -n "${RCLONE_REMOTE:-}" ]] && echo "RCLONE_REMOTE=$RCLONE_REMOTE"; [[ -n "${DRIVE_DIR:-}" ]] && echo "DRIVE_DIR=$DRIVE_DIR"; true; } > "$CONF"
  load_conf
  [[ "${SKIP_PASSPHRASE:-}" == 1 ]] || set_passphrase
  install_schedule && ok "nightly backup scheduled (04:15, keeps $KEEP)"
  run_backup
  ;;
run) run_backup 2>&1 | tee -a "$LOG" ; exit "${PIPESTATUS[0]}" ;;
status)
  load_conf
  echo "Where: ${RCLONE_REMOTE:-$DEST}"; echo "Kept: $(remote_list | wc -l | tr -d ' ') (max $KEEP)"
  echo "Newest: $(remote_list | tail -1)"
  [[ -f "$CFG/last.json" ]] && echo "Last run: $(cat "$CFG/last.json")"
  launchctl print "gui/$UIDN/$LABEL" >/dev/null 2>&1 && echo "Schedule: on (04:15 daily)" || echo "Schedule: OFF"
  remote_list | grep -q . && true
  if [[ -n "${RCLONE_REMOTE:-}" ]]; then rclone lsf "$RCLONE_REMOTE/key" | grep -q identity.age; else [[ -f "$DEST/key/identity.age" ]]; fi \
    && echo "Passphrase key in Drive: yes" || echo "Passphrase key in Drive: MISSING (run init)"
  ;;
verify)
  load_conf; need_age
  f="${2:-$(remote_list | tail -1)}"; [[ -n "$f" ]] || die "no backups yet"
  T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
  remote_cat "$f" | age -d -i "$CFG/identity.txt" | tar -xzf - -C "$T"
  ( cd "$T/bundle" && shasum -a 256 -c -s MANIFEST.sha256 ) || die "$f: checksum mismatch"
  ok "$f: $(wc -l < "$T/bundle/MANIFEST.sha256" | tr -d ' ') files intact"
  ;;
passphrase) set_passphrase ;;
stop) launchctl bootout "gui/$UIDN/$LABEL" 2>/dev/null || true; rm -f "$PLIST"; ok "nightly backup off" ;;
*) sed -n '2,9p' "$0"; exit 1 ;;
esac
