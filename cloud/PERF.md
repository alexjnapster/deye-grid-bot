# Speed on the free Oracle server (E2.1.Micro, 2 vCPU share, 1 GB) — 2026-12-13

Measured on 130.61.56.176 with the live bot, Python 3.12. "Before" = state at the start of the
session, "after" = after the cloud-kit changes below. Bot code (bot.py, cards.py, charge.py) was
not changed here; suggestions for it are at the end, with numbers.

## Before / after

| what | before | after | note |
|---|---|---|---|
| server → Mac live.json (mirror) | 0.8–3.4 s (avg ≈ 2 s) | **0.25–0.35 s** | snapshot.py looks every 0.5 s instead of 5 s; same traffic (only changes are sent) |
| Nest Hub / TV / projector page (hubcast :8790) | mirror + ≈0.1 s (kqueue) → ≈ 2 s | **≈ 0.4 s** | they read /api/hub on the Mac, which follows the mirrored live.json |
| menu bar app | mirror + up to 5 s (reads live.json every 5 s) | ≈ 0.3 s + up to 5 s | its 5 s timer now dominates (menubar.py, see suggestions) |
| menu bar request (restore / bands) → server | up to 15 s | **up to 5 s** | mirror.py TICK 15 → 5 s (ssh only when a request exists) |
| Deye API from server (TCP / TLS) | 2–24 ms / ≈ 90 ms | same | same Frankfurt region; a poll's HTTP part is well under 0.2 s |
| Telegram API from server (TLS / TTFB) | 50–94 ms / 60–100 ms | same | |
| poll local processing (Grid … log after job fire) | ≈ 60–80 ms | same | add_sample 0.04 ms, live.json write 0.5 ms (no fsync; durable would be 2.1 ms) |
| "Set Max A Charge" order → "sent" | ≈ 12 s | same | Deye cloud ↔ inverter round trip, not the server |
| status card (cards.status_png) | first 2.3 s, then 0.80 s | same | matplotlib import 1.7 s on first draw; 29 KB PNG |
| /chart 24 h (history.chart_png) | 0.80 s | same | 105 KB PNG |
| Mini App via tunnel from the Mac: /healthz | 0.18–0.42 s | same | server side < 1 ms; the rest is the Cloudflare quick tunnel |
| Mini App page `/` | 0.15–0.22 s, 10.5 KB gzip (31 KB raw) | same | |
| bot start → first fresh live.json (warm restart) | ≈ 12–14 s | same | 5 s is the first poll's fixed delay, ≈ 4 s Deye login + inverter lookup |
| cold boot → bot "started" | 14 s (VM booting, snapd/cloud-init busy) | – | `import bot` alone is 0.5 s warm |
| bot RSS | 135 MB at start → 164–180 MB after first cards | see final check | MALLOC_ARENA_MAX=2 now set |
| bot CPU average | 0.86 % (120 s window) | ≈ same | load average 0.1–0.2: the VM is mostly idle |
| health.py run (every 2 min) | 0.22 s, 21 MB | same, now Nice 10 / idle IO | |

## Changed in the cloud kit
* `snapshot.py --stream`: mtime check every 0.5 s (`DEYE_STREAM_LOOK`), was 5 s. Frames still go only
  when a file changed, so egress is unchanged.
* `mirror.py`: loop tick 5 s (was 15 s) → menu bar requests reach the server faster; ssh runs only
  when there is something to send.
* `server-harden.sh` (re-run on the server): bot unit gets `MALLOC_ARENA_MAX=2`, `CPUWeight=200`,
  `IOWeight=200`; deye-health / deye-backup get `Nice=10`, `CPUWeight=20`, `IOSchedulingClass=idle`.
* Already in place and kept: MPLBACKEND=Agg + prebuilt font cache in `.mplconfig`, compiled .pyc,
  sqlite WAL + synchronous=NORMAL (history.py), no fsync on live.json.
* Not done on purpose: PYTHONOPTIMIZE (drops asserts, may change behaviour), tmpfs (live.json is
  7 KB and written once a minute: no gain), disabling snapd (the Oracle cloud agent is a snap and its
  metrics keep the Always Free VM from being reclaimed as idle).

## Suggestions for the bot thread (bot.py / cards.py / history.py / menubar.py)
1. **Warm matplotlib at start, off the event loop** (`asyncio.to_thread(import matplotlib.pyplot)` in
   post_init, or draw one throwaway card): the first card/alert after a restart drops 2.3 s → 0.8 s.
   Costs ≈ 30 MB RSS that the bot pays anyway after the first card.
2. **First poll at once** instead of +5 s (job_queue `first=0.5`): restart → fresh data 12–14 s → ≈ 8 s.
3. **Remember the inverter SN (and token expiry) in state.json**: skip `find_inverters` on start
   (≈ 1–4 s of the start-up above), refresh it daily or on an error.
4. **Render cards in a separate process** (`concurrent.futures.ProcessPoolExecutor(max_workers=1)`,
   started lazily): a 0.8 s draw in a thread holds the GIL long enough to delay Telegram updates and
   the Mini App; a process keeps the loop free. Only worth it if replies feel slow during alerts —
   on 1 GB it costs ≈ 60 MB for the worker, so keep max_workers=1 and recycle it hourly.
5. **Cache chart PNGs per minute** like `_card_cache` (key: hours + last sample rowid): repeated /chart
   or Mini App chart taps cost 0.8 s each now.
6. **menubar.py: watch live.json instead of a 5 s timer** (kqueue on the folder, as hubcast.py does)
   → menu bar ≈ 0.3 s after the server instead of up to 5 s.
7. **Mini App tunnel**: the quick-tunnel URL changes on every restart (seen at 00:45 today). A named
   Cloudflare tunnel (free account) or the planned HTTPS endpoint gives a fixed URL and avoids the
   ≈ 6 s wait for a new URL after each restart.
8. Not needed: sqlite pragmas (already right), fsync removal (already off), lazy imports beyond
   matplotlib (`import bot` is 0.5 s).

## Round 2 — screens straight from the server (2026-12-13, 04:00–04:45)
Server write → seen, median / worst (7–10 min samples):

| path | before | after |
|---|---|---|
| Nest Hub page (server page SSE, HTTPS) | 0.87 / 1.01 s | **0.08 / 0.22 s** (hubweb watches every 0.2 s, was 1 s) |
| Mac live.json (mirror) | 0.42 / 0.54 s | **0.23 / 0.27 s** (snapshot looks every 0.25 s) |
| /v1/stream (TV, Luma, feed) | 0.31 / 0.46 s | 0.32 / 0.45 s (network-bound) |
| /v1/stream bytes per update | 7.1 KB | 2.9 KB with `&patch=1` (the "values" block changes every poll) |
| Mini App | quick tunnel, new URL each restart, ready ≈ 6 s after start, 0.18–0.42 s | **fixed https://app.130-61-56-176.sslip.io/**, ready 0.6 s after start, 0.15 s, no cloudflared (−38 MB) |

Also: BBR + fq, TCP Fast Open, keepalive 120 s (dead links found in ~3 min, not 2 h), SSH keepalive 15 s.
Cost: caddy 49 MB + dataapi 36 MB + hubweb 34 MB, ≈ 2 s CPU per 10 min together; ≈ 540 MB still available.
