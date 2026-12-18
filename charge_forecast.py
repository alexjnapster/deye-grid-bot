"""Charge ETA (owner's pick 9, 2026-12-18): "до 80 % о 05:40 при цьому темпі".

An estimate, not a promise: from the measured battery watts per amp and the SOC rate of the last 5-10 min, it plays
the planned climb forward (+5 A after each hold up to the expected ceiling), slows down above ~65 % (the BMS taper)
and steeply from 95 %. Unknown when not charging or during F56. Smoothed so it doesn't jump every reading.
"""
from __future__ import annotations

TAPER_FROM, STEEP_FROM = 65.0, 95.0
STEP_A = 5
TICK_S = 30.0
MAX_S = 36 * 3600


def taper(soc: float) -> float:
    if soc < TAPER_FROM:
        return 1.0
    if soc < STEEP_FROM:
        return 1.0 - 0.5 * (soc - TAPER_FROM) / (STEEP_FROM - TAPER_FROM)
    return 0.25


def soc_rate(hist: list[tuple[float, float]], now: float) -> float | None:
    """%/min over the last 10 min (needs 5+ min of data and a real change)."""
    pts = [(t, s) for t, s in hist if now - t <= 600 and s is not None]
    if len(pts) < 2 or pts[-1][0] - pts[0][0] < 300:
        return None
    d = pts[-1][1] - pts[0][1]
    if d <= 0:
        return None
    return d / ((pts[-1][0] - pts[0][0]) / 60)


def estimate(*, now: float, soc: float | None, target: float, batt_w: float | None, amps: float | None,
             kwh: float | None, top_amps: float | None, hold_s: float, hist: list[tuple[float, float]] | None = None,
             f56: bool = False, step_a: float | None = None, step_s: float | None = None) -> dict:
    """step_a / step_s: the climb as it really went (climb_pace()); else +5 A after each hold."""
    out = {"target": int(target), "at": None, "minutes": None, "basis": "unknown"}
    if soc is not None and soc >= target:
        return {**out, "at": now, "minutes": 0, "basis": "reached"}
    charging_w = -batt_w if batt_w is not None and batt_w < -30 else 0.0
    if f56 or soc is None or not kwh or charging_w <= 0 or not amps or amps <= 0:
        return {**out, "basis": "f56" if f56 else "not charging"}
    w_per_a = charging_w / (amps * taper(soc))           # battery watts per amp of the setting (≈ battery volts)
    w_per_a = min(max(w_per_a, 20.0), 80.0)
    model_now = amps * taper(soc) * w_per_a / (kwh * 1000) * 100 / 60
    k, basis = 1.0, "watts"
    meas = soc_rate(hist or [], now)
    if meas and model_now > 0:
        k, basis = min(1.5, max(0.5, meas / model_now)), "watts+soc"
    top = max(amps, float(top_amps or amps))
    a, s, t, since_step = float(amps), float(soc), 0.0, 0.0
    while s < target and t < MAX_S:
        gap = step_s if step_s else hold_s + TICK_S        # a step needs its hold and the next reading
        if a < top and since_step >= gap:
            a, since_step = min(top, a + (step_a or STEP_A)), 0.0
        s += a * taper(s) * w_per_a / (kwh * 1000) * 100 / 60 * k * (TICK_S / 60)
        t += TICK_S
        since_step += TICK_S
    if s < target:
        return out
    return {**out, "at": now + t, "minutes": int(round(t / 60)), "basis": basis + (" + climb" if top > amps else "")}


def climb_pace(steps: list[tuple[float, float]], now: float, window_s: float = 7200.0,
               max_gap_s: float = 600.0) -> tuple[float, float] | None:
    """(amps per step, seconds per step) from the bot's own recent up-steps [(at, +amps)], or None with fewer than
    3 steps. Gaps over max_gap_s (a hold at the top, a drop) don't count as climbing time."""
    pts = sorted((t, a) for t, a in steps if now - t <= window_s and a > 0)
    gaps = [b[0] - a[0] for a, b in zip(pts, pts[1:]) if 0 < b[0] - a[0] <= max_gap_s]
    if len(pts) < 3 or len(gaps) < 2:
        return None
    recent = gaps[-6:]
    mean = sum(recent) / len(recent)                    # the mean: holds alternate 60/120 s (2026-12-18 live)
    amps = sorted(a for _, a in pts[-6:])
    return float(amps[len(amps) // 2]), float(max(10.0, mean))


class Smoother:
    """Keeps the shown time steady: moves 30 % toward a new estimate, jumps only if it differs by more than 30 min."""

    def __init__(self):
        self.at: float | None = None
        self.target: int | None = None

    def feed(self, est: dict, now: float) -> dict:
        if est.get("at") is None or est.get("basis") == "reached":
            self.at, self.target = None, est.get("target")
            return est
        new = float(est["at"])
        if self.at is None or self.target != est["target"] or abs(new - self.at) > 1800:
            self.at = new
        else:
            self.at = 0.7 * self.at + 0.3 * new
        self.target = est["target"]
        self.at = max(self.at, now)
        return {**est, "at": self.at, "minutes": int(round((self.at - now) / 60))}
