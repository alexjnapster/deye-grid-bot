#!/usr/bin/env python3
"""Nest doorbell → Telegram sender.

Pulls Google SDM events from a Pub/Sub **pull** subscription and sends a redacted
"someone's at the door" notification to the owner's Telegram chat, reusing the
existing bot.  SEND-ONLY on Telegram (no getUpdates / no polling) so it never
conflicts with the primary bot.  The ring logic lives in ring_adapter.summarize_event;
this file is the thin auth/transport layer around it.

Photo: a battery Nest doorbell has no still-image API, so when the event's
CameraClipPreview arrives (same session as the chime) we download its short preview
clip and send its first frame as a photo.  The preview URL is used only to fetch
bytes and is never logged.

Never logs: the bot token, SDM media tokens / preview URLs, or message bodies.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid
import urllib.parse
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ring_adapter as ra  # summarize_event, redact, log, DOORBELL_NAME

# --- config (env, with sane defaults) -------------------------------------
PROJECT = os.environ.get("GCP_PROJECT", "mapsforapp-385012")
SUBSCRIPTION = os.environ.get("PUBSUB_SUBSCRIPTION", "nest-sdm-events-sub")
DEYE_ENV = os.environ.get("DEYE_ENV", "/Users/rodichev/Developer/deye-grid-bot/.env")
DEYE_STATE = os.environ.get("DEYE_STATE", "/Users/rodichev/Developer/deye-grid-bot/state.json")
MAX_AGE = int(os.environ.get("RING_MAX_AGE", "180"))  # drop events older than this (backlog / restart)
SEND_KINDS = set(x.strip() for x in os.environ.get("RING_KINDS", "ring").split(",") if x.strip())
SNAPSHOT = os.environ.get("RING_SNAPSHOT", "0") == "1"
PREVIEW_WINDOW = int(os.environ.get("RING_PREVIEW_WINDOW", "120"))  # link a clip to a ring within N s
FFMPEG = os.environ.get("FFMPEG", "/opt/homebrew/bin/ffmpeg")
TMPDIR = os.environ.get("RING_TMPDIR", "/Users/rodichev/.config/ring-adapter/tmp")

CLIP = "sdm.devices.events.CameraClipPreview.ClipPreview"


def _load_env(path: str) -> dict:
    out = {}
    try:
        for line in open(path):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return out


def _recipients() -> list:
    ids = [x for x in re.split(r"[\s,]+", os.environ.get("RING_CHAT_IDS", "").strip()) if x]
    if ids:
        return ids
    try:
        d = json.load(open(DEYE_STATE))
        owners = d.get("owners") or []
        return [str(i) for i in owners]
    except Exception:
        return []


_ENV = _load_env(DEYE_ENV)
BOT_TOKEN = _ENV.get("TELEGRAM_BOT_TOKEN", "")
CHAT_IDS = _recipients()
_SEEN: dict = {}          # per-press dedup for the text ring (ring_adapter owns the values)
_RUNG: dict = {}          # session_id -> expiry: sessions that chimed (eligible for a photo)
_PHOTO_SENT: dict = {}    # session_id -> expiry: sessions whose photo we already sent
_COUNT = 0               # messages received since start (debug)


def _prune(now: float) -> None:
    for d in (_RUNG, _PHOTO_SENT):
        for k in [k for k, exp in d.items() if exp <= now]:
            del d[k]


def _api(method: str, data: bytes, content_type: str):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    req = urllib.request.Request(url, data=data)
    req.add_header("Content-Type", content_type)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


TELEGRAM_ON = os.environ.get("RING_TELEGRAM", "1") != "0"   # 0 once the Pi path (pi_door.py -> bot) is live


def telegram_send(text: str, silent: bool = False) -> None:
    if not TELEGRAM_ON:
        ra.log("telegram off (RING_TELEGRAM=0): the Pi path sends")
        return
    if not BOT_TOKEN or not CHAT_IDS:
        ra.log("telegram: no token or no recipients; skip")
        return
    for cid in CHAT_IDS:
        body = urllib.parse.urlencode(
            {"chat_id": cid, "text": text, "disable_notification": "true" if silent else "false"}
        ).encode()
        try:
            ok = _api("sendMessage", body, "application/x-www-form-urlencoded").get("ok")
            ra.log(f"telegram sent ok={ok} to …{str(cid)[-2:]}")
        except urllib.error.HTTPError as e:
            ra.log(f"telegram HTTP {e.code}")  # no body: it can echo the text back
        except Exception as e:
            ra.log(f"telegram send failed: {type(e).__name__}")


def _multipart(fields: dict, file_field: str, filename: str, filebytes: bytes) -> tuple:
    boundary = "----ring" + uuid.uuid4().hex
    nl = b"\r\n"
    buf = []
    for k, v in fields.items():
        buf.append(("--" + boundary).encode())
        buf.append(f'Content-Disposition: form-data; name="{k}"'.encode())
        buf.append(b"")
        buf.append(str(v).encode())
    buf.append(("--" + boundary).encode())
    buf.append(f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"'.encode())
    buf.append(b"Content-Type: image/jpeg")
    buf.append(b"")
    buf.append(filebytes)
    buf.append(("--" + boundary + "--").encode())
    buf.append(b"")
    return nl.join(buf), f"multipart/form-data; boundary={boundary}"


def telegram_send_photo(jpeg: bytes, caption: str, silent: bool = True) -> bool:
    if not TELEGRAM_ON or not BOT_TOKEN or not CHAT_IDS:
        return False
    sent_any = False
    for cid in CHAT_IDS:
        body, ctype = _multipart(
            {"chat_id": cid, "caption": caption, "disable_notification": "true" if silent else "false"},
            "photo", "door.jpg", jpeg,
        )
        try:
            ok = _api("sendPhoto", body, ctype).get("ok")
            ra.log(f"telegram photo ok={ok} to …{str(cid)[-2:]}")
            sent_any = sent_any or bool(ok)
        except urllib.error.HTTPError as e:
            ra.log(f"telegram photo HTTP {e.code}")
        except Exception as e:
            ra.log(f"telegram photo failed: {type(e).__name__}")
    return sent_any


def _frame_from_preview(url: str) -> bytes | None:
    """Download the short preview clip and return a JPEG of a frame. URL never logged."""
    tag = uuid.uuid4().hex[:8]
    mp4 = os.path.join(TMPDIR, f"c_{tag}.mp4")
    jpg = os.path.join(TMPDIR, f"c_{tag}.jpg")
    try:
        os.makedirs(TMPDIR, exist_ok=True)
        with urllib.request.urlopen(url, timeout=20) as r:
            data = r.read()
        with open(mp4, "wb") as f:
            f.write(data)
        # grab a frame ~0.8s in (skips the first dark/keyframe); fall back to the very first frame
        cmd = [FFMPEG, "-nostdin", "-loglevel", "error", "-ss", "0.8", "-i", mp4,
               "-frames:v", "1", "-q:v", "3", "-y", jpg]
        if subprocess.run(cmd, timeout=25).returncode != 0 or not os.path.exists(jpg):
            cmd = [FFMPEG, "-nostdin", "-loglevel", "error", "-i", mp4,
                   "-frames:v", "1", "-q:v", "3", "-y", jpg]
            subprocess.run(cmd, timeout=25)
        if os.path.exists(jpg) and os.path.getsize(jpg) > 0:
            with open(jpg, "rb") as f:
                return f.read()
    except Exception as e:
        ra.log(f"preview frame failed: {type(e).__name__}")
    finally:
        for p in (mp4, jpg):
            try:
                os.remove(p)
            except OSError:
                pass
    return None


def _session_of(events: dict) -> str | None:
    for ev in events.values():
        if isinstance(ev, dict) and ev.get("eventSessionId"):
            return ev["eventSessionId"]
    return None


def on_message(message) -> None:
    now = time.time()
    _prune(now)
    try:
        event = json.loads(message.data.decode("utf-8"))
    except Exception as e:
        ra.log(f"bad message: {type(e).__name__}")
        message.ack()
        return

    events = (event.get("resourceUpdate") or {}).get("events") or {}
    session = _session_of(events) if isinstance(events, dict) else None
    global _COUNT
    _COUNT += 1   # debug: every message, kinds only (no ids, no URLs), so "nothing arrives" is provable
    kinds = ",".join(k.rsplit(".", 1)[-1] for k in events) if isinstance(events, dict) and events else \
        ("traits" if (event.get("resourceUpdate") or {}).get("traits") else "relation" if event.get("relationUpdate") else "other")
    ra.log(f"msg #{_COUNT} {kinds}")

    # --- 1) the instant text ring (ring_adapter does classification + per-press dedup) ---
    r = ra.summarize_event(event, seen=_SEEN)
    act = r["action"]
    if act in ("ring", "person", "motion", "clip") and act in SEND_KINDS:
        at = r.get("at")
        if at is not None and (now - at) > MAX_AGE:
            ra.log(f"skip stale {act} age={int(now-at)}s")
        else:
            title = (r.get("notify") or {}).get("title") or f"🔔 {ra.DOORBELL_NAME}"
            ra.log(f"RING {act} -> telegram")
            telegram_send(title)
            if session:
                _RUNG[session] = now + PREVIEW_WINDOW   # this press may get a photo when its clip lands
    elif act not in ("ring", "duplicate", "bad", "ignore") and act not in SEND_KINDS:
        # a skipped signal must not hold the per-press dedup against a kind we DO send
        k = r.get("key")
        if k:
            _SEEN.pop(k, None)

    # --- 2) the photo: when this press's preview clip arrives, send a frame ---
    if SNAPSHOT and isinstance(events, dict) and CLIP in events and session:
        if session in _RUNG and session not in _PHOTO_SENT and (now - r.get("at", now) <= MAX_AGE if r.get("at") else True):
            url = events[CLIP].get("previewUrl") if isinstance(events[CLIP], dict) else None
            if url:
                _PHOTO_SENT[session] = now + 600  # mark first so redelivery can't double-send
                jpeg = _frame_from_preview(url)
                if jpeg:
                    telegram_send_photo(jpeg, f"🔔 {ra.DOORBELL_NAME}", silent=True)
                else:
                    _PHOTO_SENT.pop(session, None)  # let a retry try again

    message.ack()


def main():  # pragma: no cover - needs live Pub/Sub creds
    from google.cloud import pubsub_v1

    sub = pubsub_v1.SubscriberClient()
    path = sub.subscription_path(PROJECT, SUBSCRIPTION)
    ra.log(
        f"ring_run start sub={SUBSCRIPTION} recipients={len(CHAT_IDS)} "
        f"kinds={sorted(SEND_KINDS)} snapshot={'on' if SNAPSHOT else 'off'} "
        f"max_age={MAX_AGE}s token={'yes' if BOT_TOKEN else 'MISSING'} telegram={'on' if TELEGRAM_ON else 'off'}"
    )
    future = sub.subscribe(path, callback=on_message)
    try:
        future.result()
    except KeyboardInterrupt:
        future.cancel()
        future.result()


if __name__ == "__main__":
    main()
