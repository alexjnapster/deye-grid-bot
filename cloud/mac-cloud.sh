#!/bin/bash
# Mac: move the bot to the Oracle server and keep the home features (Nest Hub, TV, cameras,
# menu bar app) fed from it. Run from anywhere:  bash ~/Developer/deye-grid-bot/cloud/mac-cloud.sh <cmd>
#
#   init <ip> [user]  remember the server (default user ubuntu, key ~/.ssh/oracle_bot)
#   setup             copy the code + tests to the server and install everything (bot stays off)
#   push-env          copy your .env to the server over SSH (camera HUB_* lines stay on the Mac)
#   harden            tune the server for 1 GB RAM (limits, swap, services, logs)
#   web               HTTPS page + read-only data feed on the server (Caddy, sslip.io), so screens read it directly
#   preflight         read-only checks on the server: tests, Deye login, Telegram token, tunnel
#   cutover           stop the Mac bot, move its state, start the server bot, start the mirror
#   status            where the bot runs, server health, mirror state
#   logs              last 40 lines of the server bot log
#   rollback          stop the server bot, bring state back, run the bot on the Mac again
set -euo pipefail
cd "$(dirname "$0")/.."
DIR="$(pwd)"
CONF="$DIR/cloud/cloud.conf"
PY="$DIR/.venv/bin/python"; [[ -x "$PY" ]] || PY="$(command -v python3)"
MLABEL="com.deye-cloud-mirror"
MPLIST="$HOME/Library/LaunchAgents/$MLABEL.plist"
UIDN="$(id -u)"

conf() { [[ -f "$CONF" ]] || { echo "Run first: bash cloud/mac-cloud.sh init <server-ip>"; exit 1; }; source "$CONF"; }
rssh() { conf; if [[ -n "${DEYE_CLOUD_SSH:-}" ]]; then $DEYE_CLOUD_SSH "$*"; return; fi; ssh -i "${KEY/#\~/$HOME}" -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new \
           -o ControlMaster=auto -o "ControlPath=$HOME/.ssh/cm-deye-%C" -o ControlPersist=10m \
           "$SSH_USER@$HOST" "$@"; }
R() { conf; echo "$REMOTE_DIR"; }
ok() { echo "✓ $*"; }
die() { echo "✗ $*" >&2; exit 1; }

mirror_start() {
  mkdir -p "$HOME/Library/LaunchAgents"
  cat > "$MPLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$MLABEL</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>$DIR/cloud/mirror.py</string></array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$DIR/cloud-mirror.log</string>
  <key>StandardErrorPath</key><string>$DIR/cloud-mirror.log</string>
</dict></plist>
PL
  launchctl bootout "gui/$UIDN/$MLABEL" 2>/dev/null || true; sleep 1
  launchctl bootstrap "gui/$UIDN" "$MPLIST" 2>/dev/null || { sleep 2; launchctl bootstrap "gui/$UIDN" "$MPLIST"; }
}
mirror_stop() { launchctl bootout "gui/$UIDN/$MLABEL" 2>/dev/null || true; rm -f "$MPLIST"; }

mac_bot_running() { pgrep -f "$DIR/bot.py" >/dev/null 2>&1; }

case "${1:-}" in
init)
  [[ -n "${2:-}" ]] || die "usage: mac-cloud.sh init <server-ip> [user]"
  printf 'HOST=%s\nSSH_USER=%s\nKEY=~/.ssh/oracle_bot\nREMOTE_DIR=deye-grid-bot\n' "$2" "${3:-ubuntu}" > "$CONF"
  [[ -f "$HOME/.ssh/oracle_bot" ]] || die "No key ~/.ssh/oracle_bot (make it: ssh-keygen -t ed25519 -f ~/.ssh/oracle_bot -N \"\")"
  rssh 'echo "$(hostname): $(. /etc/os-release; echo $PRETTY_NAME), $(uname -m), $(nproc) CPU, $(free -m | awk "/Mem/ {print \$2}") MB"' \
    && ok "server reachable" || die "can't SSH to $2 (is the key the one you pasted into Oracle?)"
  ;;
setup)
  conf
  "$PY" cloud/mirror.py push --direct --tests
  rssh "bash $(R)/cloud/server-setup.sh"
  rssh "cd $(R) && .venv/bin/pip install -q pytest pytest-asyncio" && ok "test tools installed"
  [[ -n "$(rssh "test -f $(R)/.env && echo y" || true)" ]] || echo "→ next: bash cloud/mac-cloud.sh push-env"
  ;;
push-env)
  conf
  [[ -f .env ]] || die "no .env here"
  # camera passwords (HUB_*) are only needed at home: they never leave the Mac
  n=$(grep -cvE '^\s*(#|$|HUB_)' .env || true)
  # cloud/server.env: server-only overrides (e.g. traffic limits), added after your settings
  { grep -vE '^\s*HUB_' .env; [[ -f cloud/server.env ]] && { echo; echo "# --- server overrides (cloud/server.env)"; cat cloud/server.env; }; } \
    | rssh "umask 077; cat > $(R)/.env.new && mv $(R)/.env.new $(R)/.env"
  ok "copied .env to the server ($n settings, HUB_* kept on the Mac). Nothing was printed."
  ;;
harden)
  conf
  "$PY" cloud/mirror.py push --direct >/dev/null
  rssh "bash $(R)/cloud/server-harden.sh"
  ;;
web)
  conf
  # church events on the server's page need Church UA's PUBLIC Supabase URL + anon key (same as the website's)
  CF="${CHURCH_APP_DIR:-$HOME/Developer/ChurchUA/app}/src/lib/env/supabase-public-fallback.ts"
  if [[ -f "$CF" ]]; then
    "$PY" - "$CF" <<'PY' | rssh "mkdir -p $(R)/cloud/hub && umask 077 && cat > $(R)/cloud/hub/church.env"
import re, sys
t = open(sys.argv[1], encoding="utf-8").read()
u = re.search(r"https://[a-z0-9]+\.supabase\.co", t); k = re.search(r"eyJ[A-Za-z0-9._-]{40,}|sb_publishable_[A-Za-z0-9_-]{10,}", t)
if u and k: print(f"CHURCH_SUPABASE_URL={u.group(0)}\nCHURCH_SUPABASE_KEY={k.group(0)}")
PY
  fi
  # a rebuilt server gets the SAME screens' key back (it is built into the TV/Luma/projector apps)
  if [[ -s server_web_token.txt ]] && [[ -z "$(rssh "test -s $(R)/cloud/hub/hub_token.txt && echo y" || true)" ]]; then
    rssh "mkdir -p $(R)/cloud/hub && umask 077 && cat > $(R)/cloud/hub/hub_token.txt" < server_web_token.txt && ok "screens' key restored"
  fi
  rssh "bash $(R)/cloud/server-web.sh"
  # the screens' key comes home (mode 600, never printed): the menu bar and the TV builds use it
  rssh "cat $(R)/cloud/hub/hub_token.txt" > server_web_token.txt.new && chmod 600 server_web_token.txt.new && mv server_web_token.txt.new server_web_token.txt
  rssh "cat $(R)/cloud/web_host.txt" > cloud/web_host.txt
  ok "server page: https://$(cat cloud/web_host.txt)/?k=… (key in server_web_token.txt)"
  ;;
push)
  "$PY" cloud/mirror.py push
  ;;
preflight)
  conf; bad=0
  rssh "test -f $(R)/.env" && ok ".env on the server" || { echo "✗ no .env on the server: run push-env"; bad=1; }
  echo "== tests (mock Deye, ~2 min)"
  rssh "cd $(R) && PYTHONPATH=. MPLBACKEND=Agg .venv/bin/python -m pytest -q -x -p no:cacheprovider cloud/selftest 2>&1 | tail -3" || bad=1
  echo "== Deye login + live reading (read-only)"
  out="$(rssh "cd $(R) && timeout 60 .venv/bin/python bot.py --check 2>&1 | tail -400" || true)"
  grep -E '✓|✗|→|inverter' <<<"$out" | head -12 || true
  grep -q 'Deye login OK' <<<"$out" || { echo "✗ Deye check failed: $(tail -1 <<<"$out")"; bad=1; }
  echo "== Telegram token (getMe only: does not disturb the running Mac bot)"
  rssh "cd $(R) && .venv/bin/python - <<'PY'
import httpx, dotenv
t = dotenv.dotenv_values('.env').get('TELEGRAM_BOT_TOKEN', '')
try:
    r = httpx.get(f'https://api.telegram.org/bot{t}/getMe', timeout=15).json()
except Exception as e:
    r = {'description': type(e).__name__}
print('✓ Telegram bot @' + r['result']['username'] if r.get('ok') else '✗ Telegram: ' + str(r.get('description')))
raise SystemExit(0 if r.get('ok') else 1)
PY" || bad=1
  echo "== server"
  rssh "cloudflared --version | head -1; systemctl is-enabled deye-health.timer deye-backup.timer | tr '\n' ' '; echo; df -h ~ | tail -1; free -m | awk '/Mem/ {print \"RAM free \" \$7 \" MB\"}'"
  rssh "test ! -f $(R)/.cutover-done" && ok "server bot is off (standby)" || echo "• server is already the active copy"
  [[ $bad == 0 ]] && ok "preflight passed" || die "preflight found problems (see above)"
  ;;
cutover)
  conf
  [[ -f .bot-in-cloud ]] && die "already cut over (see: status)"
  echo "This stops the bot on the Mac and starts it on $HOST. Charge control moves with it."
  read -r -p "Type YES to continue: " a; [[ "$a" == "YES" ]] || die "cancelled"
  rssh "test -f $(R)/.env" || die "no .env on the server: run push-env first"
  "$PY" cloud/mirror.py push >/dev/null 2>&1 || "$PY" cloud/mirror.py push   # newest code first
  echo "== 1/5 stopping the Mac bot"
  bash mac-setup.sh stop >/dev/null
  for i in $(seq 1 30); do mac_bot_running || break; sleep 1; done
  mac_bot_running && { pkill -f "$DIR/bot.py" || true; sleep 3; }
  mac_bot_running && die "the Mac bot is still running; nothing was moved"
  ok "Mac bot stopped"
  echo "== 2/5 moving state (history, settings backup, owners, panels)"
  "$PY" - "$DIR" <<'PY' | rssh "cd $(R) && rm -f history.db-wal history.db-shm && tar -xm -C . && echo unpacked"
import io, sqlite3, sys, tarfile, tempfile
from pathlib import Path
d = Path(sys.argv[1]); buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w") as tar:
    for p in sorted(d.glob("*.json")):
        if p.name != "cloud-health.json":
            tar.add(p, arcname=p.name)
    if (d / "history.db").exists():
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "history.db"
            s = sqlite3.connect(d / "history.db"); t = sqlite3.connect(out)
            s.backup(t); t.execute("PRAGMA journal_mode=WAL"); t.commit(); t.close(); s.close()
            tar.add(out, arcname="history.db")
sys.stdout.buffer.write(buf.getvalue())
PY
  echo "== 3/5 starting the server bot"
  rssh "touch $(R)/.cutover-done && sudo systemctl enable --now deye-grid-bot >/dev/null 2>&1 && sudo systemctl start deye-health.timer"
  echo "== 4/5 waiting for its first fresh reading (up to 3 min)"
  t0=$(date +%s); good=0
  for i in $(seq 1 36); do
    sleep 5
    age=$(rssh "python3 -c \"import json,time;print(int(time.time()-json.load(open('$(R)/live.json'))['written']))\"" 2>/dev/null || echo 999)
    [[ "$age" =~ ^[0-9]+$ && $age -lt $(( $(date +%s) - t0 )) ]] && { good=1; break; }
  done
  if [[ $good != 1 ]] || rssh "tail -50 $(R)/bot.log | grep -q Conflict"; then
    echo "✗ the server bot did not come up cleanly. Last log lines:"; rssh "tail -15 $(R)/bot.log" || true
    echo "== rolling back to the Mac"
    rssh "sudo systemctl disable --now deye-grid-bot >/dev/null 2>&1; rm -f $(R)/.cutover-done"
    bash mac-setup.sh >/dev/null && die "rolled back: the bot runs on the Mac again"
  fi
  ok "server bot is live (fresh reading ${age}s old)"
  echo "== 5/5 starting the home mirror"
  touch .bot-in-cloud
  "$PY" cloud/mirror.py once >/dev/null || echo "• first sync failed; the mirror keeps retrying (log: cloud-mirror.log)"
  mirror_start
  "$PY" - <<'PY'
import json, time
d = json.load(open("live.json")); print(f"✓ Mac files now come from the server (live.json {int(time.time()-d['written'])}s old)")
PY
  ok "done. The Mac can sleep: the bot keeps running on $HOST."
  ;;
status)
  conf
  if [[ -f .bot-in-cloud ]]; then echo "Bot runs on: Oracle server $HOST"; else echo "Bot runs on: this Mac"; fi
  mac_bot_running && echo "Mac bot process: running" || echo "Mac bot process: stopped"
  rssh "cd $(R) && echo -n 'Server bot: ' && systemctl is-active deye-grid-bot; /usr/bin/python3 cloud/health.py --no-heal; true" || echo "server: unreachable"
  launchctl print "gui/$UIDN/$MLABEL" >/dev/null 2>&1 && echo "Mirror: running (log cloud-mirror.log)" || echo "Mirror: off"
  [[ -f .cloud-mirror/status.json ]] && "$PY" -c "import json,time;s=json.load(open('.cloud-mirror/status.json'));print('Last sync:', int(time.time()-s.get('ok',0)), 's ago', '| error: '+s['error'] if s.get('error') else '')"
  ;;
logs)
  rssh "tail -40 $(R)/bot.log"
  ;;
rollback)
  conf
  echo "This stops the server bot and runs the bot on this Mac again."
  read -r -p "Type YES to continue: " a; [[ "$a" == "YES" ]] || die "cancelled"
  rssh "sudo systemctl disable --now deye-grid-bot >/dev/null 2>&1; rm -f $(R)/.cutover-done"
  ok "server bot stopped"
  mirror_stop
  "$PY" cloud/mirror.py pull-state && ok "state copied back"
  rm -f .bot-in-cloud
  bash mac-setup.sh
  ;;
*)
  sed -n '2,14p' "$0"; exit 1 ;;
esac
