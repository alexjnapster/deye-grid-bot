# The bot on a free cloud server (Google Cloud e2-micro now, Oracle later)

The Telegram bot (bot.py, Mini App, alerts, charge control) runs on a free cloud server (any Ubuntu box reachable over SSH),
so it keeps working while the MacBook sleeps. The home parts stay on the Mac: Nest Hub cast
(hubcast.py), TV/projector, camera snapshots and the menu bar app.

## How home gets its data
`cloud/mirror.py` (launchd `com.deye-cloud-mirror`, log `cloud-mirror.log`) talks to the server
over SSH with `~/.ssh/oracle_bot`. No ports are opened, no extra accounts.

| what | direction | how often |
|---|---|---|
| live.json, schedule.json, stations.json, tuning_suggestion.json, cloud-health.json, settings.json | server → Mac | streamed within ~0.5 s of a change |
| history.db: new rows (full copy on first start and weekly) | server → Mac | 30 s |
| charge_restore.request, charge_bands.request / .dismiss (menu bar) | Mac → server, then removed here | 5 s |
| church.json (hubcast, for the morning brief), anker.json | Mac → server | when changed |
| bot code edited on the Mac (not hubcast/menubar/tests) | Mac → server | after 60 s still |
| newest daily backup → `cloud-backups/` (7 kept) | server → Mac | weekly |

Code pushes are compiled on the server first; a file that doesn't compile is refused and nothing
is installed (see `cloud-mirror.log`). The bot restarts itself on new code (systemd Restart=always).

## Only one copy controls charging
* The server unit refuses to start without `~/deye-grid-bot/.cutover-done`.
* After cutover the Mac has `.bot-in-cloud`; `mac-setup.sh` then refuses to start a Mac copy.
* `cloud/health.py` (every 2 min) spots Telegram "409 Conflict" (two copies polling) and messages
  the owner once per 6 h. It never picks a winner itself.

## Commands (on the Mac)
```
bash cloud/mac-cloud.sh init <ip>    # remember the server, test SSH
bash cloud/mac-cloud.sh setup        # code + tests to the server, install (bot stays off)
bash cloud/mac-cloud.sh push-env     # .env to the server over SSH (HUB_* camera lines stay home)
bash cloud/mac-cloud.sh preflight    # tests, Deye login, Telegram token, tunnel: read-only
bash cloud/mac-cloud.sh cutover      # stop Mac bot, move state, start server bot, start mirror
bash cloud/mac-cloud.sh status | logs
bash cloud/mac-cloud.sh rollback     # back to the Mac
```
Cutover rolls back by itself if the server bot doesn't produce a fresh reading in 3 minutes.

## On the server
* `~/deye-grid-bot` (code, .env, state), `.venv`, logs `bot.log` (rotating) + `bot.crash.log`.
* systemd: `deye-grid-bot.service`, `deye-health.timer` (2 min, restarts a stalled bot at most
  every 30 min), `deye-backup.timer` (03:30 Kyiv → `~/deye-backups`, 14 days, includes .env).
* `sudo systemctl status deye-grid-bot`, `journalctl -u deye-health -n 20`.
* `server-setup.sh` is safe to re-run (e.g. after requirements change).

## Traffic (Google's free tier: 1 GB/month out)
The mirror is one long SSH stream that only sends changes (~70 MB/month measured). The bot uploads
each panel picture once (file_id reuse), shrunk to ~26 KB, and `cloud/server.env` sets
PANEL_MIN_SECONDS=300 on the server only (push-env appends it). Moving to Oracle later:
`init <new-ip>`, `setup`, `push-env`, then rollback/cutover, or copy state the same way.

## Screens straight from the server (HTTPS)
`bash cloud/mac-cloud.sh web` (runs `server-web.sh`) publishes, at `https://130-61-56-176.sslip.io` (Caddy,
Let's Encrypt; Oracle needs a VCN ingress rule for TCP 80,443):
* the screens' page and `/api/hub` (+ `/api/hub/stream`): `deye-hubweb`, the same `hubcast.py --no-cast` and
  `hub.html` as on the Mac (pushed by the mirror into `cloud/hub/`, a new hubcast.py restarts it), no cameras;
* a read-only data feed `/v1/live|settings|schedule|health|all|stream`: `deye-dataapi` (`cloud/dataapi.py`).
Both need the screens' key (server `cloud/hub/hub_token.txt`, Mac copy `server_web_token.txt`, mode 600).
health.py checks all three. The key is in the daily backup (`cloud-hub/`) and on the Mac; `web` puts the
Mac's copy back on a rebuilt server, so the installed TV/Luma/projector apps keep working. Cameras, casting to the Hub, adb and Church UA songs stay on the Mac (home Wi-Fi).
