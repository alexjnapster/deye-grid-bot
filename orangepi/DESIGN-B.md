# Option B — Apple↔Google bridge on the Starling box (design & staging only)

Owner decision (17 Dec, 16:32–16:34 Kyiv): **Option B**, integrated with the existing bot + Oracle
server; **Starling/Orange Pi = primary home hub**; reuse Oracle/bot, the Fly mirror and the
previously‑held GCP e2‑micro in **distinct** roles; Mac is *not* the primary hub. The read‑only
phase (STAGING.md Phase 1) is the **first safety gate**, not a reduction of this end goal.

**This document is design and staging only.** No deployment, flash, cutover, credential move, new
cloud spend, new public port, duplicate sender, or live inverter control is implied or authorized.

Evidence legend: ✅ **verified in source/runtime** · ✏️ **design (untested)** · ❓ **manual check required**.

---

## 1. Verified topology (today)

| Node | Role today | Evidence |
|---|---|---|
| **Oracle VM** `130.61.56.176` (E2.1.Micro, 1 GB, Ubuntu 24.04, Always‑Free) | ✅ **The production bot**: Telegram, Mini App, alerts, **charge control**; hub web page + read‑only data API (Caddy/`sslip.io`) | PERF.md "live bot on 130.61.56.176"; `web_host.txt`; `mac-cloud.sh` "Bot runs on: Oracle server"; `server-setup.sh` units |
| **Mac** | ✅ **Home node**: hubcast→Nest Hub, go2rtc cameras, menu‑bar widget, `mirror.py` (pull from Oracle over SSH) | CLOUD.md; `.bot-in-cloud` present; `com.deye-*` launchd |
| **Nest Hub** "Dining Room Display" `192.168.86.73` | ✅ Cast target; shows the **Oracle hub page** via custom receiver **`01ECA33C`** | hubcast.log; `.env` `HUB_CAST_URL/APP_ID` |
| **Nest speakers** | ✅ Managed by hubcast (tracks playing/buffering/paused; loads radio) | hubcast.py |
| **GCP e2‑micro** | ❓ **Previously‑held**, not the live bot now ("…now, Oracle later" is a stale doc title) | CLOUD.md title vs PERF.md/web_host; **existence/billing/auth = manual** |
| **Fly** `dnipro-power-bot` | ❓ **Config present, running‑state unverified**; no FLY.md, nothing else references it → likely legacy | `fly.toml` only |

**Critical correction (owner‑flagged):** the Nest Hub renders the **cloud** hub URL, so the existing
dashboard **requires WAN + Oracle up**. Local sensor data alone does **not** make the existing
receiver offline‑capable. A LAN dashboard fallback is a **separate** capability (see §4, §5).

---

## 2. Target role map (Option B) — distinct roles, reuse everything

| Node | Option‑B role | Changes from today |
|---|---|---|
| **Oracle VM** | ✅ keep as **sole remote coordination surface**: Telegram authority, Mini App, alerts, charge control, hub web page + data API | unchanged — single source of truth |
| **Starling / Orange Pi** | ✏️ **primary home hub**: LAN discovery, Cast/AirPlay, local read‑only health/telemetry, lightweight coordination; later owns hubcast, AirConnect, doorbell adapter, speaker UI | new; staged behind gates |
| **Mac** | ✏️ **demoted to media host**: go2rtc cameras + menu‑bar widget; **fallback** home node | hubcast ownership leaves after a one‑caster cutover (gate 2) |
| **GCP e2‑micro** (if it exists ❓) | ✏️ **passive node**: health‑check / restore‑test / cold standby image — **never a second Telegram poller** | role only after existence/billing/auth verified |
| **Fly mirror** (if running ❓) | ✏️ **read‑only redacted public mirror / cold standby** — **never a second poller** | resolve first if it is currently polling |
| **Stronger host** (Mac now, Pi 4 later) | ✏️ **Nest→Apple Home video** (Scrypted) — does **not** become the main hub | separate lane |
| **Surfaces**: Nest Hub, speakers, doorbell, Mini App, Mac widget | ✏️ surfaces of the one system | gain a Hub Health card (§4) |

**One‑writer invariants (fail‑closed):**
- **One Telegram authority** — Oracle only. The box never polls Telegram. (Existing `.cutover-done`
  guard + `health.py` 409 detector remain the enforcement.)
- **One cast controller** — explicit *caster ownership* marker, not blind reconnect. Only one
  hubcast drives the Nest Hub; the Mac's stops before the box's starts (gate 2).
- On any uncertainty about who owns a role → **no second authority** (hold, don't guess).

---

## 3. Integration contract (reuse existing boundaries — no new public ports)

The system already has exactly the boundaries we need; Option B **reuses** them:

| Boundary (existing) | Who | Direction | Reuse in B |
|---|---|---|---|
| **SSH mirror** (`mirror.py` ↔ Oracle, `~/.ssh/oracle_bot`) | Mac today | server→home stream of `live/schedule/health…`; home→server requests | ✏️ the **box runs `mirror.py`** instead of/alongside the Mac — same channel, no new port |
| **Hub web page + data API** (Caddy `sslip.io`, `/api/hub`, `/v1/*`) | Oracle | read‑only HTTPS | ✏️ Mini App + screens keep reading it; box's LAN dashboard is a **separate** fallback |
| **Menu‑bar request files** (`charge_*.request` via mirror) | Mac→Oracle | control intents, server executes | ✏️ Hub Health card + speaker UI use the **same request pattern**, read‑only first |
| **Receiver app `01ECA33C`** | Nest Hub | loads a URL | ✏️ keep for cloud page; LAN fallback = a **second, explicit** receiver bootstrap to a box‑served URL (test separately) |
| **hubcast doorbell contract** (`STARLING_HOST` shape hubcast already consumes) | was Starling | ring event → card | ✏️ a new **doorbell adapter emits the same shape** → hubcast card works unchanged |

Rules baked into the contract: credentials **scoped by role**; **no raw `.env`** in any copy plan
(the box's read‑only collector carries none); tokens/stills/stream URLs **never in logs or default
Telegram payloads**; writes **atomic, bounded retention**; after a gap show **the gap**, never
interpolate; **sample once, fan out** to bounded local aggregates (no re‑fetch per consumer).

---

## 4. New features (design only)

**(1) Hub Health card — Mini App + Mac widget.** Read‑only first, no new credentials/exposure.
Shows: LAN vs cloud **freshness** (exact source timestamps, stale‑marked), **last heartbeat**,
**degraded reason**, and **active owner** (which node owns bot / casting). Source: existing
`cloud-health.json` + a new **bounded box heartbeat** sent over the existing mirror channel (no new
port). Never shows last‑known data as current.

**(2) Per‑speaker now‑playing / volume — optional later control.** Design only. One **device ID**
per action, **confirmation for unusual actions**, **no automatic interruption** of active playback.
Built on hubcast's existing play/buffer/pause tracking + `pychromecast` volume. Surfaced in the Mini
App/widget behind the one‑writer rule.

**(3) Alert arbitration (refines spoken alerts).** Use a **separate test/alert speaker** (not the
dashboard speaker, not active music), **rate‑limit + deduplicate**, prefer **non‑interrupting**
notifications. No alert replay on restart (collector/`speak_alerts` already remember state).

**(4) Doorbell event adapter — replaces *just* the old Starling contract.** Receives **one ring**,
normalizes a **minimal, expiring event ID**, shows the ring card **even if the image is
invalid/unavailable**, and **never repeats on reconnect**. Keeps provider tokens, camera stills and
stream URLs **out of logs and default Telegram payloads**; the snapshot is a **separate opt‑in**.
The adapter emits hubcast's existing doorbell shape, so the Nest Hub card lights up again with no
hubcast change. Runs on the **stronger host** (Mac/Pi 4), **not** the 512 MB box.

✅ **Model confirmed: Google Nest Doorbell (battery), 2021.** Verified capabilities via Google
**Device Access / SDM** (owner approved the one‑time **$5** registration, 17 Dec):
- **Live view = WebRTC only** (`GenerateWebRtcStream`/`StopWebRtcStream`), **not RTSP** (RTSP is
  Nest‑app‑only for this model). **Battery streams can't be extended** → stop + regenerate; **no
  continuous stream, no 24/7 recording** may be inferred from wiring.
- **Events = Chime (press), Motion, Person + a Clip Preview still** — gives the ring trigger and a
  snapshot. This is **cloud‑dependent** (Google SDM), so the doorbell path needs **WAN + Google up**.
- **Realistic deliverables:** ring **notification** (via the Oracle bot, from the SDM event) +
  **opt‑in snapshot** (Clip Preview) + **on‑demand short live view**. Through **Scrypted → Apple
  Home**, talkback is available **in the Home app**.
- **Honest limit on "talk with them in Telegram":** Telegram is **not a WebRTC intercom** — reliable
  **two‑way talk belongs to the Home/Nest app**, not a Telegram button. Telegram gets the ring +
  still + an on‑demand clip, not a persistent duplex stream.
- **Two independent video lines (you can run both at once):**
  1. **Google‑native** — the **Google Home/Nest app** and your **Nest Hub** show the doorbell straight
     from Google's cloud. **Needs no Mac, no box, no Scrypted** — only WAN. This line never depends on
     a host being awake.
  2. **Apple Home (HKSV)** — via **Scrypted** on an always‑on **strong host**. This is the line that
     needs a host running. The 512 MB box **cannot** do it (no usable H.264 encode); the Mac can, but
     **sleeps**. For HomeKit video that survives Mac sleep, Scrypted must run on an **always‑on strong
     host** (a Raspberry Pi 4 / mini‑PC), ❓ which the owner does not yet have — purchase needs approval.
  The **box can still own the cheap, always‑on ring line** (SDM Chime event → Telegram/Home
  notification + snapshot) even while the Mac sleeps; only the *video transcode* needs the strong host.
- ❓/✏️ **Must test on this unit** (do not assume): whether a Scrypted doorbell **group keeps HKSV
  face/person** (one report shows grouping drops it to generic "someone rang"), and **battery drain**
  from HKSV. Decide **reuse existing authorization vs a fresh Device Access registration**.

---

## 5. Failure matrix — what works when… (✅ verified mechanism, ✏️ designed)

Surfaces × failures. "Stale‑ok" = shows last‑known data clearly marked stale.

| Surface | Mac asleep | WAN/ISP down | Oracle down | Router/AP power loss | Speaker power loss |
|---|---|---|---|---|---|
| **Telegram bot / Mini App** (Oracle) | ✅ works | ❌ unreachable | ❌ down | ❌ (no LAN) | n/a |
| **Nest Hub — cloud page** (receiver→Oracle URL) | ✏️ works (box casts) | ❌ cloud URL dead | ❌ dead | ❌ | n/a |
| **Nest Hub — LAN fallback page** (box‑served) | ✏️ works | ✏️ **works, stale‑ok** (local data) | ✏️ works | ❌ | n/a |
| **Local LAN dashboard** (collector :8899) | ✏️ works | ✏️ works, stale‑ok | ✏️ works | ❌ | n/a |
| **Local telemetry** (box, read‑only Modbus) | ✏️ works | ✏️ works if inverter on LAN | ✏️ works | ❌ | n/a |
| **AirPlay→speakers** (AirConnect, LAN) | ✏️ works | ✏️ works (local audio) | ✏️ works | ❌ | that speaker gone |
| **Spoken alerts** (Google TTS) | ✏️ works | ⚠️ needs WAN unless offline‑TTS | ✏️ works (TTS is Google, not Oracle) | ❌ | arbitration picks another |
| **Mac widget** | ❌ (Mac off) | shows stale‑ok | shows stale‑ok | ❌ | n/a |
| **Doorbell** (battery Nest, SDM) | ✏️ works if host=Pi 4; off if host=Mac | ❌ **cloud API — dead without WAN** | ✏️ HomeKit ring works; Telegram ring needs Oracle | ❌ | n/a |

**Honest limits the owner flagged:**
- The box's "always‑connected" placement **does not certify uptime** through **router or power
  loss** — every LAN capability dies if the router/AP or the box's power drops. Benefit requires the
  **router on backup power** too (measure this).
- Offline Nest Hub needs the **LAN fallback page + a second receiver bootstrap** — a *distinct*
  capability to build and test, separate from Cast discovery and from cloud‑independent audio. Not
  assumed from "local data exists".
- `130.61.56.176` cloud dashboard rendering over a blackout still needs **internet**.

---

## 6. A/B/C recap (for traceability) + recommendation

| | What it is | Works when… | Cost | Rollback |
|---|---|---|---|---|
| **A** | box = wired read‑only monitor + LAN display; Oracle sole authority; Mac caster/cameras unchanged | best under Mac‑sleep; stale‑ok under WAN/Oracle loss | none (no purchase ✅) | pull card |
| **B** (chosen) | A **plus** staged one‑caster cutover of hubcast to the box + AirConnect on a non‑dashboard speaker; video/doorbell on stronger host | adds LAN audio + box‑owned casting | none new verified ❓ | revert caster ownership to Mac; disable box services |
| **C** | Mac‑only AirConnect/doorbell sandbox, no board, no bot change | fastest validation / board‑failure recovery; **not** a Mac‑sleep backup | none | stop the sandbox |

**Recommendation:** proceed **B, strictly staged on A as gate 1**. Keep **C** in reserve to validate
AirConnect/doorbell on the Mac if the board slips or to de‑risk before gate 2. No cutover of any
authority until the gates below pass.

---

## 7. Staging gates (B)

1. **Gate 1 — read‑only (STAGING.md Phase 1).** Collector + LAN dashboard, no writes/senders.
   *Exit:* `test_collect.py` green (done on dev), + 24 h hardware soak, stale‑ok UI, LAN‑only‑after‑WAN proven.
2. **Gate 2 — one‑caster cutover of hubcast.** Box owns casting via an **explicit lease**; Mac's
   hubcast stops first. *Exit:* **zero double‑cast** over 24 h; Nest Hub keeps rendering; clean revert.
3. **Gate 3 — AirConnect on a NON‑dashboard speaker.** *Exit:* discover/play/pause/track/volume/
   reconnect; 30‑min play; WAN‑off fallback; **measured audio‑vs‑dashboard contention** (count any
   dashboard‑cast interruptions) — required **before** recommending any further cutover.
4. **Gate 4 — doorbell adapter on the stronger host.** One‑ring, expiring ID, no reconnect repeat,
   no secrets in logs/payloads; opt‑in snapshot. Model/power verified first.
5. Across all: **24 h soak, zero duplicate real outputs, honest no‑WAN UI**, fail‑closed on
   uncertainty. Official Mac/Fly/Oracle alert paths stay **independent and untouched** until verified.

---

## 8. Improvements / optimizations (folded in)

- **Dependencies:** pin exact ARM/Python versions; **do not assume Trixie piwheels availability** —
  verify armhf wheels exist for the chosen image before relying on them (the collector is
  **stdlib‑only**, so it sidesteps this entirely; heavier pieces must prove their wheels).
- **Keep off the collector:** media deps and long‑term chart rendering (matplotlib) — not on the box.
- **Data flow:** sample once → fan out to **bounded local aggregates**; atomic writes; limited
  retention; after recovery **show gaps, not interpolation**; always stale‑mark.
- **Credentials:** scoped by role; **no raw `.env`** in any copy plan (collector carries none).
- **Cast ownership:** explicit source‑ownership marker, **not** blind reconnect loops.
- **Review checklist:** enumerate actual **write/sender** paths; **fail‑closed** defaults; on
  uncertainty, no second authority.

---

## 9. Manual checks required (I cannot/should not do these)

- ❓ **GCP e2‑micro**: existence, current workload, **billing**, and authorization (GCP console).
- ❓ **Fly** `dnipro-power-bot`: is a machine actually running? billing? If it polls Telegram, it is a
  conflict to resolve before giving it the read‑only/standby role.
- ❓ **Oracle**: confirm it remains the **sole** Telegram authority; VCN ingress rules unchanged.
- ✅ **Doorbell model = Nest Doorbell (battery)**; path = Device Access/SDM **WebRTC + Chime event**;
  $5 registration **approved**. Remaining ❓: **HKSV face/person survival** through a Scrypted doorbell
  group on this unit, **battery drain**, and **reuse existing auth vs fresh Device Access** registration.
- ❓ **Receiver offline test**: whether `01ECA33C` can be pointed at a **box‑served LAN URL** for the
  offline dashboard fallback.
- ❓ **Hardware** (Phase 0): board health, arch/RAM/temperature, 3 cold starts, DHCP.
- ❓ **Contention**: measured audio‑vs‑dashboard‑cast interference on real devices (gate 3).
- ❓ **Power/router**: confirm router/AP (and the box) are on inverter backup, or the "always‑on"
  placement does not survive an outage.

---

## 10. Hardware to acquire (owner buys; Mac hosts until it arrives)

Plan: Mac runs Scrypted now; when the Pi arrives, move Scrypted (and optionally the always‑on hub
roles) to it. The 512 MB Orange Pi stays the cheap wired read‑only monitor, or becomes redundant.

**The board (8 GB — don't skimp; RAM is cheap and video + hub roles want it):**
- **Best: Raspberry Pi 5 (8 GB)** — ~2–3× the Pi 4 for Scrypted WebRTC→HomeKit transcoding; room to
  host everything.
- **Fine: Raspberry Pi 4 Model B (8 GB)** — genuinely enough for one doorbell + the hub roles; cheaper.

**Must‑haves with it:**
- **Official power supply** — Pi 5: **27 W USB‑C**; Pi 4: **15 W USB‑C**. Cheap PSUs cause throttling.
- **Active cooling** — Pi 5: official **Active Cooler**; Pi 4: a **fan case** (Argon ONE / FLIRC+fan).
  Sustained transcoding throttles without it.
- **SSD, not just microSD** — a 24/7 server wears SD cards out. Pi 5: **NVMe + M.2 HAT** (Argon ONE V3
  M.2 case bundles case+cooling+SSD slot). Pi 4: a **USB 3.0 SSD**. 256 GB is plenty. (Your existing
  microSD can be the boot/fallback.)
- **Wired Ethernet** — both have gigabit; no extra part. Keep it wired like today.

**HomeKit prerequisites (needed for the Apple‑Home video line, HKSV especially — not the Pi):**
- ✅ **Apple home hub** (HomePod / HomePod mini / Apple TV) — owner confirmed present (17 Dec).
- ✅ **iCloud+** — owner confirmed present. HKSV **records to iCloud**, so the SSD is for OS/server
  reliability, not footage.
→ Both prerequisites met: the full Apple‑Home doorbell line (live view + HKSV) is viable once the
  Scrypted host is up; only the on‑unit tests (HKSV face survival, battery drain) + $5 registration
  remain, done at the doorbell gate.

*No implementation, approval, or live action is implied by this document.*
