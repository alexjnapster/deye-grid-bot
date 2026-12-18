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

import climb_rules

AMP_KEYS = ("MAX_CHARGE_CURRENT", "GRID_CHARGE_AMPS", "GRID_CHARGE_AMPERE")
STEP_A = 5
CHARGE_NOW_STEP_A = 15          # owner 2026-12-18 03:03: Charge now climbs +15 A per stable hold (nothing else does)
START_A = 5
MIN_HOLD_S = 60
HOLD_MIN_VOLTS = 158.0
MIN_HZ, MAX_HZ = 47.5, 51.5
# owner's card 2026-12-18 "Shorter hold + fast return": a strong grid earns a short hold, still +5 A per step
FAST_HOLD_S = 40.0              # HOLD_FAST_SECONDS: the hold when every reading in it is >= FAST_MIN_VOLTS
FAST_MIN_VOLTS = 175.0          # HOLD_FAST_MIN_VOLTS (owner's card 2026-12-18 03:54: 175 V, was 180)
FAST_RETURN_MIN_VOLTS = 170.0   # owner's card 2026-12-18 02:19: on the way back to the last stable level, 40 s from 170 V
MIN_FRESH = 2                   # a hold needs at least 2 fresh readings (Deye data can lag): never step on one
STABLE_LEVEL_S = 300            # a level held this long counts as "last stable"
LOCAL_SETTLE_S = 15             # home Wi-Fi readings this soon after a step don't count for its hold
RESTART_GAP_S = 5 * 60
FM_HOLD_S = 20.0
FM_RULES_VOLTS = 180.0
FM_RECOVER_S = 600.0
HARD_MAX_A = 95                 # owner 2026-12-18: never above 95 A, whatever CHARGE_MAX_AMPS or the bands say
TRIP_V = 185.0                  # the inverter's own under-voltage trip (regs 334-336 read 185.0 V on 2026-12-18)
NEAR_TRIP_MARGIN_V = 5.0        # no step up while the latest reading is within this of TRIP_V (14:15 replay)
FALL_V = 3.0                    # no step up when the hold fell this much from its highest reading to its last
HIGH_STEP_MIN_V = 0.0           # the policy alone: off; the bot sets AUTO_STEP_HIGH_MIN_V (190). Owner card 2026-12-18 13:10: +15 A steps when every reading in the hold is >= 190 V
FM_RECOVER_CLIMB_S = 30 * 60          # a restart counts as "the grid stayed on" only if the bot was gone at most this long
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
        self.rules_on = True                    # CLIMB_RULES=on
        # fast mode (owner 2026-12-18 12:01 «Do all that»), each part its own switch (0 = off):
        self.fm_hold_s = FM_HOLD_S              # FAST_HOLD_LOCAL_S: hold when Wi-Fi readings are in it and all >= 175 V
        self.fm_rules_volts = FM_RULES_VOLTS    # FAST_RULES_MIN_V: the extra waits only when a reading is under this
        self.fm_recover_s = FM_RECOVER_S        # FAST_RECOVER_S: back from F56 / relay open this fast -> +15 A steps
        self.high_min_v = HIGH_STEP_MIN_V
        self.hard_max_a = HARD_MAX_A            # 0 = off
        self.trip_v = 0.0                       # the policy alone: off; the bot sets INVERTER_TRIP_V (TRIP_V, 185)
        self.near_trip_v = NEAR_TRIP_MARGIN_V       # AUTO_STEP_HIGH_MIN_V (0 = off): +15 A when the hold is all >= this
        self.drop_at: float | None = None       # when F56 / relay open began with the grid still there
        self.recover_until = 0.0                # +15 A steps back to the last good level until then
        # owner 2026-12-18 03:03 «charge now need to have not 5A jumps but quickly climb by 15A»: the ONE exception to
        # +5 A. The bot sets this to CHARGE_NOW_STEP_AMPS (15) only while a Charge-now request is active; else 5.
        self.step_a = STEP_A
        self.readings: list[tuple[float, float]] = []   # (reading time, volts) of stable readings, last 30 min
        self.last_stable: dict[str, dict] = {}  # key -> {"amps", "at"}: the last level that held >= 5 min
        # owner's picks 2026-12-18 (1-3, 5-8, 16-19): sag prediction, trend, ceiling, cool-down, relay floor, ...
        self.rules = climb_rules.ClimbRules(Path(path).with_name("charge_climb.json") if path else None)
        self._relay_prev: tuple[bool, float | None] | None = None
        # coordinator 2026-12-18 (the owner's "improve the charging bot"): a restart (release) starts at 5 A again and
        # cost ~15 min of climbing. held = the last level that passed its hold (a step up was approved from it);
        # conn_at = the last reading with the grid on and the relay closed. Both are saved; after a restart with the
        # grid on throughout, the fast return goes back up to `held` (still from 5 A, +5 A / +15 A per hold).
        self.held: dict[str, dict] = {}
        self.sources: dict[float, str] = {}     # reading time -> "cloud" / "local" (the hold's fresh readings)
        self.conn_at = 0.0
        self._restart: dict | None = None
        self._load()

    def now(self, at: float | None = None) -> float:
        return at or self.t or self.clock()

    # ---- state ------------------------------------------------------------------------------------------------
    def _load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            d = json.loads(self.path.read_text())
            if not isinstance(d, dict):
                return
            self.last = {k: int(v) for k, v in (d.get("last") or {}).items() if v is not None}
            self.up_at = {k: float(v) for k, v in (d.get("up_at") or {}).items()}
            self.last_stable = {k: {"amps": int(v["amps"]), "at": float(v["at"])}
                                for k, v in (d.get("last_stable") or {}).items() if isinstance(v, dict)}
            held = {k: {"amps": int(v["amps"]), "at": float(v["at"])}
                    for k, v in (d.get("held") or {}).items() if isinstance(v, dict)}
            self._restart = {"held": held, "conn_at": float(d.get("conn_at") or 0)}
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            self.last, self.up_at, self.last_stable, self._restart = {}, {}, {}, None   # corrupt: start clean

    def _save(self) -> None:
        if not self.path:
            return
        try:
            tmp = self.path.with_name("." + self.path.name + ".tmp")
            tmp.write_text(json.dumps({"last": self.last, "up_at": self.up_at, "last_stable": self.last_stable,
                                       "held": self.held, "conn_at": self.conn_at, "saved": self.clock()}))
            tmp.replace(self.path)
        except OSError:
            pass

    @staticmethod
    def norm(key: str) -> str:
        return "GRID_CHARGE_AMPS" if key in ("GRID_CHARGE_AMPS", "GRID_CHARGE_AMPERE") else key

    # ---- readings ---------------------------------------------------------------------------------------------
    def observe(self, *, grid_on: bool, relay_closed: bool, volts: float | None, hz: float | None,
                alarm: bool = False, bms_amps: float | None = None, at: float | None = None,
                battery_low: bool = False, source: str = "cloud") -> str | None:
        """Feed every reading. Returns why it is unstable, or None. source: "cloud" (Deye Cloud, ~1 a minute) or
        "local" (the home Wi-Fi logger every ~5 s, forwarded by the Mac, used only for holds)."""
        at = at or self.clock()
        late = at < self.t                          # older than a reading already seen (the cloud lags the Wi-Fi)
        if not self.seen and not self.unstable_at:
            self.unstable_at = at                   # stability is counted from the first reading, not from 1970
        self.t = max(self.t, at)
        self.seen = True
        self.connected = bool(grid_on and relay_closed)
        if grid_on and (not relay_closed or alarm):
            if self.drop_at is None:
                self.drop_at = at
        elif grid_on and relay_closed and self.drop_at is not None:
            if self.fm_recover_s and at - self.drop_at <= self.fm_recover_s:
                self.recover_until = at + FM_RECOVER_CLIMB_S
            self.drop_at = None
        elif not grid_on:
            self.drop_at, self.recover_until = None, 0.0          # a real outage: the normal 5 A climb
        if self._restart is not None:
            self._after_restart(at)
        if self.connected and at - self.conn_at >= 60:
            self.conn_at = at
            self._save()
        # 16: learn the volts where the inverter opens its relay with the grid still there (not in an inverter alarm)
        prev = self._relay_prev
        # (and not with the battery at its low level: on Dec 17-18 every relay opening was at SOC 13-18 %, the
        # battery's own protection, not the grid)
        if prev and prev[0] and grid_on and not relay_closed and not alarm and not battery_low and volts and volts > 100:
            self.rules.relay_open(at, prev[1])
        if grid_on:
            self._relay_prev = (bool(relay_closed), volts if relay_closed else (prev[1] if prev else None))
        if grid_on and relay_closed and volts:
            self.rules.reading(at, volts, True)      # 1: the first reading after a raise teaches the sag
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
            # late news of a problem (a cloud reading older than local ones already counted) still voids the hold
            # from now: the newer local readings may not have seen it (the relay, an alarm)
            self.unstable_at, self.unstable_why = (max(at, self.t) if late else at), why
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
            if not any(t == at for t, _ in self.readings[-6:]):      # a repeated (stale) reading is not fresh
                self.readings.append((at, float(volts)))
                self.readings.sort()
                self.sources[at] = source
            self.readings = [x for x in self.readings if x[0] > at - FAST_RETURN_WINDOW_S]
            self.sources = {t: s for t, s in self.sources.items() if t > at - FAST_RETURN_WINDOW_S}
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
            for k, cur in self.last.items():                       # 7: every level that held 5 min
                if cur and self.stable_for(k, at) >= STABLE_LEVEL_S:
                    self.rules.held(at, cur)
        return why

    def _after_restart(self, at: float) -> None:
        """The first reading after a start. If the grid stayed on (this reading connected, the last connected one at
        most RESTART_GAP_S before) the level that last held, if it held within FAST_RETURN_WINDOW_S, becomes the fast
        return's target. Otherwise (grid off, relay open, a long gap, stale): the normal climb, no fast return."""
        rs, self._restart = self._restart, None
        ok = self.connected and rs.get("conn_at") and 0 <= at - rs["conn_at"] <= RESTART_GAP_S
        if not ok:
            self.last_stable = {}
            return
        for k, h in (rs.get("held") or {}).items():
            if at - h["at"] > FAST_RETURN_WINDOW_S or h["amps"] <= START_A:
                continue
            ls = self.last_stable.get(k)
            if not ls or at - ls["at"] > FAST_RETURN_WINDOW_S or ls["amps"] < h["amps"]:
                self.last_stable[k] = {"amps": int(h["amps"]), "at": h["at"]}
        self.held = dict(rs.get("held") or {})

    def hold_needed(self, key: str, at: float | None = None) -> tuple[float, int, bool]:
        """(seconds of hold this step needs, fresh readings in the hold so far, fast). 40 s when every fresh reading
        in the hold is >= FAST_MIN_VOLTS, else hold_s (100 s)."""
        at = self.now(at)
        k = self.norm(key)
        up = self.up_at.get(k, 0.0)
        # readings after the last step (the one it was decided on doesn't count again); only stable ones are kept, so
        # the first reading after a problem, or the very first reading after a start, does count
        win = [v for _, v in self.window(k, at)]
        # below the remembered stable level (fast return) a 170 V grid is enough; above it the normal 175 V
        floor = self.fast_return_min_volts if self.fast_return_to(k, at) is not None else self.fast_min_volts
        fast = bool(win) and all(v >= floor for v in win)
        cur = self.last.get(k)
        strong = self.fm_rules_volts and bool(win) and all(v >= self.fm_rules_volts for v in win)
        if fast and cur is not None and not strong and self.rules.slow_near_ceiling(cur + STEP_A, at):
            fast = False                            # 3: within 10 A of this hour's ceiling: the slow hold
        need = min(self.fast_hold_s, self.hold_s) if fast else self.hold_s
        if fast and self.fm_hold_s and any(self.sources.get(t) == "local" for t, _ in self.window(k, at)):
            need = min(need, self.fm_hold_s)        # fast mode: Wi-Fi readings every few seconds, all >= 175 V
        if self.rules.last_down_at > up:            # 19: after a step down, 3 min steady first
            need = max(need, self.rules.post_down_s)
        return need, len(win), fast

    def ready(self, key: str, at: float | None = None) -> bool:
        """Read-only: would the hold allow a step up now (connected, long enough, enough fresh readings)? The rules'
        own checks still run in decide()."""
        at = self.now(at)
        k = self.norm(key)
        if not self.connected or self.last.get(k) is None:
            return False
        need, fresh, _ = self.hold_needed(k, at)
        return self.stable_for(k, at) >= need and fresh >= MIN_FRESH

    def window(self, key: str, at: float | None = None) -> list[tuple[float, float]]:
        """The hold's fresh stable readings: after the last step up (the reading it was decided on doesn't count
        again), after the last problem and the last step down."""
        at = self.now(at)
        k = self.norm(key)
        up = self.up_at.get(k, 0.0)
        # a home Wi-Fi reading in the first LOCAL_SETTLE_S after a step doesn't count: the order is still on its way
        return [(t, v) for t, v in self.readings
                if t > up and t >= self.unstable_at and t > self.rules.last_down_at and t <= at
                and not (self.sources.get(t) == "local" and t < up + LOCAL_SETTLE_S)]

    def big_step_ok(self, key: str, at: float | None = None) -> bool:
        """+15 A allowed: every fresh reading of the hold >= high_min_v (190 V) and steady (swing < max_swing).
        A hold that fell 214 -> 193 V (replay 2026-12-18 02:52) gets +5 A."""
        hw = self.window(self.norm(key), self.now(at))
        if not self.high_min_v or len(hw) < MIN_FRESH:
            return False
        steady = max(v for _, v in hw) - min(v for _, v in hw) < self.rules.max_swing
        return steady and all(v >= self.high_min_v for _, v in hw)

    def near_trip_block(self, key: str, at: float | None = None) -> str | None:
        """Why a step up must wait near the inverter's own trip voltage, or None. 2026-12-18 14:15: at 95 A the grid
        sagged 190.9 -> 185.8 V, the bot stepped to 100 A and the inverter left the grid within 3 s."""
        win = self.window(self.norm(key), self.now(at))
        if not win:
            return None
        last_v = win[-1][1]
        if self.trip_v and last_v < self.trip_v + self.near_trip_v:
            return f"чекаю: {last_v:.0f} В — близько до відключення інвертора ({self.trip_v:g} В)"
        k, at = self.norm(key), self.now(at)
        since = max(self.up_at.get(k, 0.0), self.unstable_at, self.rules.last_down_at)
        top = max([v for t, v in self.readings if since <= t <= at] or [last_v])   # settling readings count here
        if top - last_v >= FALL_V and last_v < self.trip_v + 3 * self.near_trip_v:
            return f"чекаю: напруга падає ({top:.0f} → {last_v:.0f} В)"
        return None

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
        since = max(self.up_at.get(self.norm(key), 0.0), self.unstable_at, self.rules.last_down_at)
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
        if self.hard_max_a and want > self.hard_max_a:
            want = self.hard_max_a                                     # 2026-12-18 14:15: the bot went 95 -> 100 A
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
        why = self.near_trip_block(k, at)           # always, fast mode or not (2026-12-18 14:15 replay)
        if why:
            return "hold", None, why
        step = self.step_a if self.step_a in (STEP_A, CHARGE_NOW_STEP_A) else STEP_A   # never anything else
        nxt = min(want, last + step)
        back = self.fast_return_to(k, at)
        if self.big_step_ok(k, at):
            step = max(step, CHARGE_NOW_STEP_A)     # owner 2026-12-18: a strong grid (all >= 190 V) climbs +15 A
            nxt = min(want, last + step)
        if back is not None and last < back and self.fm_recover_s and at <= self.recover_until:
            step = max(step, CHARGE_NOW_STEP_A)     # fast mode: back from a short F56 / relay drop in +15 A steps
            nxt = min(want, last + step)
        if back is not None and last < back:
            nxt = min(nxt, back)                    # a +15 A step never overshoots the level it is returning to
        win_all = self.window(k, at)
        strong = self.fm_rules_volts and bool(win_all) and all(v >= self.fm_rules_volts for _, v in win_all)
        if self.rules_on:
            win = self.window(k, at)
            recent = [x for x in win if x[0] >= at - need - 30] or win[-MIN_FRESH:]
            if len(recent) < MIN_FRESH:
                recent = win[-MIN_FRESH:]
            why = self.rules.block(last, nxt, recent, at, strong=bool(strong))   # the hold: its last `need` s
            if why:
                return "hold", None, why
        h = self.held.get(k)
        if last > START_A and (not h or last >= h["amps"] or at - h["at"] > FAST_RETURN_WINDOW_S):
            # it passed its hold: remembered for a restart. The highest such level of the last 30 min wins (a lower
            # level on the way back up after a restart never overwrites it)
            self.held[k] = {"amps": int(last), "at": at}
        if nxt != want:
            return "clamp", nxt, f"+{step} A per step ({last} -> {nxt} A, asked {want} A)"
        return "send", want, ""

    def sent(self, key: str, value, at: float | None = None) -> None:
        if key not in AMP_KEYS or value in (None, "off"):
            return
        at = self.now(at)
        k = self.norm(key)
        v = int(value)
        prev = self.last.get(k)
        if prev is not None and v > prev and k == "MAX_CHARGE_CURRENT":
            self.rules.sent_raise(at, prev, v, self.readings[-1][1] if self.readings else None)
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
        return {"step_a": self.step_a, "hold_s": int(self.hold_s), "min_volts": self.min_volts,
                "amps": self.last.get(k), "connected": self.connected,
                "stable_s": int(max(0, self.stable_for(k, at))) if self.seen else None,
                "next_step_in_s": (int(max(0, need - self.stable_for(k, at))) if self.seen else None),
                "hold_needed_s": int(need), "fast": fast, "fast_min_volts": self.fast_min_volts,
                "fast_hold_s": int(self.fast_hold_s), "fresh_readings": fresh,
                "fast_return_min_volts": self.fast_return_min_volts,
                "last_stable": (self.last_stable.get(k) or {}).get("amps"),
                "fast_return_to": self.fast_return_to(k, at),
                "fast_mode": {"hold_s": self.fm_hold_s, "rules_min_v": self.fm_rules_volts,
                              "recover_s": self.fm_recover_s, "high_step_min_v": self.high_min_v, "recovering": at <= self.recover_until},
                "fresh_sources": sorted({self.sources.get(t, "cloud") for t, _ in self.window(k, at)}),
                "rules": self.rules.live(at) if self.rules_on else None,
                "last_problem": self.unstable_why or None,
                "last_problem_at": self.unstable_at or None}
