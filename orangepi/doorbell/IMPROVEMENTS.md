# Doorbell + box — R&D log and next iterations (17 Dec)

## What was verified this round (facts, not assumptions)
- **Nest Doorbell (battery) via SDM is cloud-only and event-driven.** No RTSP, no continuous stream,
  no 24/7 recording. Events = Chime/Motion/Person + a ClipPreview still. Live view is on-demand WebRTC.
  → The Telegram "ring" line is a *notification*, not a video feed; video/two-way lives in Apple Home.
- **Scrypted's google-device-access needs Scrypted Cloud** for Google→plugin push, and a **Pub/Sub
  *push* subscription** to Scrypted's endpoint (from the plugin README, confirmed against the live UI
  showing "Error retrieving Cloud Endpoint" before cloud login). The default *pull* sub we made is
  harmless but not what Scrypted consumes.
- **Redirect URIs** are `https://home.scrypted.app/web/oauth/callback` **and** `https://www.google.com`
  (both, per the README — resolves the earlier worry about www.google.com being unusable).
- **Hard owner gates**: Scrypted Cloud account login, Google "Allow" consent, HomeKit pairing. These
  can't be automated and block completion — so the sane stopping point is "everything reversible done,
  runbook ready".

## Improvements applied
1. `ring_adapter.py`: dedup by **eventSessionId** so one press = one notification even when Chime +
   Motion + Person + ClipPreview all fire; **TTL-expiring** keys so a restart never replays; media
   token/preview URL kept in a separate field and **never logged** (`redact()` + import-boundary test).
2. Notification uses a **configured friendly name**, never the SDM resource path/userId (less to leak).
3. `SETUP.md`: a single ordered runbook with the account's real values, split DONE vs owner-TODO.

## Next iterations (prioritised, when the owner has finished A–F in SETUP.md)
1. **Wire the Telegram line**: a tiny Pub/Sub puller (pull sub + ADC) → `handle()` → bot `send_message`.
   Keep it on the box later (cheap ring line) so it fires even when the Mac sleeps; needs WAN regardless.
2. **Snapshot opt-in**: `RING_SNAPSHOT=1` → fetch the ClipPreview still via SDM, post as photo. Measure
   battery cost over a week before leaving it on.
3. **De-dupe across the two lines**: if Apple Home HKSV already notifies, let Telegram be opt-in/quiet
   hours only, to avoid double pings.
4. **Move to the Pi** (Pi 5 8GB preferred): Scrypted + ring line off the Mac; frees the Mac to sleep.
5. **Box lanes** (independent of the doorbell): flash → read-only collector → AirPlay/HK sensors. These
   are the *offline-capable* value; the doorbell never is.

## Honest state
Diminishing returns on the doorbell until the owner clears the gates — further "improvements" now would
be speculative code against an unfinished link. The collector + bridges + ring adapter are tested and
idle-safe; the next real work is owner-gated setup, then wiring the puller against a live subscription.
