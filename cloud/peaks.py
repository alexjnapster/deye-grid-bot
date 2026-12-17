"""Per-minute peak grid load over the last 24 h, from the home Wi-Fi reads (2026-12-17).

cloud/mirror.py LocalReader feeds every local.json it has (its own 5 s read, or livelan's when that runs) into
Peaks.add(); only fresh, verified reads count (deye_local.Verifier: the main check and the grid-current check).
peaks.json (next to local.json, atomic writes):

  {"v": 1, "rows": [[minute_ts, peak_amps, second_of_peak, peak_kva, avg_amps, peak_kw_est], ...],   oldest first, 24 h
   "now": {"amps": .., "kva": .., "volts": .., "at": .., "pf": ..}, "written": ..}

peak_kw_est (2026-12-17) is the peak's real power estimate: peak_kva x the power factor the cloud's own numbers give
(TotalGridPower / (GridVoltageL1L2 x GridCurrentL1L2)), taken from live.json only while that reading is under 6 min
old and above 2 A, clamped to 0.3-1.0; the last good factor is carried up to 30 min, then null. Rows written before
have 5 values: readers take the 6th as missing.

A minute without a usable read has no row: gaps stay gaps, nothing is invented. The minute in progress is the
last row and is rewritten as reads arrive. kVA is apparent power (grid voltage x current / 1000): the grid limit
and the breaker go by current, and the power factor is low at small loads (register scan 2026-12-17).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

KEEP = 86400
FRESH = 15          # a local.json older than this (s) is not a reading of "now"
PF_FRESH = 360      # the cloud reading must be this new (s) to give a power factor
PF_CARRY = 1800     # a good power factor is used this long (s) after the last one
PF_MIN_AMPS = 2.0   # below this the cloud's grid power is too coarse to divide


def cloud_pf(live: dict, now: float) -> float | None:
    """Power factor from the cloud's own grid numbers in live.json, or None when they can't give one."""
    try:
        at = float(live.get("collected_at") or 0)
        if not 0 <= now - at < PF_FRESH:
            return None
        v = live.get("values") or {}
        g = lambda k: float((v.get(k) or [None])[0])
        watts, volts, amps = abs(g("TotalGridPower")), g("GridVoltageL1L2"), abs(g("GridCurrentL1L2"))
        if amps <= PF_MIN_AMPS or volts < 100:
            return None
        return round(min(1.0, max(0.3, watts / (volts * amps))), 3)
    except (TypeError, ValueError, AttributeError):
        return None


def usable(doc: dict, now: float) -> tuple[float, float, float] | None:
    """(at, amps, volts) from a local.json document, or None when it can't be trusted right now."""
    try:
        if not doc.get("ok") or not doc.get("verified"):
            return None
        if not (doc.get("check") or {}).get("amps_verified"):
            return None
        at = float(doc.get("at") or 0)
        if not 0 <= now - at <= FRESH:
            return None
        v = doc.get("values") or {}
        amps, volts = v.get("GridCurrentL1L2"), v.get("GridVoltageL1L2")
        if amps is None or volts is None:
            return None
        amps, volts = abs(float(amps)), float(volts)
        if amps > 200 or not 0 <= volts < 300:      # a garbled read, not a load
            return None
        return at, amps, volts
    except (TypeError, ValueError, AttributeError):
        return None


class Peaks:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.rows: list[list[float]] = []
        self.now: dict | None = None
        self.cur: dict | None = None        # the minute in progress: {m, peak, sec, kva, kw, sum, n}
        self.last_at = 0.0
        self.pf: float | None = None
        self.pf_at = 0.0
        try:
            d = json.loads(self.path.read_text())
            self.rows = [list(r[:6]) + [None] * (6 - len(r)) for r in d.get("rows") or []
                         if isinstance(r, list) and len(r) in (5, 6)]
        except (OSError, ValueError, AttributeError):
            pass

    def update_pf(self, live: dict, now: float) -> float | None:
        """Take a fresh power factor from live.json, keep the last one up to PF_CARRY, else none."""
        pf = cloud_pf(live, now)
        if pf is not None:
            self.pf, self.pf_at = pf, now
        elif self.pf is not None and now - self.pf_at > PF_CARRY:
            self.pf = None
        return self.pf

    def add(self, at: float, amps: float, volts: float) -> bool:
        """One reading. False when it was already counted (same timestamp) or is older than the last one."""
        if at <= self.last_at:
            return False
        self.last_at = at
        m = int(at // 60) * 60
        kva = volts * amps / 1000
        c = self.cur
        if c is None or c["m"] != m:
            if self.rows and self.rows[-1][0] == m:         # restarted inside a minute already written
                r = self.rows.pop()
                c = {"m": m, "peak": r[1], "sec": r[2], "kva": r[3], "kw": r[5], "sum": r[4], "n": 1}
            else:
                c = {"m": m, "peak": -1.0, "sec": 0, "kva": 0.0, "kw": None, "sum": 0.0, "n": 0}
            self.cur = c
        if amps > c["peak"]:
            c["peak"], c["sec"], c["kva"] = amps, int(at - m), kva
            c["kw"] = round(kva * self.pf, 3) if self.pf is not None else None
        c["sum"] += amps
        c["n"] += 1
        row = [m, round(c["peak"], 2), c["sec"], round(c["kva"], 3), round(c["sum"] / c["n"], 2), c["kw"]]
        if self.rows and self.rows[-1][0] == m:
            self.rows[-1] = row
        else:
            self.rows.append(row)
        self.rows = [r for r in self.rows if r[0] > at - KEEP]
        self.now = {"amps": round(amps, 2), "kva": round(kva, 3), "volts": round(volts, 1), "at": at, "pf": self.pf}
        return True

    def doc(self, now: float) -> dict:
        return {"v": 1, "rows": [r for r in self.rows if r[0] > now - KEEP], "now": self.now, "written": now}

    def save(self, now: float) -> bytes:
        data = json.dumps(self.doc(now), separators=(",", ":")).encode()
        tmp = self.path.with_name("." + self.path.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, self.path)
        return data
