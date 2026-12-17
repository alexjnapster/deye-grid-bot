# Connecting your Google and Apple worlds with the box

Your two ecosystems don't talk to each other: **Google** (Nest Hub, Nest doorbell/cameras,
Google/Nest speakers, Chromecast) and **Apple** (iPhone, HomeKit / Apple Home, AirPlay). The
Orange Pi Zero box can sit in the middle as a small, always-on **bridge** — most of it today,
one part on a future Pi 4.

Think of the box as a **data + audio bridge**. It's too weak for video transcoding, but it's
perfect for moving *state, events and audio* between the two worlds — which is where the real
daily value is.

## The five bridges

| # | Bridge | Direction | Runs on | Status |
|---|---|---|---|---|
| A | AirPlay → Google/Chromecast speakers (AirConnect) | Apple → Google (audio) | **box** | ready (installed) |
| B | Bot alerts spoken on Google speakers (pychromecast TTS) | events → Google (audio) | **box** | built (`bridge/speak_alerts.py`) |
| C | Nest Hub dashboard (`hubcast.py`) | data → Google (screen) | **box** | already built |
| D | Deye / air-raid state → Apple Home sensors (HAP-python) | data → Apple (+ automations) | **box** | provided (`bridge/hk_sensors.py`) |
| E | Nest camera / doorbell → Apple Home (go2rtc / Scrypted) | Google → Apple (video) | **Mac / Pi 4** | needs more muscle |

### A — AirPlay → your Google speakers  *(Apple → Google audio)*
`deye-airconnect.service` runs [AirConnect](https://github.com/philippe44/AirConnect). Every
Google Home / Nest / Chromecast speaker shows up as an **AirPlay target** on your iPhone and
Mac. Play anything from an Apple device straight to the Google speakers. Pure relay — trivial
for this board. *This is your original "AirPlay to Google speakers" goal, done.*

### B — Alerts spoken on Google speakers  *(events → Google audio)*  — BUILT
`bridge/speak_alerts.py` (service `deye-speak.service`) watches `live.json` and, on the
transitions the bot already detects, speaks a short message on your Google speakers:
*"Увага. Повітряна тривога."*, *"Світло зникло."*, *"Батарея 15 відсотків."* It's decoupled from
`bot.py` (reads `live.json` only), so it can't destabilise the bot and toggles independently.
Configure with the `SPEAK_*` keys in `.env` (speakers, language, quiet hours, which events,
battery levels, min interval — see `.env.example`). TTS uses Google Translate's public endpoint
(the speaker fetches the audio over the internet); for fully offline TTS see the note at the end.

### C — Nest Hub dashboard  *(data → Google screen)*
`hubcast.py` already paints a full dashboard on your Nest Hub (power flow, outage schedule,
weather, the Dnipro congregation's services, camera snapshots). Moving it to the box means it
**survives Mac sleep and blackouts**.

### D — Deye & air-raid state → Apple Home  *(data → Apple + automations)*
`bridge/hk_sensors.py` publishes four HomeKit sensors from `live.json`:
**Grid Power**, **Battery %**, **Air Raid**, **Threat Nearby**. Once paired, Apple Home can run
**automations** off them — e.g. *when Grid Power opens (power lost) → run a "blackout" scene*,
or *when Air Raid opens → flash the HomeKit lights*. This is the big win that needs no video.

### E — Nest doorbell / cameras → Apple Home  *(Google → Apple video)*
This is the one piece the box can't do (no hardware H.264 encode, 512 MB, sealed case).
It belongs on the **Mac today** (you already run go2rtc there, bridging the Imilab camera to
Apple Home) or on a **Raspberry Pi 4** later. A Nest doorbell specifically also needs Google's
**Device Access** registration (one-time ~$5) via Scrypted or Homebridge, and battery-doorbell
support is limited — worth a reality check before relying on live video.

## Why this is worth it: cross-ecosystem automations

Once state flows both ways, you get behaviours neither ecosystem can do alone:

- **Grid drops** → Apple Home runs a "power saving" scene *and* the box speaks *"Світла немає"*
  on the kitchen Nest speaker *and* the Nest Hub switches to the outage view.
- **Air-raid alert** → HomeKit lights flash red, the Nest Hub shows the alert, and the warning
  is spoken on every Google speaker — all from one event the bot already detects.
- **Battery below 15%** → Apple notification + spoken warning on Google speakers.
- **Someone's iPhone plays music** → AirPlay straight to the Google speakers (bridge A).

## Honest end-state

- **Box (now):** bridges A–D — the audio + data + dashboard layer, outage-proof, ~1 W.
- **Mac or a $35–80 Pi 4 (optional):** bridge E — camera/doorbell video to Apple Home.
- **If you outgrow this:** a Pi 4 running **Home Assistant** is the ultimate unifier — it speaks
  to both Google and Apple (HomeKit bridge / Matter) and would absorb all five bridges plus the
  Deye integration in one place. The box is too small for full Home Assistant; keep it as the
  dedicated alerts/casting node and let a Pi 4 be the hub if you expand.

## Fully offline spoken alerts (optional upgrade to bridge B)

Bridge B's default TTS uses Google Translate's public endpoint, so the *speaker* needs internet
at the moment it speaks. During a blackout that's usually fine (the alerts that matter — air
raid, grid back — still have internet if the router is on backup), but for a fully offline setup:
pre-render the handful of fixed phrases to mp3 with `espeak-ng`/`pico2wave` at install time,
serve them from a tiny HTTP server on the box's LAN IP, and have `speak_alerts.py` cast
`http://<box-ip>:<port>/grid_off.mp3` instead of the Google URL. Everything else stays the same.
Say the word and I'll add the offline renderer + mini server.
