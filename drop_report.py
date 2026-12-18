"""Round E #3 (2026-12-18): one silent line to the owner per drop while charging (the relay opened or F56), with
the cause: the voltage before and after, whether a bot step came within 30 s before, and how long the climb took
to get back to the level it had. Each drop also counts in a daily tally for the morning summary."""
from __future__ import annotations

import time
from datetime import datetime

STEP_WINDOW_S = 30.0
GIVE_UP_S = 3600.0
KEEP_DAYS = 14


class DropWatch:
    def __init__(self, tally: dict | None = None):
        self.pending: dict | None = None
        self.tally: dict = dict(tally or {})        # {"YYYY-MM-DD": {"n": 3, "bot": 1}}

    def start(self, *, at: float, kind: str, amps_before: int | None, v_before: float | None,
              v_after: float | None, step_at: float | None, day: str) -> dict | None:
        if self.pending:                            # one drop at a time: a second one while recovering counts too
            self.pending["again"] = self.pending.get("again", 0) + 1
        by_bot = bool(step_at and 0 <= at - step_at <= STEP_WINDOW_S)
        t = self.tally.setdefault(day, {"n": 0, "bot": 0})
        t["n"] += 1
        t["bot"] += int(by_bot)
        for d in sorted(self.tally)[:-KEEP_DAYS]:
            self.tally.pop(d, None)
        if self.pending:
            return None
        self.pending = {"at": at, "kind": kind, "amps": amps_before, "v_before": v_before, "v_after": v_after,
                        "by_bot": by_bot, "step_s": (at - step_at) if by_bot else None}
        return self.pending

    def check(self, now: float, amps_now: int | None, grid_on: bool) -> dict | None:
        """The finished drop (with 'back_s', None when it didn't get back), or None while still recovering."""
        p = self.pending
        if not p:
            return None
        if p.get("amps") and amps_now is not None and amps_now >= p["amps"]:
            p["back_s"] = now - p["at"]
        elif now - p["at"] > GIVE_UP_S or not grid_on or not p.get("amps"):
            p["back_s"] = None
        else:
            return None
        self.pending = None
        return p

    @staticmethod
    def text(p: dict, uk: bool = True, clock=lambda t: time.strftime("%H:%M", time.localtime(t))) -> str:
        what = ("реле відкрилось" if p["kind"] == "relay" else "F56") if uk else \
               ("relay opened" if p["kind"] == "relay" else "F56")
        vb = f"{p['v_before']:.0f}" if p.get("v_before") else "?"
        va = f"{p['v_after']:.0f}" if p.get("v_after") else "?"
        if p.get("by_bot"):
            cause = (f"після кроку бота за {p['step_s']:.0f} с" if uk else f"{p['step_s']:.0f} s after a bot step")
        else:
            cause = "без кроку бота" if uk else "no bot step before it"
        amps = p.get("amps")
        if p.get("back_s") is not None:
            m, s = divmod(int(p["back_s"]), 60)
            back = (f"назад до {amps} А за {m} хв {s:02d} с" if uk else f"back to {amps} A in {m} min {s:02d} s")
        else:
            back = (f"до {amps} А не повернувся" if uk else f"didn't get back to {amps} A") if amps else ""
        head = f"⚡ {clock(p['at'])} {what}: {vb} → {va} В, {cause}" if uk else \
               f"⚡ {clock(p['at'])} {what}: {vb} → {va} V, {cause}"
        return head + (f"; {back}" if back else "")

    def day_line(self, day: str, uk: bool = True) -> str | None:
        t = self.tally.get(day)
        if not t or not t.get("n"):
            return None
        return (f"⚡ Вчора інвертор відключався {t['n']} р., з них після кроку бота: {t['bot']}" if uk else
                f"⚡ Yesterday the inverter dropped {t['n']}×, {t['bot']} right after a bot step")


def day_key(at: float, tz=None) -> str:
    return datetime.fromtimestamp(at, tz).strftime("%Y-%m-%d")
