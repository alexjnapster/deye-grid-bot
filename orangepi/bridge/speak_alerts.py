#!/usr/bin/env python3
"""Bridge B - speak the bot's alerts on your Google / Chromecast speakers.

Watches the bot's live.json and, on the transitions the bot already detects
(grid on<->off, air-raid start/stop, battery crossing a low threshold), casts a
short spoken message to your Google speakers via pychromecast. Read-only: it never
touches the inverter and never talks to Telegram.

It is DECOUPLED from bot.py on purpose - it only reads live.json - so it can't
destabilise the main bot and can be turned off independently.

Config (all via .env / environment, all optional):
  SPEAK_ENABLED=1                     master switch (default on if the service runs)
  SPEAK_SPEAKERS=Кухня,Вітальня       friendly names of cast devices; empty = all found
  SPEAK_LANG=uk                       TTS language
  SPEAK_VOLUME=0.6                     set this volume before speaking (0.0-1.0); blank = leave as is
  SPEAK_QUIET=23:00-07:00             quiet window (local time); alerts are skipped inside it
  SPEAK_EVENTS=grid,air,battery       which event families to announce
  SPEAK_BATTERY_LEVELS=30,15          speak when SOC drops through these (during an outage)
  SPEAK_MIN_INTERVAL=20               min seconds between any two spoken messages
  SPEAK_POLL_SECONDS=10               how often to read live.json
  SPEAK_TTS=google                    google = Google Translate TTS URL (needs internet)
  LIVE_JSON=/opt/deye-grid-bot/live.json
  SPEAK_STATE=/opt/deye-grid-bot/speak_alerts.state   remembers last state across restarts

Messages are short, Ukrainian by default, and overridable (see PHRASES below).
Note on TTS: the default uses Google Translate's public TTS endpoint; the speaker
fetches the audio itself over the internet. If you want fully offline TTS, pre-render
mp3s and serve them from the box - see the note at the bottom of orangepi/BRIDGE.md.
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.parse
from datetime import datetime

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("deye-speak")

LIVE_JSON = os.environ.get("LIVE_JSON", "/opt/deye-grid-bot/live.json")
STATE_FILE = os.environ.get("SPEAK_STATE", "/opt/deye-grid-bot/speak_alerts.state")
LANG = os.environ.get("SPEAK_LANG", "uk")
VOLUME = os.environ.get("SPEAK_VOLUME", "").strip()
POLL = int(os.environ.get("SPEAK_POLL_SECONDS", "10"))
MIN_INTERVAL = int(os.environ.get("SPEAK_MIN_INTERVAL", "20"))
EVENTS = set(e.strip() for e in os.environ.get("SPEAK_EVENTS", "grid,air,battery").split(",") if e.strip())
SPEAKERS = [s.strip() for s in os.environ.get("SPEAK_SPEAKERS", "").split(",") if s.strip()]
BATTERY_LEVELS = sorted((int(x) for x in os.environ.get("SPEAK_BATTERY_LEVELS", "30,15").split(",") if x.strip()),
                        reverse=True)
QUIET = os.environ.get("SPEAK_QUIET", "").strip()

# Phrases - override any with SPEAK_MSG_<KEY> in .env (e.g. SPEAK_MSG_GRID_OFF="...").
PHRASES = {
    "grid_off": "Увага. Світло зникло.",
    "grid_on": "Світло з'явилося.",
    "air_on": "Увага. Повітряна тривога.",
    "air_off": "Відбій тривоги.",
    "battery": "Батарея {soc} відсотків.",
}
for key in list(PHRASES):
    PHRASES[key] = os.environ.get("SPEAK_MSG_" + key.upper(), PHRASES[key])


def read_live() -> dict:
    try:
        with open(LIVE_JSON) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load_state() -> dict:
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def in_quiet_hours(now: datetime) -> bool:
    if not QUIET or "-" not in QUIET:
        return False
    try:
        a, b = QUIET.split("-", 1)
        start = datetime.strptime(a.strip(), "%H:%M").time()
        end = datetime.strptime(b.strip(), "%H:%M").time()
    except ValueError:
        return False
    t = now.time()
    return start <= t < end if start <= end else (t >= start or t < end)


def tts_url(text: str) -> str:
    q = urllib.parse.urlencode({"ie": "UTF-8", "client": "tw-ob", "tl": LANG, "q": text[:195]})
    return "https://translate.google.com/translate_tts?" + q


# ---- casting -------------------------------------------------------------
_browser = None
_casts: dict = {}


def _discover():
    """Discover cast devices once and keep them. Lazy so the import failing never
    crashes the whole daemon."""
    global _browser, _casts
    import pychromecast  # imported lazily
    if _browser is not None:
        return
    if SPEAKERS:
        chromecasts, _browser = pychromecast.get_listed_chromecasts(friendly_names=SPEAKERS)
    else:
        chromecasts, _browser = pychromecast.get_chromecasts()
    for cc in chromecasts:
        _casts[cc.name] = cc
    log.info("discovered %d cast device(s): %s", len(_casts), ", ".join(_casts) or "(none)")


def speak(text: str) -> None:
    try:
        _discover()
    except Exception as e:  # pychromecast missing or discovery failed
        log.warning("cast discovery failed: %s", e)
        return
    if not _casts:
        log.warning("no cast devices found; cannot speak %r", text)
        return
    url = tts_url(text)
    for name, cc in list(_casts.items()):
        try:
            cc.wait(timeout=10)
            if VOLUME:
                try:
                    cc.set_volume(max(0.0, min(1.0, float(VOLUME))))
                except (ValueError, Exception):
                    pass
            mc = cc.media_controller
            mc.play_media(url, "audio/mp3")
            mc.block_until_active(timeout=10)
            log.info("spoke on %s: %s", name, text)
        except Exception as e:
            log.warning("could not speak on %s: %s", name, e)


# ---- event loop ----------------------------------------------------------
def battery_crossed(prev_soc, soc) -> int | None:
    """Return the level just crossed downward (e.g. 30, 15), else None."""
    if not isinstance(prev_soc, (int, float)) or not isinstance(soc, (int, float)):
        return None
    for lvl in BATTERY_LEVELS:
        if prev_soc > lvl >= soc:
            return lvl
    return None


def main():
    if os.environ.get("SPEAK_ENABLED", "1") not in ("1", "true", "yes", "on"):
        log.info("SPEAK_ENABLED is off; idling.")
        while True:
            time.sleep(3600)

    state = load_state()
    last_spoken = 0.0
    log.info("speak_alerts started (events=%s speakers=%s quiet=%s)",
             ",".join(sorted(EVENTS)) or "-", ",".join(SPEAKERS) or "all", QUIET or "-")

    while True:
        time.sleep(POLL)
        data = read_live()
        if not data:
            continue
        now = datetime.now()
        pending = []  # (text,)

        grid = data.get("grid")
        air = data.get("air_alert") or {}
        air_active = bool(air.get("active")) if isinstance(air, dict) else bool(air)
        soc = data.get("soc")

        if "grid" in EVENTS and grid in ("on", "off") and state.get("grid") not in (None, grid):
            pending.append(PHRASES["grid_off"] if grid == "off" else PHRASES["grid_on"])
        if "air" in EVENTS and state.get("air") is not None and air_active != state["air"]:
            pending.append(PHRASES["air_on"] if air_active else PHRASES["air_off"])
        if "battery" in EVENTS and grid == "off":
            lvl = battery_crossed(state.get("soc"), soc)
            if lvl is not None:
                pending.append(PHRASES["battery"].format(soc=lvl))

        # update remembered state regardless of whether we speak
        if grid in ("on", "off"):
            state["grid"] = grid
        state["air"] = air_active
        if isinstance(soc, (int, float)):
            state["soc"] = soc
        save_state(state)

        if pending and not in_quiet_hours(now):
            for text in pending:
                if time.time() - last_spoken < MIN_INTERVAL:
                    time.sleep(MIN_INTERVAL)
                speak(text)
                last_spoken = time.time()
        elif pending:
            log.info("quiet hours: skipped %s", " | ".join(pending))


if __name__ == "__main__":
    main()
