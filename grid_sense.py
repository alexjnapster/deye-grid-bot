"""Tri-state grid detection from the home Wi-Fi (Modbus) readings, 2026-12-18.

on       AC 100-300 V
off      ONLY when AC ~0 V and grid power ~0 W
unknown  anything else, a missing value or a lost link: never "off"

A change counts only after 2 agreeing readings at least 2 s apart; a gap in the data over 25 s resets the baseline
(the next readings start a new count). The cloud stays the authority: when the two disagree for more than 3 min the
bot logs it and goes by the cloud.
"""
from __future__ import annotations

ON_MIN_V, ON_MAX_V = 100.0, 300.0
OFF_MAX_V, OFF_MAX_W = 5.0, 30.0
CONFIRM_N, CONFIRM_GAP_S = 2, 2.0
GAP_RESET_S = 25.0
DISAGREE_S = 180.0


def classify(volts, watts) -> str:
    try:
        v = None if volts is None else float(volts)
        w = None if watts is None else float(watts)
    except (TypeError, ValueError):
        return "unknown"
    if v is not None and ON_MIN_V <= v <= ON_MAX_V:
        return "on"
    if v is not None and w is not None and abs(v) <= OFF_MAX_V and abs(w) <= OFF_MAX_W:
        return "off"
    return "unknown"


class GridSense:
    def __init__(self):
        self.state = "unknown"           # the confirmed state
        self.since = None                # when it was confirmed
        self._cand, self._cand_at, self._cand_n = None, None, 0
        self._last_at = None
        self._disagree_at = None

    def feed(self, at: float, volts, watts) -> str | None:
        """One reading. Returns the new state when it just changed (confirmed), else None."""
        if self._last_at is not None and at <= self._last_at:
            return None                                   # the same or an older reading
        if self._last_at is not None and at - self._last_at > GAP_RESET_S:
            self._cand, self._cand_n = None, 0            # a gap: start the count again
            if self.state != "unknown":
                self.state, self.since = "unknown", at    # and don't trust the old state across the gap
        self._last_at = at
        c = classify(volts, watts)
        if c == "unknown":
            self._cand, self._cand_n = None, 0
            if self.state != "unknown":
                self.state, self.since = "unknown", at
                return "unknown"
            return None
        if c == self.state:
            self._cand, self._cand_n = None, 0
            return None
        if c != self._cand:
            self._cand, self._cand_at, self._cand_n = c, at, 1
            return None
        if at - self._cand_at >= CONFIRM_GAP_S:
            self._cand_n += 1
            self._cand_at = at
        if self._cand_n >= CONFIRM_N:
            self.state, self.since = c, at
            self._cand, self._cand_n = None, 0
            return c
        return None

    def stale(self, now: float) -> bool:
        return self._last_at is None or now - self._last_at > GAP_RESET_S

    def current(self, now: float) -> str:
        """The state, or "unknown" when the Wi-Fi data stopped (a lost link is never "off")."""
        return "unknown" if self.stale(now) else self.state

    def disagreement(self, cloud: str | None, now: float) -> float:
        """Seconds the Wi-Fi state (on/off) has disagreed with the cloud's; 0 when they agree or either is unknown."""
        mine = self.current(now)
        if cloud not in ("on", "off") or mine not in ("on", "off") or mine == cloud:
            self._disagree_at = None
            return 0.0
        if self._disagree_at is None:
            self._disagree_at = now
        return now - self._disagree_at
