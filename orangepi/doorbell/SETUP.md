# Nest Doorbell (battery) → Apple Home + Telegram — setup runbook

Model: **Google Nest Doorbell (battery)**. Path: **Google Device Access / SDM → Scrypted → HomeKit**,
plus a **Telegram ring line** (`ring_adapter.py`). Live view = WebRTC (on‑demand), events = Chime/
Motion/Person + Clip Preview. Runs on the **Mac now**, moves to a **Pi 4** later.

Legend: ✅ done (by Claude, 17 Dec) · 🧑 **you must do** (password / account / consent / phone).

---

## Your exact values (reuse these everywhere)
| Thing | Value |
|---|---|
| Google Cloud project | **`mapsforapp-385012`** (MapsForApp) |
| Pub/Sub topic | **`projects/mapsforapp-385012/topics/nest-sdm-events`** |
| Pub/Sub publisher grant | `sdm-publisher@googlegroups.com` = **Pub/Sub Publisher** on that topic ✅ |
| Scrypted web UI | **`https://localhost:10443`** |
| Scrypted admin login | file **`~/.scrypted/admin-credentials.txt`** (user `admin`, chmod 600) ✅ |
| OAuth redirect URIs | `https://home.scrypted.app/web/oauth/callback` **and** `https://www.google.com` |
| GDA (Device Access) Project ID | *(read it from the Device Access project page — see step 4)* |

---

## Already done ✅
1. **Device Access project created** (the $5 one), with **Events enabled** → your Pub/Sub topic.
2. **Pub/Sub topic** `nest-sdm-events` + default subscription + **publisher grant** to `sdm-publisher@googlegroups.com`.
3. **APIs enabled** in `mapsforapp-385012`: **Smart Device Management** + **Cloud Pub/Sub**.
4. **Scrypted installed** on the Mac (service, `https://localhost:10443`) + **admin account** (creds file above).
5. **Plugins installed**: `@scrypted/google-device-access`, `@scrypted/homekit`, `@scrypted/cloud`.

## Remaining — in order (≈10 min when you're back)

### A. Scrypted Cloud login 🧑 (needed so Google can push events)
1. Scrypted → **Scrypted Cloud** plugin (`#/device/20`) → **Login** / connect. Sign in (or create a free
   Scrypted account). This gives the plugin a public push URL.

### B. OAuth consent screen + client 🧑 (I left this for you — it's your account's security consent)
In **console.cloud.google.com** (project `mapsforapp-385012`), APIs & Services:
2. **OAuth consent screen** → **External** → fill app name + your email → add **your Gmail as a Test user**
   → Save. *(Optional but nice: Publish the app so the token doesn't expire every 7 days.)*
3. **Credentials → Create credentials → OAuth client ID → Web application.** Add **both** redirect URIs:
   `https://home.scrypted.app/web/oauth/callback` and `https://www.google.com`. Create.
   **Copy the Client ID and Client Secret.**

### C. Point the Device Access project at the client 🧑
4. **console.nest.google.com/device-access/project-list** → open your project → **add the OAuth Client ID**
   from step 3. Copy the **Project ID** shown here (that's the GDA Project ID for Scrypted).

### D. Fill the Scrypted plugin 🧑
5. Scrypted → **Google Device Access** plugin (`#/device/18`) → enter **Project ID** (step 4),
   **OAuth Client ID** + **Secret** (step 3) → **Save**.
6. Click **LOGIN** → Google opens → **select your account → Allow → tick the doorbell → Continue**
   (click through the "unverified app" warning — that's expected for a personal app). Your doorbell
   appears in Scrypted.

### E. Pub/Sub push subscription 🧑 (completes the event path)
7. Copy the **Pub/Sub Address** shown at the bottom of the Google Device Access plugin page.
8. console.cloud.google.com → **Pub/Sub → Subscriptions → Create subscription**:
   - Subscription ID: `scrypted-push`
   - Topic: **enter manually** → `projects/mapsforapp-385012/topics/nest-sdm-events`
   - Delivery type: **Push** → Endpoint URL = the Scrypted Pub/Sub Address (step 7)
   - Message retention: **1 hour** (avoids overload). Create.
   *(The default pull subscription `nest-sdm-events-sub` can be left or deleted — the push one is what Scrypted uses.)*

### F. HomeKit 🧑 (your iPhone)
9. Scrypted → the **doorbell device** → enable the **HomeKit** integration (and HomeKit Secure Video if
   you want recording — needs your HomePod/Apple TV hub + iCloud+, both confirmed present).
10. Scrypted → **HomeKit** plugin (`#/device/26`) → it shows a **pairing QR / 8‑digit code**.
11. iPhone **Home app → + → Add Accessory → More options… → Scrypted bridge → enter the code**. Done —
    the doorbell is in Apple Home with live view, two‑way talk, and (if enabled) HKSV recording.

### G. Telegram ring line (optional, separate)
See `ring_adapter.py` — subscribes to the same SDM events (pull) and posts a redacted "someone's at the
door" + snapshot to the bot. It needs the bot token + a pull subscription; it never logs tokens, stills
or stream URLs. Wire it after A–F prove out.

---

## Battery-model reality (don't expect otherwise)
- Live view is **on‑demand WebRTC** (battery can't hold a continuous stream) — short sessions, regenerated.
- **No 24/7 recording**; HKSV records event clips **to iCloud**, and costs battery — test drain.
- Two‑way talk lives in the **Home/Nest app**, not as a Telegram button.
- The doorbell path is a **Google cloud API** → it **needs WAN**; there's no LAN‑offline doorbell for a
  battery Nest. (Local telemetry + AirPlay on the box are the offline‑capable lanes.)

## Rollback
- Scrypted: remove the doorbell accessory in Home, disable the plugins, or `launchctl unload
  ~/Library/LaunchAgents/app.scrypted.server.plist`.
- Google: delete the OAuth client + the push subscription; the topic and $5 project can stay.
