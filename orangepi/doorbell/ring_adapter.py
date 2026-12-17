#!/usr/bin/env python3
"""Nest doorbell → Telegram ring line.  STDLIB ONLY for the core.

Consumes Google SDM events (from the Pub/Sub subscription on
projects/mapsforapp-385012/topics/nest-sdm-events) and produces a **redacted**
notification + an optional hubcast-style doorbell card.

Contract (checked by test_ring_adapter.py), straight from the review brief:
  * ONE ring per press — deduplicate by event session, even across reconnects/redelivery.
  * A minimal, **expiring** event id (dedup entries age out; restart never re-fires old rings).
  * Show the ring even if the image is missing/invalid.
  * NEVER put provider tokens, the media eventId, preview URLs or the device resource
    path into logs or the default notification payload. The snapshot is a separate opt-in
    that uses the media token internally and still never logs it.

summarize_event(sdm_event, now, seen) is PURE and does all the logic; the daemon is a thin
Pub/Sub puller around it (auth/creds supplied at runtime — not needed for the tests).
"""
from __future__ import annotations

import json
import os
import time

# --- config (env) ---------------------------------------------------------
DOORBELL_NAME = os.environ.get("DOORBELL_NAME", "Вхідні двері")  # friendly, not the resource path
DEDUP_TTL = int(os.environ.get("RING_DEDUP_TTL", "600"))          # seconds an event id stays "seen"
SNAPSHOT_OPT_IN = os.environ.get("RING_SNAPSHOT", "0") == "1"      # off by default

CHIME = "sdm.devices.events.DoorbellChime.Chime"
MOTION = "sdm.devices.events.CameraMotion.Motion"
PERSON = "sdm.devices.events.CameraPerson.Person"
CLIP = "sdm.devices.events.CameraClipPreview.ClipPreview"

# Fields that must never reach logs or the default payload.
_SENSITIVE_KEYS = ("eventId", "eventThreadId", "previewUrl", "userId", "resourceGroup")


def _parse_ts(ts) -> float | None:
    if isinstance(ts, (int, float)):
        return float(ts)
    if isinstance(ts, str):
        try:
            # SDM timestamps are RFC3339 UTC, e.g. 2026-12-17T10:11:12.345Z
            from datetime import datetime, timezone
            s = ts.replace("Z", "+00:00")
            return datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp() \
                if "+" not in s else datetime.fromisoformat(s).timestamp()
        except ValueError:
            return None
    return None


def _prune(seen: dict, now: float) -> None:
    for k in [k for k, exp in seen.items() if exp <= now]:
        del seen[k]


def summarize_event(sdm_event, now=None, seen=None, ttl=DEDUP_TTL) -> dict:
    """PURE. Given one decoded SDM event dict, decide what (if anything) to emit.

    Returns a dict with:
      action: ring | person | motion | clip | ignore | duplicate | bad
      card:   hubcast-style doorbell card (redacted) or None
      notify: redacted notification payload or None   (safe to log/send)
      media:  {"event_token": .., "preview_url": ..} or None  (SENSITIVE — never log)
      key:    the dedup key used
    """
    now = time.time() if now is None else now
    seen = {} if seen is None else seen
    out = {"action": "bad", "card": None, "notify": None, "media": None, "key": None,
           "at": None, "has_image": False}

    if not isinstance(sdm_event, dict):
        return out
    ru = sdm_event.get("resourceUpdate")
    events = ru.get("events") if isinstance(ru, dict) else None
    if not isinstance(events, dict):
        out["action"] = "ignore"
        return out

    out["at"] = _parse_ts(sdm_event.get("timestamp"))

    # classify (ring wins over person/motion for the same press)
    if CHIME in events:
        kind = "ring"
    elif PERSON in events:
        kind = "person"
    elif MOTION in events:
        kind = "motion"
    elif CLIP in events:
        kind = "clip"
    else:
        out["action"] = "ignore"
        return out

    # dedup key: the session groups chime+motion+person of one press; fall back to top eventId
    session = None
    for ev in events.values():
        if isinstance(ev, dict) and ev.get("eventSessionId"):
            session = ev["eventSessionId"]
            break
    key = session or sdm_event.get("eventId") or f"{kind}:{out['at']}"
    out["key"] = key

    _prune(seen, now)
    if key in seen:
        out["action"] = "duplicate"     # reconnect/redelivery/second-signal of same press
        return out
    seen[key] = now + ttl

    out["action"] = kind
    out["card"] = {"type": "doorbell", "event": kind, "device": DOORBELL_NAME, "at": out["at"]}

    titles = {"ring": f"🔔 Хтось біля дверей ({DOORBELL_NAME})",
              "person": f"👤 Людина біля дверей ({DOORBELL_NAME})",
              "motion": f"👁 Рух біля дверей ({DOORBELL_NAME})",
              "clip": f"🎬 Нова подія ({DOORBELL_NAME})"}
    out["notify"] = {"title": titles[kind], "device": DOORBELL_NAME, "at": out["at"]}

    # sensitive media handles kept apart; only used if the owner opted into snapshots
    clip_ev = events.get(CLIP, {})
    preview = clip_ev.get("previewUrl") if isinstance(clip_ev, dict) else None
    token = None
    for ev in events.values():
        if isinstance(ev, dict) and ev.get("eventId"):
            token = ev["eventId"]
            break
    if preview or token:
        out["has_image"] = True
        out["media"] = {"event_token": token, "preview_url": preview}  # NEVER log this
    return out


def redact(obj) -> str:
    """Safe string form for logs: drops sensitive keys at any depth."""
    def scrub(o):
        if isinstance(o, dict):
            return {k: ("<redacted>" if k in _SENSITIVE_KEYS else scrub(v)) for k, v in o.items()}
        if isinstance(o, list):
            return [scrub(x) for x in o]
        return o
    return json.dumps(scrub(obj), ensure_ascii=False)


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)


# --- daemon (thin; creds supplied at runtime, not needed for tests) -------
def handle(sdm_event, seen, notifier=None, snapshot_fetch=None) -> dict:
    """Process one event and (optionally) notify. notifier/snapshot_fetch are injected
    so this is testable and so the Pub/Sub/auth layer stays out of the core."""
    r = summarize_event(sdm_event, seen=seen)
    if r["action"] in ("bad", "ignore", "duplicate"):
        log(f"skip {r['action']} key={r['key']}")
        return r
    log(f"{r['action']} {redact(r['notify'])}")       # notify is already redacted-safe
    if notifier:
        img = None
        if SNAPSHOT_OPT_IN and r["has_image"] and snapshot_fetch:
            try:
                img = snapshot_fetch(r["media"])       # uses the token internally; never logged
            except Exception as e:
                log(f"snapshot failed: {type(e).__name__}")   # no detail (may hold a URL)
        notifier(r["notify"], image=img)
    return r


def main():  # pragma: no cover - requires live Pub/Sub creds
    """Template: pull from the subscription and hand each decoded SDM event to handle().
    Supply a pull function (google-cloud-pubsub or REST + ADC) and a Telegram notifier."""
    raise SystemExit("Configure a Pub/Sub puller + Telegram notifier before running "
                     "(see doorbell/SETUP.md §G). The core is summarize_event/handle.")


if __name__ == "__main__":
    main()
