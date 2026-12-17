"""On-demand live data for the Anker stations (2026-12-17).

The Anker app's "realtime" request makes a station stream live values; asking all the time keeps Anker's cloud
and the station busy for nothing. So anker_reader.py asks often only while a screen actually shows the stations,
and otherwise takes a short snapshot every few minutes (still fresh enough for the low-battery alerts).

A screen says "I'm showing stations" by writing {"at": <epoch>, "by": "..."} to one of:
  stations_wanted.json        written on the server (Telegram /stations, Mini App, Hub page); the mirror brings it home
  stations_wanted.local.json  written on the Mac (menu bar app, hubcast)
Either counts for WANTED_FOR seconds. No dependencies: anker_reader.py runs on its own Python.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

WANTED = "stations_wanted.json"
WANTED_LOCAL = "stations_wanted.local.json"
WANTED_FOR = 90          # seconds a mark counts
MARK_EVERY = 10          # don't rewrite the file more often


def mark(folder: Path, by: str, local: bool = False, now: float | None = None) -> bool:
    """Say a screen shows the stations now. Returns True if the file was written."""
    now = now or time.time()
    p = Path(folder) / (WANTED_LOCAL if local else WANTED)
    try:
        if p.exists() and now - (json.loads(p.read_text()).get("at") or 0) < MARK_EVERY:
            return False
    except (OSError, ValueError):
        pass
    try:
        tmp = p.with_name("." + p.name + ".tmp")
        tmp.write_text(json.dumps({"at": now, "by": str(by)[:40]}))
        os.replace(tmp, p)
        return True
    except OSError:
        return False


def wanted_at(folder: Path) -> float:
    best = 0.0
    for name in (WANTED, WANTED_LOCAL):
        try:
            best = max(best, float(json.loads((Path(folder) / name).read_text()).get("at") or 0))
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    return best


def plan(folder: Path, now: float, last_trigger: float, was_fast: bool,
         fast: int = 60, slow: int = 480, burst: int = 90) -> tuple[bool, int, bool]:
    """(send a realtime request now?, its timeout in s, fast mode?).
    Fast (a screen is looking): ask every `fast` s for fast+60 s, so values stream without gaps.
    Slow: ask every `slow` s for a `burst` of a few readings; `slow` stays under the 10 min staleness limit
    of stations.py, so low-battery alerts keep working. Switching to fast asks at once."""
    is_fast = now - wanted_at(folder) < WANTED_FOR
    every = fast if is_fast else slow
    due = (is_fast and not was_fast) or now - last_trigger >= every
    return due, (fast + 60 if is_fast else burst), is_fast
