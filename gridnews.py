"""Emergency outage news (user 2026-12-14): Ukrenergo's channel, and any other public Telegram
channels in GRID_NEWS_CHANNELS. Finds posts about emergency cuts (ГАВ, аварійні відключення) or
tomorrow's schedules that concern the owner's region. Pure text rules, no AI, so it is fast and
never invents anything."""
from __future__ import annotations

import re

EMERG = re.compile(r"аварійн\w*\s+(відключ|графік)|\bГАВ\b|екстрен\w*\s+відключ|emergency (power )?outage", re.I)
PLAN = re.compile(r"(графік\w*\s+погодинн\w*\s+відключ|\bГПВ\b|обмежен\w*\s+потужност\w*|\bГОП\b)", re.I)
ALL = re.compile(r"(в|у)с(іх|ій)\s+(регіон|област|україн)|більшост\w*\s+регіон|по всій", re.I)
CANCEL = re.compile(r"(скасован|відмінен|завершен|припинен)\w*", re.I)


def region_re(region: str) -> re.Pattern:
    stem = {"дніпропетровська": r"дніпр(опетровськ|о\b|і\b|а\b|ов)\w*|дніпропетровщин\w*"}.get(region.lower(), re.escape(region[:6]))
    return re.compile(stem, re.I)


def classify(text: str, region: str = "дніпропетровська") -> dict | None:
    """{"kind": "emergency"|"emergency_end"|"plan", "scope": "region"|"all", "summary": first lines} or None."""
    t = " ".join((text or "").split())
    if not t:
        return None
    here = bool(region_re(region).search(t))
    every = bool(ALL.search(t))
    if not (here or every):
        return None
    if EMERG.search(t):
        kind = "emergency_end" if CANCEL.search(t) else "emergency"
    elif PLAN.search(t):
        kind = "plan"
    else:
        return None
    first = re.split(r"(?<=[.!?])\s+", t)
    return {"kind": kind, "scope": "region" if here else "all", "summary": " ".join(first[:2])[:400]}
