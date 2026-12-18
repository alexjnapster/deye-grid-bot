#!/bin/bash
# Nightly encrypted backup of the Orange Pi (deye-home-backup.timer, 03:30). No Drive login on the Pi:
# the bundle is encrypted HERE with age to the PUBLIC key (/opt/deye-home/backup-recipient.txt, the same key as
# the Mac and server backups) and sent to the server through the Pi key's gate (snapshot.py --pi-backup, nothing
# else); the server's nightly Drive backup uploads it to gdrive:DeyeBackup/pi and checks Drive's MD5.
# Only the Mac (and the passphrase-locked key in Drive) can open it.
#
#   bash /opt/deye-home/pi-backup.sh          make and send one now
#   DRY=1 bash /opt/deye-home/pi-backup.sh    make it, list what is inside, send nothing
#
# In it: /opt/deye-home (code, .env, tokens, state, a consistent copy of each sqlite db; no venvs, logs, caches),
# the deye units and drop-ins, the hardening drop-ins, the apt IPv4 rule, sudoers rule, ~/.ssh/deye_orangepi(.pub),
# ~/go2rtc-test configs if present, /opt/deye-collector config (read only) and /opt/airconnect/config.xml.
set -euo pipefail
umask 077
D=/opt/deye-home
RECIP_FILE="${RECIPIENT_FILE:-$D/backup-recipient.txt}"
KEY="${DEYE_CLOUD_KEY:-$HOME/.ssh/deye_orangepi}"
STATUS="$D/logs/pi-backup.json"
T=""
cleanup() { [[ -n "$T" && -d "$T" ]] && rm -rf "$T"; T=""; }
fail() { echo "✗ $1" >&2; printf '{"last_error":"%s","at":"%s"}\n' "$1" "$(date -u +%FT%TZ)" > "$STATUS.err"; cleanup; exit 1; }
trap cleanup EXIT

if [[ "${DRY:-}" != 1 ]]; then
  command -v age >/dev/null || fail "age is not installed (apt install age)"
  RECIPIENT="$(grep -Eo 'age1[0-9a-z]+' "$RECIP_FILE" 2>/dev/null | head -1 || true)"
  [[ -n "$RECIPIENT" ]] || fail "no age1 public key in $RECIP_FILE"
fi

T="$(mktemp -d /tmp/deye-pi-backup.XXXXXX)"; S="$T/deye-pi"; mkdir -p "$S/state" "$S/system"
STAMP="$(date +%Y%m%d-%H%M)"

# --- /opt/deye-home without venvs, logs and caches; sqlite files as consistent copies
tar -C / --exclude='opt/deye-home/.venv' --exclude='opt/deye-home/bot/.venv' --exclude='opt/deye-home/logs' \
    --exclude='__pycache__' --exclude='*.pyc' --exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' \
    -cf - opt/deye-home | tar -C "$S/state" -xf -
find "$D" -name '*.db' -not -path '*/.venv/*' | while IFS= read -r db; do
  out="$S/state${db}"; mkdir -p "$(dirname "$out")"
  python3 - "$db" "$out" <<'PY' || fail "sqlite copy of $db failed integrity_check"
import sqlite3, sys
s = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=30); d = sqlite3.connect(sys.argv[2])
s.backup(d); d.execute("PRAGMA journal_mode=DELETE"); d.commit()
ok = d.execute("PRAGMA integrity_check").fetchone()[0] == "ok"; d.close(); s.close(); sys.exit(0 if ok else 1)
PY
done

# --- system files (root-only ones through sudo -n; kept relative to /)
for p in /etc/systemd/system/deye-* /etc/systemd/system/rnd-* /etc/systemd/system/ssh.service.d \
         /etc/systemd/system/systemd-logind.service.d /etc/apt/apt.conf.d/99force-ipv4 /etc/sudoers.d/90-oleksandr \
         /etc/systemd/system.conf /opt/deye-collector /opt/airconnect/config.xml "$HOME/.ssh/deye_orangepi" \
         "$HOME/.ssh/deye_orangepi.pub" "$HOME/go2rtc-test"; do
  [[ -e "$p" ]] || continue
  mkdir -p "$S/system$(dirname "$p")"
  sudo -n cp -Rp "$p" "$S/system$(dirname "$p")/" 2>/dev/null || cp -Rp "$p" "$S/system$(dirname "$p")/" 2>/dev/null \
    || echo "warning: could not read $p" >&2
done
sudo -n chown -R "$(id -u):$(id -g)" "$S" 2>/dev/null || true
rm -f "$S/system/opt/go2rtc-test/go2rtc_linux_arm" "$S/system$HOME/go2rtc-test/go2rtc_linux_arm" 2>/dev/null || true

{ echo "made=$(date -u +%FT%TZ)"; echo "stamp=$STAMP"; echo "host=$(hostname)"; echo "version=$(cat $D/VERSION 2>/dev/null)"
  echo "units=$(systemctl list-unit-files 'deye-*' --no-legend 2>/dev/null | awk '{print $1"="$2}' | tr '\n' ' ')"
} > "$S/INFO.txt"
( cd "$S" && find . -type f ! -name MANIFEST.sha256 | LC_ALL=C sort | while IFS= read -r f; do sha256sum "$f"; done > MANIFEST.sha256 )

tar -C "$T" -czf "$T/plain.tgz" deye-pi
if [[ "${DRY:-}" == 1 ]]; then tar -tzf "$T/plain.tgz" | sed 's#^deye-pi/##' | grep -v '/$'; du -h "$T/plain.tgz"; exit 0; fi
rm -rf "$S"
age -r "$RECIPIENT" -o "$T/b.age" "$T/plain.tgz"; rm -f "$T/plain.tgz"
[[ "$(head -c 21 "$T/b.age")" == "age-encryption.org/v1" ]] || fail "encrypted file has no age header"
SIZE="$(stat -c %s "$T/b.age")"; MD5="$(md5sum < "$T/b.age" | cut -c1-32)"

# --- send through the gate with mirror.py's own ssh settings (cloud.conf + this Pi's key); the server names the file
GOT="$(DEYE_CLOUD_KEY="$KEY" python3 -I -c '
import sys; sys.path.insert(0, "/opt/deye-home/cloud"); import mirror
r = mirror.ssh(f"cd {mirror.rdir()} && /usr/bin/python3 cloud/snapshot.py --pi-backup", open(sys.argv[1], "rb").read(), timeout=600)
sys.stdout.write(r.stdout.decode(errors="replace").strip()); sys.stderr.write(r.stderr.decode(errors="replace")[-300:]); sys.exit(r.returncode)
' "$T/b.age")" || fail "send to the server failed"
[[ "$GOT" == *"$MD5"* ]] || fail "the server's copy differs (got: ${GOT:0:120})"
printf '{"last_ok":"%s","size":%s,"md5":"%s","server":"%s"}\n' "$(date -u +%FT%TZ)" "$SIZE" "$MD5" "${GOT:0:200}" > "$STATUS"
rm -f "$STATUS.err"
echo "✓ Pi backup $SIZE bytes encrypted and on the server ($GOT)"
