"""After a hard night (2026-12-18, owner: "not charging again"): two pure helpers the bot feeds every reading.

F56Cycles: the inverter's own DC-voltage-low protection (F56) going on and off again and again while the battery is
under its shutdown %. After 2+ F56 starts within 30 min at SOC < shutdown it says so ONCE per episode (an episode
ends after 60 min without F56, or once SOC is back above the shutdown %), so the owner hears "the inverter's
protection, not the bot" once, with the owner-only "hold 5 A until SOC > shutdown" option (off by default).

NightLog: from 00:00 to 07:00 local, what happened (charging minutes, SOC low/high, F56 starts, lowest grid V,
minutes with the grid off). At the first reading after 07:00, if the grid was off at some point that night, the bot
sends one morning summary. Both keep their state in one small JSON file so a restart doesn't lose the night.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

CYCLE_WINDOW_S = 30 * 60
CYCLES_TO_TELL = 2
EPISODE_QUIET_S = 60 * 60
NIGHT_END_HOUR = 7
CHARGING_W = 50


class F56Cycles:
    def __init__(self, state: dict | None = None):
        s = state or {}
        self.starts: list[float] = [float(x) for x in s.get("starts", [])]
        self.told_at: float | None = s.get("told_at")
        self.episode_start: float | None = s.get("episode_start")
        self.reset_at: float = float(s.get("reset_at") or 0)     # cycles before this belong to an earlier episode

    def state(self) -> dict:
        return {"starts": self.starts[-50:], "told_at": self.told_at, "episode_start": self.episode_start,
                "reset_at": self.reset_at}

    def tonight(self, now: float, hours: float = 12) -> int:
        return sum(1 for t in self.starts if t > now - hours * 3600)

    def start(self, at: float, soc: float | None, shutdown: float) -> bool:
        """An F56 hold began. True = tell the owner now (once per episode)."""
        if self.starts and at - self.starts[-1] > EPISODE_QUIET_S:
            self.told_at = self.episode_start = None             # a new episode
        self.starts.append(at)
        if self.episode_start is None:
            self.episode_start = at
        recent = [t for t in self.starts if t > max(at - CYCLE_WINDOW_S, self.reset_at)]
        if soc is None or soc >= shutdown or len(recent) < CYCLES_TO_TELL or self.told_at:
            return False
        self.told_at = at
        return True

    def soc_back(self, soc: float | None, shutdown: float) -> None:
        if soc is not None and soc > shutdown and self.told_at:
            self.told_at = self.episode_start = None
            self.reset_at = self.starts[-1] if self.starts else 0.0


class NightLog:
    def __init__(self, state: dict | None = None):
        s = state or {}
        self.night: str | None = s.get("night")                 # the date the night ends on (YYYY-MM-DD)
        self.d: dict = s.get("d") or {}
        self.sent: str | None = s.get("sent")

    def state(self) -> dict:
        return {"night": self.night, "d": self.d, "sent": self.sent}

    def tick(self, local: datetime, dt_s: float, grid_on: bool, batt_w: float | None, soc: float | None,
             volts: float | None) -> dict | None:
        """One reading. Returns the finished night's numbers once, at the first reading after 07:00, if the grid was
        off at some point that night; else None."""
        day = local.date().isoformat()
        if local.hour < NIGHT_END_HOUR:
            if self.night != day:
                self.night, self.d = day, {"charge_s": 0.0, "off_s": 0.0, "soc_first": soc, "soc_min": soc,
                                           "soc_max": soc, "v_min": None, "f56": 0}
            d = self.d
            dt = max(0.0, min(dt_s, 600.0))                       # a gap (restart) counts at most 10 min
            if batt_w is not None and batt_w < -CHARGING_W:
                d["charge_s"] += dt
            if not grid_on:
                d["off_s"] += dt
            if soc is not None:
                d["soc_first"] = d["soc_first"] if d.get("soc_first") is not None else soc
                d["soc_min"] = soc if d.get("soc_min") is None else min(d["soc_min"], soc)
                d["soc_max"] = soc if d.get("soc_max") is None else max(d["soc_max"], soc)
                d["soc_last"] = soc
            if grid_on and volts and volts > 100:
                d["v_min"] = volts if d.get("v_min") is None else min(d["v_min"], volts)
            return None
        if self.night == day and self.sent != day:
            self.sent = day
            d = dict(self.d)
            if soc is not None:
                d["soc_last"] = soc
            return d if d.get("off_s", 0) > 0 else None
        return None

    def f56(self, local: datetime) -> None:
        if local.hour < NIGHT_END_HOUR and self.night == local.date().isoformat():
            self.d["f56"] = self.d.get("f56", 0) + 1


def morning_text(d: dict, uk: bool = True) -> str:
    ch, off = int(d.get("charge_s", 0) // 60), int(d.get("off_s", 0) // 60)
    lo, last = d.get("soc_min"), d.get("soc_last")
    gained = (last - lo) if (lo is not None and last is not None) else None
    v = d.get("v_min")
    if uk:
        parts = [f"🌅 <b>Ніч після відключення</b>: світла не було {off // 60} год {off % 60} хв",
                 f"🔋 заряджалося {ch} хв" + (f", SOC {lo:g} → {last:g} % (+{gained:g})" if gained is not None else ""),
                 f"⚠️ F56 (захист інвертора): {d.get('f56', 0)} раз(и)" if d.get("f56") else "✅ F56 не було",
                 f"📉 мінімум мережі {v:.0f} В" if v else "📉 мережа: даних немає"]
    else:
        parts = [f"🌅 <b>Night after an outage</b>: no grid for {off // 60} h {off % 60} min",
                 f"🔋 charged {ch} min" + (f", SOC {lo:g} → {last:g}% (+{gained:g})" if gained is not None else ""),
                 f"⚠️ F56 (inverter protection): {d.get('f56', 0)} time(s)" if d.get("f56") else "✅ no F56",
                 f"📉 lowest grid {v:.0f} V" if v else "📉 grid: no data"]
    return "\n".join(parts)


class Store:
    def __init__(self, path):
        self.path = Path(path)

    def load(self) -> tuple[F56Cycles, NightLog]:
        try:
            s = json.loads(self.path.read_text())
        except (OSError, ValueError):
            s = {}
        s = s if isinstance(s, dict) else {}
        return F56Cycles(s.get("f56")), NightLog(s.get("night"))

    def save(self, f: F56Cycles, n: NightLog) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"f56": f.state(), "night": n.state()}))
        tmp.replace(self.path)
