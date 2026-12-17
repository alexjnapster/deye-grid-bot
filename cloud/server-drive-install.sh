#!/bin/bash
# Install the nightly encrypted server backup to Google Drive ON THE SERVER. Run from the Mac:
#
#   bash cloud/server-drive-install.sh --dry-run   show what it would do (read-only checks only)
#   bash cloud/server-drive-install.sh             do it
#
# It installs age (official release; Ubuntu's is too old for the post-quantum key) and rclone (apt) on
# the server, puts the age PUBLIC key in ~/.config/deye-backup/recipient.txt (the private key stays on
# the Mac), copies only the [gdrive] section of this Mac's rclone.conf (mode 600), copies
# server-drive-backup.sh and the deye-drive-backup.service/.timer units, enables the timer (03:45 Kyiv),
# runs one backup and checks it from the Mac (download, decrypt with the Mac key, check every file).
# Secrets are piped over ssh and never printed. Mac side: bash 3.2.
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
export RCLONE_LOG_LEVEL="${RCLONE_LOG_LEVEL:-ERROR}"
cd "$(dirname "$0")/.."
BOT="$(pwd)"
DRY=""; [[ "${1:-}" == "--dry-run" ]] && DRY=1
AGE_VERSION="${AGE_VERSION:-v1.4.0}"
ID="$HOME/.config/deye-backup/identity.txt"
REMOTE_NAME="gdrive"
DEST="gdrive:DeyeBackup/server"

ok()   { echo "✓ $*"; }
die()  { echo "✗ $*" >&2; exit 1; }
plan() { echo "  [dry-run] would $*"; }

# shellcheck disable=SC1091
source "$BOT/cloud/cloud.conf"
K="${KEY/#\~/$HOME}"
SSHC=(ssh -i "$K" -o BatchMode=yes -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new "$SSH_USER@$HOST")

echo "== Mac side"
command -v rclone >/dev/null || die "rclone missing on the Mac: brew install rclone"
command -v age >/dev/null || die "age missing on the Mac: brew install age"
rclone listremotes | grep -x "$REMOTE_NAME:" >/dev/null || die "no $REMOTE_NAME: remote: rclone config create gdrive drive scope=drive.file"
rclone lsd "$REMOTE_NAME:" >/dev/null 2>&1 || die "$REMOTE_NAME: is not authorized: rclone config reconnect gdrive:"
[[ -f "$ID" ]] || die "no backup key at $ID (run: bash cloud/drive-backup.sh init)"
RECIPIENT="$(age-keygen -y "$ID")"
ok "rclone remote works, backup public key ready"

echo "== Server $SSH_USER@$HOST"
INFO="$("${SSHC[@]}" 'echo "home=$HOME"; echo "arch=$(dpkg --print-architecture)"; echo "age=$(age --version 2>/dev/null)"; echo "rclone=$(rclone version 2>/dev/null | head -1)"; echo "sudo=$(sudo -n true 2>/dev/null && echo yes || echo no)"; echo "rconf=$( [ -f ~/.config/rclone/rclone.conf ] && echo yes || echo no)"')" \
  || die "server $HOST does not answer over ssh"
RHOME="$(echo "$INFO" | sed -n 's/^home=//p')"; ARCH="$(echo "$INFO" | sed -n 's/^arch=//p')"
RAGE="$(echo "$INFO" | sed -n 's/^age=//p')"; RRCL="$(echo "$INFO" | sed -n 's/^rclone=//p')"
[[ "$(echo "$INFO" | sed -n 's/^sudo=//p')" == yes ]] || die "passwordless sudo is not available on the server"
RBOT="$RHOME/$REMOTE_DIR"
ok "home $RHOME, arch $ARCH, age: ${RAGE:-none}, rclone: ${RRCL:-none}"

# age: need >= 1.3 for age1pq recipients
need_age=1
case "$RAGE" in v1.[3-9]*|v1.[1-9][0-9]*|v[2-9]*) need_age="";; esac
URL="https://github.com/FiloSottile/age/releases/download/$AGE_VERSION/age-$AGE_VERSION-linux-$ARCH.tar.gz"
if [[ -n "$need_age" ]]; then
  if [[ -n "$DRY" ]]; then plan "install age $AGE_VERSION from $URL into /usr/local/bin"
  else
    "${SSHC[@]}" "set -e; t=\$(mktemp -d); curl -fsSL -o \$t/age.tgz '$URL'; tar -xzf \$t/age.tgz -C \$t; sudo install -m 755 \$t/age/age \$t/age/age-keygen /usr/local/bin/; rm -rf \$t; /usr/local/bin/age --version" \
      || die "could not install age on the server"
  fi
fi
if [[ -z "$RRCL" ]]; then
  if [[ -n "$DRY" ]]; then plan "sudo apt-get install -y rclone"
  else "${SSHC[@]}" "sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq rclone >/dev/null && rclone version | head -1" || die "could not install rclone"; fi
fi

# age round trip: the server encrypts to the Mac's public key, the Mac must decrypt it
if [[ -z "$DRY" ]]; then
  W="$(mktemp -d "${TMPDIR:-/tmp}/deye-srv-install.XXXXXX")"
  "${SSHC[@]}" "echo deye-roundtrip | PATH=/usr/local/bin:\$PATH age -r '$RECIPIENT'" > "$W/rt.age" || { rm -rf "$W"; die "age on the server cannot encrypt to the backup key"; }
  [[ "$(age -d -i "$ID" "$W/rt.age")" == deye-roundtrip ]] || { rm -rf "$W"; die "age round trip failed"; }
  rm -rf "$W"; ok "server age encrypts to the Mac key (round trip checked)"
fi

if [[ -n "$DRY" ]]; then
  plan "write $RHOME/.config/deye-backup/recipient.txt (public key only)"
  plan "write $RHOME/.config/rclone/rclone.conf with only the [gdrive] section, mode 600$( [[ "$(echo "$INFO" | sed -n 's/^rconf=//p')" == yes ]] && echo ' (old file kept as rclone.conf.bak-<date>)')"
  plan "copy cloud/server-drive-backup.sh to $RBOT/cloud/"
  plan "install /etc/systemd/system/deye-drive-backup.{service,timer} (User=$SSH_USER, 03:45 Europe/Kyiv) and enable the timer"
  plan "run one backup now (systemctl start deye-drive-backup.service), then check it from the Mac: bash cloud/drive-backup.sh check-server"
  echo "Dry run only: nothing changed."
  exit 0
fi

"${SSHC[@]}" "umask 077; mkdir -p ~/.config/deye-backup && printf '%s\n' '$RECIPIENT' > ~/.config/deye-backup/recipient.txt"
ok "public key on the server"
# only the gdrive section; contains the Drive token: piped, never printed
# grep -c, not grep -q: -q quits early, rclone gets SIGPIPE and pipefail turns that into a failure
[[ "$(env -u RCLONE_LOG_LEVEL rclone config show "$REMOTE_NAME" | grep -c '^type = drive')" == 1 ]] || die "rclone config show gdrive gave no drive section"
env -u RCLONE_LOG_LEVEL rclone config show "$REMOTE_NAME" | "${SSHC[@]}" "umask 077; mkdir -p ~/.config/rclone; f=~/.config/rclone/rclone.conf; [ -f \$f ] && cp -p \$f \$f.bak-\$(date +%Y%m%d-%H%M); cat > \$f.new && mv \$f.new \$f && chmod 600 \$f"
"${SSHC[@]}" "rclone lsd gdrive: >/dev/null 2>&1 && rclone mkdir '$DEST'" || die "rclone on the server cannot reach Google Drive"
ok "rclone on the server reaches Google Drive"

"${SSHC[@]}" "mkdir -p '$RBOT/cloud' && cat > '$RBOT/cloud/server-drive-backup.sh.new' && mv '$RBOT/cloud/server-drive-backup.sh.new' '$RBOT/cloud/server-drive-backup.sh' && chmod 755 '$RBOT/cloud/server-drive-backup.sh'" \
  < "$BOT/cloud/server-drive-backup.sh"
for u in service timer; do
  sed -e "s|@USER@|$SSH_USER|g" -e "s|@HOME@|$RHOME|g" -e "s|@BOT@|$RBOT|g" "$BOT/cloud/systemd/deye-drive-backup.$u" \
    | "${SSHC[@]}" "sudo tee /etc/systemd/system/deye-drive-backup.$u >/dev/null"
done
"${SSHC[@]}" "sudo systemctl daemon-reload && sudo systemctl enable --now deye-drive-backup.timer >/dev/null 2>&1 && systemctl list-timers deye-drive-backup.timer --no-pager | sed -n 2p"
ok "timer enabled"

echo "== First backup (a minute or two)"
"${SSHC[@]}" "sudo systemctl start deye-drive-backup.service; cat ~/deye-drive-backup.json" || {
  "${SSHC[@]}" "journalctl -u deye-drive-backup.service -n 20 --no-pager" || true; die "first server backup failed"; }
rclone lsl "$DEST" --include 'deye-server-*.tar.gz.age' | sort -k2,3 | tail -3
bash "$BOT/cloud/drive-backup.sh" check-server
ok "server backup to Google Drive installed"
