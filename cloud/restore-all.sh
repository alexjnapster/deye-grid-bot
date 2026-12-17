#!/bin/bash
# Rebuild everything from the encrypted Google Drive backup.
#
# On a NEW Mac: install Google Drive for desktop, sign in, then in Terminal:
#     bash ~/Library/CloudStorage/GoogleDrive-*/"My Drive"/DeyeBackup/restore-all.sh
#
#   restore-all.sh                 the Mac (tools, code, secrets, services, menu bar app); then checks
#                                  the server and offers to rebuild it if it's gone
#   restore-all.sh server [IP]     rebuild the bot on a fresh Ubuntu server (new IP, key from the backup)
#   restore-all.sh all [IP]        both, no questions about which
#   --file NAME                    a specific backup (default: newest)
#   --dry-run [DIR]                unpack and check everything into DIR (default a temp folder):
#                                  nothing installed, no services touched, no SSH
#   --passphrase                   use the passphrase even if this Mac still has the backup key
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
HERE="$(cd "$(dirname "$0")" && pwd)"
MODE="mac"; IP=""; FILE=""; DRY=""; TARGET=""; FORCE_PASS=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    mac|server|all) MODE="$1" ;;
    --file) FILE="$2"; shift ;;
    --dry-run) DRY=1; if [[ -n "${2:-}" && "${2:0:1}" != "-" && ! "${2:-}" =~ ^(mac|server|all)$ ]]; then TARGET="$2"; shift; fi ;;
    --passphrase) FORCE_PASS=1 ;;
    [0-9]*.[0-9]*.[0-9]*.[0-9]*) IP="$1" ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1"; exit 1 ;;
  esac; shift
done

STAMP="$(date +%Y%m%d-%H%M%S)"
step() { echo; echo "== $*"; }
ok()   { echo "✓ $*"; }
warn() { echo "• $*"; }
die()  { echo "✗ $*" >&2; exit 1; }
run()  { if [[ -n "$DRY" ]]; then echo "  [dry-run] would run: $*"; else "$@"; fi; }
HANDS=()   # things only the person can do, printed at the end
hands() { HANDS+=("$*"); }

if [[ -n "$DRY" ]]; then
  TARGET="${TARGET:-$(mktemp -d "${TMPDIR:-/tmp}/deye-restore-dry.XXXXXX")}"
  mkdir -p "$TARGET/home"; H="$TARGET/home"
  echo "DRY RUN into $TARGET (your real files and services are not touched)"
else
  H="$HOME"
fi

W="$(mktemp -d "${TMPDIR:-/tmp}/deye-restore.XXXXXX")"; chmod 700 "$W"
trap 'rm -rf "$W"' EXIT

# ---------- 1. tools ----------
need_tools() {
  step "1. Tools"
  [[ "$(uname)" == Darwin ]] || die "this part runs on a Mac"
  if ! xcode-select -p >/dev/null 2>&1; then
    if [[ -n "$DRY" ]]; then warn "Xcode Command Line Tools missing (would install)"; else
      echo "Installing Apple's Command Line Tools: click Install in the window that opens, then come back."
      xcode-select --install || true
      until xcode-select -p >/dev/null 2>&1; do sleep 10; done
    fi
  fi
  if ! command -v brew >/dev/null; then
    if [[ -n "$DRY" ]]; then warn "Homebrew missing (would install)"; else
      echo "Installing Homebrew (asks for your Mac password)…"
      /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
      eval "$(/opt/homebrew/bin/brew shellenv 2>/dev/null || /usr/local/bin/brew shellenv)"
    fi
  fi
  command -v age >/dev/null || run brew install age
  command -v age >/dev/null || [[ -n "$DRY" ]] || die "age did not install"
  ok "tools ready"
}

# ---------- 2. decrypt ----------
find_backup() {
  if [[ -n "$FILE" ]]; then [[ -f "$FILE" ]] || FILE="$HERE/$FILE"; [[ -f "$FILE" ]] || die "no such backup: $FILE"; echo "$FILE"; return; fi
  local d f
  for d in "$HERE" "$PWD" "$HOME/Downloads" "$HOME"/Library/CloudStorage/GoogleDrive-*/"My Drive"/DeyeBackup; do
    f="$(ls -1 "$d"/deye-full-*.tar.gz.age 2>/dev/null | sort | tail -1 || true)"
    [[ -n "$f" ]] && { echo "$f"; return; }
  done
  # nothing local: fetch the newest backup + key with rclone, if a gdrive: remote is set up
  if command -v rclone >/dev/null && rclone listremotes 2>/dev/null | grep -x 'gdrive:' >/dev/null; then
    local t n; t="$W/dl"; mkdir -p "$t"   # inside the work dir, so it is wiped with it
    n="$(rclone lsf --files-only gdrive:DeyeBackup --include 'deye-full-*.tar.gz.age' 2>/dev/null | sort | tail -1)"
    if [[ -n "$n" ]]; then
      echo "  fetching $n from gdrive:DeyeBackup" >&2
      rclone copyto "gdrive:DeyeBackup/$n" "$t/$n" >&2 && \
      { rclone copyto gdrive:DeyeBackup/key/identity.age "$t/key/identity.age" >/dev/null 2>&1 || true; } && \
      { echo "$t/$n"; return; }
    fi
  fi
  die "no backup found next to this script, in Downloads, in Google Drive/DeyeBackup or on gdrive:DeyeBackup"
}

unpack() {
  step "2. Unlocking the backup"
  B="$(find_backup)"; KEYDIR="$(dirname "$B")/key"
  ok "backup: $(basename "$B") ($(du -h "$B" | cut -f1 | tr -d ' '))"
  ID="$W/identity.txt"
  if [[ -n "${DEYE_IDENTITY:-}" ]]; then cp "$DEYE_IDENTITY" "$ID"
  elif [[ -z "$FORCE_PASS" && -f "$HOME/.config/deye-backup/identity.txt" ]]; then
    cp "$HOME/.config/deye-backup/identity.txt" "$ID"; ok "using this Mac's backup key (add --passphrase to test the passphrase instead)"
  else
    # key/identity.age (Drive folder layout) or identity.age right beside the backup (browser download)
    local KF=""
    for KF in "$KEYDIR/identity.age" "$(dirname "$B")/identity.age" "$HERE/identity.age" "$HERE/key/identity.age"; do
      [[ -f "$KF" ]] && break; KF=""
    done
    [[ -n "$KF" ]] || die "no identity.age (or key/identity.age) next to the backup: download it from Drive into the same folder"
    echo "Enter your backup passphrase:"
    ( umask 077; age -d -o "$ID" "$KF" ) || die "wrong passphrase"
  fi
  chmod 600 "$ID"
  age -d -i "$ID" "$B" | tar -xzf - -C "$W" || die "could not decrypt $(basename "$B")"
  ( cd "$W/bundle" && shasum -a 256 -c -s MANIFEST.sha256 ) || die "backup is damaged (checksums differ)"
  ok "decrypted and checked: $(wc -l < "$W/bundle/MANIFEST.sha256" | tr -d ' ') files intact"
  eval "$(grep -E '^[a-z_]+=' "$W/bundle/INFO.txt" | tr -d '"$`\\' | sed 's/^\([a-z_]*\)=\(.*\)$/INFO_\1="\2"/')"
  ok "made $INFO_made on ${INFO_mac_user}'s Mac (macOS $INFO_macos); bot ran on $([[ $INFO_bot_in_cloud == 1 ]] && echo the server || echo the Mac)"
}

# ---------- 3. Mac ----------
restore_mac() {
  local S="$W/bundle/mac" OLDH="$INFO_mac_home"
  local BOT="${INFO_bot_dir/#$OLDH/$H}"
  step "3. Files"
  if [[ -z "$DRY" ]]; then
    for svc in com.deye-grid-bot com.deye-menubar $(cd "$S/LaunchAgents" 2>/dev/null && ls *.plist 2>/dev/null | sed 's/\.plist$//'); do
      launchctl bootout "gui/$(id -u)/$svc" 2>/dev/null && warn "stopped $svc" || true
    done
  fi
  if [[ -d "$BOT" ]]; then mv "$BOT" "$BOT.before-restore-$STAMP"; warn "your current folder was kept as $(basename "$BOT").before-restore-$STAMP"; fi
  mkdir -p "$(dirname "$BOT")"; cp -Rp "$S/deye-grid-bot" "$BOT"
  ok "bot folder → $BOT"
  mkdir -p "$H/.ssh"; chmod 700 "$H/.ssh"
  local f n
  for f in "$S"/home/.ssh/*; do
    [[ -e "$f" ]] || continue; n="$(basename "$f")"
    if [[ -f "$H/.ssh/$n" ]] && ! cmp -s "$f" "$H/.ssh/$n"; then
      if [[ "$n" == known_hosts || "$n" == config ]]; then cat "$f" >> "$H/.ssh/$n"; sort -u -o "$H/.ssh/$n" "$H/.ssh/$n" 2>/dev/null || true; continue; fi
      mv "$H/.ssh/$n" "$H/.ssh/$n.bak-$STAMP"
    fi
    cp -p "$f" "$H/.ssh/$n"; chmod 600 "$H/.ssh/$n"
  done
  chmod 644 "$H"/.ssh/*.pub 2>/dev/null || true
  ok "SSH keys for the server"
  if [[ -d "$S/home/.android" ]]; then mkdir -p "$H/.android"; cp -p "$S"/home/.android/* "$H/.android/"; chmod 600 "$H/.android/adbkey" 2>/dev/null || true; ok "adb key (the TV already trusts it)"; fi
  if [[ -d "$S/home/.cloudflared" ]]; then mkdir -p "$H/.cloudflared"; cp -Rp "$S/home/.cloudflared/." "$H/.cloudflared/"; ok "cloudflared"; fi
  if [[ -f "$S/home/churchua/supabase-public-fallback.ts" ]]; then
    f="$H/Developer/ChurchUA/app/src/lib/env/supabase-public-fallback.ts"
    [[ -f "$f" ]] || { mkdir -p "$(dirname "$f")"; cp -p "$S/home/churchua/supabase-public-fallback.ts" "$f"; ok "Church UA public key file"; }
  fi
  if [[ -d "$S/home/Developer/go2rtc" ]]; then
    f="$H/Developer/go2rtc"
    if [[ -d "$f" ]]; then mv "$f" "$f.before-restore-$STAMP"; warn "your current go2rtc folder was kept as go2rtc.before-restore-$STAMP"; fi
    mkdir -p "$H/Developer"; cp -Rp "$S/home/Developer/go2rtc" "$f"; chmod +x "$f/go2rtc" "$f"/homekit/*.sh 2>/dev/null || true
    ok "go2rtc: cameras, Apple Home bridge (pairing kept), live instance"
  fi
  mkdir -p "$H/.config/deye-backup"; chmod 700 "$H/.config/deye-backup"
  [[ -f "$S/home/.config/deye-backup/backup.conf" ]] && cp -p "$S/home/.config/deye-backup/backup.conf" "$H/.config/deye-backup/"
  [[ -f "$H/.config/deye-backup/identity.txt" ]] || { cp "$ID" "$H/.config/deye-backup/identity.txt"; chmod 600 "$H/.config/deye-backup/identity.txt"; }
  ok "backup key, so nightly backups carry on"
  mkdir -p "$H/Library/LaunchAgents"
  for f in "$S"/LaunchAgents/*.plist; do
    [[ -e "$f" ]] || continue
    sed "s#$OLDH/#$H/#g" "$f" > "$H/Library/LaunchAgents/$(basename "$f")"
  done
  ok "launchd services ($(ls "$S"/LaunchAgents/*.plist 2>/dev/null | wc -l | tr -d ' '))"

  step "4. Apps and Python"
  local pkgs="" p
  for p in ffmpeg cloudflared; do command -v $p >/dev/null || pkgs="$pkgs $p"; done
  ls /opt/homebrew/opt/python@3.13/bin/python3.13 >/dev/null 2>&1 || command -v python3.13 >/dev/null || pkgs="$pkgs python@3.13"
  [[ -n "$pkgs" ]] && run brew install $pkgs
  command -v adb >/dev/null || run brew install --cask android-platform-tools
  if [[ -z "$DRY" ]]; then
    PYB="$(command -v python3.13 || echo /opt/homebrew/bin/python3.13)"
    "$PYB" -m venv "$BOT/.venv"
    "$BOT/.venv/bin/pip" install -q --upgrade pip
    "$BOT/.venv/bin/pip" install -q -r "$BOT/requirements.txt" pychromecast httpx
    ok "Python environment"
  else run python3.13 -m venv "$BOT/.venv"; run pip install -r requirements.txt pychromecast httpx; fi

  step "5. Services"
  if [[ "$INFO_bot_in_cloud" == 1 ]]; then
    touch "$BOT/.bot-in-cloud"
    rm -f "$H/Library/LaunchAgents/com.deye-grid-bot.plist"   # the bot runs on the server; never two copies
  else
    run bash "$BOT/mac-setup.sh"
  fi
  # every other com.deye* service from the backup (mirror, Hub cast, go2rtc + Apple Home bridge + its watchdog, live
  # on Wi-Fi, nightly jobs, backup). The menu bar app (com.deye-energy) is started by its build below.
  local svc
  for f in "$H"/Library/LaunchAgents/com.deye*.plist; do
    [[ -f "$f" ]] || continue; svc="$(basename "$f" .plist)"
    case "$svc" in com.deye-grid-bot|com.deye-energy|com.deye-menubar) continue ;; esac
    if run launchctl bootstrap "gui/$(id -u)" "$f"; then ok "started $svc"; else warn "could not start $svc (see  launchctl print gui/$(id -u)/$svc)"; fi
  done
  if command -v swift >/dev/null || [[ -n "$DRY" ]]; then run bash "$BOT/macapp/build.sh"; else hands "Deye Energy menu bar app: after Xcode Command Line Tools finish, run  bash $BOT/macapp/build.sh"; fi

  hands "Nest Hub / cameras: if macOS asks to allow \"Local Network\" for Python, click Allow (System Settings › Privacy & Security › Local Network)."
  hands "Deye Energy: allow notifications when asked (System Settings › Notifications › Deye Energy)."
  hands "Cameras / Apple Home / Live on Wi-Fi: when macOS asks to allow \"go2rtc\" or \"python3\" to find devices on the Local Network or to accept incoming connections, click Allow. The Home app keeps the \"Second Floor\" cameras (the pairing is restored); if they say No Response, wait 2 minutes (the bridge watchdog restarts it)."
  hands "If macOS says \"Background items added\", leave them on (System Settings › General › Login Items)."
  hands "TV / projector: the adb key is restored, so try  adb connect 192.168.86.81:<port from TV › Developer options › Wireless debugging>. If the TV asks, tick Always allow. If it refuses, tap Pair device with code there and run  adb pair <ip:port> <code>."
  hands "Nightly backups upload to Google Drive with rclone: if it is not set up on this Mac yet, run  brew install rclone && rclone config create gdrive drive scope=drive.file  (redo the sign-in later with  rclone config reconnect gdrive:) (check:  bash $BOT/cloud/drive-backup.sh status)."
  MAC_BOT="$BOT"
}

# ---------- 4. server ----------
server_alive() {
  [[ -z "$DRY" ]] || return 1
  # shellcheck disable=SC1090
  source "$MAC_BOT/cloud/cloud.conf"
  ssh -i "${KEY/#\~/$HOME}" -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new "$SSH_USER@$HOST" \
    "systemctl is-active deye-grid-bot" 2>/dev/null | grep -qx active
}

# A nightly server backup made ON the server (deye-server-*.tar.gz.age, cloud/server-drive-backup.sh) is
# usually newer than the server part inside the Mac bundle: use it when it is. Looks next to this script,
# next to the Mac backup, in the current folder and Downloads, then in gdrive:DeyeBackup/server (rclone).
# Sets SD (state dir) and SYSD (system files dir) on success.
SERVER_REMOTE="${SERVER_REMOTE:-gdrive:DeyeBackup/server}"
pick_server_backup() { # $1 = stamp of the bundle's server part (YYYYMMDD-HHMM or empty)
  local have="${1:-00000000-0000}" f="" n="" d cand src=""
  for d in "$HERE" "$(dirname "$B")" "$PWD" "$HOME/Downloads"; do
    cand="$(ls -1 "$d"/deye-server-*.tar.gz.age 2>/dev/null | sort | tail -1 || true)"
    if [[ -n "$cand" ]] && { [[ -z "$f" ]] || [[ "$(basename "$cand")" > "$(basename "$f")" ]]; }; then f="$cand"; fi
  done
  if command -v rclone >/dev/null && rclone listremotes 2>/dev/null | grep -x "${SERVER_REMOTE%%:*}:" >/dev/null; then
    n="$(RCLONE_LOG_LEVEL=ERROR rclone lsf --files-only "$SERVER_REMOTE" --include 'deye-server-*.tar.gz.age' 2>/dev/null | sort | tail -1 || true)"
  fi
  local lname=""; [[ -n "$f" ]] && lname="$(basename "$f")"
  if [[ -n "$n" && ( -z "$lname" || "$n" > "$lname" ) ]]; then src="$SERVER_REMOTE/$n"; lname="$n"; f=""; fi
  [[ -n "$lname" ]] || return 1
  local st; st="$(echo "$lname" | sed -E 's/^deye-server-([0-9]{8}-[0-9]{4}).*/\1/')"
  [[ "$st" > "$have" ]] || { ok "server part inside the Mac backup ($have) is as new as $lname: using it"; return 1; }
  if [[ -n "$src" ]]; then
    RCLONE_LOG_LEVEL=ERROR rclone copyto "$src" "$W/srvnew.age" || { warn "could not download $src: using the server part inside the Mac backup"; return 1; }
    f="$W/srvnew.age"
  fi
  mkdir -p "$W/srvnew"
  if ! age -d -i "$ID" "$f" | tar -xzf - -C "$W/srvnew" || ! ( cd "$W/srvnew/deye-server" && shasum -a 256 -c -s MANIFEST.sha256 ); then
    warn "$lname does not decrypt or is damaged: using the server part inside the Mac backup"; rm -rf "$W/srvnew"; return 1
  fi
  SD="$W/srvnew/deye-server/state"; SYSD="$W/srvnew/deye-server/system"
  ok "using the newer server backup $lname ($( [[ -n "$src" ]] && echo "from $src" || echo "from $(dirname "$f")")) instead of the one inside the Mac backup ($have)"
}

restore_server() {
  local S="$W/bundle/server" BOT="${MAC_BOT:-${INFO_bot_dir/#$INFO_mac_home/$H}}"
  [[ -d "$BOT/cloud" ]] || die "restore the Mac part first (it holds the server kit): bash $0"
  step "6. Server"
  SD=""; SYSD=""
  local bstamp=""; bstamp="$(grep -oE '[0-9]{8}-[0-9]{4}' "$S/SOURCE.txt" 2>/dev/null | head -1 || true)"
  if ! pick_server_backup "$bstamp"; then
    [[ -f "$S/server-state.tgz" ]] || die "this backup has no server part and no deye-server-*.tar.gz.age was found"
    warn "server part: $(cat "$S/SOURCE.txt" 2>/dev/null)"
    mkdir -p "$W/srv"; tar -xzf "$S/server-state.tgz" -C "$W/srv"
    SD="$(ls -d "$W"/srv/deye-backup-* | head -1)"
  fi
  [[ -f "$SD/.env" ]] || die "server .env missing in the backup"
  if [[ -f "$SD/history.db" ]]; then
    local PYC; PYC="$(command -v python3)"
    "$PYC" -c "import sqlite3,sys;r=sqlite3.connect(sys.argv[1]).execute('PRAGMA integrity_check').fetchone()[0];sys.exit(r!='ok')" "$SD/history.db" \
      && ok "server history.db intact" || die "server history.db damaged"
  fi
  ok "server .env ($(grep -cvE '^\s*(#|$)' "$SD/.env") settings), $(ls "$SD"/*.json 2>/dev/null | wc -l | tr -d ' ') state files"
  if [[ -z "$IP" ]]; then
    [[ -n "$DRY" ]] && IP="203.0.113.10" || { read -r -p "IP address of the NEW server (Ubuntu 24.04, user ubuntu, with the backup's SSH key added): " IP; }
  fi
  [[ "$IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "not an IP address: $IP"
  # shellcheck disable=SC1090
  if [[ -f "$S/cloud.conf" ]]; then source "$S/cloud.conf"; else source "$BOT/cloud/cloud.conf"; fi
  local OLDIP="$HOST"
  if [[ -n "$DRY" ]]; then
    echo "  [dry-run] would write cloud/cloud.conf HOST=$IP (was $OLDIP) and run: mac-cloud.sh setup, push the server .env + state + history.db, harden, start the bot, start the mirror"
    return
  fi
  echo "Before going on: make sure the OLD server ($OLDIP) is off or terminated, otherwise two bots fight over Telegram."
  echo "New server: $IP. Its SSH key: $(cat "$H/.ssh/$(basename "${KEY}").pub" 2>/dev/null || echo "${KEY}.pub") (paste it into Oracle when creating the server)."
  read -r -p "Type YES to rebuild the bot on $IP: " a; [[ "$a" == YES ]] || die "cancelled"
  cp -p "$BOT/cloud/cloud.conf" "$BOT/cloud/cloud.conf.before-restore-$STAMP" 2>/dev/null || true
  printf 'HOST=%s\nSSH_USER=%s\nKEY=%s\nREMOTE_DIR=%s\n' "$IP" "$SSH_USER" "$KEY" "$REMOTE_DIR" > "$BOT/cloud/cloud.conf"
  local M="bash $BOT/cloud/mac-cloud.sh"
  launchctl bootout "gui/$(id -u)/com.deye-cloud-mirror" 2>/dev/null || true
  rm -f "$BOT/.cloud-mirror/status.json"
  $M setup
  local R=(ssh -i "${KEY/#\~/$HOME}" -o BatchMode=yes -o StrictHostKeyChecking=accept-new "$SSH_USER@$IP")
  ( cd "$SD" && tar -cf - .env $(ls *.json 2>/dev/null) $( [[ -f history.db ]] && echo history.db ) ) \
    | "${R[@]}" "cd $REMOTE_DIR && rm -f history.db-wal history.db-shm && umask 077 && tar -xmf - && chmod 600 .env && echo unpacked"
  ok "server .env, state and history restored"
  if [[ -z "$SYSD" && -f "$S/server-system.tgz" ]]; then
    mkdir -p "$W/sys"; tar -xzf "$S/server-system.tgz" -C "$W/sys" 2>/dev/null || true; SYSD="$W/sys"
  fi
  if [[ -n "$SYSD" ]]; then
    local CFD; CFD="$(ls -d "$SYSD"/.cloudflared "$SYSD"/home/*/.cloudflared 2>/dev/null | head -1 || true)"
    if [[ -n "$CFD" ]]; then tar -C "$(dirname "$CFD")" -cf - .cloudflared | "${R[@]}" "tar -xf - -C ~" && ok "cloudflared settings"; fi
  fi
  $M harden || warn "harden reported a problem (bot still works; see above)"
  $M preflight || warn "preflight found problems (see above)"
  "${R[@]}" "touch $REMOTE_DIR/.cutover-done && sudo systemctl enable --now deye-grid-bot >/dev/null 2>&1 && sudo systemctl start deye-health.timer deye-backup.timer"
  echo "Waiting for the first fresh reading (up to 3 min)…"
  local i age=999
  for i in $(seq 1 36); do sleep 5
    age=$("${R[@]}" "python3 -c \"import json,time;print(int(time.time()-json.load(open('$REMOTE_DIR/live.json'))['written']))\"" 2>/dev/null || echo 999)
    [[ "$age" =~ ^[0-9]+$ && $age -lt 120 ]] && break
  done
  [[ "$age" =~ ^[0-9]+$ && $age -lt 120 ]] && ok "server bot is live on $IP" || warn "no fresh reading yet: check  bash $BOT/cloud/mac-cloud.sh logs"
  touch "$BOT/.bot-in-cloud"; rm -f "$H/Library/LaunchAgents/com.deye-grid-bot.plist"
  f="$H/Library/LaunchAgents/com.deye-cloud-mirror.plist"
  [[ -f "$f" ]] && launchctl bootstrap "gui/$(id -u)" "$f" 2>/dev/null; ok "home mirror started"
  hands "Oracle: the new server's IP is $IP. If it is ephemeral, reserve it in the Oracle console so it never changes."
}

# ---------- 5. dry-run checks ----------
dry_checks() {
  step "Checks"
  local B="${MAC_BOT:-}" PYC; PYC="$(command -v python3)"; local bad=0
  if [[ -n "$B" ]]; then
    [[ -f "$B/.env" ]] && ok ".env restored ($(grep -cvE '^\s*(#|$)' "$B/.env") settings)" || { echo "✗ .env missing"; bad=1; }
    if [[ -f "$HOME/Developer/deye-grid-bot/.env" ]]; then
      cmp -s "$B/.env" "$HOME/Developer/deye-grid-bot/.env" && ok ".env identical to the live one" || warn ".env differs from the live one (changed since the backup?)"
    fi
    "$PYC" -c "import sqlite3,sys;r=sqlite3.connect(sys.argv[1]).execute('PRAGMA integrity_check').fetchone()[0];print('✓ history.db', r);sys.exit(r!='ok')" "$B/history.db" || bad=1
    "$PYC" -m py_compile "$B"/*.py "$B"/cloud/*.py 2>/dev/null && ok "all Python files compile" || { echo "✗ some Python files don't compile"; bad=1; }
    local f; for f in "$H"/Library/LaunchAgents/*.plist; do plutil -lint -s "$f" || bad=1; [[ "$H" != "$INFO_mac_home" ]] && sed "s#$H/##g" "$f" | grep -q "$INFO_mac_home/" && { echo "✗ old path left in $f"; bad=1; }; done
    ok "launchd plists valid ($(ls "$H"/Library/LaunchAgents/*.plist 2>/dev/null | wc -l | tr -d ' '))"
    for f in "$H"/.ssh/oracle_bot_free "$H"/.android/adbkey "$B/hub_token.txt" "$H/Developer/go2rtc/go2rtc" "$H/Developer/go2rtc/go2rtc.yaml" "$H/Developer/go2rtc/homekit/go2rtc-hk.yaml"; do [[ -f "$f" ]] && ok "present: ${f#$TARGET/}" || warn "not in backup: ${f#$TARGET/}"; done
  fi
  [[ $bad == 0 ]] && ok "dry run passed" || die "dry run found problems"
}

need_tools
unpack
case "$MODE" in
  mac)
    restore_mac
    if [[ "$INFO_bot_in_cloud" == 1 && -z "$DRY" ]]; then
      step "Server check"
      if server_alive; then ok "the bot is running on the server ($HOST): nothing to rebuild there"
      else
        warn "the server ($HOST) does not answer or the bot is not running there."
        read -r -p "Rebuild the bot on a new server now? Enter its IP, or press Enter to skip: " IP
        [[ -n "$IP" ]] && restore_server || hands "Server not rebuilt. When you have a new server: bash $MAC_BOT/cloud/restore-all.sh server <IP>"
      fi
    fi
    [[ -n "$DRY" ]] && restore_server ;;
  server) [[ -n "$DRY" ]] && restore_mac; MAC_BOT="${MAC_BOT:-${INFO_bot_dir/#$INFO_mac_home/$H}}"; restore_server ;;
  all) restore_mac; restore_server ;;
esac
[[ -n "$DRY" ]] && dry_checks

echo
echo "================ Done ================"
if [[ ${#HANDS[@]} -gt 0 ]]; then
  echo "Only you can do these:"
  i=1; for h in "${HANDS[@]}"; do echo " $i. $h"; i=$((i+1)); done
fi
