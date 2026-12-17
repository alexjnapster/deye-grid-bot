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

    def _save(self) -> None:
        if not self.path:
            return
        try:
            tmp = self.path.with_name("." + self.path.name + ".tmp")
            tmp.write_text(json.dumps({"last": self.last, "up_at": self.up_at, "saved": self.clock()}))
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
        else:
            self.last_ok = {"at": at, "v": volts, "hz": hz}
        return why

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
        if stable < self.hold_s:
            why = (f"holding {last} A: stable {int(max(0, stable))} of {int(self.hold_s)} s"
                   + (f" (last problem: {self.unstable_why})" if self.unstable_why and self.unstable_at > self.up_at.get(k, 0)
                      else ""))
            return "hold", None, why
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
        return {"step_a": STEP_A, "hold_s": int(self.hold_s), "min_volts": self.min_volts,
                "amps": self.last.get(k), "connected": self.connected,
                "stable_s": int(max(0, self.stable_for(k, at))) if self.seen else None,
                "next_step_in_s": (int(max(0, self.hold_s - self.stable_for(k, at))) if self.seen else None),
                "last_problem": self.unstable_why or None,
                "last_problem_at": self.unstable_at or None}
