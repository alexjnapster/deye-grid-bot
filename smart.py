"""Smart features built on history.db: learned house load, battery forecasts,
self-tuning charge steps, anomaly checks, pre-charge advice and weekly insights.
Everything here is read-only analysis; the bot decides what to do with it."""
from __future__ import annotations

import statistics
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

DAY = 86400


def _pct(values: list[float], q: float) -> float | None:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    k = (len(vals) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def _rows(db, start: float, end: float, cols: str = "ts, voltage, soc, load, battery, grid, gridw, amps"):
    return db.execute(f"SELECT {cols} FROM samples WHERE ts >= ? AND ts <= ? ORDER BY ts", (start, end)).fetchall()


# ---- 2. learned load profile ---------------------------------------------------------
class LoadProfile:
    """Average house load for each hour, learned from the last few weeks (user 2026-12-14: «learns»):
    by weekday and hour, then weekday/weekend and hour, then the hour, then the overall mean.
    The last 7 days count twice, so a new routine shows up within days. Load while the grid was OFF
    is learned separately (people use less during outages); runtime forecasts prefer it."""

    def __init__(self, db, tz: ZoneInfo, days: int = 21, now: float | None = None):
        now = now or time.time()
        self.tz = tz
        by: dict[tuple[bool, int], list[float]] = {}
        by_d: dict[tuple[int, int], list[float]] = {}
        by_h: dict[int, list[float]] = {}
        off_h: dict[int, list[float]] = {}
        allv, offv = [], []
        recent = now - 7 * DAY
        for ts, load, grid in _rows(db, now - days * DAY, now, "ts, load, grid"):
            if load is None or load < 20:
                continue                       # ~0 W = the house was switched off (or no inverter output): not a habit
            dt = datetime.fromtimestamp(ts, tz)
            w = 2 if ts >= recent else 1
            for _ in range(w):
                by.setdefault((dt.weekday() >= 5, dt.hour), []).append(load)
                by_d.setdefault((dt.weekday(), dt.hour), []).append(load)
                by_h.setdefault(dt.hour, []).append(load)
                allv.append(load)
                if grid == "off":
                    off_h.setdefault(dt.hour, []).append(load)
                    offv.append(load)
        self.samples = len(allv)
        self.mean = statistics.fmean(allv) if allv else None
        self.hour = {k: statistics.fmean(v) for k, v in by.items() if len(v) >= 3}
        self.day_hour = {k: statistics.fmean(v) for k, v in by_d.items() if len(v) >= 4}
        self.hour_any = {k: statistics.fmean(v) for k, v in by_h.items() if len(v) >= 3}
        self.p99 = {k: _pct(v, 0.99) for k, v in by_h.items() if len(v) >= 12}
        self.off_samples = len(offv)
        self.off_mean = statistics.fmean(offv) if offv else None
        self.off_hour = {k: statistics.fmean(v) for k, v in off_h.items() if len(v) >= 4}
        # how much less the house uses during outages than usual, learned once there is enough of both
        self.off_ratio = None
        if self.off_samples >= 40 and self.mean:
            pairs = [(self.off_hour[h], self.hour_any[h]) for h in self.off_hour if self.hour_any.get(h)]
            if len(pairs) >= 4:
                self.off_ratio = max(0.4, min(1.3, sum(a for a, _ in pairs) / sum(b for _, b in pairs)))

    @property
    def ready(self) -> bool:
        return self.samples >= 60

    def watts(self, ts: float, outage: bool = False) -> float | None:
        dt = datetime.fromtimestamp(ts, self.tz)
        w = (self.day_hour.get((dt.weekday(), dt.hour)) or self.hour.get((dt.weekday() >= 5, dt.hour))
             or self.hour_any.get(dt.hour) or self.mean)
        if outage:
            if dt.hour in self.off_hour:
                return self.off_hour[dt.hour] if w is None else 0.7 * self.off_hour[dt.hour] + 0.3 * w * (self.off_ratio or 1)
            if w is not None and self.off_ratio:
                return w * self.off_ratio
        return w

    def energy_wh(self, start: float, end: float, step: int = 600) -> float:
        wh, t = 0.0, start
        while t < end:
            w = self.watts(t, outage=True) or 0
            dt = min(step, end - t)
            wh += w * dt / 3600
            t += dt
        return wh

    def runtime(self, usable_wh: float, start: float, efficiency: float = 0.95, limit_h: int = 72) -> float | None:
        """Seconds the battery lasts from start, following the usual load hour by hour."""
        if not self.ready or usable_wh <= 0:
            return None
        left, t = usable_wh, start
        while t < start + limit_h * 3600:
            w = (self.watts(t, outage=True) or 0) / efficiency
            need = w * 600 / 3600
            if w > 0 and need >= left:
                return t - start + left / w * 3600
            left -= need
            t += 600
        return limit_h * 3600.0


# ---- 3. self-tuning charge steps --------------------------------------------------------
@dataclass
class TuneResult:
    ready: bool
    bands: str = ""
    note: str = ""
    p10: float | None = None
    p50: float | None = None
    p90: float | None = None
    early_drop: float | None = None   # V the grid sags right after power returns, vs 30-60 min later
    hold_minutes: int | None = None
    days: float = 0.0


def tune_bands(db, max_amps: int, min_start: float, now: float | None = None, days: int = 14,
               steps: int = 6, first_amps: int = 20) -> TuneResult:
    """Fit the voltage steps to how this grid actually behaves: start near the low end of
    normal voltage and reach full current near the upper-middle, so charging climbs on a
    typical evening instead of waiting for voltage that rarely comes. Also measures how much
    the voltage sags just after an outage ends, to suggest a gentler hold time."""
    now = now or time.time()
    rows = _rows(db, now - days * DAY, now, "ts, voltage, grid")
    on = [v for ts, v, g in rows if g == "on" and v and v > 60]
    span = (rows[-1][0] - rows[0][0]) / DAY if rows else 0
    if len(on) < 300 or span < 2:
        return TuneResult(False, days=span)
    p10, p50, p90 = _pct(on, 0.10), _pct(on, 0.50), _pct(on, 0.90)
    lo = max(min_start, round(p10))
    hi = max(lo + steps, round(_pct(on, 0.75)))
    vs = [round(lo + (hi - lo) * i / (steps - 1)) for i in range(steps)]
    amps = [round((first_amps + (max_amps - first_amps) * i / (steps - 1)) / 5) * 5 for i in range(steps)]
    amps[-1] = max_amps
    bands = ",".join(f"{v}:{a}" for v, a in zip(vs, amps))
    # sag right after power returns
    drops = []
    for (ts,) in db.execute("SELECT ts FROM events WHERE state='on' AND ts >= ?", (now - days * DAY,)):
        early = [v for t, v, g in rows if ts <= t < ts + 600 and v]
        later = [v for t, v, g in rows if ts + 1800 <= t < ts + 3600 and v]
        if early and later:
            drops.append(statistics.fmean(later) - statistics.fmean(early))
    early_drop = statistics.fmean(drops) if drops else None
    hold = 10 if early_drop is not None and early_drop > 10 else 5
    return TuneResult(True, bands, "", p10, p50, p90, early_drop, hold, span)


# ---- 4. anomalies -------------------------------------------------------------------------
def unusual_load(profile: LoadProfile, load_w: float | None, ts: float) -> float | None:
    """The usual high (99th percentile) for this hour when the load is well above it."""
    if load_w is None or not profile.ready:
        return None
    hour = datetime.fromtimestamp(ts, profile.tz).hour
    p99 = profile.p99.get(hour)
    if p99 is None:
        return None
    return p99 if load_w > max(p99 * 1.3, p99 + 1500) else None


def battery_capacity_estimates(db, now: float | None = None, days: int = 30, min_drop: float = 15) -> list[float]:
    """kWh per 100 % SOC, from each outage long enough to drain the battery noticeably:
    energy the battery delivered divided by how much SOC fell."""
    now = now or time.time()
    out = []
    ev = db.execute("SELECT ts, state FROM events WHERE ts >= ? ORDER BY ts", (now - days * DAY,)).fetchall()
    for i, (ts, st) in enumerate(ev):
        if st != "off" or i + 1 >= len(ev):
            continue
        end = ev[i + 1][0]
        rows = _rows(db, ts, end, "ts, soc, battery")
        rows = [r for r in rows if r[1] is not None and r[2] is not None and r[0] < end and r[2] > 0]
        if len(rows) < 6:
            continue
        drop = rows[0][1] - rows[-1][1]
        if drop < min_drop:
            continue
        wh = sum(max(0.0, rows[k][2]) * (rows[k + 1][0] - rows[k][0]) / 3600 for k in range(len(rows) - 1))
        if wh > 0:
            out.append(wh / drop * 100 / 1000)
    return out


# ---- 1. pre-charge advice -----------------------------------------------------------------
@dataclass
class PreCharge:
    start: float          # outage start
    end: float            # outage end
    need_kwh: float       # usable energy the outage will take (with margin)
    have_kwh: float       # usable energy in the battery now
    target_soc: float     # SOC to reach before the outage
    hours_to_start: float


def precharge_advice(profile: LoadProfile, soc: float | None, capacity_kwh: float | None, empty_soc: float,
                     outage: tuple[float, float] | None, now: float | None = None, margin: float = 1.15,
                     lookahead_h: float = 3.0) -> PreCharge | None:
    """If a scheduled outage starts soon and the battery is short for it at the usual load,
    say how much to charge before it starts."""
    now = now or time.time()
    if soc is None or not capacity_kwh or outage is None or not profile.ready:
        return None
    start, end = outage
    if not (now < start <= now + lookahead_h * 3600):
        return None
    need = profile.energy_wh(start, end) / 0.95 / 1000 * margin
    have = capacity_kwh * max(0.0, soc - empty_soc) / 100
    if have >= need:
        return None
    target = min(100.0, empty_soc + need / capacity_kwh * 100)
    return PreCharge(start, end, need, have, target, (start - now) / 3600)


# ---- 6. weekly insights -------------------------------------------------------------------
@dataclass
class Week:
    outages: int
    off_hours: float
    prev_off_hours: float | None
    grid_kwh: float | None
    house_kwh: float | None
    charged_kwh: float | None
    peak_grid_kw: float | None
    over_limit_minutes: float
    v_avg: float | None
    low_v_hours: float
    best_day: str | None
    worst_day: str | None


def _energy(rows, idx, positive_only=False, negative_only=False) -> float | None:
    wh, seen = 0.0, False
    for k in range(len(rows) - 1):
        v = rows[k][idx]
        dt = rows[k + 1][0] - rows[k][0]
        if v is None or dt > 1800:
            continue
        if positive_only and v < 0 or negative_only and v > 0:
            continue
        seen = True
        wh += abs(v) * dt / 3600
    return wh / 1000 if seen else None


def week_insights(history, tz: ZoneInfo, limit_kw: float | None, low_v: float, now: float | None = None) -> Week:
    now = now or time.time()
    start = now - 7 * DAY
    p = history.period(start, now)
    prev = history.period(start - 7 * DAY, start)
    rows = _rows(history.db, start, now)
    on_v = [r[1] for r in rows if r[5] == "on" and r[1]]
    low_s = sum(rows[k + 1][0] - rows[k][0] for k in range(len(rows) - 1)
                if rows[k][5] == "on" and rows[k][1] and rows[k][1] < low_v and rows[k + 1][0] - rows[k][0] < 1800)
    peak = max((r[6] for r in rows if r[6] is not None), default=None)
    over = 0.0
    if limit_kw:
        over = sum(rows[k + 1][0] - rows[k][0] for k in range(len(rows) - 1)
                   if rows[k][6] is not None and rows[k][6] > limit_kw * 1000 and rows[k + 1][0] - rows[k][0] < 1800) / 60
    days = {}
    for d in range(7):
        a = datetime.fromtimestamp(now, tz).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=d)
        dp = history.period(a.timestamp(), min(now, (a + timedelta(days=1)).timestamp()))
        if dp.covered > 6 * 3600:
            days[a.strftime("%Y-%m-%d")] = dp.off_seconds
    return Week(
        outages=p.outages, off_hours=p.off_seconds / 3600,
        prev_off_hours=prev.off_seconds / 3600 if prev.covered > DAY else None,
        grid_kwh=_energy(rows, 6, positive_only=True), house_kwh=_energy(rows, 3),
        charged_kwh=_energy([r for r in rows if r[5] == "on"], 4, negative_only=True),
        peak_grid_kw=peak / 1000 if peak is not None else None, over_limit_minutes=over,
        v_avg=statistics.fmean(on_v) if on_v else None, low_v_hours=low_s / 3600,
        best_day=min(days, key=days.get) if days else None, worst_day=max(days, key=days.get) if days else None)


# ---- battery health ---------------------------------------------------------------------------
def charge_capacity_estimates(db, now: float | None = None, days: int = 30, min_gain: float = 15) -> list[tuple[float, float]]:
    """(ts, kWh per 100 % SOC) from charging runs: energy put into the battery divided by the SOC gained.
    Compared with what it gives back on discharge, this is the battery's round-trip efficiency."""
    now = now or time.time()
    rows = _rows(db, now - days * DAY, now, "ts, soc, battery")
    out, run = [], []

    def close():
        if len(run) >= 6:
            gain = run[-1][1] - run[0][1]
            if gain >= min_gain:
                wh = sum(-run[k][2] * (run[k + 1][0] - run[k][0]) / 3600 for k in range(len(run) - 1))
                if wh > 0:
                    out.append((run[0][0], wh / gain * 100 / 1000))

    for r in rows:
        ok = r[1] is not None and r[2] is not None and r[2] < -50
        if ok and run and r[0] - run[-1][0] <= 900:
            run.append(r)
        else:
            close()
            run = [r] if ok else []
    close()
    return out


def _capacity_points(db, now: float, days: int) -> list[tuple[float, float]]:
    """(outage start, kWh per 100 %) for each discharge run."""
    pts = []
    for start in range(int(now - days * DAY), int(now), 30 * DAY):
        end = min(now, start + 30 * DAY)
        ev = db.execute("SELECT ts, state FROM events WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end)).fetchall()
        for i, (ts, st) in enumerate(ev):
            if st != "off" or i + 1 >= len(ev):
                continue
            rows = [r for r in _rows(db, ts, ev[i + 1][0], "ts, soc, battery") if r[1] is not None and r[2] is not None
                    and r[2] > 0]
            if len(rows) < 6 or rows[0][1] - rows[-1][1] < 15:
                continue
            wh = sum(max(0.0, rows[k][2]) * (rows[k + 1][0] - rows[k][0]) / 3600 for k in range(len(rows) - 1))
            if wh > 0:
                pts.append((ts, wh / (rows[0][1] - rows[-1][1]) * 100 / 1000))
    return pts


@dataclass
class Health:
    ready: bool
    capacity_kwh: float | None = None     # what the battery really delivers from 100 % (recent median)
    rated_kwh: float | None = None
    pct_of_rated: float | None = None
    trend_pct: float | None = None         # recent vs. the earlier period, + = better
    efficiency_pct: float | None = None    # energy out / energy in
    runs: int = 0
    status: str = "unknown"                # ok | watch | low | unknown

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def battery_health(db, rated_kwh: float | None, now: float | None = None, days: int = 120) -> Health:
    now = now or time.time()
    dis = _capacity_points(db, now, days)
    chg = charge_capacity_estimates(db, now, days)
    h = Health(ready=len(dis) >= 3, rated_kwh=rated_kwh, runs=len(dis))
    if not h.ready:
        return h
    recent = [c for ts, c in dis if ts >= now - 30 * DAY] or [c for _, c in dis[-5:]]
    older = [c for ts, c in dis if ts < now - 30 * DAY]
    h.capacity_kwh = round(statistics.median(recent), 2)
    if rated_kwh:
        h.pct_of_rated = round(h.capacity_kwh / rated_kwh * 100)
    if len(older) >= 3:
        h.trend_pct = round((h.capacity_kwh / statistics.median(older) - 1) * 100, 1)
    if len(chg) >= 3:
        h.efficiency_pct = round(min(100.0, h.capacity_kwh / statistics.median(c for _, c in chg) * 100))
    low = (h.pct_of_rated is not None and h.pct_of_rated < 75) or (h.efficiency_pct is not None and h.efficiency_pct < 80)
    watch = ((h.pct_of_rated is not None and h.pct_of_rated < 85) or (h.trend_pct is not None and h.trend_pct <= -5)
             or (h.efficiency_pct is not None and h.efficiency_pct < 88))
    h.status = "low" if low else "watch" if watch else "ok"
    return h


# ---- outage-schedule accuracy ------------------------------------------------------------------
def _overlap(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> float:
    return sum(max(0.0, min(x1, y1) - max(x0, y0)) for x0, x1 in a for y0, y1 in b)


@dataclass
class Accuracy:
    ready: bool
    days: int = 0
    planned_h: float = 0.0
    actual_h: float = 0.0
    match_pct: float | None = None       # of planned off-time, how much really was off
    extra_h: float = 0.0                 # off-time outside the plan (emergency cuts)
    start_delay_min: float | None = None # median: real start minus planned start (+ = later)
    end_delay_min: float | None = None   # median: real return minus planned end (+ = later)
    matched: int = 0
    planned: int = 0

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def schedule_accuracy(planned: list[tuple[float, float]], actual: list[tuple[float, float]],
                      days: int, window_min: float = 90) -> Accuracy:
    """Compare planned outages with real ones (from grid events). A planned block counts as matched
    when a real outage starts within window_min of its start."""
    acc = Accuracy(ready=bool(planned), days=days, planned=len(planned))
    if not planned:
        return acc
    acc.planned_h = round(sum(b - a for a, b in planned) / 3600, 1)
    acc.actual_h = round(sum(b - a for a, b in actual) / 3600, 1)
    ov = _overlap(planned, actual)
    acc.match_pct = round(ov / max(1.0, sum(b - a for a, b in planned)) * 100)
    acc.extra_h = round(max(0.0, sum(b - a for a, b in actual) - ov) / 3600, 1)
    starts, ends = [], []
    for p0, p1 in planned:
        near = [x for x in actual if abs(x[0] - p0) <= window_min * 60]
        if near:
            a0, a1 = min(near, key=lambda x: abs(x[0] - p0))
            starts.append((a0 - p0) / 60)
            ends.append((a1 - p1) / 60)
    acc.matched = len(starts)
    if starts:
        acc.start_delay_min = round(statistics.median(starts))
        acc.end_delay_min = round(statistics.median(ends))
    return acc



def grid_windows(events: list[tuple], now: float, days: int = 14) -> dict:
    """Learn how long the grid usually stays on (wartime: short, uneven windows) from on/off events.
    events: [(ts, 'on'|'off')] sorted. Returns {'median_on_h', 'p25_on_h', 'count'}; empty when too few."""
    ons = []
    start = None
    for ts, state in events:
        if ts < now - days * 86400:
            continue
        if state == "on":
            start = ts
        elif state == "off" and start is not None:
            if ts - start > 300:                     # ignore blips under 5 min
                ons.append((ts - start) / 3600)
            start = None
    if len(ons) < 3:
        return {}
    ons.sort()
    pick = lambda q: ons[min(len(ons) - 1, int(q * len(ons)))]
    return {"median_on_h": round(pick(0.5), 2), "p25_on_h": round(pick(0.25), 2), "count": len(ons)}


# ---- energy for any period (evening digest, weekly chart) ------------------------------------
def period_energy(history, start: float, end: float) -> dict:
    """kWh the house used, took from the grid and put into the battery between start and end."""
    rows = _rows(history.db, start, end)
    return {"house": _energy(rows, 3), "grid": _energy(rows, 6, positive_only=True),
            "charged": _energy([r for r in rows if r[5] == "on"], 4, negative_only=True)}


def week_days(history, tz: ZoneInfo, now: float | None = None, days: int = 7) -> list[dict]:
    """One entry per day, oldest first: {day, off_hours, house_kwh, grid_kwh} for the weekly chart."""
    now = now or time.time()
    top = datetime.fromtimestamp(now, tz).replace(hour=0, minute=0, second=0, microsecond=0)
    out = []
    for d in range(days - 1, -1, -1):
        a = top - timedelta(days=d)
        b = min(now, (a + timedelta(days=1)).timestamp())
        p = history.period(a.timestamp(), b)
        e = period_energy(history, a.timestamp(), b)
        out.append({"day": a.strftime("%Y-%m-%d"), "covered": p.covered, "off_hours": p.off_seconds / 3600,
                    "outages": p.outages, "house_kwh": e["house"], "grid_kwh": e["grid"]})
    return out


def capacity_fade(points: list[dict]) -> float | None:
    """Capacity change per year in % (least squares over the weekly health history), once it spans 60+ days."""
    pts = [(p["at"], p["kwh"]) for p in points if p.get("kwh")]
    if len(pts) < 4 or pts[-1][0] - pts[0][0] < 60 * DAY:
        return None
    n = len(pts)
    mx = sum(t for t, _ in pts) / n
    my = sum(k for _, k in pts) / n
    den = sum((t - mx) ** 2 for t, _ in pts)
    if not den or not my:
        return None
    slope = sum((t - mx) * (k - my) for t, k in pts) / den          # kWh per second
    return round(slope * 365 * DAY / my * 100, 1)


# ---- outage prediction (user 2026-12-14): published schedule blended with what really happened ----------
def outage_forecast(planned_past: list[tuple[float, float]], actual_past: list[tuple[float, float]],
                    upcoming: list[tuple[float, float]], now: float, tz: ZoneInfo, days: int = 14,
                    window_min: float = 90) -> dict:
    """For each upcoming planned cut: how likely it really happens (past hit rate, overall and for that
    time of day), and when, shifted by the usual start/end delay. Plus hours with a learned risk of
    cuts outside the plan in the next 12 h."""
    def hit(p0):
        return any(abs(a0 - p0) <= window_min * 60 for a0, _ in actual_past)
    n = len(planned_past)
    hits = [hit(p0) for p0, _ in planned_past]
    base = (sum(hits) + 1) / (n + 2)                       # Laplace: no history -> 50 %
    bucket = {}
    for (p0, _), h in zip(planned_past, hits):
        bucket.setdefault(datetime.fromtimestamp(p0, tz).hour // 3, []).append(h)
    acc = schedule_accuracy(planned_past, actual_past, days, window_min)
    ds, de = (acc.start_delay_min or 0) * 60, (acc.end_delay_min or 0) * 60
    cuts = []
    for a, b in upcoming:
        bk = bucket.get(datetime.fromtimestamp(a, tz).hour // 3, [])
        conf = base if len(bk) < 3 else 0.5 * base + 0.5 * (sum(bk) + 1) / (len(bk) + 2)
        cuts.append({"start": a, "end": b, "pred_start": a + ds, "pred_end": b + de,
                     "confidence": round(conf * 100)})
    # unplanned risk by hour of day: share of past days with an off period outside any plan in that hour
    span_days = max(1, min(days, round((now - min([x[0] for x in actual_past] + [now])) / DAY)))
    hour_days = {}
    for a0, a1 in actual_past:
        t = a0
        while t < a1:
            covered = any(p0 - 1800 <= t <= p1 + 1800 for p0, p1 in planned_past)
            if not covered:
                dt = datetime.fromtimestamp(t, tz)
                hour_days.setdefault(dt.hour, set()).add(dt.date())
            t += 900
    risk = []
    for k in range(1, 13):
        t = now + k * 3600
        h = datetime.fromtimestamp(t, tz).hour
        if any(a <= t < b for a, b in upcoming):
            continue
        p = len(hour_days.get(h, ())) / span_days
        if p >= 0.3 and span_days >= 5:
            risk.append({"hour": h, "at": t, "risk": round(p * 100)})
    return {"cuts": cuts, "base_pct": round(base * 100), "history": n,
            "start_delay_min": acc.start_delay_min, "end_delay_min": acc.end_delay_min, "unplanned": risk}


# ---- after-attack pattern (user 2026-12-14): prediction only, never changes charging ----------------
def attack_pattern(alerts: list[dict], outages: list[tuple[float, float]], tz: ZoneInfo, now: float,
                   within_h: float = 12, min_alert_min: float = 60) -> dict:
    """How often a long NIGHT air alert (22:00-06:00 start, >= 60 min) was followed by a power cut
    within 12 h, against the usual chance of a cut in any 12 h. Needs 4+ such nights."""
    big = []
    for a in alerts:
        s, e = a.get("start"), a.get("end")
        if not s or not e or e - s < min_alert_min * 60:
            continue
        h = datetime.fromtimestamp(s, tz).hour
        if h >= 22 or h < 6:
            big.append(a)
    def cut_after(t0):
        return next((o for o in outages if t0 <= o[0] <= t0 + within_h * 3600), None)
    hits = [(a, cut_after(a["end"])) for a in big]
    n, k = len(big), sum(1 for _, c in hits if c)
    lags = sorted((c[0] - a["end"]) / 3600 for a, c in hits if c)
    # baseline: share of all 12 h windows (every 6 h over the span) that had a cut
    span0 = min([o[0] for o in outages] + [now - 14 * DAY])
    wins = [span0 + i * 6 * 3600 for i in range(int((now - span0 - within_h * 3600) // (6 * 3600)))]
    base = sum(1 for w in wins if cut_after(w)) / len(wins) if wins else None
    return {"nights": n, "followed": k, "pct": round(k / n * 100) if n else None,
            "baseline_pct": round(base * 100) if base is not None else None,
            "lag_h": [round(lags[0], 1), round(lags[-1], 1)] if lags else None, "ready": n >= 4}


# ---- weather: how much more the house uses when it is colder -------------------------------------
def temp_slope(days: list[tuple[float, float]]) -> float | None:
    """(mean °C, house kWh) per day -> extra share of energy per degree colder (e.g. 0.02 = +2 %/°C).
    Needs 7+ days spanning 4+ °C; clamped to 0..6 %/°C."""
    pts = [(t, k) for t, k in days if t is not None and k]
    if len(pts) < 7 or max(t for t, _ in pts) - min(t for t, _ in pts) < 4:
        return None
    n = len(pts)
    mt, mk = sum(t for t, _ in pts) / n, sum(k for _, k in pts) / n
    den = sum((t - mt) ** 2 for t, _ in pts)
    if not den or not mk:
        return None
    slope = sum((t - mt) * (k - mk) for t, k in pts) / den        # kWh per °C (negative when cold costs more)
    return round(max(0.0, min(0.06, -slope / mk)), 4)


# ---- weekly battery report (user 2026-12-15): how hard the battery worked this week -----------------------
def battery_week(db, start: float, end: float, capacity_kwh: float | None, low_soc: float = 20) -> dict:
    """Use of the battery between start and end from the samples: energy out/in (kWh), equivalent full
    cycles, lowest charge and when, hours below low_soc and at 100 %, deep discharges (dips below
    low_soc counted once each). Battery W: + = discharging, - = charging."""
    rows = _rows(db, start, end, "ts, soc, battery")
    out = {"from": start, "to": end, "samples": len(rows), "out_kwh": None, "in_kwh": None, "cycles": None,
           "min_soc": None, "min_soc_at": None, "low_hours": 0.0, "full_hours": 0.0, "deep": 0}
    if len(rows) < 2:
        return out
    out["out_kwh"] = _energy(rows, 2, positive_only=True)
    out["in_kwh"] = _energy(rows, 2, negative_only=True)
    if out["out_kwh"] is not None and capacity_kwh:
        out["cycles"] = round(out["out_kwh"] / capacity_kwh, 2)
    below = False
    for k, (ts, soc, _) in enumerate(rows):
        if soc is None:
            continue
        if out["min_soc"] is None or soc < out["min_soc"]:
            out["min_soc"], out["min_soc_at"] = soc, ts
        if soc < low_soc and not below:
            out["deep"] += 1
        below = soc < low_soc
        if k + 1 < len(rows):
            dt = rows[k + 1][0] - ts
            if dt <= 1800:
                if soc < low_soc:
                    out["low_hours"] += dt / 3600
                if soc >= 99.5:
                    out["full_hours"] += dt / 3600
    for k in ("out_kwh", "in_kwh"):
        if out[k] is not None:
            out[k] = round(out[k], 1)
    out["low_hours"], out["full_hours"] = round(out["low_hours"], 1), round(out["full_hours"], 1)
    return out


def month_energy(db, start: float, end: float) -> dict:
    """kWh between start and end: house use, bought from the grid, and what the battery gave the house
    while the grid was off (energy that otherwise would have meant darkness or a generator)."""
    rows = _rows(db, start, end, "ts, load, battery, gridw, grid")

    def integ(pick) -> float | None:
        wh, seen = 0.0, False
        for k in range(len(rows) - 1):
            dt = rows[k + 1][0] - rows[k][0]
            v = pick(rows[k])
            if v is None or dt > 1800:
                continue
            seen = True
            wh += v * dt / 3600
        return round(wh / 1000, 1) if seen else None

    return {"house": integ(lambda r: abs(r[1]) if r[1] is not None else None),
            "grid": integ(lambda r: r[3] if r[3] is not None and r[3] > 0 else (0.0 if r[3] is not None else None)),
            "battery_off": integ(lambda r: (r[2] if r[2] and r[2] > 0 else 0.0) if r[4] == "off" and r[2] is not None else None)}
