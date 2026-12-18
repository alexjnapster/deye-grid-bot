"""Charging safeguards the owner set on 2026-12-17 (after the evening the inverter kept dropping off the grid).

One place decides every charge-current order the bot sends, whatever path asked for it (the voltage ramp, Charge now,
the low-SOC reserve, a restart resync, the read-back, the owner's restore):

* **Never jump.** A raise is at most +5 A above the last value the bot sent (or above 5 A when that is unknown, e.g.
  after a restart), and only after a hold: the whole window since the previous step was stable.
* **Stable** = the grid relay stayed closed, every grid-voltage reading stayed >= HOLD_MIN_VOLTS (158 V, the lowest
  sample, not the average), the frequency stayed in range, no inverter alarm, and the battery's BMS allows charging.
* **Decreases** go out at once (safety), also while the inverter is in standby.
* **Grid peak shaving is never turned on** again (only "off" may be sent), except in the owner's optional safe mode
  (PEAK_SAFE=on, approved 2026-12-17 17:50): then peak_ok() must say the conditions hold right now.

Nothing here talks to the inverter: OrderLog asks decide() before each order and calls sent() after it.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

AMP_KEYS = ("MAX_CHARGE_CURRENT", "GRID_CHARGE_AMPS", "GRID_CHARGE_AMPERE")
STEP_A = 5
START_A = 5
MIN_HOLD_S = 60
HOLD_MIN_VOLTS = 158.0
MIN_HZ, MAX_HZ = 47.5, 51.5
# owner's card 2026-12-18 "Shorter hold + fast return": a strong grid earns a short hold, still +5 A per step
FAST_HOLD_S = 40.0              # HOLD_FAST_SECONDS: the hold when every reading in it is >= FAST_MIN_VOLTS
FAST_MIN_VOLTS = 180.0          # HOLD_FAST_MIN_VOLTS
FAST_RETURN_MIN_VOLTS = 170.0   # owner's card 2026-12-18 02:19: on the way back to the last stable level, 40 s from 170 V
MIN_FRESH = 2                   # a hold needs at least 2 fresh readings (Deye data can lag): never step on one
STABLE_LEVEL_S = 300            # a level held this long counts as "last stable"
FAST_RETURN_WINDOW_S = 30 * 60  # after a short drop, the way back to the last stable level (if it was this recent)


def hold_seconds(charge_hold_minutes: float | None) -> float:
    """CHARGE_HOLD_MINUTES / 3 per 5 A step, never under a minute (and never 0)."""
    try:
        m = float(charge_hold_minutes or 0)
    except (TypeError, ValueError):
        m = 0
    return max(MIN_HOLD_S, m * 60 / 3)


class StepPolicy:
    def __init__(self, path: Path | None = None, hold_s: float = 200, min_volts: float = HOLD_MIN_VOLTS,
                 clock=time.time):
        self.path = Path(path) if path else None
        self.hold_s = max(MIN_HOLD_S, float(hold_s or 0))
        self.min_volts = float(min_volts or HOLD_MIN_VOLTS)
        self.clock = clock
        self.last: dict[str, int] = {}          # key -> amps the bot last sent
        self.up_at: dict[str, float] = {}       # key -> when the last raise went out
        self.unstable_at = 0.0                  # the newest unstable reading
        self.unstable_why = ""
        self.connected = False                  # grid on and the relay closed (last reading)
        self.seen = False                       # at least one reading observed
        self.last_ok: dict = {}
        self.peak_ok = None                     # callable -> None when a peak-shaving "on" is allowed now, else why
        self.t = 0.0                            # time of the newest reading: holds are measured in reading time
        self.fast_hold_s = FAST_HOLD_S
        self.fast_min_volts = FAST_MIN_VOLTS
        self.fast_return = True                 # FAST_RETURN=on
        self.fast_return_min_volts = FAST_RETURN_MIN_VOLTS
        self.readings: list[tuple[float, float]] = []   # (reading time, volts) of stable readings, last 30 min
        self.last_stable: dict[str, dict] = {}  # key -> {"amps", "at"}: the last level that held >= 5 min
        self._load()

    def now(self, at: float | None = None) -> float:
        return at or self.t or self.clock()

    # ---- state ------------------------------------------------------------------------------------------------
    def _load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            d = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return
        self.last = {k: int(v) for k, v in (d.get("last") or {}).items() if v is not None}
        self.up_at = {k: float(v) for k, v in (d.get("up_at") or {}).items()}
        self.last_stable = {k: v for k, v in (d.get("last_stable") or {}).items() if isinstance(v, dict)}

    def _save(self) -> None:
        if not self.path:
            return
        try:
            tmp = self.path.with_name("." + self.path.name + ".tmp")
            tmp.write_text(json.dumps({"last": self.last, "up_at": self.up_at, "last_stable": self.last_stable,
                                       "saved": self.clock()}))
            tmp.replace(self.path)
        except OSError:
            pass

    @staticmethod
    def norm(key: str) -> str:
        return "GRID_CHARGE_AMPS" if key in ("GRID_CHARGE_AMPS", "GRID_CHARGE_AMPERE") else key

    # ---- readings ---------------------------------------------------------------------------------------------
    def observe(self, *, grid_on: bool, relay_closed: bool, volts: float | None, hz: float | None,
                alarm: bool = False, bms_amps: float | None = None, at: float | None = None) -> str | None:
        """Feed every reading. Returns why it is unstable, or None."""
        at = at or self.clock()
        if not self.seen and not self.unstable_at:
            self.unstable_at = at                   # stability is counted from the first reading, not from 1970
        self.t = max(self.t, at)
        self.seen = True
        self.connected = bool(grid_on and relay_closed)
        why = None
        if not grid_on:
            why = "no grid"
        elif not relay_closed:
            why = "relay open (standby)"
        elif volts is None or volts < self.min_volts:
            why = f"{volts if volts is not None else '?'} V < {self.min_volts:g} V"
        elif hz is not None and hz > 1 and not (MIN_HZ <= hz <= MAX_HZ):
            why = f"{hz} Hz"
        elif alarm:
            why = "inverter alarm"
        elif bms_amps is not None and bms_amps <= 0:
            why = "BMS allows 0 A"
        if why:
            self.unstable_at, self.unstable_why = at, why
            # a failed hold on the way back down-rates the remembered level (not for a plain grid-off: that drop is
            # what the fast return is for)
            for k, ls in list(self.last_stable.items()):
                cur = self.last.get(k)
                if (why != "no grid" and cur is not None and START_A < cur < ls["amps"]
                        and at - ls["at"] <= FAST_RETURN_WINDOW_S):
                    ls["amps"] = max(START_A, cur - STEP_A)
                    self._save()
        else:
            self.last_ok = {"at": at, "v": volts, "hz": hz}
            if not self.readings or self.readings[-1][0] != at:      # a repeated (stale) reading is not fresh
                self.readings.append((at, float(volts)))
            self.readings = [x for x in self.readings if x[0] > at - FAST_RETURN_WINDOW_S]
            for k, cur in self.last.items():
                if cur and cur > START_A and self.stable_for(k, at) >= STABLE_LEVEL_S:
                    ls = self.last_stable.get(k)
                    # never down-rate it just because a lower level held on the way back (only a failed hold does)
                    fresh_ls = ls and at - ls["at"] <= FAST_RETURN_WINDOW_S
                    if fresh_ls and cur < ls["amps"]:
                        continue
                    if not ls or ls["amps"] != cur or at - ls["at"] > 60:
                        self.last_stable[k] = {"amps": cur, "at": at}
                        self._save()
        return why

    def hold_needed(self, key: str, at: float | None = None) -> tuple[float, int, bool]:
        """(seconds of hold this step needs, fresh readings in the hold so far, fast). 40 s when every fresh reading
        in the hold is >= FAST_MIN_VOLTS, else hold_s (100 s)."""
        at = self.now(at)
        k = self.norm(key)
        up = self.up_at.get(k, 0.0)
        # readings after the last step (the one it was decided on doesn't count again); only stable ones are kept, so
        # the first reading after a problem, or the very first reading after a start, does count
        win = [v for t, v in self.readings if t > up and t >= self.unstable_at and t <= at]
        # below the remembered stable level (fast return) a 170 V grid is enough; above it the normal 180 V
        floor = self.fast_return_min_volts if self.fast_return_to(k, at) is not None else self.fast_min_volts
        fast = bool(win) and all(v >= floor for v in win)
        return (min(self.fast_hold_s, self.hold_s) if fast else self.hold_s), len(win), fast

    def fast_return_to(self, key: str, at: float | None = None) -> int | None:
        """The last stable level the climb is going back to after a short drop, if any."""
        if not self.fast_return:
            return None
        at = self.now(at)
        k = self.norm(key)
        ls, cur = self.last_stable.get(k), self.last.get(k)
        if ls and cur is not None and cur < ls["amps"] and at - ls["at"] <= FAST_RETURN_WINDOW_S:
            return int(ls["amps"])
        return None

    # ---- decisions --------------------------------------------------------------------------------------------
    def stable_for(self, key: str, at: float | None = None) -> float:
        at = self.now(at)
        since = max(self.up_at.get(self.norm(key), 0.0), self.unstable_at)
        return at - since

    def decide(self, key: str, value, at: float | None = None) -> tuple[str, object, str]:
        """('send', value, '') | ('clamp', new value, why) | ('hold', None, why)."""
        at = self.now(at)
        if key == "PEAK_SHAVING_W":
            if value in (None, "off", 0):
                return "send", value, ""
            why = self.peak_ok() if self.peak_ok else "grid peak shaving is never turned on (owner's rule 2026-12-17)"
            if why:
                return "hold", None, why
            return "send", value, ""
        if key not in AMP_KEYS or value in (None, "off"):
            return "send", value, ""
        k = self.norm(key)
        want = int(value)
        last = self.last.get(k)
        if last is not None and want <= last:
            return "send", want, ""                                   # a decrease or the same value: at once
        if last is None:
            # unknown (restart, first order): never more than the 5 A start
            if want <= START_A:
                return "send", want, ""
            return "clamp", START_A, f"start from {START_A} A"
        if not self.connected:
            return "hold", None, "standby: no grid or the relay is open"
        stable = self.stable_for(k, at)
        need, fresh, fast = self.hold_needed(k, at)
        if stable < need:
            why = (f"holding {last} A: stable {int(max(0, stable))} of {int(need)} s"
                   + (" (fast: every reading ≥ %g V)" % self.fast_min_volts if fast else "")
                   + (f" (last problem: {self.unstable_why})" if self.unstable_why and self.unstable_at > self.up_at.get(k, 0)
                      else ""))
            return "hold", None, why
        if fresh < MIN_FRESH:                       # Deye data can lag: never step on a single (or repeated) reading
            return "hold", None, f"holding {last} A: waiting for {MIN_FRESH} fresh readings ({fresh} so far)"
        nxt = min(want, last + STEP_A)
        if nxt != want:
            return "clamp", nxt, f"+{STEP_A} A per step ({last} -> {nxt} A, asked {want} A)"
        return "send", want, ""

    def sent(self, key: str, value, at: float | None = None) -> None:
        if key not in AMP_KEYS or value in (None, "off"):
            return
        at = self.now(at)
        k = self.norm(key)
        v = int(value)
        prev = self.last.get(k)
        if prev is None or v > prev:
            self.up_at[k] = at
        self.last[k] = v
        self._save()

    def forget(self) -> None:
        """The inverter was changed from outside: what the bot sent no longer says what it has."""
        self.last, self.up_at = {}, {}
        self._save()

    def live(self, at: float | None = None) -> dict:
        at = self.now(at)
        k = "MAX_CHARGE_CURRENT"
        need, fresh, fast = self.hold_needed(k, at)
        return {"step_a": STEP_A, "hold_s": int(self.hold_s), "min_volts": self.min_volts,
                "amps": self.last.get(k), "connected": self.connected,
                "stable_s": int(max(0, self.stable_for(k, at))) if self.seen else None,
                "next_step_in_s": (int(max(0, need - self.stable_for(k, at))) if self.seen else None),
                "hold_needed_s": int(need), "fast": fast, "fast_min_volts": self.fast_min_volts,
                "fast_hold_s": int(self.fast_hold_s), "fresh_readings": fresh,
                "fast_return_min_volts": self.fast_return_min_volts,
                "last_stable": (self.last_stable.get(k) or {}).get("amps"),
                "fast_return_to": self.fast_return_to(k, at),
                "last_problem": self.unstable_why or None,
                "last_problem_at": self.unstable_at or None}
