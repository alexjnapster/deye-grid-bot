"""Planned outage schedule (ГПВ) from the public Telegram channel of the
power company, e.g. https://t.me/s/cek_info.

The channel posts the whole day's schedule as text:

    ... 12 ГРУДНЯ з 00:00 до 24:00 застосовуватимуться відключення наступних черг:
    🔹 Черга 1.1
    03:00-10:00
    13:30-20:30
    ...

A later full post for the same date replaces the earlier one. Short notices
("зміни в ГПВ 11 ГРУДНЯ ... черга 4.1 подовжена до 20:00") and emergency
outage posts ("ЕКСТРЕНІ АВАРІЙНІ ВІДКЛЮЧЕННЯ") cannot be turned into times,
so they are passed on as text when they concern our queue or city.
"""
from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

MONTHS = {"СІЧНЯ": 1, "ЛЮТОГО": 2, "БЕРЕЗНЯ": 3, "КВІТНЯ": 4, "ТРАВНЯ": 5, "ЧЕРВНЯ": 6, "ЛИПНЯ": 7,
          "СЕРПНЯ": 8, "ВЕРЕСНЯ": 9, "ЖОВТНЯ": 10, "ЛИСТОПАДА": 11, "ГРУДНЯ": 12}
MONTH_NAMES_UK = ["", "січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня",
                  "вересня", "жовтня", "листопада", "грудня"]
DATE_RE = re.compile(r"(\d{1,2})\s+(" + "|".join(MONTHS) + r")", re.IGNORECASE)
RANGE_RE = re.compile(r"(\d{1,2}):(\d{2})\s*[-–—]\s*(\d{1,2}):(\d{2})")
MSG_RE = re.compile(r'<div class="tgme_widget_message [^"]*"[^>]*data-post="[^"/]+/(\d+)"')


@dataclass
class Post:
    id: int
    posted: datetime | None
    text: str


@dataclass
class Notice:
    post_id: int
    text: str


@dataclass
class Emergency:
    post_id: int
    posted: float | None
    city: str          # '' = whole region, else lower-case city name, e.g. 'дніпро'
    active: bool       # True: emergency outages applied, schedules don't work; False: cancelled


CITY_RE = re.compile(r"\bм\.\s*([А-ЯІЇЄҐа-яіїєґ'’ʼ\- ]{3,30}?)\s*(?:[!‼️,.\n]|$)")


def norm_city(name: str) -> str:
    return re.sub(r"[^а-яіїєґa-z\- ]", "", (name or "").lower()).strip()


def city_matches(city: str, wanted: str) -> bool:
    """'' (region-wide) always matches; otherwise compare the first 5 letters
    so 'Дніпро' matches 'ДНІПРІ' or 'м.Дніпро'."""
    if not city or not wanted:
        return True
    a, b = norm_city(city), norm_city(wanted)
    return a[:5] == b[:5]


@dataclass
class ParseResult:
    days: dict[str, list[tuple[int, int]]] = field(default_factory=dict)  # 'YYYY-MM-DD' -> [(start_min, end_min)]
    day_posts: dict[str, int] = field(default_factory=dict)
    notices: list[Notice] = field(default_factory=list)
    emergencies: list[Emergency] = field(default_factory=list)
    bad_days: dict[str, str] = field(default_factory=dict)   # 'YYYY-MM-DD' -> why the parsed plan looks wrong
    bad_posts: dict[str, int] = field(default_factory=dict)
    posts_seen: int | None = None        # parse_posts sets it; 0 = the page had no posts at all


def implausible(raw: list[tuple[str, str, str, str]]) -> str | None:
    """Why the parsed ranges of one day can't be right, or None. Keeps a garbled or half-edited post from
    replacing a good plan (2026-12-17)."""
    if not raw:
        return "no ranges"
    if len(raw) > 12:
        return f"{len(raw)} ranges"
    ranges = []
    for a, b, c, e in raw:
        h1, m1, h2, m2 = int(a), int(b), int(c), int(e)
        if h1 > 24 or h2 > 24 or m1 > 59 or m2 > 59 or (h1 == 24 and m1) or (h2 == 24 and m2):
            return f"bad time {a}:{b}-{c}:{e}"
        s0, e0 = h1 * 60 + m1, h2 * 60 + m2
        if e0 <= s0:
            return f"backwards range {a}:{b}-{c}:{e}"
        if e0 - s0 < 10:
            return f"{e0 - s0} min range"
        ranges.append((s0, e0))
    ranges.sort()
    if any(ranges[i][0] < ranges[i - 1][1] for i in range(1, len(ranges))):
        return "overlapping ranges"
    return None


def _clean(fragment: str) -> str:
    fragment = re.sub(r"<br\s*/?>", "\n", fragment)
    fragment = re.sub(r"<i class=\"emoji\"[^>]*><b>(.*?)</b></i>", r"\1", fragment)
    fragment = re.sub(r"<[^>]+>", "", fragment)
    return html.unescape(fragment).replace("\xa0", " ").strip()


def parse_page(page: str) -> list[Post]:
    """Messages from a t.me/s/<channel> page, oldest first."""
    posts = []
    starts = [(m.start(), int(m.group(1))) for m in MSG_RE.finditer(page)]
    for i, (pos, pid) in enumerate(starts):
        chunk = page[pos: starts[i + 1][0] if i + 1 < len(starts) else len(page)]
        m = re.search(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', chunk, re.S)
        if not m:
            continue  # photo-only post
        t = re.search(r'<time[^>]*datetime="([^"]+)"', chunk)
        posted = None
        if t:
            try:
                posted = datetime.fromisoformat(t.group(1))
            except ValueError:
                pass
        posts.append(Post(pid, posted, _clean(m.group(1))))
    posts.sort(key=lambda p: p.id)
    return posts


def _post_date(text: str, posted: datetime | None, tz: ZoneInfo) -> date | None:
    m = DATE_RE.search(text)
    if not m:
        return None
    day, month = int(m.group(1)), MONTHS[m.group(2).upper()]
    ref = (posted or datetime.now(tz)).astimezone(tz)
    year = ref.year
    if month < ref.month - 6:
        year += 1
    elif month > ref.month + 6:
        year -= 1
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _minutes(h: str, m: str) -> int:
    return min(24 * 60, int(h) * 60 + int(m))


def parse_posts(posts: list[Post], queue: str, tz: ZoneInfo, city: str = "") -> ParseResult:
    res = ParseResult(posts_seen=len(posts))
    q = re.escape(queue)
    block_re = re.compile(r"Черга\s*" + q + r"(?![\d.])\s*:?\s*\n((?:[^\n]*\d{1,2}:\d{2}\s*[-–—]\s*\d{1,2}:\d{2}[^\n]*\n?)+)",
                          re.IGNORECASE)
    for p in posts:
        text = p.text
        if "черга" in text.lower() and "Черга" in text and block_re.search(text):
            d = _post_date(text, p.posted, tz)
            m = block_re.search(text)
            if d and m:
                raw = RANGE_RE.findall(m.group(1))
                why = implausible(raw)
                if why:
                    res.bad_days[d.isoformat()] = why     # keep the last good plan for this day
                    res.bad_posts[d.isoformat()] = p.id
                    continue
                ranges = [(_minutes(a, b), _minutes(c, e)) for a, b, c, e in raw]
                res.days[d.isoformat()] = sorted(r for r in ranges if r[1] > r[0])
                res.day_posts[d.isoformat()] = p.id
                res.bad_days.pop(d.isoformat(), None)     # a later good post fixes an earlier garbled one
                res.bad_posts.pop(d.isoformat(), None)
                continue
        low = text.lower()
        if ("екстрен" in low or "аварійн" in low) and "відключен" in low and ("скасов" in low or "застосов" in low):
            m = CITY_RE.search(text)
            res.emergencies.append(Emergency(p.id, p.posted.timestamp() if p.posted else None,
                                             norm_city(m.group(1)) if m else "", "скасов" not in low))
            continue
        about_queue = re.search(r"(?<![\d.])" + q + r"(?![\d])", text) is not None
        is_change = "змін" in low and ("гпв" in low or "графік" in low)
        is_emergency = "екстрені" in low or "аварійні відключення" in low or "графіки погодинних" in low
        city_ok = not city or city.lower() in low or not re.search(r"\bм\.\s*\w|мешканці", low)
        if (is_change and about_queue) or (is_emergency and city_ok):
            res.notices.append(Notice(p.id, text))
    return res


def invert(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Off ranges -> on ranges within the day."""
    out, cur = [], 0
    for a, b in sorted(ranges):
        if a > cur:
            out.append((cur, a))
        cur = max(cur, b)
    if cur < 24 * 60:
        out.append((cur, 24 * 60))
    return out


def fmt_range(r: tuple[int, int]) -> str:
    return f"{r[0] // 60:02d}:{r[0] % 60:02d}–{r[1] // 60:02d}:{r[1] % 60:02d}"


def day_label(iso: str, lang: str = "uk") -> str:
    d = date.fromisoformat(iso)
    return f"{d.day} {MONTH_NAMES_UK[d.month]}" if lang == "uk" else d.strftime("%d %b")


class ScheduleStore:
    """Known schedules and the last post already handled, kept on disk."""

    def __init__(self, path: Path):
        self.path = path
        self.days: dict[str, list[tuple[int, int]]] = {}
        self.last_post = 0
        self.reminded: list[str] = []
        self.emergency: dict[str, dict] = {}  # city ('' = region) -> {"active", "since", "post"}
        self.stale = False                    # the last check could not be trusted: the plan shown is the saved one
        self.stale_reason = ""
        self.saved_at: float | None = None    # when the plan was last confirmed by a good read
        self.bad: dict[str, str] = {}         # days whose newest post looked wrong (the older plan is kept)
        try:
            d = json.loads(path.read_text())
            self.days = {k: [tuple(r) for r in v] for k, v in d.get("days", {}).items()}
            self.last_post = int(d.get("last_post", 0))
            self.reminded = list(d.get("reminded", []))
            self.emergency = dict(d.get("emergency", {}))
            self.stale = bool(d.get("stale"))
            self.stale_reason = str(d.get("stale_reason") or "")
            self.saved_at = d.get("saved_at")
            self.bad = dict(d.get("bad_days") or {})
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        keep = (date.today() - timedelta(days=7)).isoformat()
        self.days = {k: v for k, v in self.days.items() if k >= keep}
        self.reminded = self.reminded[-50:]
        import safeio
        safeio.write_json(self.path, {"days": self.days, "last_post": self.last_post, "reminded": self.reminded,
                                      "emergency": self.emergency, "stale": self.stale,
                                      "stale_reason": self.stale_reason or None, "saved_at": self.saved_at,
                                      "bad_days": self.bad}, indent=1)

    def mark_stale(self, why: str) -> None:
        """Keep the last good plan, but say it is not fresh (screens: «збережено о HH:MM · не оновлено»)."""
        if not self.stale or self.stale_reason != why:
            self.stale, self.stale_reason = True, why
            self.save()

    def stale_text(self, tz, lang: str = "uk") -> str | None:
        if not self.stale:
            return None
        if self.saved_at:
            from datetime import datetime as _dt
            t = _dt.fromtimestamp(self.saved_at, tz)
            today = _dt.now(tz).date()
            when = f"{t:%H:%M}" if t.date() == today else f"{t:%d.%m %H:%M}"
            return f"збережено о {when} · не оновлено" if lang == "uk" else f"saved at {when} · not updated"
        return "не оновлено" if lang == "uk" else "not updated"

    def emergency_active(self, wanted_city: str) -> dict | None:
        """The active emergency that concerns us (region-wide or our city), if any."""
        hits = [dict(v, city=c) for c, v in self.emergency.items() if v.get("active") and city_matches(c, wanted_city)]
        return max(hits, key=lambda v: v.get("post", 0)) if hits else None

    def merge(self, res: ParseResult) -> tuple[list[str], list[str], list[Notice], list[Emergency]]:
        """Apply a parse. Returns (new dates, changed dates, new notices, emergency changes).
        An empty read (no posts at all) or a day whose plan looks wrong keeps the saved plan and marks it stale."""
        import time as _time
        if res.posts_seen == 0:
            self.mark_stale("no posts")              # the channel page came back empty or changed its layout
            return [], [], [], []
        new, changed = [], []
        first_run = self.last_post == 0
        em_changes = []
        for e in sorted(res.emergencies, key=lambda e: e.post_id):
            cur = self.emergency.get(e.city)
            if cur and cur.get("post", 0) >= e.post_id:
                continue
            if not cur or bool(cur.get("active")) != e.active:
                if e.post_id > self.last_post:
                    em_changes.append(e)
            self.emergency[e.city] = {"active": e.active, "since": e.posted, "post": e.post_id}
        for day, ranges in sorted(res.days.items()):
            if res.day_posts.get(day, 0) <= self.last_post:
                continue
            old = self.days.get(day)
            if old is None:
                new.append(day)
            elif list(old) != list(ranges):
                changed.append(day)
            self.days[day] = ranges
        for d, w in res.bad_days.items():
            if res.bad_posts.get(d, 0) > self.last_post:
                self.bad[d] = w
        for d in res.days:
            if res.day_posts.get(d, 0) > self.last_post:
                self.bad.pop(d, None)                # a good plan for that day arrived
        today = date.today().isoformat()
        self.bad = {d: w for d, w in self.bad.items() if d >= today}
        if self.bad:
            self.stale, self.stale_reason = True, "; ".join(f"{d}: {w}" for d, w in sorted(self.bad.items()))[:200]
        else:
            self.stale, self.stale_reason, self.saved_at = False, "", _time.time()
        notices = [n for n in res.notices if n.post_id > self.last_post]
        top = max([self.last_post, *res.day_posts.values(), *res.bad_posts.values(), *(n.post_id for n in res.notices),
                   *(e.post_id for e in res.emergencies)])
        self.last_post = top
        self.save()
        if first_run:  # don't flood with old posts on the very first check
            return [], [], [], []
        return new, changed, notices, em_changes


async def fetch_page(channel: str, before: int | None = None, timeout: float = 20) -> str:
    url = f"https://t.me/s/{channel}" + (f"?before={before}" if before else "")
    async with httpx.AsyncClient(timeout=timeout, headers={"User-Agent": "Mozilla/5.0"}, follow_redirects=True) as c:
        r = await c.get(url)
        r.raise_for_status()
        return r.text


async def fetch_posts(channel: str, pages: int = 1) -> list[Post]:
    """Latest posts; with pages > 1 also older ones (about 20 per page)."""
    posts: dict[int, Post] = {}
    before = None
    for _ in range(pages):
        batch = parse_page(await fetch_page(channel, before))
        if not batch:
            break
        for p in batch:
            posts[p.id] = p
        before = min(p.id for p in batch)
    return [posts[k] for k in sorted(posts)]
