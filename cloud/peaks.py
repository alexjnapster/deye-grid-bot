"""Per-minute peak grid load over the last 24 h, from the home Wi-Fi reads (2026-12-17).

cloud/mirror.py LocalReader feeds every local.json it has (its own 5 s read, or livelan's when that runs) into
Peaks.add(); only fresh, verified reads count (deye_local.Verifier: the main check and the grid-current check).
peaks.json (next to local.json, atomic writes):

  {"v": 1, "rows": [[minute_ts, peak_amps, second_of_peak, peak_kva, avg_amps], ...],   oldest first, last 24 h
   "now": {"amps": .., "kva": .., "volts": .., "at": ..}, "written": ..}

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
        self.cur: dict | None = None        # the minute in progress: {m, peak, sec, kva, sum, n}
        self.last_at = 0.0
        try:
            d = json.loads(self.path.read_text())
            self.rows = [list(r) for r in d.get("rows") or [] if isinstance(r, list) and len(r) == 5]
        except (OSError, ValueError, AttributeError):
            pass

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
                c = {"m": m, "peak": r[1], "sec": r[2], "kva": r[3], "sum": r[4], "n": 1}
            else:
                c = {"m": m, "peak": -1.0, "sec": 0, "kva": 0.0, "sum": 0.0, "n": 0}
            self.cur = c
        if amps > c["peak"]:
            c["peak"], c["sec"], c["kva"] = amps, int(at - m), kva
        c["sum"] += amps
        c["n"] += 1
        row = [m, round(c["peak"], 2), c["sec"], round(c["kva"], 3), round(c["sum"] / c["n"], 2)]
        if self.rows and self.rows[-1][0] == m:
            self.rows[-1] = row
        else:
            self.rows.append(row)
        self.rows = [r for r in self.rows if r[0] > at - KEEP]
        self.now = {"amps": round(amps, 2), "kva": round(kva, 3), "volts": round(volts, 1), "at": at}
        return True

    def doc(self, now: float) -> dict:
        return {"v": 1, "rows": [r for r in self.rows if r[0] > now - KEEP], "now": self.now, "written": now}

    def save(self, now: float) -> bytes:
        data = json.dumps(self.doc(now), separators=(",", ":")).encode()
        tmp = self.path.with_name("." + self.path.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, self.path)
        return data
