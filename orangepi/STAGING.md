# Starling/Orange Pi Zero reuse — staging & review (17 Dec 2026)

Governs the rollout. **This is review and staging. Nothing here authorizes a live or physical
action** — no flashing, no deploy, no stopping the Mac/Fly, no inverter/charging change, no
purchase, no real-camera pairing, no credential transfer. Each phase runs **only after explicit,
separate go-ahead**, and only after the previous phase's gate passes.

Box order: **boot only → read-only local telemetry → audio bridge.**
**Doorbell is pulled forward (owner, 17 Dec) into its own parallel lane on the Mac** — independent of
the box gates. See `doorbell/SETUP.md`. The owner still runs the live steps (Device Access $5, OAuth,
HomeKit pairing); staging-only until each is done.

### Live progress log — doorbell lane (17 Dec, done by Claude on the Mac)
- Google Cloud `mapsforapp-385012`: Pub/Sub topic `nest-sdm-events` + default sub created; publisher
  grant to `sdm-publisher@googlegroups.com`; **Smart Device Management** + **Cloud Pub/Sub** APIs enabled. ✅
- Device Access project created by owner ($5 paid), events → that topic. ✅ ("It worked.")
- Scrypted installed (service, `https://localhost:10443`) + **admin account** (creds in `~/.scrypted/admin-credentials.txt`, 0600). ✅
- Scrypted plugins installed: **google-device-access**, **homekit**, **cloud**. ✅
- Built + tested `doorbell/ring_adapter.py` (24/24) — redacted Telegram ring line. ✅
- **Still owner-gated** (see `doorbell/SETUP.md` A–F): Scrypted Cloud login, OAuth consent+client,
  Google "Allow", Pub/Sub push subscription, HomeKit pairing. Not started while owner away (their account/consent).

### Box lane (Orange Pi Zero) — still queued for the owner
SD card (confirmed removable 32 GB `/dev/disk8`) **not yet flashed** — `dd` needs the owner's password
(I can't run sudo). Four commands are in `doorbell/SETUP.md` / README. Image verified and ready.

---

## Proposed image + authentication status

| Field | Value |
|---|---|
| Board target | Armbian **`orangepizero`** (original Orange Pi Zero, Allwinner **H2+**, 512 MB, XR819, 10/100) |
| Support level | **Community-maintained** (`orangepizero.csc`) — not standard-supported |
| Variant | **Debian 13 Trixie, Minimal (CLI)**, kernel **6.18.64** (board page "current 6.18.64", build 2026‑11‑20) |
| Alias URL | `https://dl.armbian.com/orangepizero/Trixie_current_minimal` (+ `.sha`, `.asc`, `.torrent`) |
| Resolved file (17 Dec, **rolling**) | `Armbian_community_26.11.0-trunk.137_Orangepizero_trixie_current_6.18.64_minimal.img.xz` |
| Checksum | **VERIFIED 17 Dec** — SHA256 `b2f6d1c542e7edcadaf38f68c96174e7a6e1277e9d7f14b013e607cba467bd25`, matches the publisher `.sha` fetched over HTTPS. Image size 352,413,020 B (~336 MB). |
| Signature | `.asc` downloaded (Armbian key `0x93D6889F0E78D5`). **Not checked — no gpg on the Mac.** Checksum-over-HTTPS stands in; install gpg to also verify the signature. |
| Authentication status | **Checksum verified over HTTPS; signature unchecked (no gpg).** Acceptable to flash; signature is the remaining optional belt-and-suspenders. |

Explicitly rejected: DietPi (its current table omits the *original* Zero), any Zero 2W/3/Plus
image, any Raspberry Pi image.

---

## Phase 0 — flash + boot only
Deliverable already written: README "Step 1/2". No project software installed.

**Gate (all must pass, recorded):**
- [ ] Owner identified the exact removable 32 GB card; contents backed up/erasable; **256 GB left untouched; SPI/unknown media never touched**.
- [ ] Image checksum **OK**; signature verified (or explicitly noted unavailable); exact filename recorded.
- [ ] Boots on the trusted LAN, Ethernet-first, known-good 5 V supply.
- [ ] Confirmed **board = H2+, arch = armv7/armhf, RAM = 512 MB, storage**, SoC temperature sane.
- [ ] Root password changed + user created + reboot; **no port forwarding**.
- [ ] **3 clean cold starts**; DHCP lease each time.
- [ ] If no DHCP: isolate media/power/link/board revision *before* any firmware talk (see below).

Until this gate passes, nothing else runs.

## Phase 1 — read-only telemetry collector + redacted dashboard
Deliverables: `collector/collect.py`, `collector/test_collect.py`, `collector/install-collector.sh`,
`collector/deploy-collector.sh`, `collector/deye-collector.service`, `collector/fixtures/`.

**What it is:** an allowlisted, **read-only** collector that samples a few real fields from an
existing source and serves a **redacted** local dashboard on the LAN. **No secrets copied.**

**What it must NOT be (enforced by design):** no second Telegram poller, no notifier, no actuator,
no backup writer, no competing Nest caster, no inverter write path. It imports **none** of the
bot's control modules; its only device option is Modbus **function 0x03 (read holding registers)**
via `deye_local.py`, or a read-only `file:`/`http(s):` source.

**Fields:** grid, SoC, battery power, data timestamp (amperage/Hz **only if the source supplies
them**). Always exposes **source + freshness + explicit `unknown`**, and marks **stale** without
replaying old alerts.

**Gate:**
- [ ] `test_collect.py` passes (fixture/recorded input): field extraction, `unknown` for missing,
      stale logic, **no-mutation** (source bytes unchanged; no send/order/write symbols), bad-timestamp
      handling, no duplicate alerts/commands on restart.
- [ ] Distinguishes **missed WAN vs failed local device vs stale upstream**.
- [ ] Physical: Ethernet/DHCP ok; **3 cold starts**; **24 h soak** with memory/temp/disk trends,
      **no OOM**, telemetry stays fresh; bounded logs; restore-tested backup **without secrets**.
- [ ] Proven **LAN-only after WAN loss**; router/AP/speaker power dependencies documented.
- [ ] Official Mac/Fly alerts remain **independent and untouched**.

## Phase 2 — audio bridge (AirConnect, audio only)
Deliverable: `systemd/deye-airconnect.service` (already written) + pinned 32-bit ARM artifact.

**Gate:**
- [ ] Pinned upstream **Linux 32-bit ARM** AirConnect artifact; architecture/runtime verified.
- [ ] **One allowlisted** Google speaker; unambiguous AirPlay name; **never auto-cast to all**.
- [ ] iPhone/iPad/Mac on the same trusted LAN: discover, play local audio, pause, switch track,
      set volume, reboot/reconnect; **30-min** play + **WAN-off fallback**; interaction with the Nest
      Hub dashboard quantified (interruptions counted).
- [ ] Audio kept **independent** of outage monitoring.
- Not claimed: AirPlay 2, synced multiroom, TV/screen mirroring, video lip-sync.
- If the box misses the budget: **prove identical AirConnect on the Mac** before any hardware change.

## Phase 3 — Nest doorbell → Apple Home (its own lane, NOT on this box)
Do **not** migrate the working Imilab/go2rtc or add video transcoding to the 512 MB board.

**Gate:**
- [ ] Exact doorbell **model/generation, app, power mode** identified (traits differ for
      legacy/wired/battery; app migration can switch RTSP→WebRTC — Google Device Access docs).
- [ ] Reuse existing valid authorization if approved; **new Device Access = one-time $5** —
      **no purchase without approval**.
- [ ] **Scrypted** (Google Device Access + HomeKit) trialed on the **Mac or a stronger always-on
      LAN host**; separate tests: cold live view, repeated reconnect, bell press, snapshot, motion,
      audio, remote view; **HKSV only if** exact model + Apple home hub + iCloud+ qualify.
- [ ] No claims of offline Nest video or 24/7 recording before proof; existing camera feed undisturbed.

## Later — full bot parity / cutover (not in scope here)
`install.sh` + `cloud/server-setup.sh` bring full parity (bot + charge control + Mini App). That is
**more than monitoring** and needs **owner approval + an explicit one-writer rollback**. See the
script review below for what must be fixed before it's used.

---

## Compatibility / acceptance table

Legend: 📄 verified in docs · 🧪 fixture/unit pass · 🔌 actual-hardware pass · ⛔ blocked/needs go-ahead

| Item | Docs | Fixture | Hardware | Notes |
|---|---|---|---|---|
| Board = original Zero H2+ 512 MB | 📄 (label+photo) | — | ⛔ | confirm arch/RAM/temp at first boot |
| Armbian `orangepizero` Trixie Minimal 6.18.64 | 📄 | — | ⛔ | community tier; rolling trunk |
| Image checksum + signature | 📄 (procedure) | — | ⛔ | **UNVERIFIED** until downloaded |
| Flash to 32 GB, 256 GB untouched | 📄 | — | ⛔ | owner confirms card |
| Read-only collector (no mutation) | 📄 | 🧪 (see test run) | ⛔ | fixtures pass on dev; hardware pending |
| Stale/unknown/freshness handling | 📄 | 🧪 | ⛔ | no alert replay |
| LAN-only after WAN loss | 📄 | 🧪 (fixture) | ⛔ | physical proof pending |
| 24 h soak (mem/temp/disk, no OOM) | — | — | ⛔ | hardware only |
| AirConnect audio, one speaker | 📄 | — | ⛔ | pin armhf artifact first |
| PyChromecast python requirement | 📄 | — | ⛔ | pin vs chosen image; **not** latest |
| Doorbell via Scrypted (Mac/Pi4) | 📄 | — | ⛔ | model/auth/$5 gate; not on box |
| Full bot cutover | 📄 | — | ⛔ | owner approval + one-writer rollback |

---

## Review — `install.sh`, `deploy.sh`, service diff

**`deploy.sh` (full bundle) — issues, must fix before any use:**
- Uses `rsync -avz --delete` over SSH as **root** → **destructive + default-root**. Fix: drop
  `--delete` (opt-in only), run a `--dry-run` first, deploy under a non-root user.
- Copies **raw `.env` + `history.db`** (secret/blob) → not for phase 1. Phase 1 uses
  `collector/deploy-collector.sh`, which sends **only the collector**, no secrets, no `--delete`,
  dry-run by default.

**`install.sh` (full bundle) — later-phase only, not yet authorized:**
- Runs `cloud/server-setup.sh` → installs the **full bot + charge control** (beyond monitoring) and
  a service that runs as the dir owner (root if deployed as root). Needs **owner approval +
  one-writer rollback (`.cutover-done`)** and a non-root run user.
- `pip install` is **unpinned** (incl. `pychromecast`, whose upstream Python requirement may exceed
  the image's) → pin armhf packages + the project's existing dependency versions; validate dry-run;
  confirm `pychromecast` against the chosen image rather than pulling latest.
- Both scripts carry a header marking them **phase 2+**, do-not-run-until-agreed.

**Service diff from the Mac (launchd) today:**
- Phase 1 adds **only** `deye-collector.service` (read-only, non-root, no network sends).
- No bot, no `deye-grid-bot`, no `hubcast` (no competing caster), no backup writer in phase 1.
- Later phases add `deye-grid-bot`/`deye-health`/`deye-backup` (via server-setup, with the cutover
  guard), then `deye-airconnect`, then — on the Mac/Pi4, not here — the doorbell/Scrypted stack.

---

## Safe manual flash steps (32 GB) — summary
Full detail in README "Step 1/2". In short: owner confirms the card → download Trixie Minimal +
`.sha` + `.asc` → `shasum -a 256 -c` **OK** + verify signature → Etcher/Armbian-Imager to the 32 GB
card only → Ethernet + 5 V → first boot, change root pw, create user, reboot → record
arch/RAM/temp. **256 GB and SPI/unknown media are never written.**

## Quick rollback
- **Phase 0:** power off, remove the card. The board returns to inert; nothing on the Mac/Fly
  changed. Re-image or set the card aside.
- **Phase 1:** `sudo systemctl disable --now deye-collector` and delete `/opt/deye-collector`. It
  never wrote to any source, sent nothing, and holds no secrets — removing it is complete.
- **Mac/Fly bot:** untouched throughout phases 0–2. No cutover happens without separate approval,
  and the one-writer guard (`.cutover-done`) means the box bot cannot start alongside the cloud bot.

## If it doesn't boot (no DHCP / no SSH)
Isolate, don't reflash blindly: try another known-good 5 V supply and cable; another port/switch on
the trusted LAN; re-seat the card; confirm the card imaged (re-verify on the Mac); note the board
revision. Only after media/power/link/revision are ruled out is a different image/firmware worth
discussing — with go-ahead.

## Home services lane: Nest Hub caster + TV agent (staged 18 Dec 2026)
Staged by `orangepi/home/setup.sh --apply` (repeatable). `deye-home-hubcast` and `deye-home-tv` are installed in
`/opt/deye-home` but **disabled**, and the Mac still runs both. The Pi found the Nest Hub with `hubcast.py --list`
(discovery only, nothing cast). Cutover, the data-feed decision for hubcast, and rollback are in
[`home/README.md`](home/README.md). The Pi pulls the Hub's data from the server itself (`deye-home-mirror`, own key limited to the read-only
stream). livelan, go2rtc, the watchdog, nightly and the full mirror stay on the Mac.
Telegram bot standby (18 Dec): the released bot + its `.env` are in `/opt/deye-home/bot`; the watcher
`deye-home-standby` is installed but DISABLED until the Mac-side "defer to the Pi" change is released
(see home/README.md, "Telegram bot standby"). The Oracle server stays the bot.
