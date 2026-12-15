"""Nest Hub dashboard: a read-only LAN web page plus a cast supervisor.

Runs on the Mac next to the bot, as its own process (launchd com.deye-hubcast).
It never touches the inverter and never writes the bot's files.

  * Serves hub.html and /api/hub on the LAN (default port 8790). Every request
    needs the random key in hub_token.txt, so other devices on the Wi-Fi can't
    read the cameras or the power data.
  * Builds /api/hub from the bot's live.json, schedule.json and history.db,
    plus Open-Meteo weather, the Church UA public events and service times of
    one congregation, and TP-Link (Tapo) camera snapshots over RTSP (ffmpeg).
  * Keeps the page cast on the Nest Hub with DashCast (the receiver CATT uses):
    re-casts when the cast drops, never over music, video or other apps, and
    backs off when someone closes it by hand.

Settings come from the bot's .env (all optional):
  HUB_MODE=always|alerts|off     always: whenever the Hub is idle; alerts: during
                                 outages, air alerts and emergency outages only
  HUB_NAME=Kitchen display       the Hub's name in Google Home (default: first Hub found)
  HUB_PORT=8790
  HUB_NIGHT=dim|off              during QUIET_HOURS: dim the page, or stop casting
  HUB_RECAST_SECONDS=45          wait after the cast timed out before re-casting
  HUB_BACKOFF_MINUTES=20         wait after someone closed the dashboard on the Hub
  HUB_LAT=48.4647 HUB_LON=35.0462 HUB_PLACE=Дніпро
  CHURCH_SLUG=dnipro             congregation slug on churches.tools
  CHURCH_APP_DIR=~/Developer/ChurchUA/app   where to read the public Supabase key
  HUB_CAMERAS=Вітальня=rtsp://user:pass@192.168.1.50:554/stream2;Кухня=rtsp://...
  HUB_CAMERA_SECONDS=15
"""
from __future__ import annotations

import gzip
import json
import math
import logging
import logging.handlers
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import threading
import zlib
import time
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Kyiv")
except Exception:  # pragma: no cover - very old Pythons
    TZ = None

HERE = Path(__file__).resolve().parent
log = logging.getLogger("hubcast")

DASHCAST_APP = "84912283"
RX_NS = "urn:x-cast:dev.deye.hub"   # our receiver's message channel: hubcast sends it the page key
IDLE_APPS = {None, "", "E8C28D3C"}  # nothing / Backdrop (the ambient home screen)
IDLE_NAMES = {"backdrop", "ambient", "photo frame", "home screen"}


# ---------------------------------------------------------------- settings ----
class Timers:
    """Kitchen timers for the Hub page, kept here so they outlive page reloads and a switch between this Mac's page and
    the server's (each keeps its own). States: run (ends at), pause (left), ring (ended; until tapped or 2 min)."""
    RING = 120
    MAX = 12

    def __init__(self, path: Path):
        self.path, self.lock = path, threading.Lock()
        try:
            self.items: List[Dict[str, Any]] = json.loads(path.read_text())
        except Exception:
            self.items = []

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.items, ensure_ascii=False))
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("timers not saved (%s)", e)

    def view(self, now: float) -> List[Dict[str, Any]]:
        with self.lock:
            out, keep = [], []
            for t in self.items:
                if t["state"] == "run" and t["ends"] <= now:
                    t["state"] = "ring"
                if t["state"] == "ring" and now - t["ends"] > self.RING:
                    continue   # rang for 2 min unanswered: gone
                keep.append(t)
                out.append(dict(t))
            if len(keep) != len(self.items):
                self.items = keep
                self._save()
            return out

    def act(self, a: Dict[str, Any], now: float) -> bool:
        op, tid = str(a.get("op") or ""), str(a.get("id") or "")[:16]
        with self.lock:
            t = next((x for x in self.items if x["id"] == tid), None)
            if op == "add":
                sec = int(float(a.get("sec") or 0))
                if not 5 <= sec <= 24 * 3600 or len(self.items) >= self.MAX:
                    return False
                name = re.sub(r"[\x00-\x1f<>]", "", str(a.get("name") or ""))[:24] or "Таймер"
                self.items.append({"id": secrets.token_hex(4), "name": name, "total": sec, "ends": now + sec,
                                   "left": sec, "state": "run"})
            elif t is None:
                return False
            elif op == "pause" and t["state"] == "run":
                t.update(state="pause", left=max(1, round(t["ends"] - now)))
            elif op == "resume" and t["state"] == "pause":
                t.update(state="run", ends=now + t["left"])
            elif op == "plus" and t["state"] in ("run", "pause"):
                d = max(-3600, min(3600, int(float(a.get("sec") or 60))))
                if t["state"] == "run":
                    t["ends"] = max(now + 5, t["ends"] + d)
                else:
                    t["left"] = max(5, t["left"] + d)
                t["total"] = max(t["total"], t["left"] if t["state"] == "pause" else round(t["ends"] - now))
            elif op in ("cancel", "ack"):
                self.items.remove(t)
            else:
                return False
            self._save()
            return True


def hub_file() -> Path:
    """The page the screens get: the released copy (./release.sh puts it in .release/) when there is one, so
    edits to hub.html reach the Hub only with a release (one reload per release), else hub.html itself."""
    r = HERE / ".release" / "hub.html"
    return r if r.exists() else HERE / "hub.html"


def release_version() -> str:
    """The shared release number (VERSION, written by ./release.sh); on the server the page runs from cloud/hub/."""
    for p in (HERE / ".release" / "VERSION", HERE / "VERSION", HERE.parent.parent / "VERSION"):
        try:
            return p.read_text().strip()[:40]
        except OSError:
            pass
    return ""


def status_page(hub: Any, key: str) -> bytes:
    """/status: the whole home system on one page (versions, server, watchdog, cameras, links). Read-only."""
    import html as _h
    d = hub.cfg.data
    def rj(n: str) -> Dict[str, Any]:
        # the data folder first; on the server it holds only links to the screens' files, the rest is in the bot folder
        for folder in (d, HERE.parent.parent):
            try:
                return json.loads((folder / n).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
        return {}
    now = time.time()
    ago = lambda t: "—" if not t else (f"{int(now - t)} с тому" if now - t < 120 else f"{int((now - t) // 60)} хв тому")
    rel, health, wd, live = release_version(), rj("cloud-health.json"), rj("watchdog.json"), rj("live.json")
    rows = []
    def row(ok: Any, name: str, detail: str) -> None:
        mark = {True: "ok", False: "bad"}.get(ok, "na")
        rows.append(f'<tr class="{mark}"><td>{"●"}</td><td>{_h.escape(name)}</td><td>{_h.escape(str(detail))}</td></tr>')
    row(True, "Версія системи", rel or "?")
    if health:
        row(bool(health.get("ok")), "Сервер", f"бот {health.get('service')}, v{health.get('version') or '?'}, дані {health.get('live_age_s')} с, "
            f"пам'ять {health.get('mem_avail_mb')} МБ, диск {health.get('disk_free_mb')} МБ, перевірено {ago(health.get('checked'))}"
            + ("; " + "; ".join(health.get("problems") or []) if health.get("problems") else ""))
    grid = {"on": "є", "off": "немає"}.get(live.get("grid"), "?")
    soc = live.get("soc")
    row(bool(live), "Живі дані", f"світло {grid}, заряд {round(soc) if isinstance(soc, (int, float)) else '?'}%, записано {ago(live.get('written') if isinstance(live.get('written'), (int, float)) else None)}")
    names = {"server_bot": "Бот на сервері", "server_page": "Сторінка екранів (сервер)", "mirror": "Зв'язок Mac ↔ сервер",
             "hubcast": "Nest Hub (hubcast)", "cameras": "Камери", "widget": "Віджет на Mac", "tv_agent": "Агент ТВ", "disk": "Диск Mac"}
    for k, v in (wd.get("parts") or {}).items():
        row(v.get("ok"), names.get(k, k), (v.get("detail") or "") + (f" · полагоджено: {v['action']}" if v.get("action") and v.get("fails") == 0 and now - (v.get("fixed_at") or 0) < 86400 else ""))
    nt = rj("nightly.json")
    if nt:
        row(bool(nt.get("ok")), "Нічний стрес-тест", (f"v{nt.get('version')}, {ago(nt.get('at'))}, {nt.get('took_s')} с: "
            + ("усе пройшло" if nt.get("ok") else "не пройшли: " + ", ".join((nt.get("failed") or [])[:4]))))
    for c in hub.cams.info():
        row(not c.get("error"), f"Камера «{c.get('name')}»", c.get("error") or (f"кадр {ago(c.get('at'))}" if c.get("at") else "чекає, поки хтось дивиться"))
    k = urllib_quote(key)
    links = [("Сторінка Hub", f"/?k={k}"), ("Вигляд для ТВ", f"/?k={k}&tv=1"), ("Дані (JSON)", f"/api/hub?k={k}")]
    body = (
        '<!doctype html><html lang="uk"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="refresh" content="30"><title>Стан домашньої системи</title><style>'
        'body{font:15px/1.45 -apple-system,system-ui,sans-serif;margin:0;padding:20px;background:#101218;color:#e8eaf0}'
        'h1{font-size:20px;margin:0 0 4px}p.s{color:#8a90a0;margin:0 0 16px}table{border-collapse:collapse;width:100%;max-width:900px}'
        'td{padding:8px 10px;border-bottom:1px solid #22262f;vertical-align:top}td:first-child{width:14px}'
        'tr.ok td:first-child{color:#4fd18b}tr.bad td:first-child{color:#ff6b6b}tr.na td:first-child{color:#777}'
        'td:nth-child(2){white-space:nowrap;font-weight:600}a{color:#7fb4ff;margin-right:14px}</style></head><body>'
        f'<h1>Стан домашньої системи</h1><p class="s">v{_h.escape(rel or "?")} · сторож перевіряв {ago(wd.get("checked"))} · оновлюється кожні 30 с</p>'
        f'<table>{"".join(rows)}</table><p style="margin-top:18px">'
        + "".join(f'<a href="{_h.escape(u)}">{_h.escape(t)}</a>' for t, u in links) + "</p></body></html>")
    return body.encode()


def urllib_quote(v: str) -> str:
    from urllib.parse import quote
    return quote(v, safe="")


def read_env(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            else:
                v = re.sub(r"\s+#.*$", "", v)
            out[k.strip()] = v
    except OSError:
        pass
    return out


class Cfg:
    def __init__(self, folder: Path = HERE):
        self.folder = folder
        env = read_env(folder / ".env")
        env.update({k: v for k, v in os.environ.items() if k.startswith(("HUB_", "CHURCH_"))})
        g = lambda k, d="": (env.get(k) or d).strip()  # noqa: E731
        self.mode = g("HUB_MODE", "always").lower()
        self.name = g("HUB_NAME")
        self.port = int(g("HUB_PORT", "8790"))
        self.night = g("HUB_NIGHT", "dim").lower()
        self.recast = float(g("HUB_RECAST_SECONDS", "45"))
        self.backoff = float(g("HUB_BACKOFF_MINUTES", "20")) * 60
        self.lat = float(g("HUB_LAT", "48.4647"))
        self.lon = float(g("HUB_LON", "35.0462"))
        self.place = g("HUB_PLACE", "Дніпро")
        self.church_slug = g("CHURCH_SLUG", "dnipro")
        self.church_dir = Path(os.path.expanduser(g("CHURCH_APP_DIR", "~/Developer/ChurchUA/app")))
        self.church_url = g("CHURCH_SUPABASE_URL")
        self.church_key = g("CHURCH_SUPABASE_KEY")
        self.cam_seconds = max(5.0, float(g("HUB_CAMERA_SECONDS", "15")))
        self.cameras: List[Tuple[str, str]] = []
        for i, part in enumerate(p for p in g("HUB_CAMERAS").split(";") if p.strip()):
            name, _, url = part.partition("=") if "=" in part.split("://")[0] else ("", "", part)
            self.cameras.append(((name or f"Камера {i + 1}").strip(), url.strip()))
        # The Hub's own night (dim clock): 00:00-06:00 by the owner's choice (2026-12-13), separate from the bot's
        # QUIET_HOURS, which still govern Telegram and the TV toasts. Override with HUB_NIGHT_HOURS in .env.
        self.quiet = g("HUB_NIGHT_HOURS", "00:00-06:00")
        # The page the Hub shows: the server's copy (keeps updating while this Mac sleeps; cameras come from here when
        # awake) when HUB_CAST_URL is set and answers, else this Mac's page on the LAN as before.
        self.cast_url = g("HUB_CAST_URL")
        # Our own Cast receiver (Cast Developer Console app id; the page is <HUB_CAST_URL host>/cast/receiver.html and lets
        # the Hub's touch screen through). Empty: DashCast as before. A launch that fails falls back to DashCast for 6 h.
        self.cast_app = g("HUB_CAST_APP_ID", "").strip().upper()
        self.queue = g("SCHEDULE_QUEUE", "1.1")
        self.city = g("SCHEDULE_CITY", "дніпро").lower()
        # Where the bot's files are (live.json, schedule.json, history.db; church.json is written there too).
        # Default: this folder, where cloud/mirror.py keeps them. Point it elsewhere with one line in .env.
        dd = g("HUB_DATA_DIR") or os.getenv("DEYE_BOT_DIR", "").strip() or env.get("DEYE_BOT_DIR", "").strip()
        self.data = Path(os.path.expanduser(dd)) if dd else folder


def now_local() -> datetime:
    return datetime.now(TZ) if TZ else datetime.now()


def in_quiet(spec: str, t: Optional[datetime] = None) -> bool:
    try:
        a, b = spec.split("-")
        ah, am = map(int, a.split(":"))
        bh, bm = map(int, b.split(":"))
    except ValueError:
        return False
    t = t or now_local()
    m, s, e = t.hour * 60 + t.minute, ah * 60 + am, bh * 60 + bm
    return s <= m < e if s < e else (m >= s or m < e)


def token(folder: Path) -> str:
    f = folder / "hub_token.txt"
    try:
        t = f.read_text().strip()
        if len(t) >= 16:
            return t
    except OSError:
        pass
    t = secrets.token_urlsafe(18)
    f.write_text(t + "\n")
    try:
        f.chmod(0o600)
    except OSError:
        pass
    return t


# ------------------------------------------------------------------ power ----
def _num(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def fmt_hm(m: int) -> str:
    m %= 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def schedule_view(sched: Dict[str, Any], t: datetime, city: str) -> Dict[str, Any]:
    """Today's and tomorrow's planned outages, and a sentence about the next change."""
    days = sched.get("days") or {}
    d0, d1 = t.date().isoformat(), (t.date() + timedelta(days=1)).isoformat()
    today, tomorrow = days.get(d0), days.get(d1)
    now_m = t.hour * 60 + t.minute
    nxt = ""
    if today is not None:
        # merge today + tomorrow into one timeline in minutes from today 00:00
        spans = sorted([(a, b) for a, b in today] + [(a + 1440, b + 1440) for a, b in (tomorrow or [])])
        merged: List[List[int]] = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        cur = next((s for s in merged if s[0] <= now_m < s[1]), None)
        if cur:
            end = cur[1]
            known = end < 1440 or tomorrow is not None
            nxt = f"За графіком без світла до {fmt_hm(end)}" + ("" if end < 1440 else " (завтра)") if known else \
                "За графіком без світла до кінця доби"
        else:
            up = next((s for s in merged if s[0] > now_m), None)
            if up:
                nxt = f"Наступне відключення о {fmt_hm(up[0])}" + (" завтра" if up[0] >= 1440 else "")
            else:
                nxt = "Сьогодні більше відключень немає" if tomorrow is None else "До кінця завтра відключень немає"
    emerg = []
    for name, e in (sched.get("emergency") or {}).items():
        if isinstance(e, dict) and e.get("active"):
            emerg.append(name.capitalize())
    return {"today": today, "tomorrow": tomorrow, "next": nxt, "emergency": emerg,
            "mine_emergency": any(n.lower() == city for n in emerg)}


_HIST: Dict[str, Any] = {"at": 0.0, "value": {}}
_HIST_LOCK = threading.Lock()


def _history_rows(db: Path, now: float):
    """Read-only, never writes. mode=ro works with WAL while the bot runs; if it cannot open
    (e.g. no -shm yet and no write access), immutable=1 reads the main file without the WAL."""
    last: Optional[Exception] = None
    for q in ("mode=ro", "mode=ro&immutable=1"):
        con = None
        try:
            con = sqlite3.connect(f"file:{db}?{q}", uri=True, timeout=1, check_same_thread=False)
            con.execute("PRAGMA query_only=1")
            rows = con.execute("SELECT ts, voltage, soc, load FROM samples WHERE ts >= ? ORDER BY ts",
                               (now - 86400,)).fetchall()
            ev = con.execute("SELECT ts, state FROM events WHERE ts >= ? ORDER BY ts", (now - 86400,)).fetchall()
            before = con.execute("SELECT ts, state FROM events WHERE ts < ? ORDER BY ts DESC LIMIT 1",
                                 (now - 86400,)).fetchone()
            return rows, ev, before
        except sqlite3.Error as e:
            last = e
        finally:
            if con is not None:
                con.close()
    raise last or sqlite3.Error("history unavailable")


def history_view(db: Path, now: float) -> Dict[str, Any]:
    """Voltage and battery for the last 24 h (about 1 point per 10 min) and today's outages.
    Cached for 60 s (points are 10 min apart); on a read error the last good value is kept."""
    if now - _HIST["at"] < 60 or not _HIST_LOCK.acquire(blocking=False):
        return _HIST["value"]
    try:
        if not db.exists():
            return _HIST["value"]
        try:
            v = _history_compute(*_history_rows(db, now), now)
        except sqlite3.Error as e:
            log.warning("history: %s (keeping last good)", e)
            _HIST["at"] = now - 45  # retry in ~15 s
            return _HIST["value"]
        _HIST.update(at=now, value=v)
        return v
    finally:
        _HIST_LOCK.release()


def _history_compute(rows, ev, before, now: float) -> Dict[str, Any]:
    pts: List[List[Any]] = []
    bucket = 600
    last = None
    for ts, v, soc, load in rows:
        b = int(ts // bucket)
        if b != last:
            pts.append([int(ts), v, soc, load])
            last = b
    spans, off = [], (now - 86400 if before and before[1] == "off" else None)
    for ts, st in ev:
        if st == "off" and off is None:
            off = ts
        elif st == "on" and off is not None:
            spans.append([int(off), int(ts)])
            off = None
    if off is not None:
        spans.append([int(off), None])
    off_s = sum(((b or now) - a) for a, b in spans)
    return {"points": pts, "off_spans": spans, "off_hours": round(off_s / 3600, 1)}


_DET: Dict[str, Any] = {"at": 0.0, "value": None}
_DET_LOCK = threading.Lock()


def _week(con, start: float, end: float) -> Dict[str, Any]:
    """Same rules as the bot's History.period(): outages that started in the window, time off for any overlap."""
    before = con.execute("SELECT ts, state FROM events WHERE ts <= ? ORDER BY ts DESC LIMIT 1", (start,)).fetchone()
    rows = con.execute("SELECT ts, state FROM events WHERE ts > ? AND ts < ? ORDER BY ts", (start, end)).fetchall()
    cur_ts, cur = (start, before[1]) if before else (None, None)
    off = 0.0
    for ts, st in rows:
        if cur == "off":
            off += ts - cur_ts
        cur_ts, cur = ts, st
    if cur == "off":
        off += end - cur_ts
    v = con.execute("SELECT MIN(voltage), AVG(voltage), MAX(voltage) FROM samples WHERE ts >= ? AND ts < ? "
                    "AND grid='on' AND voltage IS NOT NULL", (start, end)).fetchone()
    outs, o = [], None
    for ts, st in ([before] if before else []) + rows:
        if st == "off" and o is None:
            o = max(ts, start)
        elif st == "on" and o is not None:
            outs.append([int(o), int(ts)])
            o = None
    if o is not None:
        outs.append([int(o), None])
    return {"outages": sum(1 for _, st in rows if st == "off"), "off_hours": round(off / 3600, 1),
            "v_min": v[0], "v_avg": round(v[1], 1) if v[1] is not None else None, "v_max": v[2],
            "list": outs[-8:][::-1]}


def details_view(db: Path, live: Dict[str, Any], now: float) -> Dict[str, Any]:
    """Extra widgets for the TV (?tv=1): 24 h chart with load, 7-day stats, last outages, smart charging.
    Read-only, cached 60 s; on a read error the last good value is kept."""
    ch = live.get("charge") or {}
    charge = {k: ch.get(k) for k in ("mode", "amps", "max_amps", "level", "levels", "paused", "live", "grid_limit_kw")}
    if now - _DET["at"] >= 60 and db.exists() and _DET_LOCK.acquire(blocking=False):
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1, check_same_thread=False)
            try:
                con.execute("PRAGMA query_only=1")
                rows = con.execute("SELECT ts, voltage, soc, load FROM samples WHERE ts >= ? ORDER BY ts",
                                   (now - 86400,)).fetchall()
                step = max(1, len(rows) // 288)
                _DET.update(at=now, value={"chart": [[int(r[0]), r[1], r[2], r[3]] for r in rows[::step]],
                                           "week": _week(con, now - 7 * 86400, now)})
            finally:
                con.close()
        except sqlite3.Error as e:
            log.warning("details: %s (keeping last good)", e)
            _DET["at"] = now - 45
        finally:
            _DET_LOCK.release()
    return dict(_DET["value"] or {}, charge=charge)


_TL: Dict[str, Any] = {"at": 0.0, "value": None}


def time_left_view(db: Path, live: Dict[str, Any], now: float, empty_pct: float = 10.0) -> Optional[Dict[str, Any]]:
    """Battery time left during an outage, from the bot's history (read-only), so every screen agrees.
    Capacity is measured, not assumed: discharged energy ÷ SOC points it took over the last 24 h (fallback 16 kWh,
    the measured value on 2026-12-12). Load is the battery's discharge power averaged over the last 60 minutes, and
    the current draw if that is higher, so a quiet minute never promises a day. Cached 60 s."""
    if live.get("grid") != "off" or _num(live.get("soc")) is None:
        _TL.update(shown=None)
        return None
    if now - _TL["at"] < 60 and _TL["value"] is not None:
        return _TL["value"]
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
        try:
            rows = con.execute("SELECT ts, soc, battery FROM samples WHERE ts >= ? ORDER BY ts", (now - 86400,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        log.debug("time left: %s", e)
        return None
    # Measured capacity: energy out of the battery between SOC steps while discharging.
    wh, pts = 0.0, 0.0
    for (t0, s0, b0), (t1, s1, b1) in zip(rows, rows[1:]):
        if b0 and b0 > 50 and s0 is not None and s1 is not None and 0 < t1 - t0 < 900:
            wh += b0 * (t1 - t0) / 3600
            pts += max(0.0, s0 - s1)
    cap_kwh = round(wh / pts * 100 / 1000, 1) if pts >= 5 else 16.0
    cap_kwh = min(max(cap_kwh, 2.0), 60.0)
    # Load: an exponentially weighted average of the battery's discharge over the last hour (τ = 30 min), ignoring
    # 0 W / missing / charging readings; needs ≥ 30 min of samples.
    recent = [(t, b) for t, _, b in rows if t >= now - 3600 and b is not None and b > 30]
    avg_w = None
    if recent and recent[-1][0] - recent[0][0] >= 1800:
        wsum = sum(math.exp(-(now - t) / 1800) for t, _ in recent)
        avg_w = sum(b * math.exp(-(now - t) / 1800) for t, b in recent) / wsum
    soc = _num(live.get("soc"))
    cur_w = _num(live.get("battery_power"))
    usable = max(0.0, soc - empty_pct) / 100 * cap_kwh
    if cur_w is not None and cur_w < -30:  # charging: no estimate
        _TL.update(at=now, value=None, shown=None); return None
    raw = usable / (avg_w / 1000) if avg_w else None
    # The shown value moves at most 15 minutes per minute, so the screens never jump.
    prev, prev_at = _TL.get("shown"), _TL.get("shown_at", now)
    shown = raw
    if raw is not None and prev is not None:
        step = 0.25 * max(1.0, (now - prev_at) / 60)
        shown = min(max(raw, prev - step), prev + step)
    _TL.update(shown=shown, shown_at=now)
    rounded = None if shown is None else (round(shown * 2) / 2 if shown < 10 else float(round(shown)))
    v = {"hours": rounded, "raw_hours": round(raw, 2) if raw is not None else None,
         "avg_load_w": round(avg_w) if avg_w else None, "load_w": round(avg_w) if avg_w else None,
         "capacity_kwh": cap_kwh, "usable_kwh": round(usable, 2), "empty_pct": empty_pct, "soc": soc}
    log.info("time left: soc=%s%% cap=%.1f kWh usable=%.2f kWh avg=%s W raw=%s h shown=%s h", soc, cap_kwh, usable,
             v["avg_load_w"], v["raw_hours"], rounded)
    _TL.update(at=now, value=v)
    return v


_ETA: Dict[str, Any] = {"pts": []}  # [(ts, watts into the battery)] over the last 10 min


def _round_min(m: float) -> int:
    """5-minute steps under 2 hours, 15-minute steps above."""
    step = 5 if m < 120 else 15
    return max(step, int(round(m / step) * step))


def eta_full_view(live: Dict[str, Any], now: float) -> Optional[Dict[str, Any]]:
    """How long until the battery is full at the current charging speed. The bot's own value (charge.eta_full) wins,
    so every screen agrees with Telegram; until it has one: remaining kWh ÷ the charging power averaged over 10 min,
    with the last 10% (above 90%) at half speed, as batteries slow down there. None when not charging (< 0.2 kW)."""
    soc, bw = _num(live.get("soc")), _num(live.get("battery_power"))
    ch = live.get("charge") if isinstance(live.get("charge"), dict) else {}
    pts = _ETA["pts"]
    ts = _num(live.get("collected_at")) or _num(live.get("written")) or now
    if bw is not None and (not pts or pts[-1][0] != ts):
        pts.append((ts, -bw))
    _ETA["pts"] = pts = [x for x in pts if x[0] >= ts - 600]
    # The bot's figure (top-level eta_full, or charge.eta_full): set only while it sees the battery charging.
    b = live.get("eta_full") if isinstance(live.get("eta_full"), dict) else ch.get("eta_full")
    if isinstance(b, dict):
        sec = _num(b.get("seconds"))
        if sec is None and _num(b.get("minutes")) is not None:
            sec = _num(b.get("minutes")) * 60
        at = _num(b.get("at")) or (now + sec if sec else None)
        if sec is None and at:
            sec = at - now
        if sec and sec > 0:
            fs = _num(b.get("fast_seconds"))
            return {"minutes": _round_min(sec / 60), "at": int(at), "short": b.get("short") or None,
                    "text": b.get("text") or None, "source": "bot",
                    "fast_minutes": _round_min(fs / 60) if fs and fs > 0 and fs < sec - 60 else None,
                    "fast_amps": b.get("fast_amps") if fs else None}
    # Our own estimate, only while the battery is clearly charging from the grid.
    if soc is None or soc >= 99.5 or bw is None or -bw < 200 or grid_state(live) != "on":
        return None
    w = [x for x in pts if x[1] > 30]
    if not w:
        return None
    wsum = sum(math.exp(-(ts - t) / 300) for t, _ in w)
    rate_kw = sum(v * math.exp(-(ts - t) / 300) for t, v in w) / wsum / 1000
    if rate_kw < 0.2:
        return None
    hb = live.get("battery_health") if isinstance(live.get("battery_health"), dict) else {}
    cap = (_num(hb.get("capacity_kwh")) if hb.get("ready") else None) or (_TL.get("value") or {}).get("capacity_kwh") \
        or _num(hb.get("rated_kwh")) or 16.0
    if soc < 90:
        h = cap * (90 - soc) / 100 / rate_kw + cap * 0.10 / (rate_kw * 0.5)
    else:
        h = cap * (100 - soc) / 100 / rate_kw
    m = _round_min(h * 60)
    return {"minutes": m, "at": int(now + m * 60), "source": "hub", "rate_kw": round(rate_kw, 2), "text": None}


def grid_state(live: Dict[str, Any]) -> Any:
    """Voltage that can't be used (a 38 Hz grid, an open relay) counts as no grid, as the bot decides."""
    return "off" if live.get("grid") == "on" and live.get("grid_usable") is False else live.get("grid")


def unusable_text(live: Dict[str, Any]) -> str:
    if live.get("grid") != "on" or live.get("grid_usable") is not False:
        return ""
    if live.get("grid_unusable_reason") == "relay":
        return "реле відключене"
    f = _num(live.get("frequency"))
    return f"є напруга, але частота {round(f)} Гц" if f else "є напруга, але вона непридатна"


def power_view(live: Dict[str, Any], now: float) -> Dict[str, Any]:
    vals = live.get("values") or {}
    vs = [x for x in (_num(v) for v in (live.get("voltages") or {}).values()) if x is not None]
    val = lambda k: _num((vals.get(k) or [None])[0])  # noqa: E731
    written = _num(live.get("written")) or 0
    units = []
    for u in ((live.get("stations") or {}).get("units") or [])[:3]:
        units.append({"name": u.get("name"), "soc": u.get("soc"), "online": u.get("online"),
                      "in_w": u.get("in_w"), "out_w": u.get("out_w")})
    return {
        "grid": grid_state(live), "grid_raw": live.get("grid"), "unusable": unusable_text(live),
        "since": live.get("since"), "voltage": max(vs) if vs else None,
        "frequency": live.get("frequency"), "soc": live.get("soc"), "battery_w": live.get("battery_power"),
        "load_w": live.get("load"), "hours_left": live.get("hours_left"), "grid_w": val("TotalGridPower"),
        "pv_w": val("TotalDCInputPower"), "today_use": val("DailyConsumption"), "today_grid": val("DailyEnergyPurchased"),
        "today_charge": val("DailyChargingEnergy"), "today_discharge": val("DailyDischargingEnergy"),
        "battery_temp": val("BMSTemperature"), "volt_alert": live.get("volt_alert"),
        "online": live.get("online"), "error": live.get("error"),
        "collected_at": live.get("collected_at"), "written": written,
        # The server writes live.json and the mirror brings it here: allow for the trip before calling it stale.
        "age_s": round(now - written) if written else None,
        "stale": (now - written) > max(600, 4 * (_num(live.get("poll_seconds")) or 60)) if written else True,
        "charge_amps": (live.get("charge") or {}).get("amps") if (live.get("charge") or {}).get("live") else None,
        "on_voltage": live.get("on_voltage"), "stations": units,
        "eta_full": eta_full_view(live, now),
    }


def charge_view(live: Dict[str, Any]) -> Dict[str, Any]:
    """The bot's charge ramp, for the power card: where it is, what it waits for, the plan before the next outage,
    and the last hour as at most 30 points [ts, voltage, amps]."""
    ch = live.get("charge") if isinstance(live.get("charge"), dict) else {}
    ser = [r for r in (ch.get("series_1h") or []) if isinstance(r, list) and len(r) >= 3 and _num(r[0])]
    step = max(1, -(-len(ser) // 30))
    pts = [[int(r[0]), _num(r[1]), _num(r[2])] for r in ser[::step]]
    if ser and pts and pts[-1][0] != int(ser[-1][0]):
        pts.append([int(ser[-1][0]), _num(ser[-1][1]), _num(ser[-1][2])])
    plan = ch.get("plan") if isinstance(ch.get("plan"), dict) else None
    nxt = ch.get("next") if isinstance(ch.get("next"), dict) else None
    return {"live": bool(ch.get("live")), "paused": bool(ch.get("paused")), "mode": ch.get("mode"),
            "amps": ch.get("amps"), "max_amps": ch.get("max_amps"), "kw": _num(ch.get("charge_kw")),
            "voltage": _num(ch.get("voltage")), "data_at": _num(ch.get("data_at")),
            "next": {"amps": nxt.get("amps"), "voltage": _num(nxt.get("voltage"))} if nxt else None,
            "plan": {k: plan.get(k) for k in ("until", "source", "need_kwh", "need_amps", "urgent", "text")} if plan else None,
            "series": pts}


def merge_series(hist: Dict[str, Any], live: Dict[str, Any]) -> Dict[str, Any]:
    """history.db arrives every 30 s through the mirror; if it is missing or behind, the last hour from live.json
    (charge.series_1h) fills the end of the 24 h line, so the sparkline never stops while the bot is fine."""
    ser = [r for r in ((live.get("charge") or {}).get("series_1h") or []) if isinstance(r, list) and len(r) >= 2]
    pts = list((hist or {}).get("points") or [])
    last = pts[-1][0] if pts else 0
    extra = [[int(r[0]), _num(r[1]), _num(live.get("soc")), None] for r in ser if _num(r[0]) and r[0] > last + 300]
    if not extra:
        return hist
    out = dict(hist or {"off_spans": [], "off_hours": 0})
    b, merged = None, []
    for r in extra:  # same 10-minute buckets as history_view
        if int(r[0] // 600) != b:
            merged.append(r); b = int(r[0] // 600)
    out["points"] = pts + merged
    out["filled_from_live"] = len(merged)
    return out


def air_view(live: Dict[str, Any]) -> Dict[str, Any]:
    a = live.get("air_alert")
    if not isinstance(a, dict):
        return {"known": False, "active": False}
    return {"known": True, "active": bool(a.get("active")), "since": a.get("since"),
            "kind": a.get("kind_text") or "Повітряна тривога", "threats": a.get("threat_text") or "",
            "place": a.get("place") or "", "error": a.get("error"),
            # NEPTUN (neptun.in.ua) fills the reason when the official source has none; its credit must be shown.
            "threat_source": a.get("threat_source") or "", "threat_credit": a.get("threat_credit") or "",
            "threat_codes": [str(x) for x in (a.get("threats") or []) if isinstance(x, str)],
            "nearby": [n for n in (a.get("nearby") or []) if isinstance(n, dict)][:3]}


# --------------------------------------------------------------- fetchers ----
class Cached:
    """Refreshes in a background thread so a slow API never delays a page request.
    On failure keeps the last good value, retries with exponential backoff (1 min .. 15 min),
    and marks the value stale once it is older than twice its TTL."""

    def __init__(self, ttl: float, fn, name: str = "fetch"):
        self.ttl, self.fn, self.name = ttl, fn, name
        self.value: Any = None
        self.at = 0.0
        self.retry_at = 0.0
        self.fails = 0
        self.lock = threading.Lock()

    def _refresh(self) -> None:
        try:
            v = self.fn()
            self.value, self.at, self.fails = v, time.time(), 0
        except Exception as e:
            self.fails += 1
            delay = min(60 * 2 ** (self.fails - 1), 900)
            self.retry_at = time.time() + delay
            log.warning("%s failed (%d, retry in %ds): %s", self.name, self.fails, delay, e)
        finally:
            self.lock.release()

    def get(self):
        now = time.time()
        due = now - self.at >= self.ttl and now >= self.retry_at
        if due and self.lock.acquire(blocking=False):
            if self.value is None:
                self._refresh()  # first load: wait for it
            else:
                threading.Thread(target=self._refresh, daemon=True, name=f"refresh-{self.name}").start()
        v = self.value
        if isinstance(v, dict) and now - self.at > 2 * self.ttl:
            return dict(v, stale=True)
        return v


_CLIENT = None
_CLIENT_LOCK = threading.Lock()


def _client():
    global _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None:
            import httpx  # in the bot's venv
            _CLIENT = httpx.Client(timeout=httpx.Timeout(12, connect=6),
                                   limits=httpx.Limits(max_connections=4, max_keepalive_connections=2,
                                                       keepalive_expiry=60),
                                   headers={"User-Agent": "deye-hubcast"})
        return _CLIENT


def http_get(url: str, headers: Optional[Dict[str, str]] = None, params: Optional[Dict[str, Any]] = None,
             method: str = "GET", body: Any = None) -> Any:
    r = _client().request(method, url, params=params, json=body, headers=headers)
    r.raise_for_status()
    return r.json()


WEATHER_MODELS = "icon_seamless,ecmwf_ifs025"   # DWD ICON (ICON-EU ~7 km over Ukraine) + ECMWF IFS 0.25°


def _pick(block: Dict[str, Any], name: str, i: int, order=("icon_seamless", "ecmwf_ifs025")) -> Any:
    """Value of `name` at index i from the first model that has one (multi-model fields are suffixed)."""
    for m in order:
        arr = block.get(f"{name}_{m}")
        if arr is not None and i < len(arr) and arr[i] is not None:
            return arr[i]
    arr = block.get(name)
    return arr[i] if arr is not None and i < len(arr) else None


def fetch_weather(cfg: Cfg) -> Dict[str, Any]:
    """The best forecast for Dnipro: DWD ICON (ICON-EU 7 km, sharpest for 0-2 days) for now, the next hours, the
    15-minute rain nowcast and today/tomorrow; ECMWF IFS (best global model) for days 3-6. Each value falls back to
    the other model when missing. Plus air quality (CAMS Europe, Open-Meteo air-quality API)."""
    j = http_get("https://api.open-meteo.com/v1/forecast", params={
        "latitude": cfg.lat, "longitude": cfg.lon, "timezone": "Europe/Kyiv", "wind_speed_unit": "ms",
        "models": WEATHER_MODELS,
        "current": "temperature_2m,apparent_temperature,weather_code,is_day,wind_speed_10m,wind_gusts_10m,"
                   "relative_humidity_2m,precipitation",
        "hourly": "temperature_2m,weather_code,precipitation_probability,precipitation,is_day,uv_index",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,precipitation_probability_max,"
                 "precipitation_sum,wind_gusts_10m_max,uv_index_max",
        "minutely_15": "precipitation", "forecast_minutely_15": 12,
        "forecast_days": 7})
    cur = j.get("current") or {}
    h = j.get("hourly") or {}
    now_iso = (cur.get("time") or "")[:13]
    times = h.get("time") or []
    start = next((i for i, t in enumerate(times) if t[:13] >= now_iso), 0)
    hours = []
    for i in range(start + 1, min(start + 25, len(times)), 3):
        hours.append({"t": times[i][11:16], "temp": _pick(h, "temperature_2m", i), "code": _pick(h, "weather_code", i),
                      "pop": _pick(h, "precipitation_probability", i, ("ecmwf_ifs025", "icon_seamless")),
                      "mm": _pick(h, "precipitation", i), "day": _pick(h, "is_day", i)})
    d = j.get("daily") or {}
    days = []
    for i, t in enumerate(d.get("time") or []):
        order = ("icon_seamless", "ecmwf_ifs025") if i < 2 else ("ecmwf_ifs025", "icon_seamless")
        def pk(name: str) -> Any:
            return _pick(d, name, i, order)
        days.append({"date": t, "code": pk("weather_code"), "max": pk("temperature_2m_max"), "min": pk("temperature_2m_min"),
                     "pop": _pick(d, "precipitation_probability_max", i, ("ecmwf_ifs025", "icon_seamless")),
                     "mm": pk("precipitation_sum"), "gusts": pk("wind_gusts_10m_max"), "uv": pk("uv_index_max"),
                     "sunrise": (pk("sunrise") or "")[11:16], "sunset": (pk("sunset") or "")[11:16],
                     "model": "ICON" if i < 2 else "ECMWF"})
    temp = cur.get("temperature_2m")
    # Nowcast: when rain or snow starts or stops within the next 3 hours (15-minute ICON steps).
    nowcast = None
    m = j.get("minutely_15") or {}
    mt = m.get("time") or []
    if mt:
        wet = [(_pick(m, "precipitation", i) or 0) >= 0.1 for i in range(len(mt))]
        what = "сніг" if temp is not None and temp <= 0.5 else "дощ"
        if wet[0]:
            stop = next((i for i, w in enumerate(wet) if not w), None)
            nowcast = f"{what.capitalize()} ущухне близько {mt[stop][11:16]}" if stop else f"{what.capitalize()} ще щонайменше 3 год"
        else:
            go = next((i for i, w in enumerate(wet) if w), None)
            if go is not None:
                nowcast = f"{what.capitalize()} почнеться близько {mt[go][11:16]}"
    air = None
    try:
        a = http_get("https://air-quality-api.open-meteo.com/v1/air-quality", params={
            "latitude": cfg.lat, "longitude": cfg.lon, "timezone": "Europe/Kyiv", "current": "european_aqi,pm2_5"})
        ac = a.get("current") or {}
        if ac.get("european_aqi") is not None:
            q = ac["european_aqi"]
            air = {"aqi": q, "pm25": ac.get("pm2_5"),
                   "label": "добре" if q <= 20 else "прийнятно" if q <= 40 else "помірно" if q <= 60 else
                            "погано" if q <= 80 else "дуже погано" if q <= 100 else "надзвичайно погано"}
    except Exception as e:  # air quality is a bonus: the forecast stands without it
        log.debug("air quality: %s", e)
    return {"place": cfg.place, "temp": temp, "feels": cur.get("apparent_temperature"),
            "code": cur.get("weather_code"), "day": cur.get("is_day", 1), "wind": cur.get("wind_speed_10m"),
            "gusts": cur.get("wind_gusts_10m"), "humidity": cur.get("relative_humidity_2m"), "mm": cur.get("precipitation"),
            "uv": (days[0].get("uv") if days else None), "nowcast": nowcast, "air": air,
            "models": "ICON (DWD) · ECMWF", "hours": hours[:8], "days": days[:7], "at": time.time()}


DAYS = [(r"понеділ|понедел|monday|^mon", 0), (r"вівтор|вторн|tuesday|^tue", 1), (r"серед|сред|wednesday|^wed", 2),
        (r"четвер|thursday|^thu", 3), (r"п['’ʼ]?ятниц|пятниц|friday|^fri", 4), (r"субот|суббот|saturday|^sat", 5),
        (r"неділ|воскрес|sunday|^sun", 6)]
WEEKDAY_ONLY = re.compile(r"^\s*(неділ\S*|понеділ\S*|вівтор\S*|серед\S*|четвер\S*|п['’ʼ]?ятниц\S*|субот\S*|"
                          r"понедел\S*|вторн\S*|сред\S*|пятниц\S*|суббот\S*|воскрес\S*|sunday|monday|tuesday|"
                          r"wednesday|thursday|friday|saturday)\s*[.,]?\s*$", re.I)
RR_DAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def _wd(s: str) -> Optional[int]:
    for pat, n in DAYS:
        if re.search(pat, (s or "").strip(), re.I):
            return n
    return None


def services_next(services: List[Dict[str, Any]], t: datetime, horizon_days: int = 8) -> List[Dict[str, Any]]:
    out = []
    for s in services or []:
        day = _wd(s.get("day") or "")
        if day is None:
            day = _wd(s.get("title") or "")
        m = re.search(r"(\d{1,2})[:.](\d{2})", s.get("time") or "")
        if day is None or not m:
            continue
        hh, mm = int(m.group(1)), int(m.group(2))
        raw = (s.get("day") or "").strip()
        lm = re.match(r"^([^/—–|:-]+)\s*[/—–|:-]\s*(.+)$", raw)
        legacy = lm.group(2).strip() if lm and _wd(lm.group(1)) is not None else ""
        parts = [p for p in (legacy, (s.get("title") or "").strip()) if p and not WEEKDAY_ONLY.match(p)]
        title = " — ".join(dict.fromkeys(parts)) or "Зібрання"
        for add in range(horizon_days):
            d = t.date() + timedelta(days=add)
            if d.weekday() != day:
                continue
            start = t.replace(year=d.year, month=d.month, day=d.day, hour=hh, minute=mm, second=0, microsecond=0)
            if start + timedelta(minutes=90) > t:
                out.append({"title": title, "start": start.timestamp(), "end": (start + timedelta(minutes=90)).timestamp(),
                            "kind": "service"})
                break
    return out


def _parse_ts(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(TZ) if TZ else dt


def expand_rrule(rrule: str, first: datetime, t: datetime, until: datetime, limit: int = 3) -> List[datetime]:
    """The next few occurrences of a simple DAILY/WEEKLY/MONTHLY rule, on the same wall-clock time."""
    p = dict(kv.split("=", 1) for kv in rrule.replace("RRULE:", "").split(";") if "=" in kv)
    freq, interval = p.get("FREQ", "WEEKLY"), max(1, int(p.get("INTERVAL", "1") or 1))
    stop = until
    if p.get("UNTIL"):
        try:
            u = datetime.strptime(p["UNTIL"][:8], "%Y%m%d")
            stop = min(stop, first.replace(year=u.year, month=u.month, day=u.day, hour=23, minute=59))
        except ValueError:
            pass
    bydays = [RR_DAYS[d[-2:]] for d in p.get("BYDAY", "").split(",") if d[-2:] in RR_DAYS] or [first.weekday()]
    out: List[datetime] = []
    d = max(first.date(), t.date() - timedelta(days=1))
    while d <= stop.date() and len(out) < limit:
        occ = first.replace(year=d.year, month=d.month, day=d.day)
        ok = False
        if freq == "DAILY":
            ok = (d - first.date()).days % interval == 0
        elif freq == "WEEKLY":
            weeks = ((d - timedelta(days=d.weekday())) - (first.date() - timedelta(days=first.weekday()))).days // 7
            ok = d.weekday() in bydays and weeks % interval == 0
        elif freq == "MONTHLY":
            months = (d.year - first.year) * 12 + d.month - first.month
            ok = d.day == first.day and months % interval == 0
        if ok and first <= occ <= stop:
            out.append(occ)
        d += timedelta(days=1)
    return out


def church_key(cfg: Cfg) -> Tuple[str, str]:
    if cfg.church_url and cfg.church_key:
        return cfg.church_url, cfg.church_key
    f = cfg.church_dir / "src/lib/env/supabase-public-fallback.ts"
    text = f.read_text(encoding="utf-8")
    url = re.search(r"https://[a-z0-9]+\.supabase\.co", text)
    key = re.search(r"eyJ[A-Za-z0-9._-]{40,}|sb_publishable_[A-Za-z0-9_-]{10,}", text)
    if not (url and key):
        raise RuntimeError(f"no public Supabase URL/key in {f}")
    return url.group(0), key.group(0)


def fetch_church(cfg: Cfg) -> Dict[str, Any]:
    url, key = church_key(cfg)
    hdr = {"apikey": key, "Authorization": f"Bearer {key}"}
    cong = http_get(f"{url}/rest/v1/rpc/get_public_congregation", headers=hdr, method="POST",
                    body={"_slug": cfg.church_slug})
    if not isinstance(cong, dict) or not cong.get("ok"):
        raise RuntimeError(f"congregation {cfg.church_slug!r} not found")
    t = now_local()
    horizon = t + timedelta(days=45)
    cols = "id,title,location,starts_at,ends_at,category,rrule,duration_minutes,is_global,congregation_id"
    base = {"select": cols, "deleted_at": "is.null", "is_published": "eq.true", "visibility": "eq.public",
            "or": f"(congregation_id.eq.{cong['id']},is_global.eq.true)", "order": "starts_at.asc", "limit": "40"}
    single = http_get(f"{url}/rest/v1/events", headers=hdr, params=[
        *base.items(), ("rrule", "is.null"), ("starts_at", f"gte.{(t - timedelta(hours=12)).isoformat()}"),
        ("starts_at", f"lte.{horizon.isoformat()}")])
    series = http_get(f"{url}/rest/v1/events", headers=hdr, params=[*base.items(), ("rrule", "not.is.null"),
                                                                    ("starts_at", f"lte.{horizon.isoformat()}")])
    events = []
    for r in (single or []) + (series or []):
        st = _parse_ts(r.get("starts_at"))
        if not st:
            continue
        en = _parse_ts(r.get("ends_at"))
        dur = (en - st) if en else timedelta(minutes=int(r.get("duration_minutes") or 90))
        starts = expand_rrule(r["rrule"], st, t, horizon) if r.get("rrule") else [st]
        for s in starts:
            if s + dur < t:
                continue
            events.append({"title": r.get("title") or "Подія", "start": s.timestamp(), "end": (s + dur).timestamp(),
                           "location": r.get("location") or "", "kind": "event",
                           "global": bool(r.get("is_global")), "category": r.get("category") or ""})
    services = services_next(cong.get("service_times") or [], t)
    items = sorted(events + services, key=lambda e: e["start"])
    seen, uniq = set(), []
    for e in items:
        k = (e["title"], int(e["start"]) // 60)
        if k not in seen:
            seen.add(k)
            uniq.append(e)
    write_church_json(cfg, uniq, t, cong.get("address") or "")
    return {"name": cong.get("name") or "", "address": cong.get("address") or "", "items": uniq[:6], "at": time.time()}


class ChurchSongs:
    """Church UA's songs API (GET /api/public/v1/songs) for the TV presenter. The key (CHURCHUA_SONGS_KEY in .env,
    songs:read scope only) stays on this Mac; the TV gets the index and, per song, the words. With no key, or while
    the API fails, the TV falls back to its demo songs (an empty index). Words are cached per song for 6 h."""
    WORDS_TTL = 6 * 3600

    def __init__(self, cfg: Cfg):
        env = read_env(cfg.folder / ".env")
        self.key = (os.getenv("CHURCHUA_SONGS_KEY") or env.get("CHURCHUA_SONGS_KEY") or "").strip()
        self.base = (os.getenv("CHURCHUA_BASE") or env.get("CHURCHUA_BASE") or "https://churches.tools").strip().rstrip("/")
        self.words: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self.wait_until = 0.0
        self.lock = threading.Lock()
        self.index = Cached(1800, self._index, "songs")
        self.cache_path = cfg.folder / "songs_cache.json"
        self.cache: Dict[str, Any] = {}
        self.cache_mtime = 0.0

    def _cache(self) -> Dict[str, Any]:
        """songs_cache.json: a read-only copy of the congregation's songbooks (no secrets), used until the songs API
        answers with the key, and whenever it fails. Reloaded when the file changes."""
        try:
            m = self.cache_path.stat().st_mtime
            if m != self.cache_mtime:
                self.cache = json.loads(self.cache_path.read_text(encoding="utf-8"))
                self.cache_mtime = m
        except FileNotFoundError:
            self.cache, self.cache_mtime = {}, 0.0
        except Exception as e:
            log.warning("songs cache unreadable: %s", e)
        return self.cache

    def _cached_index(self) -> Dict[str, Any]:
        c = self._cache()
        return {"books": [b for b in c.get("books") or [] if b.get("songs")], "sets": c.get("sets") or [],
                "source": "cache" if c.get("books") else "none", "at": time.time()}

    def _get(self, params: Optional[Dict[str, Any]] = None) -> Any:
        if time.time() < self.wait_until:
            raise RuntimeError("songs API: waiting out a rate limit")
        r = _client().get(f"{self.base}/api/public/v1/songs", params=params,
                          headers={"Authorization": f"Bearer {self.key}", "Accept": "application/json"})
        if r.status_code == 429:
            self.wait_until = time.time() + float(r.headers.get("Retry-After") or 60)
        if r.status_code in (401, 403, 422, 429):
            raise RuntimeError(f"songs API answered {r.status_code}")  # never the key or the body
        r.raise_for_status()
        return r.json()

    def _index(self) -> Dict[str, Any]:
        if not self.key:
            return self._cached_index()
        try:
            j = self._get()
        except Exception as e:
            log.warning("songs API failed, serving the songs cache: %s", e)
            return self._cached_index()
        order = {"global": 0, "own": 1, "subscribed": 2}
        books = sorted(j.get("songbooks") or [], key=lambda b: order.get(b.get("source"), 3))
        out = [{"id": b.get("id"), "title": b.get("title") or "Пісенник", "source": b.get("source") or "",
                "songs": [{"id": x.get("id"), "no": x.get("number"), "title": x.get("title") or ""}
                          for x in (b.get("songs") or []) if x.get("id")]} for b in books]
        sets = [{"id": t.get("id"), "title": t.get("title") or "Збірка", "date": t.get("scheduled_date"),
                 "items": [{"song": i.get("song_id"), "pos": i.get("position") or 0, "plan": i.get("verse_plan")}
                           for i in sorted(t.get("items") or [], key=lambda i: i.get("position") or 0) if i.get("song_id")]}
                for t in (j.get("sets") or [])]
        return {"books": [b for b in out if b["songs"]], "sets": [t for t in sets if t["items"]], "source": "churchua",
                "at": time.time()}

    def songs_words(self, ids: List[str]) -> List[Dict[str, Any]]:
        ids = [i for i in dict.fromkeys(ids) if re.fullmatch(r"[0-9a-fA-F-]{36}", i)][:50]
        now = time.time()
        with self.lock:
            missing = [i for i in ids if now - self.words.get(i, (0, None))[0] > self.WORDS_TTL]
        if missing and self.key:
            try:
                for k in range(0, len(missing), 50):
                    j = self._get({"ids": ",".join(missing[k:k + 50])})
                    with self.lock:
                        for x in j.get("songs") or []:
                            secs = [{"label": s_.get("label"), "chorus": bool(s_.get("is_chorus")), "lines": s_.get("lines") or []}
                                    for s_ in (x.get("sections") or [])]
                            order = [o.get("section") if isinstance(o, dict) else o for o in (x.get("sung_order") or [])]
                            self.words[x["id"]] = (time.time(), {
                                "id": x["id"], "title": x.get("title") or "", "credit": x.get("credit_line") or x.get("author") or "",
                                "allowed": x.get("lyrics_allowed", True) is not False, "sections": secs,
                                "order": [o for o in order if isinstance(o, int) and 0 <= o < len(secs)]})
            except Exception as e:  # keep what we have (the last good copy)
                log.warning("song words failed: %s", e)
        cw = self._cache().get("words") or {}
        with self.lock:
            return [self.words[i][1] if i in self.words else cw[i] for i in ids if i in self.words or i in cw]


def write_church_json(cfg: Cfg, items: List[Dict[str, Any]], t: datetime, address: str = "") -> None:
    """church.json next to live.json for the bot's morning brief: the next 7 days, sorted by start.
    Written atomically (temp file + os.replace) and only when the list changed; a failed fetch never reaches here,
    so the last good file stays."""
    end = (t + timedelta(days=7)).timestamp()
    out = [{"title": e.get("title") or "", "start": int(e["start"]), "end": int(e["end"]) if e.get("end") else None,
            "place": (e.get("location") or (address if e.get("kind") == "service" else "") or None), "kind": "service" if e.get("kind") == "service" else "event"}
           for e in items if e.get("start") and e["start"] <= end]
    out.sort(key=lambda e: e["start"])
    f = cfg.data / "church.json"
    try:
        old = json.loads(f.read_text(encoding="utf-8")).get("items")
    except Exception:
        old = None
    if old == out:
        return
    tmp = f.with_name(".church.json.tmp")
    tmp.write_text(json.dumps({"updated": int(time.time()), "items": out}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, f)
    log.info("church.json: %d items for the next 7 days", len(out))


# ---------------------------------------------------------------- cameras ----
class Cameras:
    """Grabs one JPEG frame per camera with ffmpeg, only while someone is looking."""

    def __init__(self, cfg: Cfg):
        self.cfg = cfg
        self.frames: Dict[int, Tuple[bytes, float]] = {}
        self.errors: Dict[int, str] = {}
        self.wanted_until = 0.0
        self.ffmpeg = shutil.which("ffmpeg") or next(
            (p for p in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg") if Path(p).exists()), None)

    def info(self) -> List[Dict[str, Any]]:
        out = []
        for i, (name, _) in enumerate(self.cfg.cameras):
            f = self.frames.get(i)
            out.append({"i": i, "name": name, "at": f[1] if f else None,
                        "motion": time.time() - self.motion.get(i, 0) < 12,
                        "error": None if f and time.time() - f[1] < 120 else
                        (self.errors.get(i) or ("немає ffmpeg" if not self.ffmpeg else None))})
        return out

    @staticmethod
    def _relay(url: str, why: Optional[Dict[str, str]] = None) -> Tuple[str, Optional[socket.socket]]:
        """macOS Local Network privacy blocks ffmpeg when launchd starts it, but this Python
        process may reach the LAN. So ffmpeg talks to a one-shot relay on 127.0.0.1 and the
        relay (in this process) talks to the camera. RTSP over TCP uses a single connection."""
        m = re.match(r"(rtsps?://)(.*@)?([^/@:]+)(?::(\d+))?(/.*)?$", url)
        if not m:
            return url, None
        host, port = m.group(3), int(m.group(4) or 554)
        lst = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        lst.bind(("127.0.0.1", 0))
        lst.listen(1)
        lst.settimeout(20)

        def pump(a: socket.socket, b: socket.socket) -> None:
            try:
                while True:
                    d = a.recv(65536)
                    if not d:
                        break
                    b.sendall(d)
            except OSError:
                pass
            finally:
                for x in (a, b):
                    try:
                        x.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        def serve() -> None:
            try:
                local, _ = lst.accept()
            except OSError:
                return
            finally:
                lst.close()
            try:
                remote = socket.create_connection((host, port), timeout=10)
            except OSError as e:
                if why is not None:
                    why["error"] = f"camera {host}:{port}: {e.strerror or e}"
                local.close()
                return
            remote.settimeout(25)
            local.settimeout(25)
            t = threading.Thread(target=pump, args=(remote, local), daemon=True)
            t.start()
            pump(local, remote)
            t.join(5)
            local.close()
            remote.close()

        threading.Thread(target=serve, daemon=True).start()
        lport = lst.getsockname()[1]
        return f"{m.group(1)}{m.group(2) or ''}127.0.0.1:{lport}{m.group(5) or ''}", lst

    def grab(self, i: int, url: str) -> None:
        why: Dict[str, str] = {}
        url, lst = self._relay(url, why)
        cmd = [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp",
               "-timeout", "10000000", "-i", url,
               "-frames:v", "1", "-an", "-vf", "scale=720:-2", "-q:v", "4", "-f", "image2", "pipe:1"]
        p = None
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 start_new_session=True)
            out, errb = p.communicate(timeout=20)
            if p.returncode == 0 and out[:2] == b"\xff\xd8" and len(out) < 4_000_000:
                self.frames[i] = (out, time.time())
                self.errors.pop(i, None)
            else:
                err = errb.decode(errors="ignore").strip().splitlines()[-1:] or ["no frame"]
                self.errors[i] = why.get("error") or re.sub(r"rtsp://[^@\s]*@", "rtsp://***@", err[0])[:120]
        except subprocess.TimeoutExpired:
            self.errors[i] = why.get("error") or "timeout"
        except OSError as e:
            self.errors[i] = str(e)[:120]
        finally:
            if p is not None and p.poll() is None:
                try:
                    os.killpg(p.pid, 9)
                except OSError:
                    p.kill()
                p.communicate()  # reap: no zombies
            if lst is not None:
                try:
                    lst.close()  # if ffmpeg never connected, free the relay at once
                except OSError:
                    pass

    # One steady RTSP session per camera while a screen looks (2026-12-14): ffmpeg keeps stream2 open through the
    # in-process relay, writes a JPEG each second to stdout and a 32×18 grey thumbnail to fd 3. The thumbnails give a
    # cheap motion score; the page refreshes faster while something moves. A dropped camera keeps its last frame and
    # reconnects quietly with backoff. Nobody looking for 75 s → the sessions close.
    motion: Dict[int, float] = {}

    def stream(self, i: int, url: str) -> None:
        backoff = 5.0
        while True:
            if not (self.cfg.cameras and self.ffmpeg and time.time() < self.wanted_until):
                time.sleep(2)
                continue
            why: Dict[str, str] = {}
            rurl, lst = self._relay(url, why)
            rfd, wfd = os.pipe()
            cmd = [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp",
                   "-timeout", "10000000", "-i", rurl, "-an",
                   "-map", "0:v", "-vf", "fps=1,scale=720:-2", "-c:v", "mjpeg", "-q:v", "5", "-f", "image2pipe", "pipe:1",
                   "-map", "0:v", "-vf", "fps=1,scale=32:18,format=gray", "-f", "rawvideo", f"pipe:{wfd}"]
            p = None
            started = time.time()
            try:
                p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     pass_fds=(wfd,), start_new_session=True)
                os.close(wfd); wfd = -1
                prev: List[bytes] = [b""]

                def thumbs() -> None:
                    with os.fdopen(rfd, "rb", buffering=0) as f:
                        buf = b""
                        while True:
                            d = f.read(576 - len(buf))
                            if not d:
                                return
                            buf += d
                            if len(buf) == 576:
                                if len(prev[0]) == 576:
                                    diff = sum(abs(a - b) for a, b in zip(buf, prev[0])) / 576
                                    if diff > 9:
                                        self.motion[i] = time.time()
                                prev[0] = buf
                                buf = b""
                threading.Thread(target=thumbs, daemon=True).start()
                buf = b""
                while p.poll() is None and time.time() < self.wanted_until:
                    d = p.stdout.read1(65536) if hasattr(p.stdout, "read1") else p.stdout.read(65536)
                    if not d:
                        break
                    buf += d
                    while True:
                        s0 = buf.find(b"\xff\xd8")
                        e0 = buf.find(b"\xff\xd9", s0 + 2) if s0 >= 0 else -1
                        if s0 < 0 or e0 < 0:
                            break
                        jpg = buf[s0:e0 + 2]
                        buf = buf[e0 + 2:]
                        if len(jpg) < 4_000_000:
                            self.frames[i] = (jpg, time.time())
                            self.errors.pop(i, None)
                            backoff = 5.0
                    if len(buf) > 8_000_000:
                        buf = b""
                if i in self.frames and time.time() - self.frames[i][1] > 30:
                    self.errors[i] = why.get("error") or "немає кадрів"
            except Exception as e:
                self.errors[i] = why.get("error") or str(e)[:120]
            finally:
                if wfd >= 0:
                    os.close(wfd)
                if p is not None:
                    if p.poll() is None:
                        try:
                            os.killpg(p.pid, 15)
                            p.wait(3)
                        except Exception:
                            try:
                                os.killpg(p.pid, 9)
                            except OSError:
                                pass
                    try:
                        p.communicate(timeout=3)
                    except Exception:
                        pass
                if lst is not None:
                    try:
                        lst.close()
                    except OSError:
                        pass
            if time.time() < self.wanted_until:   # dropped while wanted: wait, then reconnect
                if time.time() - started > 120:
                    backoff = 5.0
                time.sleep(backoff)
                backoff = min(60.0, backoff * 2)

    def run(self) -> None:
        if os.environ.get("HUB_CAM_ONESHOT") != "1":
            for i, (_, url) in enumerate(self.cfg.cameras):
                threading.Thread(target=self.stream, args=(i, url), daemon=True, name=f"cam{i}").start()
            while True:
                if self.frames and time.time() > self.wanted_until + 600:
                    self.frames.clear()  # nobody looking for 10 min: drop the pictures
                time.sleep(15)
        while True:  # one thread, one grab at a time: grabs never overlap
            try:
                if self.cfg.cameras and self.ffmpeg and time.time() < self.wanted_until:
                    for i, (_, url) in enumerate(self.cfg.cameras):
                        self.grab(i, url)
                elif self.frames and time.time() > self.wanted_until + 600:
                    self.frames.clear()  # nobody looking for 10 min: drop the pictures
            except Exception as e:  # never let the camera thread die
                log.warning("cameras: %s", e)
            time.sleep(self.cfg.cam_seconds)


class ServerShare:
    """One source for the outside data (weather + air, church events): the server's page fetches them, and the
    Mac's hubcast takes them from there in one small request every 4 min instead of calling the same APIs again.
    Only on the Mac (it knows the server's address); if the server can't be reached or its value is stale, the
    Mac fetches by itself as before, so the Hub keeps working when the server is away."""

    def __init__(self) -> None:
        self.lock, self.at, self.value = threading.Lock(), 0.0, None
        try:
            host = (HERE / "cloud" / "web_host.txt").read_text().strip()
            key = (HERE / "server_web_token.txt").read_text().strip()
            self.url = f"https://{host}/api/hub?k={urllib_quote(key)}" if host and key else ""
        except OSError:
            self.url = ""

    def get(self, field: str) -> Any:
        if not self.url:
            raise LookupError("no server")
        with self.lock:
            if self.value is None or time.time() - self.at > 240:
                import urllib.request
                with urllib.request.urlopen(self.url, timeout=10) as r:
                    self.value, self.at = json.loads(r.read()), time.time()
        v = (self.value or {}).get(field)
        if not v or (isinstance(v, dict) and (v.get("stale") or v.get("error"))):
            raise LookupError(f"server has no fresh {field}")
        return v


SHARE = ServerShare()


def shared(field: str, direct):
    """The server's copy when it is fresh, else our own fetch."""
    def fn():
        try:
            return SHARE.get(field)
        except Exception as e:
            log.debug("%s from the server: %s; fetching here", field, e)
            return direct()
    return fn


# ------------------------------------------------------------------ state ----
class Hub:
    def __init__(self, cfg: Cfg):
        self.cfg = cfg
        self.weather = Cached(600, shared("weather", lambda: fetch_weather(cfg)), "weather")
        self.songs = ChurchSongs(cfg)
        self.church = Cached(300, shared("church", lambda: fetch_church(cfg)), "church")  # Church UA every 5 min (was 15)
        self.cams = Cameras(cfg)
        self.timers = Timers(HERE / ".state" / "timers.json")
        self.cast_state: Dict[str, Any] = {}
        self._good: Dict[str, Tuple[float, Dict[str, Any]]] = {}  # name -> (mtime, last good value)
        self._payload: Dict[bool, Tuple[float, bytes, bytes]] = {}
        self._payload_lock = threading.Lock()
        self._page: Tuple[float, bytes, bytes] = (0.0, b"", b"")
        # Pushed updates: the version goes up whenever live.json or schedule.json lands; streams wait on it.
        self.version = 0
        self.changed = threading.Condition()
        self.streams = 0

    def bump(self, why: str = "") -> None:
        """New data on disk: drop the cached payload and wake every open stream."""
        with self._payload_lock:
            self._payload.clear()
        with self.changed:
            self.version += 1
            self.changed.notify_all()

    def watch(self) -> None:
        """Wakes within ~0.1 s of the mirror replacing live.json or schedule.json. kqueue on the folder (the mirror
        swaps files in with os.replace, so a watch on the old file would go deaf); a 1 s stat loop if kqueue fails."""
        names = ("live.json", "schedule.json")
        def stamp():
            out = []
            for n in names:
                try:
                    out.append((self.cfg.data / n).stat().st_mtime_ns)
                except OSError:
                    out.append(0)
            return out
        last = stamp()
        kq = fd = None
        try:
            import select
            kq = select.kqueue()
            fd = os.open(str(self.cfg.data), os.O_RDONLY)
            ev = select.kevent(fd, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                               fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_ATTRIB)
            kq.control([ev], 0, 0)
            log.info("watching %s for new data (kqueue)", self.cfg.data)
        except Exception as e:  # not macOS/BSD, or no access: poll
            log.info("file watch unavailable (%s); checking every second", e)
            kq = None
        while True:
            try:
                if kq is not None:
                    kq.control(None, 4, 5.0)   # returns on any change in the folder, or after 5 s
                    time.sleep(0.05)           # let a burst of renames settle
                else:
                    time.sleep(1.0)
                cur = stamp()
                if cur != last:
                    last = cur
                    self.bump()
            except Exception as e:
                log.warning("watch: %s", e)
                time.sleep(2)

    def _json(self, name: str) -> Dict[str, Any]:
        """Re-reads only when the file changed; a missing or half-written file keeps the last good value."""
        f = self.cfg.data / name
        old = self._good.get(name)
        try:
            mt = f.stat().st_mtime_ns
            if old and old[0] == mt:
                return old[1]
            v = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(v, dict):
                raise ValueError("not an object")
            # A mirror that resends an older copy (reconnect, restore) never moves the screens back in time.
            ow, nw = (_num(old[1].get("written")) if old else None), _num(v.get("written"))
            if ow and nw and nw < ow - 1:
                log.info("%s is older than the copy on screen (%.0f s); keeping the newer one", name, ow - nw)
                self._good[name] = (mt, old[1])
                return old[1]
            self._good[name] = (mt, v)
            return v
        except (OSError, ValueError) as e:
            if old:
                log.debug("%s unreadable (%s); keeping last good", name, e)
                return old[1]
            return {}

    def payload_bytes(self, tv: bool = False) -> Tuple[bytes, bytes]:
        """JSON and its gzip, built at most once every 3 s however many clients poll."""
        now = time.time()
        self.cams.wanted_until = now + 75
        at, raw, gz = self._payload.get(tv, (0.0, b"", b""))
        if now - at < 3 and raw:
            return raw, gz
        with self._payload_lock:
            at, raw, gz = self._payload.get(tv, (0.0, b"", b""))
            if time.time() - at < 3 and raw:
                return raw, gz
            d = self.payload()
            if tv:
                d["details"] = details_view(self.cfg.data / "history.db", self.live(), d["now"])
            raw = json.dumps(d, ensure_ascii=False, default=str, separators=(",", ":")).encode()
            gz = gzip.compress(raw, 5)
            self._payload[tv] = (time.time(), raw, gz)
            return raw, gz

    def page(self) -> Tuple[bytes, bytes]:
        f = hub_file()
        mt = f.stat().st_mtime
        if mt != self._page[0]:
            raw = f.read_bytes()
            self._page = (mt, raw, gzip.compress(raw, 6))
        return self._page[1], self._page[2]

    def live(self) -> Dict[str, Any]:
        return self._json("live.json")

    def want_cast(self, live: Optional[Dict[str, Any]] = None) -> bool:
        mode = self.cfg.mode
        if mode == "off":
            return False
        live = live if live is not None else self.live()
        alert = self.alerting(live)
        if mode == "alerts":
            return alert
        if self.cfg.night == "off" and in_quiet(self.cfg.quiet) and not alert:
            return False
        return True

    def alerting(self, live: Dict[str, Any]) -> bool:
        if grid_state(live) == "off" or air_view(live)["active"]:
            return True
        return schedule_view(self._json("schedule.json"), now_local(), self.cfg.city)["mine_emergency"]

    def payload(self) -> Dict[str, Any]:
        now, t = time.time(), now_local()
        live = self.live()
        self.cams.wanted_until = now + 75
        return {
            "now": now, "tz": "Europe/Kyiv", "night": in_quiet(self.cfg.quiet, t),
            "power": dict(power_view(live, now), time_left_smoothed=time_left_view(
                self.cfg.data / "history.db", live, now, float(os.getenv("BATTERY_EMPTY_PERCENT", "10") or 10))),
            "air": air_view(live),
            "schedule": dict(schedule_view(self._json("schedule.json"), t, self.cfg.city), queue=self.cfg.queue),
            "history": merge_series(history_view(self.cfg.data / "history.db", now), live),
            "charge": charge_view(live),
            "weather": self.weather.get(), "church": self.church.get(),
            "cams": self.cams.info(), "cam_seconds": self.cfg.cam_seconds,
            # The bot's smart extras, passed through as they are (each absent or null until the bot writes it).
            "smart": {k: live.get(k) for k in ("morning_brief", "readiness", "battery_health", "appliance_hint",
                                                "schedule_accuracy", "status_text", "runtime_learned", "soc_forecast",
                                                "outage_forecast", "runner")},
            "charge_text": {k: (live.get("charge") or {}).get(k) for k in ("status_text", "reason_text")},
            # The page's own version: an open screen reloads itself when hub.html changes (new design in ~30 s).
            "page_v": int(hub_file().stat().st_mtime),
            "release": release_version(),
            "played": self.cast_state.get("played"),
            "timers": self.timers.view(now),
        }


# ------------------------------------------------------------------- http ----
_SEEN: Dict[Tuple[str, str], float] = {}


def make_handler(hub: Hub, key: str):
    class H(BaseHTTPRequestHandler):
        server_version = "hubcast"
        timeout = 10  # per-socket: a stuck client cannot hold a thread

        def log_message(self, *a):  # quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str, extra: Optional[Dict[str, str]] = None,
                  gz: Optional[bytes] = None):
            if gz is not None and "gzip" in (self.headers.get("Accept-Encoding") or ""):
                body, extra = gz, dict(extra or {}, **{"Content-Encoding": "gzip"})
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, socket.timeout):
                pass

        def _stream(self, tv: bool) -> None:
            """Server-Sent Events: the full payload as soon as new data lands, and at least every 30 s (clock-driven
            parts: weather, church, cameras). A comment every 15 s keeps the connection alive. At most 6 at once."""
            if hub.streams >= 6:
                return self._send(503, b"busy", "text/plain")
            hub.streams += 1
            log.info("live stream opened by %s (%d open)", self.client_address[0], hub.streams)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                self.connection.settimeout(60)
                self.wfile.write(b"retry: 3000\n\n")
                seen, sent_at = -1, 0.0
                while True:
                    with hub.changed:
                        if hub.version == seen and time.time() - sent_at < 30:
                            hub.changed.wait(15)
                    if hub.version != seen or time.time() - sent_at >= 30:
                        seen = hub.version
                        raw, _ = hub.payload_bytes(tv=tv)
                        self.wfile.write(b"event: hub\ndata: " + raw + b"\n\n")
                        sent_at = time.time()
                    else:
                        self.wfile.write(b": ka\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
                pass
            finally:
                hub.streams -= 1
                self.close_connection = True

        def _refuse(self):
            self._send(405, b"method not allowed", "text/plain")

        do_PUT = do_DELETE = do_PATCH = _refuse

        def do_POST(self):
            """Only the Hub page's own actions (timers for now): key in the address, a small JSON body."""
            u = urlparse(self.path)
            if len(self.path) > 2048 or not secrets.compare_digest((parse_qs(u.query).get("k") or [""])[0], key):
                return self._send(403, b"forbidden", "text/plain")
            if u.path != "/api/timers":
                return self._refuse()
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 < n <= 2048:
                    return self._send(413, b"too big", "text/plain")
                a = json.loads(self.rfile.read(n))
                assert isinstance(a, dict)
            except Exception:
                return self._send(400, b"bad request", "text/plain")
            ok = hub.timers.act(a, time.time())
            hub.bump("timers")
            raw = json.dumps({"ok": ok, "timers": hub.timers.view(time.time())}, ensure_ascii=False).encode()
            return self._send(200 if ok else 409, raw, "application/json; charset=utf-8")

        def do_GET(self):
            if len(self.path) > 2048:
                return self._send(414, b"too long", "text/plain")
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/cast/receiver.html":   # our Cast receiver: the page only, its key comes in a Cast message
                raw, gz = hub.page()
                return self._send(200, raw, "text/html; charset=utf-8", {"Cache-Control": "no-cache"}, gz=gz)
            if not secrets.compare_digest((q.get("k") or [""])[0], key):
                return self._send(403, b"forbidden", "text/plain")
            ip = self.client_address[0]
            if ip != "127.0.0.1" and time.time() - _SEEN.get((ip, u.path), 0) > 300:  # who is reading, once per 5 min
                _SEEN[(ip, u.path)] = time.time()
                log.info("client %s: %s", ip, u.path)
            if u.path in ("/", "/index.html"):
                raw, gz = hub.page()
                return self._send(200, raw, "text/html; charset=utf-8", gz=gz)
            if u.path == "/api/hub":
                raw, gz = hub.payload_bytes(tv=(q.get("tv") or [""])[0] == "1")
                tag = '"%x"' % (zlib.crc32(raw) & 0xFFFFFFFF)
                if self.headers.get("If-None-Match") == tag:
                    return self._send(304, b"", "application/json", {"ETag": tag})
                return self._send(200, raw, "application/json; charset=utf-8", {"ETag": tag}, gz=gz)
            if u.path == "/status":
                return self._send(200, status_page(hub, key), "text/html; charset=utf-8")
            if u.path == "/api/tap":  # touch probe: does a tap on the cast page reach it? (one line per 2 s at most)
                if time.time() - _SEEN.get(("tap", ip), 0) > 2:
                    _SEEN[("tap", ip)] = time.time()
                    log.info("hub tap from %s on %s", ip, re.sub(r"[^\w.\-]", "", (q.get("on") or ["?"])[0])[:40])
                return self._send(204, b"", "text/plain")
            if u.path == "/api/songs":
                v = hub.songs.index.get() or {"books": [], "sets": []}
                return self._send(200, json.dumps(v, ensure_ascii=False).encode(), "application/json; charset=utf-8")
            if u.path == "/api/songs/words":
                ids = ((q.get("ids") or [""])[0]).split(",")
                v = {"songs": hub.songs.songs_words(ids)}
                return self._send(200, json.dumps(v, ensure_ascii=False).encode(), "application/json; charset=utf-8")
            if u.path == "/api/hub/stream":
                return self._stream((q.get("tv") or [""])[0] == "1")
            m = re.fullmatch(r"/cam/(\d+)\.jpg", u.path)
            if m:
                f = hub.cams.frames.get(int(m.group(1)))
                if f:
                    return self._send(200, f[0], "image/jpeg")
                return self._send(404, b"no frame", "text/plain")
            return self._send(404, b"not found", "text/plain")

    return H


# ------------------------------------------------------------------- cast ----
def lan_ip(towards: Optional[str]) -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((towards or "8.8.8.8", 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class Supervisor:
    """Keeps DashCast showing our page while the Hub is idle."""

    SHORT_RUN = 240  # a cast closed sooner than this was probably closed by a person

    def __init__(self, hub: Hub, key: str):
        self.hub, self.key = hub, key
        self.cast = None
        self.dash = None
        self.rx = None
        self.rx_at = 0.0
        self.browser = None
        self.ours_since: Optional[float] = None
        self.hold_until = 0.0
        self.fails = 0
        self.page_mt: Optional[float] = None  # hub.html's mtime when we last loaded it on the Hub
        # Sharing the screen: the Hub shows one app at a time, so we step aside for anything else and come back
        # as soon as it is over. Status pushes from the Hub wake the loop at once instead of the 15 s poll.
        self.wake = threading.Event()
        self.seen: Tuple[Any, str] = (None, "")
        self.yielded_to: Optional[str] = None   # the app that took the screen from us
        self.other_ended: Optional[float] = None  # when it gave the screen back (to time our return)
        self.paused_since: Optional[float] = None
        self.last_cast = 0.0
        self.left_at: Optional[float] = None   # when our page left the screen, verdict pending
        self.left_ran = 0.0

    # status listeners (called from pychromecast's thread): just wake the loop
    def new_cast_status(self, status) -> None:
        self.wake.set()

    def new_media_status(self, status) -> None:
        self.wake.set()
        try:  # what was just played, for a quiet «Щойно грало» line on the page
            md = getattr(status, "media_metadata", None) or {}
            title = md.get("title") or md.get("songName")
            if title and self.cast and not self.ours_app(getattr(self.cast.status, "app_id", None)):
                self.hub.cast_state["played"] = {"title": str(title)[:80],
                                                 "artist": str(md.get("artist") or md.get("albumArtist") or "")[:60],
                                                 "at": time.time()}
        except Exception:
            pass

    def _cast_now(self, now: float, why: str) -> None:
        if self.last_cast and now - self.last_cast < 120:   # never flash: one cast per 2 minutes at most
            self.hold_until = self.last_cast + 120
            log.info("Would cast (%s) but cast %.0f s ago; next try in %.0f s", why, now - self.last_cast,
                     self.hold_until - now)
            return
        self.hub.payload_bytes()  # warm: the page's first request is served from cache
        url = self.url()
        log.info("Casting %s (%s)", url.split("?")[0], why)
        if self.rx_on(now) and getattr(self, "cast_to", "") == "server":
            log.info("Casting our receiver app %s (%s)", self.hub.cfg.cast_app, why)
            self.rx_at = now
            self.rx.launch(callback_function=lambda *a: self.rx_key(), force_launch=True)
        else:
            self.dash.load_url(url, force=False)
        self.last_cast = now
        self.hold_until = now + 20
        self.ours_since = None

    def rx_on(self, now: float) -> bool:
        return bool(self.hub.cfg.cast_app and self.rx is not None and now >= getattr(self, "rx_off_until", 0))

    def rx_key(self) -> None:
        """Hand our receiver the page key (in a Cast message: never in the address the console stores)."""
        try:
            k = (parse_qs(urlparse(self.hub.cfg.cast_url).query).get("k") or [""])[0]   # the server page's own key
            self.rx.send_message({"k": k})
        except Exception as e:
            log.info("receiver key not sent (%s)", e)

    def ours_app(self, app: Any) -> bool:
        return app == DASHCAST_APP or bool(self.hub.cfg.cast_app and app == self.hub.cfg.cast_app)

    def _host(self) -> Optional[str]:
        ci = getattr(self.cast, "cast_info", None)
        return getattr(ci, "host", None) or getattr(self.cast, "host", None)

    def lan_url(self) -> str:
        return f"http://{lan_ip(self._host())}:{self.hub.cfg.port}/?k={self.key}"

    def server_ok(self) -> bool:
        u = self.hub.cfg.cast_url
        if not u.startswith("https://"):
            return False
        try:
            p = urlparse(u)
            return _client().get(f"{p.scheme}://{p.netloc}/healthz", timeout=4).status_code == 200
        except Exception:
            return False

    def url(self) -> str:
        """The server page when it answers (HUB_CAST_URL), else this Mac's page; remembers which one it cast."""
        if self.server_ok():
            self.cast_to = "server"
            return self.hub.cfg.cast_url
        self.cast_to = "lan"
        return self.lan_url()

    def recheck_target(self, now: float, ours: bool) -> bool:
        """While our page is on screen, every minute: server page gone (2 failed checks) -> reopen on this Mac's page;
        on the Mac's page and the server answers again -> back to the server page (at most every 10 minutes)."""
        if not ours or not self.hub.cfg.cast_url or now - getattr(self, "_target_at", 0) < 60:
            return False
        self._target_at = now
        ok = self.server_ok()
        to = getattr(self, "cast_to", None) or "lan"   # on screen since before a restart: treat as this Mac's page
        self._srv_fail = 0 if ok else getattr(self, "_srv_fail", 0) + 1
        if to == "server" and self._srv_fail >= 2:
            why = "server page not answering: back to this Mac's page"
        elif to == "lan" and ok and now - getattr(self, "_back_at", 0) > 600:
            self._back_at = now
            why = "server page answers again: switching to it"
        else:
            return False
        self.cast.quit_app()
        self.ours_since = None
        self.hold_until = now + 4
        self.last_cast = 0.0
        log.info("%s", why)
        return True

    def _stop_browser(self) -> None:
        b, self.browser = self.browser, None
        if b is not None:
            try:
                b.stop_discovery()
            except Exception:
                pass

    def connect(self) -> bool:
        import pychromecast
        from pychromecast.controllers.dashcast import DashCastController
        name = self.hub.cfg.name
        if name:
            casts, browser = pychromecast.get_listed_chromecasts(friendly_names=[name], timeout=15)
        else:
            casts, browser = pychromecast.get_chromecasts(timeout=15)
        # Keep discovery running while connected: the cast socket resolves the Hub
        # through the same zeroconf instance, so stopping it here breaks the connection.
        self._stop_browser()
        self.browser = browser

        def model(c):
            return (getattr(getattr(c, "cast_info", None), "model_name", None) or getattr(c, "model_name", "") or "")

        def fname(c):
            return (getattr(getattr(c, "cast_info", None), "friendly_name", None) or getattr(c, "name", "") or "")

        if not name:
            casts = [c for c in casts if "hub" in model(c).lower()] or []
        if not casts:
            self._stop_browser()
            log.warning("No Nest Hub found%s; retrying later", f" named {name!r}" if name else "")
            return False
        self.cast = casts[0]
        self.cast.wait(timeout=15)
        self.dash = DashCastController()
        self.cast.register_handler(self.dash)
        self.rx = None
        if self.hub.cfg.cast_app:
            from pychromecast.controllers import BaseController
            self.rx = BaseController(RX_NS, self.hub.cfg.cast_app)
            self.cast.register_handler(self.rx)
        try:
            self.cast.register_status_listener(self)
            self.cast.media_controller.register_status_listener(self)
        except Exception as e:
            log.info("status push unavailable (%s); checking every 5 s", e)
        log.info("Connected to %s (%s) at %s", fname(self.cast), model(self.cast), self._host())
        self.hub.cast_state.update(device=fname(self.cast), model=model(self.cast))
        return True

    def step(self) -> None:
        now = time.time()
        st = self.cast.status
        app = getattr(st, "app_id", None)
        disp = (getattr(st, "display_name", None) or "").lower()
        ours = self.ours_app(app)
        if self.rx_at:   # our receiver was asked for: on screen within 30 s, else DashCast for the next 6 h
            if app == self.hub.cfg.cast_app:
                self.rx_at = 0.0
                self.rx_key()
            elif now - self.rx_at > 30:
                self.rx_at = 0.0
                self.rx_off_until = now + 6 * 3600
                self.last_cast = 0.0
                log.warning("Our receiver app %s did not open (Hub shows %s): DashCast for 6 h", self.hub.cfg.cast_app,
                            app)
        idle = app in IDLE_APPS or disp in IDLE_NAMES
        # A new hub.html: reload it on the Hub right away, but only while the Hub is showing our page.
        try:
            mt = hub_file().stat().st_mtime
        except OSError:
            mt = None
        if self.page_mt is None:
            self.page_mt = mt
        elif ours and mt and mt != self.page_mt and self.dash is not None:
            self.page_mt = mt
            if app != DASHCAST_APP:   # our receiver reloads itself softly on the new version: no relaunch, no blink
                log.info("hub.html changed: our receiver reloads it in place")
                return
            # DashCast ignores a new address while it runs, so close it and open it again at once (no backoff:
            # this close is ours, not a person's). The Hub shows its home screen for a few seconds in between.
            self.cast.quit_app()
            self.ours_since = None
            self.hold_until = now + 4
            self.last_cast = 0.0  # our own reopen: not limited by the 2-minute rule
            log.info("hub.html changed: reopening the page on the Hub")
            return
        if self.recheck_target(now, ours):
            return
        want = self.hub.want_cast()
        self.hub.cast_state.update(app=app, app_name=disp, ours=ours, want=want, mode=self.hub.cfg.mode,
                                   hold_until=self.hold_until, checked=now)
        name = disp or str(app)
        if (app, disp) != self.seen:  # log every change of what the Hub shows, with the decision
            prev_ours, self.seen = self.ours_app(self.seen[0]), (app, disp)
            log.info("Hub shows: %s%s", name, " (idle)" if idle else "")
            if ours and self.other_ended:
                log.info("Dashboard back on screen %.0f s after %s ended", now - self.other_ended,
                         self.yielded_to or "the other app")
                self.other_ended = None
                self.yielded_to = None
            elif ours:
                self.yielded_to = None
            elif (prev_ours or self.left_at) and not idle:
                self.yielded_to = name
                self.left_at = None
                log.info("Stepping aside for %s (no backoff: it took the screen, nobody closed us)", name)
            elif idle and self.yielded_to and self.other_ended is None:
                self.other_ended = now
                log.info("%s ended: coming back in 20 s", self.yielded_to)
        if ours:
            self.paused_since = None
            if self.ours_since is None:
                self.ours_since = now
            if not want:
                log.info("Stopping the dashboard (mode %s)", self.hub.cfg.mode)
                self.cast.quit_app()
                self.ours_since = None
                self.hold_until = now + 30
            return
        if self.ours_since is not None and idle and self.left_at is None:
            # We just left the screen. Another app often appears only a few seconds later (the Hub passes
            # through its home screen, up to ~15 s for a slow app), so the verdict waits 20 s: taken by an app, or closed by a person.
            self.left_at, self.left_ran = now, now - self.ours_since
            return
        if self.left_at is not None and idle and now - self.left_at < 20:
            return
        if self.ours_since is not None:
            ran = self.left_ran if self.left_at else now - self.ours_since
            self.ours_since = None
            self.left_at = None
            if idle and self.yielded_to is None and ran < self.SHORT_RUN:
                self.hold_until = now + self.hub.cfg.backoff
                log.info("Dashboard closed after %.0fs, probably by hand; waiting %.0f min", ran,
                         self.hub.cfg.backoff / 60)
            elif idle and self.yielded_to is None:
                self.hold_until = now + self.hub.cfg.recast
                log.info("Dashboard ended after %.0f min; back in %.0f s", ran / 60, self.hub.cfg.recast)
        if not want:
            return
        if not idle:
            # Someone else's app. Music: never while it plays; take the screen back 30 s after it finished,
            # or after 5 min paused. Anything without a media status (a timer, a call, the doorbell): wait for idle.
            ms = None
            try:
                if now - getattr(self, "_asked", 0) > 10:  # ask the other app for its player state (cheap)
                    self._asked = now
                    self.cast.media_controller.update_status()
                ms = self.cast.media_controller.status
            except Exception:
                pass
            state = getattr(ms, "player_state", "UNKNOWN") or "UNKNOWN"
            reason = getattr(ms, "idle_reason", None)
            if state in ("PLAYING", "BUFFERING"):
                self.paused_since = None
            elif state == "PAUSED":
                self.paused_since = self.paused_since or now
                if now - self.paused_since >= 300 and now >= self.hold_until:
                    self._cast_now(now, f"{name} paused for 5 min")
            elif state == "IDLE" and reason in ("FINISHED", "CANCELLED", "ERROR"):
                self.paused_since = self.paused_since or now
                if now - self.paused_since >= 30 and now >= self.hold_until:
                    self.yielded_to = self.yielded_to or name
                    self.other_ended = self.other_ended or self.paused_since
                    self._cast_now(now, f"{name} finished playing")
            return
        self.paused_since = None
        if self.yielded_to and self.other_ended and now - self.other_ended < 20:
            return
        if now < self.hold_until:
            return
        self._cast_now(now, f"after {self.yielded_to}" if self.yielded_to else "Hub idle")

    def run(self) -> None:
        delay = 30
        while True:
            try:
                if self.cast is None and not self.connect():
                    time.sleep(delay)
                    delay = min(delay * 2, 600)
                    continue
                delay = 30
                self.wake.clear()
                self.step()
                self.fails = 0
            except Exception as e:
                self.fails += 1
                log.warning("Cast check failed (%s): %s", self.fails, e)
                if self.fails >= 3:
                    try:
                        if self.cast:
                            self.cast.disconnect(timeout=5)
                    except Exception:
                        pass
                    self.cast = None
                    self._stop_browser()
                    self.fails = 0
            # Wake when the Hub reports a change, or after 5 s so a pending return (the 20 s grace, a paused
            # player) is checked on time; never busier than once a second.
            self.wake.wait(5)
            time.sleep(1)


# ------------------------------------------------------------------- main ----
def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--no-cast", action="store_true", help="only serve the page")
    ap.add_argument("--url", action="store_true", help="print the page address and exit")
    ap.add_argument("--list", action="store_true", help="list cast devices and exit")
    ap.add_argument("--log-file", help="log here, rotated at 1 MB (used by the service)")
    args = ap.parse_args()
    fmt = "%(asctime)s %(levelname)s %(message)s"
    if args.log_file:  # the service: rotate at 1 MB, keep 2 old files
        h = logging.handlers.RotatingFileHandler(args.log_file, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
        h.setFormatter(logging.Formatter(fmt))
        logging.basicConfig(level=logging.INFO, handlers=[h])
    else:
        logging.basicConfig(level=logging.INFO, format=fmt)
    for noisy in ("httpx", "httpcore", "zeroconf", "pychromecast"):
        logging.getLogger(noisy).setLevel(logging.WARNING if noisy != "zeroconf" else logging.ERROR)
    import warnings
    warnings.filterwarnings("ignore", message=".*OpenSSL.*")
    cfg = Cfg()
    key = token(cfg.folder)
    if args.list:
        import pychromecast
        casts, browser = pychromecast.get_chromecasts(timeout=10)
        browser.stop_discovery()
        for c in casts:
            ci = getattr(c, "cast_info", c)
            print(f"{getattr(ci, 'friendly_name', '?')!r:34} {getattr(ci, 'model_name', '?'):24} {getattr(ci, 'host', '?')}")
        return
    if args.url:
        print(f"http://{lan_ip(None)}:{cfg.port}/?k={key}")
        return
    hub = Hub(cfg)
    class Server(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 128  # the default 5 drops connections under bursts
        block_on_close = False

    srv = Server(("0.0.0.0", cfg.port), make_handler(hub, key))
    threading.Thread(target=srv.serve_forever, daemon=True, name="http").start()
    threading.Thread(target=hub.cams.run, daemon=True, name="cams").start()
    threading.Thread(target=hub.watch, daemon=True, name="watch").start()

    def heartbeat() -> None:  # one line every 30 min: memory and threads, to spot leaks
        import resource
        while True:
            time.sleep(1800)
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1048576
            log.info("alive: threads %d, peak RSS %.1f MB", threading.active_count(), rss)
    threading.Thread(target=heartbeat, daemon=True, name="heartbeat").start()
    log.info("Hub page on http://%s:%s/?k=… (mode %s, %d camera(s))", lan_ip(None), cfg.port, cfg.mode,
             len(cfg.cameras))
    if args.no_cast or cfg.mode == "off":
        threading.Event().wait()
    Supervisor(hub, key).run()


if __name__ == "__main__":
    main()
