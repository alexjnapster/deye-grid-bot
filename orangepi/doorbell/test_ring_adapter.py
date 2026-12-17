#!/usr/bin/env python3
"""Tests for the Nest doorbell ring adapter. Run: python3 test_ring_adapter.py
Exit 0 = all pass, 1 = failure. No network, no creds.
"""
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ring_adapter as ra  # noqa: E402

FAILS = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILS.append(name)


def load(name):
    with open(os.path.join(HERE, "fixtures", name)) as f:
        return json.load(f)


RING = load("ring.json")
CLIP = load("clip.json")
SENSITIVE = ["MEDIA-TOKEN-xyz-sensitive", "SECRET-PREVIEW-URL", "AVPHwUID-sensitive",
             "SESSION-abc", "enterprises/proj-uuid", "DEVICE-UUID"]

# 1) a ring is detected and produces a card + notify
seen = {}
r = ra.summarize_event(RING, now=1000.0, seen=seen)
check("ring detected", r["action"] == "ring")
check("ring has card", r["card"] and r["card"]["event"] == "ring")
check("ring has notify", r["notify"] and "двері" in r["notify"]["title"])
check("timestamp parsed", isinstance(r["at"], float) and r["at"] > 0)

# 2) NO secrets in the card or notify (the safe-to-send/log payloads)
blob = json.dumps(r["card"], ensure_ascii=False) + json.dumps(r["notify"], ensure_ascii=False)
check("no secrets in card/notify", not any(s in blob for s in SENSITIVE))
# the media token/url DO live in the sensitive 'media' field (used internally, never logged)
check("media token captured separately", r["media"] and r["media"]["event_token"] == "MEDIA-TOKEN-xyz-sensitive")

# 3) redact() scrubs sensitive keys for logging
logged = ra.redact({"eventId": "MEDIA-TOKEN-xyz-sensitive", "ok": 1,
                     "nested": {"previewUrl": "SECRET-PREVIEW-URL"}})
check("redact removes event token", "MEDIA-TOKEN-xyz-sensitive" not in logged)
check("redact removes preview url", "SECRET-PREVIEW-URL" not in logged)
check("redact keeps safe fields", '"ok": 1' in logged)

# 4) dedup: same press (same eventSessionId) does NOT fire twice — even the ClipPreview that
#    arrives a second later for the same session is a duplicate, not a new notification.
dup = ra.summarize_event(RING, now=1001.0, seen=seen)       # redelivery of the chime
check("redelivered ring is duplicate", dup["action"] == "duplicate")
clip_same = ra.summarize_event(CLIP, now=1002.0, seen=seen)  # clip of the SAME press
check("clip of same press is duplicate", clip_same["action"] == "duplicate")

# 5) expiry: after the TTL the same key may fire again (but a restart with empty 'seen'
#    must not replay — that's covered because 'seen' starts empty each process)
seen2 = {}
ra.summarize_event(RING, now=2000.0, seen=seen2, ttl=600)
later = ra.summarize_event(RING, now=2000.0 + 601, seen=seen2, ttl=600)
check("fires again after TTL", later["action"] == "ring")

# 6) classification: a standalone motion / person event
motion = {"eventId": "m1", "timestamp": "2026-12-17T10:20:00Z", "resourceUpdate":
          {"events": {ra.MOTION: {"eventSessionId": "S2"}}}}
person = {"eventId": "p1", "timestamp": "2026-12-17T10:21:00Z", "resourceUpdate":
          {"events": {ra.PERSON: {"eventSessionId": "S3"}}}}
check("motion classified", ra.summarize_event(motion, now=3000.0, seen={})["action"] == "motion")
check("person classified", ra.summarize_event(person, now=3000.0, seen={})["action"] == "person")

# 7) malformed / empty -> handled, never crashes
check("non-dict -> bad", ra.summarize_event([1, 2], now=1.0, seen={})["action"] == "bad")
check("no events -> ignore", ra.summarize_event({"resourceUpdate": {}}, now=1.0, seen={})["action"] == "ignore")
bad_ts = {"timestamp": "not-a-date", "resourceUpdate": {"events": {ra.CHIME: {"eventSessionId": "S9"}}}}
r_bad = ra.summarize_event(bad_ts, now=1.0, seen={})
check("bad timestamp still rings", r_bad["action"] == "ring")
check("bad timestamp -> at None", r_bad["at"] is None)

# 8) show the ring even if image missing/invalid
no_img = {"eventId": "x", "timestamp": "2026-12-17T10:30:00Z",
          "resourceUpdate": {"events": {ra.CHIME: {"eventSessionId": "S10"}}}}
r_ni = ra.summarize_event(no_img, now=4000.0, seen={})
check("rings with no image", r_ni["action"] == "ring" and r_ni["has_image"] is False)

# 9) handle(): notifier gets the redacted payload; snapshot stays opt-in
sent = []
ra.SNAPSHOT_OPT_IN = False
ra.handle(RING, seen={}, notifier=lambda n, image=None: sent.append((n, image)))
check("handle notifies on ring", len(sent) == 1 and sent[0][1] is None)
check("handle payload has no secrets", not any(s in json.dumps(sent[0][0], ensure_ascii=False) for s in SENSITIVE))

# 10) adapter source imports no telegram/http client in code (only in comments)
src = open(os.path.join(HERE, "ring_adapter.py")).read()
imports = [l for l in src.splitlines() if l.strip().startswith(("import ", "from "))]
for mod in ("telegram", "httpx", "requests", "google"):
    hit = any(re.match(rf"\s*(?:import|from)\s+{re.escape(mod)}(?:\.|\s|$)", l) for l in imports)
    check(f"core does not hard-import {mod!r}", not hit)

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: " + ", ".join(FAILS))
    sys.exit(1)
print("all ring-adapter tests passed")
