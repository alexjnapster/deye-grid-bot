"""The voltage at which the inverter really leaves the grid, learned from the home Wi-Fi readings (every few s).

2026-12-18: registers 334-336 (grid under-voltage stages) went 185 -> 150 V. The bot's step guard (no step up within
5 V of the trip line) starts at INVERTER_TRIP_V=185. Once the grid has ridden through lower with the relay closed,
the line follows the lowest voltage that held, never below MIN_LINE_V. If the relay then opens with the grid still
there, at a voltage at or above the line, the line goes back up to that voltage (never above the default).
"""
from __future__ import annotations

import logging
import time

log = logging.getLogger("deye-grid-bot")

MIN_LINE_V = 155.0          # never lower than this, whatever the readings say
SUSTAIN_N = 3               # readings in a row below the line with the relay closed ...
SUSTAIN_S = 6.0             # ... spanning at least this long
KEEP_S = 7 * 86400          # evidence older than a week is forgotten (the inverter's settings may change)
OPEN_LOOKBACK_S = 15.0      # the last closed reading this close before an open is the voltage it opened at
GRID_THERE_V = 100.0        # an open with the grid still above this is a trip, not an outage


class TripLine:
    def __init__(self, default_v: float, state: dict | None = None):
        self.default_v = float(default_v or 0)
        s = state or {}
        self.floor = s.get("floor")             # [at, volts]: lowest voltage that held with the relay closed
        self.opens = [tuple(x) for x in s.get("opens", [])]   # [(at, volts before the open)]
        self._run: list[tuple[float, float]] = []
        self._last_closed: tuple[float, float] | None = None
        self._was_closed: bool | None = None
        self.line = self.compute(time.time())

    def state(self) -> dict:
        return {"floor": self.floor, "opens": [list(x) for x in self.opens], "line": self.line, "default": self.default_v}

    def compute(self, now: float) -> float:
        if not self.default_v:
            return 0.0
        line = self.default_v
        if self.floor and now - self.floor[0] <= KEEP_S:
            line = min(line, max(MIN_LINE_V, float(self.floor[1])))
        for at, v in self.opens:
            if now - at <= KEEP_S and v >= line:
                line = min(self.default_v, max(line, float(v)))
        return round(line, 1)

    def observe(self, at: float, volts: float | None, relay_closed: bool | None) -> float | None:
        """One reading. Returns the new line when it changed, else None."""
        if volts is None or relay_closed is None or not self.default_v:
            return None
        changed = False
        if relay_closed:
            self._last_closed = (at, volts)
            if volts < self.line:
                self._run.append((at, volts))
                if len(self._run) >= SUSTAIN_N and self._run[-1][0] - self._run[0][0] >= SUSTAIN_S:
                    low = min(v for _, v in self._run)
                    if not self.floor or low < self.floor[1] or at - self.floor[0] > KEEP_S:
                        self.floor = [at, low]
                        changed = True
            else:
                self._run.clear()
        else:
            self._run.clear()
            if self._was_closed and volts >= GRID_THERE_V and self._last_closed \
                    and at - self._last_closed[0] <= OPEN_LOOKBACK_S:
                v0 = self._last_closed[1]
                if v0 < self.default_v + 3:                  # a trip near the protection, not a 202 V hiccup
                    self.opens.append((self._last_closed[0], v0))
                    self.opens = self.opens[-20:]
                    changed = True
        self._was_closed = bool(relay_closed)
        if not changed:
            return None
        new = self.compute(at)
        if new != self.line:
            log.info("Trip line %.1f -> %.1f V (%s)", self.line, new,
                     f"held closed at {self.floor[1]:.1f} V" if new < self.line else "relay opened near it")
            self.line = new
            return new
        return None
