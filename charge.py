"""Grid-charging ramp: charge the battery from the grid faster when the grid
voltage is good, slower (or not at all) when it is weak.

Bands map a grid voltage to a grid-charge current. After an outage the ramp
starts at zero and climbs one band at a time, only after the voltage has held
for a while. If the voltage sags below the current band it steps down at once.

No hunting: up needs band + up_margin, down happens at band - down_margin (an
8 V gap); a step up must not be predicted (from the learned volts-per-amp of
the line) to pull the voltage to the step-down point; a sag right after our
own step up pauses that level for 45 min (doubling on repeats, up to 3 h) and
is remembered per hour of day, where the next try waits twice as long.

Modes:
  off   nothing
  test  decide and report in Telegram what it WOULD set; no inverter changes
  on    send the setting to the inverter through Deye Cloud
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field


def parse_bands(text: str) -> list[tuple[float, int]]:
    """'145:20,160:40,170:60,180:100' -> [(145, 20), (160, 40), ...] sorted by voltage."""
    bands = []
    for part in text.replace(" ", "").split(","):
        if not part:
            continue
        v, a = part.split(":")
        bands.append((float(v), int(float(a))))
    bands.sort()
    if any(b[1] < a[1] for a, b in zip(bands, bands[1:])):
        raise ValueError("CHARGE_BANDS: current must not go down as voltage goes up")
    return bands


def fine_bands(bands: list[tuple[float, int]], step: int, start_amps: int = 0) -> list[tuple[float, int]]:
    """Split the bands into small current steps so charging rises gently: raise, wait, raise.
    '154:20,159:35' with step 5 from 10 A -> 15 A and 20 A at 154 V, 25 A at 155.7 V, 30 A at 157.3 V, 35 A at 159 V.
    The voltage for an in-between step is interpolated, so no step needs more voltage than its band."""
    if step <= 0 or not bands:
        return list(bands)
    out: list[tuple[float, int]] = []
    prev_v, prev_a = bands[0][0], max(0, start_amps)
    for v, a in bands:
        amps = prev_a + step
        while amps < a:
            frac = (amps - prev_a) / (a - prev_a)
            out.append((round(prev_v + (v - prev_v) * frac, 1), amps))
            amps += step
        if a > prev_a or not out:
            out.append((v, a))
        prev_v, prev_a = v, max(prev_a, a)
    return out


@dataclass
class Decision:
    level: int          # 0 = grid charging off, n = bands[n-1]
    amps: int
    reason: str         # 'up' / 'down' / 'reset'
    voltage: float


@dataclass
class ChargeRamp:
    bands: list[tuple[float, int]]
    max_amps: int
    min_amps: int = 0              # current at level 0: below the first band and during outages
    hold_seconds: float = 600      # voltage must hold this long before a step up
    down_margin: float = 5         # step down when voltage < band - margin
    min_gap_seconds: float = 180   # at least this long between two changes
    up_margin: float = 3           # step up only when voltage >= next band + margin (hysteresis: 8 V gap)
    deep_sag: float = 15           # this far under the band: drop straight to the level that fits
    sag_window: float = 900        # a sag this soon after a step up means that step caused it
    cap_minutes: float = 45        # then don't go above the last good level for this long
    cap_max_minutes: float = 180   # repeated sags double the pause, up to this
    floor_volts: float = 0         # under load below this: -1 step, then wait for recover_volts more (0 = off)
    recover_volts: float = 0       # climb again only once the voltage is this much above the dip
    hard_volts: float = 0          # below this: straight back to the lowest current (safety)
    recover_target: float | None = None
    sag_to_start: bool = False     # on any sag go back to the lowest current and climb again from there
    down_step_amps: int = 0        # on a mild sag lower the current by this much (0 = one level)
    headroom: float = 2            # predicted voltage after a step up must stay this far above the step-down point
    level: int = 0
    changed_at: float = 0.0
    samples: deque = field(default_factory=lambda: deque(maxlen=200))
    # learned, kept across restarts (state()/load_state())
    volts_per_amp: float = 0.0     # how much the grid sags per amp we draw (line impedance)
    cap_level: int | None = None
    cap_until: float = 0.0
    sags: list = field(default_factory=list)          # [ts, level] of recent sags caused by a step up
    hour_fail: dict = field(default_factory=dict)     # "HH" -> [level, ts]: level that sagged at this hour
    _probe: tuple | None = None    # (t_up, voltage before, amps added, level) to learn volts_per_amp
    dirty: bool = False

    def amps_for(self, level: int) -> int:
        return min(self.min_amps, self.max_amps) if level <= 0 else min(self.bands[level - 1][1], self.max_amps)

    def threshold(self, level: int) -> float:
        return self.bands[level - 1][0] if level > 0 else 0.0

    # ---- memory ---------------------------------------------------------
    def state(self) -> dict:
        return {"volts_per_amp": round(self.volts_per_amp, 4), "cap_level": self.cap_level,
                "cap_until": self.cap_until, "sags": self.sags[-20:], "hour_fail": self.hour_fail,
                "level": self.level, "saved_at": time.time()}

    def load_state(self, d: dict) -> None:
        try:
            self.volts_per_amp = min(1.5, max(0.0, float(d.get("volts_per_amp") or 0)))
            self.cap_level = d.get("cap_level")
            self.cap_until = float(d.get("cap_until") or 0)
            self.sags = [list(x) for x in d.get("sags") or []][-20:]
            self.hour_fail = {str(k): list(v) for k, v in (d.get("hour_fail") or {}).items()}
        except (TypeError, ValueError):
            pass

    def capped(self, now: float | None = None) -> int | None:
        """Highest level allowed right now, or None when there is no pause."""
        now = now or time.time()
        if self.cap_level is not None and now < self.cap_until:
            return self.cap_level
        return None

    @staticmethod
    def _hour(now: float) -> str:
        return time.strftime("%H", time.localtime(now))

    def _learn_sag(self, failed_level: int, now: float) -> None:
        """The step up to failed_level pulled the voltage down: pause above the level below it."""
        recent = [x for x in self.sags if now - x[0] < 6 * 3600]
        minutes = min(self.cap_max_minutes, self.cap_minutes * (2 ** len(recent)))
        self.cap_level = max(0, failed_level - 1)
        self.cap_until = now + minutes * 60
        self.sags = (recent + [[now, failed_level]])[-20:]
        self.hour_fail[self._hour(now)] = [failed_level, now]
        self.dirty = True

    def _learn_impedance(self, voltage: float, now: float) -> None:
        if not self._probe:
            return
        t_up, v_before, d_amps, lvl = self._probe
        age = now - t_up
        if age < 30:
            return
        self._probe = None
        if age > 300 or d_amps <= 0:
            return
        k = min(1.5, max(0.0, (v_before - voltage) / d_amps))
        self.volts_per_amp = k if self.volts_per_amp <= 0 else 0.7 * self.volts_per_amp + 0.3 * k
        self.dirty = True

    # ---- ramp -----------------------------------------------------------
    def grid_lost(self, voltage: float = 0.0) -> Decision | None:
        """An outage: drop to level 0 (min_amps) right away, so charging starts
        low when power comes back, then climbs the bands again."""
        was = self.level
        self.level, self.changed_at = 0, 0.0
        self.samples.clear()
        self._probe = None
        self.recover_target = None
        if was != 0:
            return Decision(0, self.amps_for(0), "outage", voltage)
        return None

    def predicted(self, level: int, voltage: float) -> float:
        """Voltage expected once we draw the current of `level` instead of the current one."""
        return voltage - self.volts_per_amp * max(0, self.amps_for(level) - self.amps_for(self.level))

    def update(self, voltage: float, now: float | None = None) -> Decision | None:
        """Feed one reading taken while the grid is on (measured under the current
        charge load). Returns a Decision when the charge current should change."""
        now = now or time.time()
        self.samples.append((now, voltage))
        self._learn_impedance(voltage, now)
        # Safety: a sharp fall goes straight back to the lowest current
        if self.level > 0 and self.hard_volts and voltage < self.hard_volts:
            was = self.level
            self._after_sag(was, voltage, now)
            return self._set(0, "down", voltage, now)
        # Under load below the floor: one step down, then wait for the line to recover by recover_volts
        if self.level > 0 and self.floor_volts and voltage < self.floor_volts:
            was = self.level
            self._after_sag(was, voltage, now)
            return self._set(was - 1, "down", voltage, now)
        # Step down at once on a sag, even right after a change: never let the charger pull a weak line down.
        if self.level > 0 and voltage < self.threshold(self.level) - self.down_margin:
            was = self.level
            new = self.level - 1                       # one band: the voltage is measured under the higher load
            if self.down_step_amps > 0:                # or a fixed cut, e.g. 10 A
                target = self.amps_for(was) - self.down_step_amps
                new = 0
                for i in range(1, was):
                    if self.amps_for(i) <= target:
                        new = i
            if self.sag_to_start:
                new = 0
            elif voltage < self.threshold(was) - self.deep_sag:
                while new > 0 and voltage < self.threshold(new) - self.down_margin:
                    new -= 1                           # deep sag: straight to what fits
            self._after_sag(was, voltage, now)
            return self._set(new, "down", voltage, now)
        if now - self.changed_at < self.min_gap_seconds:
            return None
        if self.level >= len(self.bands):
            return None
        nxt_level = self.level + 1
        cap = self.capped(now)
        if cap is not None and nxt_level > cap:
            return None
        if self.recover_target is not None:
            if voltage < self.recover_target:
                return None                            # still waiting for the line to come back up
        nxt = self.threshold(nxt_level)
        hold = self.hold_seconds
        hf = self.hour_fail.get(self._hour(now))
        if hf and nxt_level >= hf[0] and now - hf[1] < 7 * 86400:
            hold = max(hold * 2, 600)                  # this hour sagged at this level lately: be patient
        # the window reaches back to the last reading before the hold began: Deye uploads every 1-5 min,
        # so a short hold (60 s in a hurry) must still see two readings, or it would never climb
        older = [t for t, _ in self.samples if now - hold - 300 <= t <= now - hold * 0.9]
        since = max(self.changed_at, max(older) if older else now - hold - 45)
        window = [v for t, v in self.samples if t >= since]
        covered = now - min((t for t, _ in self.samples if t >= since), default=now)
        if not window or covered < hold * 0.9:
            return None
        low = min(window)
        if low < nxt + self.up_margin:
            return None
        # judge under the new load: the step must not itself push the voltage to the step-down point
        if self.predicted(nxt_level, low) < nxt - self.down_margin + self.headroom:
            return None
        if self.floor_volts and self.predicted(nxt_level, low) < self.floor_volts + self.headroom:
            return None                                # the step itself would pull us under the floor
        if self.recover_target is not None and low < self.recover_target:
            return None
        self.recover_target = None
        if self.amps_for(nxt_level) == self.amps_for(self.level):
            self.level += 1  # same current (capped): move on silently
            return None
        self._probe = (now, sorted(window)[len(window) // 2], self.amps_for(nxt_level) - self.amps_for(self.level),
                       nxt_level)
        return self._set(nxt_level, "up", voltage, now)

    def _after_sag(self, was: int, voltage: float, now: float) -> None:
        if now - self.changed_at < self.sag_window and getattr(self, "_last_reason", "") == "up":
            self._learn_sag(was, now)                  # our own step up did this: don't retry soon
        self._probe = None
        if self.recover_volts:
            self.recover_target = voltage + self.recover_volts

    def _set(self, level: int, reason: str, voltage: float, now: float) -> Decision:
        self.level, self.changed_at = level, now
        self._last_reason = reason
        return Decision(level, self.amps_for(level), reason, voltage)
