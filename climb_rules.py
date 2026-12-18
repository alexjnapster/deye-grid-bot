"""Smarter climbing and stepping down (owner's picks 2026-12-18 02:21: ideas 1, 2, 3, 5, 6, 7, 8).

Steps up stay +5 A after a stable hold (charge_safety.StepPolicy). These rules only make a step WAIT longer or make
a step down gentler / better aimed; none of them can raise the current by more than 5 A or skip a hold.

1 Sag prediction  volts-per-amp of this line, learned from our own steps (and the history at start), robust median,
                  per 6-hour band when there is enough data. A step waits unless the hold's lowest reading minus the
                  predicted sag of +5 A stays >= 158 V + SAG_MARGIN_VOLTS (2 V).
2 Trend           no step while the hold's readings fall faster than 1 V/min, even above 158 V.
3 Ceiling         per hour of day, the levels where the line failed (decay ~7 days, from 2 separate episodes). Within
                  10 A of it the hold is the slow one, and after a new failure there: 5 A below it for 30 min.
5 Blip filter     one reading < 158 V that recovers on the next fresh reading: no step down (the hold still fails).
                  Two in a row: step down. Any reading < 150 V: straight to 5 A, no filter.
6 Graded down     155-157 V: -5 A; < 155 V: -10 A; < 150 V: 5 A.
7 Last good level a step down goes to the last level that held 5 min below the current one, if that is lower.
8 Cool-down       a level that failed is not retried for 5 min; two failures at a level within 60 min: 5 A below it
                  for 30 min.
Owner's picks 02:24 (16-19):
16 Relay floor    the grid V at which the inverter opened its relay with the grid still there (not during an inverter
                  alarm such as F56), a low percentile with decay. A step waits unless the predicted V after +5 A stays
                  >= that floor + RELAY_FLOOR_MARGIN_VOLTS (5). The 158 V down rules don't change.
17 Steadiness     a hold passes only if max - min of its fresh readings < HOLD_MAX_SWING_VOLTS (12).
18 Early down     a fall of >= FAST_FALL_VOLTS (8) between two fresh readings landing within 10 V of max(158, relay
                  floor): -5 A at once (a failure: the cool-down applies).
19 After a down   the next +5 A needs a 3 min steady hold (POST_DOWN_HOLD_SECONDS), then the normal holds.
"""
from __future__ import annotations

import json
import math
import statistics
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

STEP_A = 5
MIN_VOLTS = 158.0
HARD_VOLTS = 150.0
MILD_VOLTS = 155.0           # 155-157 V: -5 A; below: -10 A
SAG_MARGIN_VOLTS = 2.0
DEFAULT_VPA = 0.5            # volts per amp until the line is learned (conservative: +5 A = -2.5 V)
VPA_MIN, VPA_MAX = 0.02, 2.0
TREND_V_PER_MIN = -1.0
CEILING_NEAR_A = 10
CEILING_DAYS = 7.0
CEILING_CAP_S = 30 * 60
COOL_S = 5 * 60
TWO_FAIL_WINDOW_S = 60 * 60
GOOD_S = 5 * 60
RELAY_FLOOR_MARGIN_VOLTS = 5.0
HOLD_MAX_SWING_VOLTS = 12.0
FAST_FALL_VOLTS = 8.0
FAST_FALL_NEAR_VOLTS = 10.0
POST_DOWN_HOLD_SECONDS = 180.0
KEEP_S = 8 * 86400
TZ = ZoneInfo("Europe/Kyiv")


SAG_SETTLE_S = 30          # learn the sag from a reading at least this long after the raise (orders take ~10-30 s)

class ClimbRules:
    def __init__(self, path: Path | None = None, tz=TZ, clock=time.time):
        self.path, self.tz, self.clock = (Path(path) if path else None), tz, clock
        self.sag_margin = SAG_MARGIN_VOLTS
        self.min_volts = MIN_VOLTS
        self.hard_volts = HARD_VOLTS
        self.trend_limit = TREND_V_PER_MIN
        self.relay_margin = RELAY_FLOOR_MARGIN_VOLTS
        self.max_swing = HOLD_MAX_SWING_VOLTS
        self.fast_fall = FAST_FALL_VOLTS
        self.post_down_s = POST_DOWN_HOLD_SECONDS
        self.relay_opens: list[list[float]] = []   # [at, volts of the last reading with the relay closed]
        self.last_down_at = 0.0
        self._prev_v: float | None = None
        self.vpa_samples: list[list[float]] = []   # [at, hour, volts per amp]
        self.failures: list[list[float]] = []      # [at, hour, amps]
        self.good: list[list[float]] = []          # [at, amps]: levels that held >= 5 min
        self.caps: list[list] = []                 # [until, amps, why]
        self._pending: dict | None = None          # a raise waiting for its first reading: learn the sag
        self._low: dict = {"at": None, "streak": 0}
        self._down_at: float | None = None
        self._down_res: tuple | None = None
        self._load()

    # ---- state -------------------------------------------------------------------------------------------------
    def _load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            d = json.loads(self.path.read_text())
            self.vpa_samples = [list(x) for x in d.get("vpa", [])][-400:]
            self.failures = [list(x) for x in d.get("failures", [])]
            self.good = [list(x) for x in d.get("good", [])][-200:]
            self.caps = [list(x) for x in d.get("caps", [])]
            self.relay_opens = [list(x) for x in d.get("relay_opens", [])][-200:]
            self.last_down_at = float(d.get("last_down_at") or 0.0)
        except Exception:
            pass

    def _save(self) -> None:
        if not self.path:
            return
        now = self.clock()
        self.failures = [f for f in self.failures if now - f[0] < KEEP_S]
        self.caps = [c for c in self.caps if c[0] > now]
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"vpa": self.vpa_samples[-400:], "failures": self.failures,
                                       "good": self.good[-200:], "caps": self.caps,
                                       "relay_opens": self.relay_opens[-200:], "last_down_at": self.last_down_at}))
            tmp.replace(self.path)
        except Exception:
            pass

    def hour(self, at: float) -> int:
        return datetime.fromtimestamp(at, self.tz).hour

    # ---- 1 sag prediction -------------------------------------------------------------------------------------
    def learn(self, at: float, d_amps: float, v_before: float, v_after: float, save: bool = True) -> None:
        if d_amps < 3 or not (100 < v_before < 300 and 100 < v_after < 300):
            return
        k = max(-VPA_MAX, min(VPA_MAX, (v_before - v_after) / d_amps))   # keep the sign: the grid's own noise
                                                                          # averages out in the median
        self.vpa_samples.append([at, self.hour(at), k])
        self.vpa_samples = self.vpa_samples[-400:]
        if save:
            self._save()

    def seed(self, rows) -> int:
        """rows: (ts, voltage, amps, grid) from history, oldest first. Learns from every +3 A or more change."""
        n = 0
        prev = None
        for ts, v, a, g in rows:
            if prev and g == "on" and prev[3] == "on" and a and prev[2] and ts - prev[0] < 180 and v and prev[1]:
                if a - prev[2] >= 3:
                    self.learn(ts, a - prev[2], prev[1], v, save=False)
                    n += 1
            prev = (ts, v, a, g)
        self._save()
        return n

    def vpa(self, at: float | None = None) -> tuple[float, int, str]:
        at = at or self.clock()
        if len(self.vpa_samples) < 5:
            return DEFAULT_VPA, len(self.vpa_samples), "default"
        band = self.hour(at) // 6
        mine = [s[2] for s in self.vpa_samples if int(s[1]) // 6 == band]
        if len(mine) >= 8:
            return max(VPA_MIN, min(VPA_MAX, statistics.median(mine))), len(mine), "hours"
        allk = [s[2] for s in self.vpa_samples]
        return max(VPA_MIN, min(VPA_MAX, statistics.median(allk))), len(allk), "all"

    def predict(self, v_low: float, d_amps: float = STEP_A, at: float | None = None) -> float:
        return v_low - self.vpa(at)[0] * d_amps

    def sent_raise(self, at: float, before: int, after: int, v_before: float | None) -> None:
        if v_before:
            self._pending = {"at": at, "d": after - before, "v": v_before}

    def reading(self, at: float, volts: float | None, ok_grid: bool) -> None:
        """Every fresh reading: finish learning a pending raise."""
        p = self._pending
        if p and volts and ok_grid and at > p["at"]:
            if at - p["at"] < SAG_SETTLE_S:          # seconds-old Wi-Fi readings: the new current isn't in yet
                return
            if at - p["at"] <= 300:
                self.learn(at, p["d"], p["v"], volts)
            self._pending = None

    # ---- 16 relay floor ------------------------------------------------------------------------------------------
    def relay_open(self, at: float, volts_before: float | None, save: bool = True) -> None:
        if volts_before and 100 < volts_before < 300:
            self.relay_opens.append([at, float(volts_before)])
            self.relay_opens = self.relay_opens[-200:]
            if save:
                self._save()

    def relay_floor(self, at: float | None = None) -> float | None:
        """A low (25th) percentile of the volts where the relay opened, newer ones weigh more (~7 days)."""
        at = at or self.clock()
        pts = sorted((v, math.exp(-(at - t) / (CEILING_DAYS * 86400))) for t, v in self.relay_opens if at - t < KEEP_S)
        if not pts:
            return None
        total, acc = sum(w for _, w in pts), 0.0
        for v, w in pts:
            acc += w
            if acc >= total * 0.25:
                return round(v, 1)
        return round(pts[-1][0], 1)

    def seed_relay(self, rows, low_soc: float = 20.0) -> int:
        """rows: (ts, relay, grid_v, alarms, soc) from input_samples, oldest first: Pull-in -> Break with the grid still
        there, no inverter alarm and the battery above its low level (else it is the battery's protection)."""
        n, prev = 0, None
        for row in rows:
            ts, relay, gv, alarms = row[:4]
            soc = row[4] if len(row) > 4 else None
            closed = str(relay or "").strip().lower() in ("pull-in", "closed", "on", "connected")
            if (prev and prev[1] and not closed and gv and gv > 100 and not (alarms or "").strip()
                    and ts - prev[0] < 600 and not (soc is not None and soc <= low_soc)):
                self.relay_open(ts, prev[2], save=False)
                n += 1
            prev = (ts, closed, gv)
        self._save()
        return n

    # ---- 2 trend ------------------------------------------------------------------------------------------------
    @staticmethod
    def slope(readings: list[tuple[float, float]]) -> float | None:
        """Least-squares V/min over the hold's readings (3+ readings over 30 s+)."""
        if len(readings) < 3 or readings[-1][0] - readings[0][0] < 30:
            return None
        t0 = readings[0][0]
        xs = [(t - t0) / 60 for t, _ in readings]
        ys = [v for _, v in readings]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        den = sum((x - mx) ** 2 for x in xs)
        if den <= 0:
            return None
        return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den

    # ---- 3 ceiling / 8 cool-down ------------------------------------------------------------------------------
    def failed(self, at: float, amps: int, why: str = "") -> None:
        if not amps or amps <= STEP_A:
            return
        h = self.hour(at)
        ceil_before = self.ceiling(at)
        self.failures.append([at, h, int(amps)])
        # 8: two failures at this level within 60 min -> 5 A below it for 30 min
        same = [f for f in self.failures if int(f[2]) == int(amps) and at - f[0] <= TWO_FAIL_WINDOW_S]
        if len(same) >= 2:
            self.caps.append([at + CEILING_CAP_S, int(amps) - STEP_A, f"2 збої на {int(amps)} А за годину"])
        # 3: a new failure at the learned ceiling -> 5 A below it for 30 min
        if ceil_before and amps >= ceil_before - STEP_A:
            self.caps.append([at + CEILING_CAP_S, int(ceil_before) - STEP_A, f"стеля ~{int(ceil_before)} А о цій годині"])
        self._save()

    def ceiling(self, at: float | None = None) -> int | None:
        """The level this hour of day tends to fail at (±1 h, decaying over ~7 days), from 2+ separate episodes."""
        at = at or self.clock()
        h = self.hour(at)
        near = [f for f in self.failures
                if min((h - int(f[1])) % 24, (int(f[1]) - h) % 24) <= 1 and at - f[0] < KEEP_S]
        if not near:
            return None
        episodes, last = 0, None
        for f in sorted(near):
            if last is None or f[0] - last > TWO_FAIL_WINDOW_S:
                episodes += 1
            last = f[0]
        if episodes < 2:
            return None
        pts = sorted((int(f[2]), math.exp(-(at - f[0]) / (CEILING_DAYS * 86400))) for f in near)
        total, acc = sum(w for _, w in pts), 0.0
        for a, w in pts:                               # weighted median
            acc += w
            if acc >= total / 2:
                return a
        return pts[-1][0]

    def cap(self, at: float | None = None) -> tuple[int, str, float] | None:
        at = at or self.clock()
        live = [c for c in self.caps if c[0] > at]
        if not live:
            return None
        c = min(live, key=lambda c: c[1])
        return max(STEP_A, int(c[1])), str(c[2]), float(c[0])

    def cooling(self, amps: int, at: float | None = None) -> float:
        """Seconds left before `amps` may be tried again (5 min after it failed)."""
        at = at or self.clock()
        fails = [f[0] for f in self.failures if int(f[2]) == int(amps)]
        if not fails:
            return 0.0
        return max(0.0, COOL_S - (at - max(fails)))

    def slow_near_ceiling(self, nxt: int, at: float | None = None) -> bool:
        c = self.ceiling(at)
        return bool(c) and nxt >= c - CEILING_NEAR_A

    # ---- 7 last good level --------------------------------------------------------------------------------------
    def held(self, at: float, amps: int) -> None:
        if amps and (not self.good or self.good[-1][1] != amps or at - self.good[-1][0] > 60):
            self.good.append([at, int(amps)])
            self.good = self.good[-200:]

    def last_good_below(self, cur: int, at: float | None = None) -> int | None:
        at = at or self.clock()
        for t, a in reversed(self.good):
            if at - t > TWO_FAIL_WINDOW_S:
                return None
            if a < cur:
                return int(a)
        return None

    # ---- the gate before a step up ------------------------------------------------------------------------------
    def block(self, cur: int, nxt: int, window: list[tuple[float, float]], at: float, strong: bool = False) -> str | None:
        """Why the +5 A step from `cur` to `nxt` must wait, or None. `window`: the hold's fresh (time, volts).
        strong (fast mode, owner 2026-12-18: every reading >= 180 V): the steadiness, sag-forecast and trend waits are
        skipped (the relay-floor forecast too: it is a sag forecast); the cap and the cool-down stay."""
        c = self.cap(at)
        if c and nxt > c[0]:
            return f"{c[1]}: до {c[0]} А ще {int((c[2] - at) // 60) + 1} хв"
        cool = self.cooling(nxt, at)
        if cool > 0:
            return f"охолодження {int(cool // 60) + 1} хв ({nxt} А не втримався)"
        if window:
            low = min(v for _, v in window)
            swing = max(v for _, v in window) - low
            if swing >= self.max_swing and not strong:
                return f"напруга гуляє {swing:.0f} В (треба < {self.max_swing:g} В)"
            pred = self.predict(low, nxt - cur, at)
            if pred < self.min_volts + self.sag_margin and not strong:
                return f"чекаю: прогноз {pred:.0f} В після +{nxt - cur} А"
            rf = self.relay_floor(at)
            if rf and pred < rf + self.relay_margin and not strong:
                return f"чекаю: прогноз {pred:.0f} В після +{nxt - cur} А, реле інвертора ~{rf:.0f} В"
            s = self.slope(window)
            if s is not None and s < self.trend_limit and not strong:
                return f"напруга падає {abs(s):.1f} В/хв"
        return None

    # ---- the step down --------------------------------------------------------------------------------------------
    def down(self, at: float, volts: float | None, base: int | None, floor: int = STEP_A) -> tuple[int | None, str]:
        """One fresh reading: (new amps or None, why). Blip filter, graded steps, last good level."""
        if self._down_at == at and self._down_res is not None:
            return self._down_res                          # the same reading again: the same answer
        res: tuple[int | None, str] = (None, "")
        prev_v, self._prev_v = self._prev_v, (volts if volts and volts > 100 else None)
        if volts is None or volts <= 100:
            self._low = {"at": at, "streak": 0}
        elif volts >= self.min_volts:
            self._low = {"at": at, "streak": 0}
            near = max(self.min_volts, self.relay_floor(at) or 0) + FAST_FALL_NEAR_VOLTS
            if (prev_v and prev_v - volts >= self.fast_fall and volts < near and base is not None and base > floor):
                res = (max(floor, int(base) - STEP_A), f"швидке падіння {prev_v:.0f}→{volts:.0f} В: −{STEP_A} А")
                self.failed(at, int(base), res[1])
        else:
            streak = self._low["streak"] + 1
            self._low = {"at": at, "streak": streak}
            if base is not None and base > floor:
                if volts < self.hard_volts:
                    res = (floor, f"{volts:.0f} В < {self.hard_volts:g} В: одразу {floor} А")
                elif streak < 2:
                    res = (None, f"один замір {volts:.0f} В: не знижую, крок вгору чекає")
                else:
                    cut = STEP_A if volts >= MILD_VOLTS else 2 * STEP_A
                    new = max(floor, int(base) - cut)
                    why = f"{volts:.0f} В: −{cut} А"
                    good = self.last_good_below(int(base), at)
                    if good is not None and good < new:
                        new, why = max(floor, good), why + f", до останнього стабільного {good} А"
                    res = (new, why)
                if res[0] is not None:
                    self.failed(at, int(base), res[1])
        if res[0] is not None:
            self.last_down_at = at
            self._save()
        self._down_at, self._down_res = at, res
        return res

    def live(self, at: float | None = None) -> dict:
        at = at or self.clock()
        k, n, basis = self.vpa(at)
        c = self.cap(at)
        return {"volts_per_amp": round(k, 3), "vpa_samples": n, "vpa_basis": basis, "sag_margin": self.sag_margin,
                "ceiling": self.ceiling(at), "cap": c[0] if c else None, "cap_why": c[1] if c else None,
                "cap_until": c[2] if c else None, "failures_24h": sum(1 for f in self.failures if at - f[0] < 86400),
                "low_streak": self._low["streak"], "relay_floor": self.relay_floor(at),
                "post_down_hold_s": int(self.post_down_s), "max_swing": self.max_swing}
