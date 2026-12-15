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
    res = ParseResult()
    q = re.escape(queue)
    block_re = re.compile(r"Черга\s*" + q + r"(?![\d.])\s*:?\s*\n((?:[^\n]*\d{1,2}:\d{2}\s*[-–—]\s*\d{1,2}:\d{2}[^\n]*\n?)+)",
                          re.IGNORECASE)
    for p in posts:
        text = p.text
        if "черга" in text.lower() and "Черга" in text and block_re.search(text):
            d = _post_date(text, p.posted, tz)
            m = block_re.search(text)
            if d and m:
                ranges = [(_minutes(a, b), _minutes(c, e)) for a, b, c, e in RANGE_RE.findall(m.group(1))]
                res.days[d.isoformat()] = sorted(r for r in ranges if r[1] > r[0])
                res.day_posts[d.isoformat()] = p.id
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
        try:
            d = json.loads(path.read_text())
            self.days = {k: [tuple(r) for r in v] for k, v in d.get("days", {}).items()}
            self.last_post = int(d.get("last_post", 0))
            self.reminded = list(d.get("reminded", []))
            self.emergency = dict(d.get("emergency", {}))
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        keep = (date.today() - timedelta(days=7)).isoformat()
        self.days = {k: v for k, v in self.days.items() if k >= keep}
        self.reminded = self.reminded[-50:]
        import safeio
        safeio.write_json(self.path, {"days": self.days, "last_post": self.last_post, "reminded": self.reminded,
                                      "emergency": self.emergency}, indent=1)

    def emergency_active(self, wanted_city: str) -> dict | None:
        """The active emergency that concerns us (region-wide or our city), if any."""
        hits = [dict(v, city=c) for c, v in self.emergency.items() if v.get("active") and city_matches(c, wanted_city)]
        return max(hits, key=lambda v: v.get("post", 0)) if hits else None

    def merge(self, res: ParseResult) -> tuple[list[str], list[str], list[Notice], list[Emergency]]:
        """Apply a parse. Returns (new dates, changed dates, new notices, emergency changes)."""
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
        notices = [n for n in res.notices if n.post_id > self.last_post]
        top = max([self.last_post, *res.day_posts.values(), *(n.post_id for n in res.notices),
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
