"""Owner's card 2026-12-18 "Shorter hold + fast return": still +5 A per step and never a jump; the hold is 40 s when
every fresh reading in it is >= 175 V (owner's card 2026-12-18 03:54; was 180) (100 s at 158-174 V), needs at least 2 fresh readings, and after a short drop
the climb goes back to the last level that held 5 min. Under 158 V still −10 A; grid-off still means 5 A."""
from __future__ import annotations

import asyncio
import random
import time

from charge_safety import MIN_FRESH, StepPolicy
from test_bot import Ctx, server  # noqa: F401  (pytest fixture)
from test_charge_now import _fakes, _live_bot
from test_features import _reading, _steady

K = "MAX_CHARGE_CURRENT"


T0 = 1000.0                                                  # observe(at=0) would mean "now": start later


def _obs(p, at, v=200.0, relay=True, grid=True):
    at = at + T0
    return p.observe(grid_on=grid, relay_closed=relay, volts=v, hz=50.0, alarm=False, bms_amps=100, at=at)


def _climb(p, t0, secs, every, v=200.0, want=95):
    sent, times = [], []
    for i in range(1, secs // every + 1):
        at = t0 + i * every
        _obs(p, at, v)
        verdict, new, _ = p.decide(K, want, at + T0)
        if verdict != "hold":
            p.sent(K, new, at + T0)
            sent.append(new)
            times.append(at)
    return sent, times


def test_strong_grid_climbs_with_40_s_holds_still_5_a_steps():
    p = StepPolicy(None, hold_s=100)
    _obs(p, 0)
    p.sent(K, 5, 0 + T0)
    sent, times = _climb(p, 0, 400, 20, v=200)
    assert sent[:3] == [10, 15, 20]
    assert all(b - a == 5 for a, b in zip([5] + sent, sent))
    assert all(b - a >= 40 for a, b in zip([0] + times, times))       # times are relative (T0 not added)
    assert len(sent) >= 8                                   # ~ every 40 s instead of every 100 s


def test_weak_grid_keeps_the_100_s_hold():
    p = StepPolicy(None, hold_s=100)
    _obs(p, 0, 170)
    p.sent(K, 5, 0 + T0)
    sent, times = _climb(p, 0, 400, 20, v=170)
    assert all(b - a >= 100 for a, b in zip([0] + times, times)) and len(sent) <= 4


def test_one_reading_under_175_in_the_hold_makes_it_slow():
    p = StepPolicy(None, hold_s=100)
    p.rules_on = False                       # a 25 V swing would also fail rule 17 (test_climb_rules.py)
    _obs(p, 0)
    p.sent(K, 5, 0 + T0)
    _obs(p, 20, 200)
    _obs(p, 30, 172)                                        # still >= 158: not unstable, but not a strong grid
    _obs(p, 45, 200)
    assert p.decide(K, 10, 45 + T0)[0] == "hold"
    need, fresh, fast = p.hold_needed(K, 45 + T0)
    assert need == 100 and not fast and fresh == 3
    _obs(p, 101, 200)
    assert p.decide(K, 10, 101 + T0)[0] == "send"


def test_never_steps_on_a_single_or_repeated_reading():
    p = StepPolicy(None, hold_s=100)
    p.sent(K, 5, 0 + T0)
    p.connected = p.seen = True
    _obs(p, 50)
    _obs(p, 50)                                             # the same Deye reading again (data lag): not fresh
    verdict, _, why = p.decide(K, 10, 90 + T0)
    assert verdict == "hold" and f"{MIN_FRESH} fresh" in why
    _obs(p, 95)
    assert p.decide(K, 10, 95 + T0)[0] == "send"


def test_under_158_still_blocks_and_restarts_the_hold():
    p = StepPolicy(None, hold_s=100)
    _obs(p, 0)
    p.sent(K, 20, 0 + T0)
    _obs(p, 20)
    _obs(p, 30, 157)
    _obs(p, 60)
    assert p.decide(K, 25, 60 + T0)[0] == "hold"
    _obs(p, 75)
    assert p.decide(K, 25, 75 + T0)[0] == "send"                 # 45 s of strong readings after the dip, 2+ fresh


def test_fast_return_to_the_last_stable_level_then_the_normal_rule():
    p = StepPolicy(None, hold_s=100)
    _obs(p, 0)
    p.sent(K, 5, 0 + T0)
    _climb(p, 0, 400, 20, want=40)                          # up to 40 A
    assert p.last[K] == 40
    for i in range(1, 17):                                  # 40 A holds for 5+ min
        _obs(p, 400 + i * 20)
    assert p.last_stable[K]["amps"] == 40
    _obs(p, 800, grid=False)                                # a short drop: the bot goes to 5 A
    assert p.decide(K, 5, 800 + T0) == ("send", 5, "")
    p.sent(K, 5, 800 + T0)
    assert p.last_stable[K]["amps"] == 40                   # a plain grid-off does not down-rate it
    assert p.fast_return_to(K, 801 + T0) == 40
    sent, _ = _climb(p, 800, 600, 20, want=95)
    assert all(b - a == 5 for a, b in zip([5] + sent, sent))
    assert p.fast_return_to(K) is None and max(sent) > 40   # back past it; above it the normal adaptive rule


def test_a_failed_hold_on_the_way_back_lowers_the_remembered_level():
    p = StepPolicy(None, hold_s=100)
    p.last, p.last_stable = {K: 20}, {K: {"amps": 40, "at": 1000.0 + T0}}
    _obs(p, 1001)
    _obs(p, 1010, v=150)                                    # a sag while fast-returning at 20 A
    assert p.last_stable[K]["amps"] == 15
    assert p.fast_return_to(K, 1020 + T0) is None                # 20 A is already above 15 A


def test_fast_return_expires_after_30_min():
    p = StepPolicy(None, hold_s=100)
    p.last, p.last_stable = {K: 5}, {K: {"amps": 40, "at": T0}}
    _obs(p, 31 * 60)
    assert p.fast_return_to(K) is None


def test_random_walk_fast_and_slow_never_more_than_5_a_nor_without_the_right_hold():
    rnd = random.Random(1218)
    for trial in range(40):
        p = StepPolicy(None, hold_s=rnd.choice([60, 100, 200]))
        t, wins = T0, []
        for _ in range(400):
            t += rnd.choice([5, 10, 20, 30, 60])
            v = rnd.choice([150, 158, 165, 179, 180, 190, 200, 210])
            relay = rnd.random() > 0.05
            if rnd.random() < 0.05:
                _obs(p, t - T0 - rnd.choice([5, 10]), v, relay)     # a late (stale) reading
            _obs(p, t - T0, v, relay)
            want = rnd.choice([5, 10, 30, 60, 95, 110])
            verdict, new, _ = p.decide(K, want, t)
            if verdict == "hold":
                continue
            prev = p.last.get(K)
            if prev is not None and new > prev:
                need, fresh, fast = p.hold_needed(K, t)
                assert new - prev <= 5 and fresh >= MIN_FRESH and p.connected
                assert p.stable_for(K, t) >= need >= min(p.fast_hold_s, p.hold_s)
                if not fast:
                    assert p.stable_for(K, t) >= p.hold_s
            p.sent(K, new, t)


def test_state_survives_a_restart(tmp_path):
    f = tmp_path / "steps.json"
    p = StepPolicy(f, hold_s=100)
    p.last_stable = {K: {"amps": 35, "at": 5.0}}
    p.sent(K, 35, 5 + T0)
    q = StepPolicy(f, hold_s=100)
    assert q.last_stable[K]["amps"] == 35


# ---- in the bot ---------------------------------------------------------------------------------------------------
def test_bot_knobs_status_and_the_158_v_rule(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        b.cfg.hold_fast_seconds, b.cfg.hold_fast_min_volts, b.cfg.fast_return = 30, 185, "off"
        r = _reading(200, soc=40, batt=-500, relay="Pull-in")
        await b.safety_tick(Ctx(), r, 200, time.time(), time.time())
        assert b.steps.fast_hold_s == 30 and b.steps.fast_min_volts == 185 and b.steps.fast_return is False
        b.cfg.hold_fast_seconds, b.cfg.hold_fast_min_volts = 5, 100        # never under 20 s nor under 158 V
        await b.safety_tick(Ctx(), r, 200, time.time() + 1, time.time() + 1)
        assert b.steps.fast_hold_s == 20 and b.steps.fast_min_volts >= 158
        b._cache = (time.time(), r)
        txt = b.preset_status_text()
        assert "20 с" in txt and "2 свіжі" in txt
        live = b.steps.live()
        assert {"hold_needed_s", "fast", "fresh_readings", "last_stable", "fast_return_to"} <= set(live)
        # under 158 V: a step down, never a raise
        calls = []
        _fakes(b, calls)
        _steady(b, 40)
        b._applied_amps, b._applied_at = 40, time.time() - 3600
        b.ramp.level = len(b.ramp.bands)
        # 2026-12-18 picks 5/6: one reading is a blip, the second in a row at 155 V steps −5 A (test_climb_rules.py)
        t = time.time()
        await b.steer_charge(Ctx(), None, _reading(155, soc=40, batt=-500, relay="Pull-in"), 155, t)
        assert b._applied_amps == 40
        await b.steer_charge(Ctx(), None, _reading(155, soc=40, batt=-500, relay="Pull-in"), 155, t + 60)
        assert b._applied_amps == 35 and not [c for c in calls if c[0] == "peak"]
        await b.deye.close()
    asyncio.run(go())


# ---- owner's card 2026-12-18 02:19: fast return from 170 V, only up to the remembered level ------------------------
def test_fast_return_at_172_v_uses_40_s_only_up_to_the_last_stable_level():
    p = StepPolicy(None, hold_s=100)
    p.last, p.last_stable = {K: 5}, {K: {"amps": 20, "at": T0}}
    p.up_at = {K: T0}
    _obs(p, 1, 172)
    sent, times = _climb(p, 1, 900, 10, v=172, want=95)
    gaps = [b - a for a, b in zip([1] + times, times)]
    below = [g for s_, g in zip(sent, gaps) if s_ <= 20]            # 10, 15, 20: the way back
    above = [g for s_, g in zip(sent, gaps) if s_ > 20]             # 25, 30, ...: the normal rule (172 V < 175 V)
    assert sent[:3] == [10, 15, 20] and all(40 <= g < 100 for g in below)
    assert above and all(g >= 100 for g in above)
    assert all(b - a == 5 for a, b in zip([5] + sent, sent))


def test_fast_return_floor_never_under_158_and_a_lower_level_never_overwrites_it():
    p = StepPolicy(None, hold_s=100)
    p.last, p.last_stable = {K: 10}, {K: {"amps": 40, "at": T0}}
    p.up_at = {K: T0}
    for i in range(1, 20):                                  # 10 A holds 6+ min at 172 V on the way back
        _obs(p, i * 20, 172)
    assert p.last_stable[K]["amps"] == 40                   # still the remembered level
    _obs(p, 400, 165)                                       # 165 V: not a fast-return reading
    assert p.hold_needed(K, 400 + T0)[2] is False


def test_bot_fast_return_knob(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        b.cfg.fast_return_min_volts = 150                    # never under the 158 V hold
        r = _reading(200, soc=40, batt=-500, relay="Pull-in")
        await b.safety_tick(Ctx(), r, 200, time.time(), time.time())
        assert b.steps.fast_return_min_volts == 158
        b.cfg.fast_return_min_volts = 170
        await b.safety_tick(Ctx(), r, 200, time.time() + 1, time.time() + 1)
        assert b.steps.fast_return_min_volts == 170
        await b.deye.close()
    asyncio.run(go())
