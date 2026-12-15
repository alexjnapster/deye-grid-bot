"""Local history (SQLite): readings for charts, grid on/off events for stats."""
from __future__ import annotations

import io
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

KEEP_DAYS = 90


@dataclass
class Period:
    off_seconds: float = 0.0
    outages: int = 0
    longest: float = 0.0
    covered: float = 0.0  # seconds of the window with a known state
    v_min: float | None = None
    v_avg: float | None = None
    v_max: float | None = None


class _Rows:
    """A finished query: rows already fetched, so no cursor is shared between threads."""
    __slots__ = ("rows",)

    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def __iter__(self):
        return iter(self.rows)


class LockedDB:
    """One SQLite connection shared by the bot loop and the chart worker threads, one query at a time.
    WAL mode lets the menu bar app and the Nest Hub read while the bot writes."""

    def __init__(self, path: str):
        self._c = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._lock = threading.RLock()
        with self._lock:
            if path != ":memory:":
                self._c.execute("PRAGMA journal_mode=WAL")
            self._c.execute("PRAGMA synchronous=NORMAL")   # safe with WAL, far fewer disk syncs
            self._c.execute("PRAGMA temp_store=MEMORY")
            self._c.execute("PRAGMA cache_size=-4000")      # 4 MB page cache, no more

    def execute(self, sql, params=()):
        with self._lock:
            return _Rows(self._c.execute(sql, params).fetchall())

    def executemany(self, sql, seq):
        with self._lock:
            self._c.executemany(sql, seq)

    def executescript(self, sql):
        with self._lock:
            self._c.executescript(sql)

    def commit(self):
        with self._lock:
            self._c.commit()

    def close(self):
        with self._lock:
            self._c.close()


class History:
    def __init__(self, path: str):
        self.db = LockedDB(path)  # /chart renders in a worker thread
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS samples (
                ts REAL PRIMARY KEY, voltage REAL, soc REAL, load REAL, battery REAL, grid TEXT);
            CREATE TABLE IF NOT EXISTS events (ts REAL PRIMARY KEY, state TEXT NOT NULL);
        """)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(samples)")}
        for col in ("gridw", "amps"):  # added later: grid power (W) and the grid-charge current in force
            if col not in cols:
                self.db.execute(f"ALTER TABLE samples ADD COLUMN {col} REAL")
        self.db.commit()
        self._last_prune = 0.0

    def close(self) -> None:
        self.db.close()

    # ---- writing ------------------------------------------------------------
    def add_sample(self, ts, voltage, soc, load, battery, grid, gridw=None, amps=None) -> None:
        self.db.execute("INSERT OR REPLACE INTO samples (ts, voltage, soc, load, battery, grid, gridw, amps) "
                        "VALUES (?,?,?,?,?,?,?,?)", (ts, voltage, soc, load, battery, grid, gridw, amps))
        self.db.commit()
        if time.time() - self._last_prune > 86400:
            self._last_prune = time.time()
            cutoff = time.time() - KEEP_DAYS * 86400
            self.db.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
            self.db.commit()
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")   # keep the -wal file small
            self.db.execute("PRAGMA optimize")

    def add_event(self, ts: float, state: str) -> None:
        last = self.db.execute("SELECT state FROM events ORDER BY ts DESC LIMIT 1").fetchone()
        if last and last[0] == state:
            return
        self.db.execute("INSERT OR REPLACE INTO events VALUES (?,?)", (ts, state))
        self.db.commit()

    # ---- reading ------------------------------------------------------------
    def period(self, start: float, end: float) -> Period:
        p = Period()
        before = self.db.execute("SELECT ts, state FROM events WHERE ts <= ? ORDER BY ts DESC LIMIT 1",
                                 (start,)).fetchone()
        rows = self.db.execute("SELECT ts, state FROM events WHERE ts > ? AND ts < ? ORDER BY ts",
                               (start, end)).fetchall()
        end = min(end, time.time())
        segments = []
        cur_ts, cur_state = (start, before[1]) if before else (None, None)
        for ts, state in rows:
            if cur_state is not None:
                segments.append((cur_ts, ts, cur_state))
            cur_ts, cur_state = ts, state
        if cur_state is not None:
            segments.append((cur_ts, end, cur_state))
        # Outages: count those that started inside the window; time counts any overlap.
        for a, b, state in segments:
            p.covered += b - a
            if state == "off":
                p.off_seconds += b - a
        for i, (ts, state) in enumerate(rows):
            if state != "off":
                continue
            p.outages += 1
            nxt = next((t for t, s in rows[i + 1:] if s == "on"), None)
            if nxt is None:
                after = self.db.execute("SELECT ts FROM events WHERE ts >= ? AND state='on' ORDER BY ts LIMIT 1",
                                        (end,)).fetchone()
                nxt = min(after[0], time.time()) if after else min(end, time.time())
            p.longest = max(p.longest, nxt - ts)
        v = self.db.execute(
            "SELECT MIN(voltage), AVG(voltage), MAX(voltage) FROM samples "
            "WHERE ts >= ? AND ts < ? AND grid='on' AND voltage IS NOT NULL", (start, end)).fetchone()
        p.v_min, p.v_avg, p.v_max = v
        return p

    def samples(self, start: float, end: float) -> list[tuple]:
        return self.db.execute("SELECT ts, voltage, soc, load, grid FROM samples WHERE ts >= ? AND ts <= ? ORDER BY ts",
                               (start, end)).fetchall()

    def charge_series(self, start: float, end: float) -> list[tuple]:
        """(ts, voltage, amps, battery W, grid W) for the charge chart."""
        return self.db.execute("SELECT ts, voltage, amps, battery, gridw FROM samples WHERE ts >= ? AND ts <= ? "
                               "ORDER BY ts", (start, end)).fetchall()

    def events(self, start: float, end: float) -> list[tuple]:
        before = self.db.execute("SELECT ts, state FROM events WHERE ts <= ? ORDER BY ts DESC LIMIT 1",
                                 (start,)).fetchall()
        rows = self.db.execute("SELECT ts, state FROM events WHERE ts > ? AND ts <= ? ORDER BY ts",
                               (start, end)).fetchall()
        return before + rows


def day_start(tz: ZoneInfo, days_ago: int = 0) -> float:
    d = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days_ago)
    return d.timestamp()


def _off_spans(h: "History", start: float, end: float) -> list[tuple[float, float]]:
    ev = h.events(start, end)
    spans = []
    for i, (t0, state) in enumerate(ev):
        if state == "off":
            t1 = ev[i + 1][0] if i + 1 < len(ev) else end
            spans.append((max(t0, start), min(t1, end)))
    return spans


def _planned_spans(days: dict, tz: ZoneInfo, start: float, end: float) -> list[tuple[float, float]]:
    out = []
    for day, ranges in (days or {}).items():
        try:
            base = datetime.fromisoformat(day).replace(tzinfo=tz)
        except ValueError:
            continue
        for a, b in ranges:
            t0 = (base + timedelta(minutes=a)).timestamp()
            t1 = (base + timedelta(minutes=b)).timestamp()
            if t1 > start and t0 < end:
                out.append((max(t0, start), min(t1, end)))
    return sorted(out)


from cards import serialized  # noqa: E402


@serialized
def chart_png(h: History, tz: ZoneInfo, hours: int, planned: dict, on_v: float, off_v: float, lang: str,
              ahead_hours: int = 6) -> bytes | None:
    """A clean two-panel chart: grid voltage with real and planned outages on
    top, battery % and house load below. The right edge shows the next hours
    of the planned schedule. None when there is no data yet."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    from matplotlib.patches import Patch

    now = time.time()
    start, end = now - hours * 3600, now + ahead_hours * 3600
    rows = h.samples(start, now)
    if len(rows) < 2:
        return None
    uk = lang == "uk"
    L = (lambda u, e: u if uk else e)
    INK, MUTED, GRID = "#1d1d1f", "#86868b", "#e8e8ed"
    AMBER, GREEN, BLUE, RED, GREY = "#ff9f0a", "#30d158", "#0a84ff", "#ff453a", "#aeaeb2"

    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10, "axes.edgecolor": GRID,
                         "axes.labelcolor": MUTED, "xtick.color": MUTED, "ytick.color": MUTED})
    dt = lambda ts: datetime.fromtimestamp(ts, tz)
    ts = [dt(r[0]) for r in rows]
    volts = [r[1] if r[1] is not None else float("nan") for r in rows]
    socs = [r[2] if r[2] is not None else float("nan") for r in rows]
    loads = [r[3] / 1000 if len(r) > 3 and r[3] is not None else float("nan") for r in rows]

    fig = plt.figure(figsize=(8, 5.6), dpi=200, facecolor="white")
    gs = fig.add_gridspec(2, 1, height_ratios=[3, 2], hspace=0.12, left=0.08, right=0.92, top=0.82, bottom=0.09)
    ax, bx = fig.add_subplot(gs[0]), fig.add_subplot(gs[1])

    # header: big current numbers
    last_v = next((v for v in reversed(volts) if v == v), None)
    last_s = next((v for v in reversed(socs) if v == v), None)
    last_l = next((v for v in reversed(loads) if v == v), None)
    grid_on = rows[-1][-1] != "off"
    fig.text(0.08, 0.93, L("Мережа", "Grid"), color=MUTED, fontsize=10)
    fig.text(0.08, 0.875, f"{last_v:.0f} {L('В', 'V')}" if last_v is not None else "—", color=INK, fontsize=22, weight="bold")
    fig.text(0.22, 0.887, L("світло є", "on") if grid_on else L("немає світла", "off"),
             color=GREEN if grid_on else RED, fontsize=11, weight="bold")
    if last_s is not None:
        fig.text(0.45, 0.93, L("Батарея", "Battery"), color=MUTED, fontsize=10)
        fig.text(0.45, 0.875, f"{last_s:.0f}%", color=INK, fontsize=22, weight="bold")
    if last_l is not None:
        fig.text(0.68, 0.93, L("Будинок", "House"), color=MUTED, fontsize=10)
        fig.text(0.68, 0.875, f"{last_l:.1f} {L('кВт', 'kW')}", color=INK, fontsize=22, weight="bold")

    for a in (ax, bx):
        for side in ("top", "right", "left"):
            a.spines[side].set_visible(False)
        a.grid(axis="y", color=GRID, linewidth=0.8)
        a.tick_params(length=0)
        a.set_xlim(dt(start), dt(end))
        a.axvline(dt(now), color=INK, linewidth=0.8, alpha=0.35)
        for t0, t1 in _off_spans(h, start, now):
            a.axvspan(dt(t0), dt(t1), color=RED, alpha=0.09, linewidth=0)
        a.xaxis.set_major_locator(mdates.HourLocator(byhour=range(0, 24, 3), tz=tz))
        a.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=tz))

    # planned outages: a slim bar along the top of the voltage panel
    vmax = max(260, max((v for v in volts if v == v), default=0) + 15)
    for t0, t1 in _planned_spans(planned, tz, start, end):
        ax.fill_between([dt(t0), dt(t1)], vmax - 12, vmax - 2, color=GREY, alpha=0.55, linewidth=0)
    ax.text(dt(start), vmax - 7, L("за графіком ", "planned "), color=MUTED, fontsize=7.5, va="center", ha="right")

    ax.fill_between(ts, volts, 0, color=AMBER, alpha=0.18, linewidth=0)
    ax.plot(ts, volts, color=AMBER, linewidth=2, solid_capstyle="round")
    ax.set_ylim(0, vmax)
    ax.set_ylabel(L("В", "V"))
    ax.tick_params(labelbottom=False)
    for y, txt in ((230, "230"),):
        ax.axhline(y, color=MUTED, linewidth=0.6, linestyle=(0, (2, 3)))

    bx.fill_between(ts, socs, 0, color=GREEN, alpha=0.18, linewidth=0)
    bx.plot(ts, socs, color=GREEN, linewidth=2)
    bx.set_ylim(0, 105)
    bx.set_ylabel("%")
    if any(v == v for v in loads):
        cx = bx.twinx()
        cx.plot(ts, loads, color=BLUE, linewidth=1.2, alpha=0.8)
        cx.set_ylim(0, max(1.0, max((v for v in loads if v == v), default=1) * 1.3))
        cx.set_ylabel(L("кВт", "kW"))
        for side in ("top", "right", "left"):
            cx.spines[side].set_visible(False)
        cx.tick_params(length=0, colors=MUTED)

    handles = [Patch(color=AMBER, label=L("напруга", "voltage")), Patch(color=GREEN, label=L("батарея", "battery")),
               Patch(color=BLUE, label=L("будинок", "house")), Patch(color=RED, alpha=0.25, label=L("не було світла", "grid off")),
               Patch(color=GREY, alpha=0.6, label=L("відключення за графіком", "planned outage"))]
    fig.legend(handles=handles, loc="lower center", ncol=5, frameon=False, fontsize=8, bbox_to_anchor=(0.5, 0.0),
               handlelength=1, handleheight=0.8, labelcolor=MUTED)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor="white")
    plt.close(fig)
    return buf.getvalue()


@serialized
def schedule_png(days: dict, tz: ZoneInfo, lang: str, queue: str, outages: list | None = None) -> bytes | None:
    """Schedule at a glance: one rounded 24-hour bar per day (today, tomorrow),
    green when power is planned, grey when it is off, with a 'now' marker."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import FancyBboxPatch

    uk = lang == "uk"
    now = datetime.now(tz)
    today = now.date()
    shown = [(today + timedelta(days=i)).isoformat() for i in (0, 1)]
    shown = [d for d in shown if d in (days or {})]
    if not shown:
        return None
    INK, MUTED, ON, OFF, BG = "#1d1d1f", "#86868b", "#30d158", "#d1d1d6", "#f5f5f7"
    months = ["", "січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня", "вересня",
              "жовтня", "листопада", "грудня"]
    plt.rcParams.update({"font.family": "DejaVu Sans"})
    fig_h = 0.95 + 1.2 * len(shown)
    fig = plt.figure(figsize=(8, fig_h), dpi=200, facecolor="white")
    ax = fig.add_axes([0.04, 0.02, 0.92, 0.96])
    ax.set_xlim(-30, 1470)
    ax.set_ylim(0, fig_h)
    ax.axis("off")
    ax.text(0, fig_h - 0.45, ("Графік відключень · черга " if uk else "Outage schedule · queue ") + queue,
            fontsize=15, weight="bold", color=INK, va="center")
    y = fig_h - 1.1
    for day in shown:
        d = datetime.fromisoformat(day).date()
        label = (("Сьогодні" if uk else "Today") if d == today else ("Завтра" if uk else "Tomorrow"))
        date_txt = f"{d.day} {months[d.month]}" if uk else d.strftime("%d %b")
        ranges = sorted(days[day])
        off_min = sum(b - a for a, b in ranges)
        ax.text(0, y + 0.32, label, fontsize=11, weight="bold", color=INK, va="center")
        ax.text(200 if uk else 150, y + 0.32, date_txt, fontsize=10, color=MUTED, va="center")
        ax.text(1440, y + 0.32, (f"без світла {off_min // 60} год {off_min % 60:02d} хв" if uk
                                 else f"off {off_min // 60} h {off_min % 60:02d} min"),
                fontsize=9.5, color=MUTED, va="center", ha="right")
        # background track (= power on), then off blocks
        ax.add_patch(FancyBboxPatch((0, y - 0.22), 1440, 0.36, boxstyle="round,pad=0,rounding_size=26",
                                    facecolor=ON, edgecolor="none", mutation_aspect=0.0055))
        for a, b in ranges:
            ax.add_patch(FancyBboxPatch((a, y - 0.22), max(4, b - a), 0.36, boxstyle="round,pad=0,rounding_size=26",
                                        facecolor=OFF, edgecolor="white", linewidth=2, mutation_aspect=0.0055))
            if b - a >= 200:
                ax.text((a + b) / 2, y - 0.04, f"{a // 60:02d}:{a % 60:02d}–{b // 60:02d}:{b % 60:02d}",
                        fontsize=8.5, color=INK, ha="center", va="center")
        for hh in range(0, 25, 3):
            ax.text(hh * 60, y - 0.42, f"{hh:02d}", fontsize=7.5, color=MUTED, ha="center", va="center")
        if d == today:
            m = now.hour * 60 + now.minute
            ax.plot([m, m], [y - 0.3, y + 0.22], color=INK, linewidth=2, solid_capstyle="round")
            ax.plot([m], [y + 0.24], marker="v", color=INK, markersize=5)
        y -= 1.2
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor="white")
    plt.close(fig)
    return buf.getvalue()
