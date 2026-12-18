"""Owner's picks 2026-12-18: smarter climbing and stepping down (1-3, 5-8, 16-19) and the charge ETA (9).
Up stays +5 A after a stable hold; these rules only make a step wait, or a step down gentler / better aimed."""
from __future__ import annotations

import asyncio
import json
import random
import time

import charge_forecast as cf
from charge_safety import MIN_FRESH, StepPolicy
from climb_rules import ClimbRules
from test_bot import Ctx, server  # noqa: F401  (pytest fixture)
from test_charge_now import _fakes, _live_bot
from test_features import _reading, _steady

K = "MAX_CHARGE_CURRENT"
T0 = 1_797_500_000.0                    # Dec 2026 (the ceiling is per hour of day)


def _obs(p, at, v=200.0, relay=True, grid=True, alarm=False):
    return p.observe(grid_on=grid, relay_closed=relay, volts=v, hz=50.0, alarm=alarm, bms_amps=100, at=T0 + at)


def _policy(amps=20, at=0):
    p = StepPolicy(None, hold_s=100)
    p.fm_rules_volts = 0        # these tests check the rules themselves: fast mode's skip above 180 V is off here
    _obs(p, at)
    p.sent(K, amps, T0 + at)
    return p


def _hold(p, start, v=200.0, n=4, every=15):
    for i in range(1, n + 1):
        _obs(p, start + i * every, v)
    return start + n * every


# ---- 1 sag prediction ---------------------------------------------------------------------------------------------
def test_sag_prediction_waits_when_plus_5_a_would_land_under_158_plus_margin():
    p = _policy()
    p.rules.vpa_samples = [[T0, 2, 1.0]] * 10               # 1 V per A: +5 A = -5 V
    end = _hold(p, 0, 164, n=8)
    verdict, _, why = p.decide(K, 95, T0 + end)
    assert verdict == "hold" and "прогноз 159 В" in why       # 164 - 5 = 159 < 158 + 2 (owner's card 02:36: margin 2 V)
    p.rules.vpa_samples = [[T0, 2, 0.3]] * 10
    assert p.decide(K, 95, T0 + end)[0] == "clamp"            # 164 - 1.5 = 162.5: fine


def test_the_sag_is_learned_from_our_own_steps_and_from_history():
    p = _policy(20)
    end = _hold(p, 0, 200, n=8)
    assert p.decide(K, 95, T0 + end)[0] == "clamp"
    p.sent(K, 25, T0 + end)
    _obs(p, end + 30, 197)                                    # 3 V after +5 A
    assert p.rules.vpa_samples[-1][2] == 0.6
    r = ClimbRules()
    n = r.seed([(0, 200, 10, "on"), (60, 199, 15, "on"), (120, 197, 20, "on"), (5000, 180, 30, "on")])
    assert n == 2 and r.vpa()[2] == "default"                 # under 5 samples: the default 0.5 V/A


# ---- 2 trend -------------------------------------------------------------------------------------------------------
def test_a_falling_trend_blocks_the_step_even_above_158():
    p = _policy()
    for i, v in enumerate((199, 198, 197, 196, 195, 194)):    # 2 V/min down, swing 5 V
        _obs(p, 20 + i * 30, v)
    verdict, _, why = p.decide(K, 95, T0 + 170)
    assert verdict == "hold" and "падає" in why


# ---- 17 steadiness -------------------------------------------------------------------------------------------------
def test_a_hold_with_a_12_v_swing_fails():                  # owner's card 02:36: 12 V (was 6 V)
    p = _policy()
    for i, v in enumerate((200, 212, 200, 204)):
        _obs(p, 20 + i * 30, v)
    verdict, _, why = p.decide(K, 95, T0 + 120)
    assert verdict == "hold" and "гуляє 12 В" in why
    p2 = _policy()
    for i, v in enumerate((200, 205, 211, 204)):              # an 11 V swing, no falling trend
        _obs(p2, 20 + i * 30, v)
    assert p2.decide(K, 95, T0 + 120)[0] == "clamp"


# ---- 16 relay floor ------------------------------------------------------------------------------------------------
def test_the_relay_floor_is_learned_and_blocks_a_step_that_would_land_near_it():
    p = _policy()
    _obs(p, 10, 185)
    _obs(p, 20, 190, relay=False)                             # the inverter opened its relay, the grid is still there
    assert p.rules.relay_floor(T0 + 30) == 185
    _obs(p, 30, 199, relay=False, alarm=True)                 # during F56: not learned
    _obs(p, 40, 199)
    _obs(p, 50, 199, relay=False, alarm=True)
    assert len(p.rules.relay_opens) == 1
    _obs(p, 55, 199)
    p.observe(grid_on=True, relay_closed=False, volts=199, hz=50, at=T0 + 56, battery_low=True)
    assert len(p.rules.relay_opens) == 1                      # at the battery's low level: its protection, not the grid
    end = _hold(p, 60, 190, n=8)
    verdict, _, why = p.decide(K, 95, T0 + end)
    assert verdict == "hold" and "реле інвертора ~185 В" in why   # 190 - 2.5 < 185 + 5
    p2 = _policy()
    p2.rules.relay_opens = list(p.rules.relay_opens)
    end = _hold(p2, 0, 196, n=8)                              # 196 - 2.5 >= 185 + 5
    assert p2.decide(K, 95, T0 + end)[0] == "clamp"


def test_relay_floor_seed_from_input_samples():
    r = ClimbRules()
    rows = [(0, "Pull-in", 186, ""), (60, "Break", 190, ""), (120, "Pull-in", 200, ""), (180, "Break", 200, "F56"),
            (240, "Pull-in", 183, ""), (300, "Break", 0, "")]
    assert r.seed_relay(rows) == 1 and r.relay_floor(400) == 186
    low = [(0, "Pull-in", 186, "", 14), (60, "Break", 190, "", 14)]   # Dec 17-18: all at SOC 13-18 %
    assert ClimbRules().seed_relay(low) == 0


# ---- 5 / 6 / 7 the step down ---------------------------------------------------------------------------------------
def test_blip_filter_one_low_reading_is_no_step_down_two_are():
    r = ClimbRules()
    assert r.down(1, 200, 40)[0] is None
    new, why = r.down(2, 156, 40)
    assert new is None and "один замір" in why
    assert r.down(2, 156, 40)[0] is None                      # the same reading again: still one
    assert r.down(3, 200, 40)[0] is None                      # recovered
    assert r.down(4, 156, 40)[0] is None
    assert r.down(5, 157, 40) == (35, "157 В: −5 А")          # two in a row, 155-157 V: -5 A
    assert r.down(6, 152, 35)[0] == 25                        # < 155 V: -10 A


def test_under_150_goes_straight_to_5_a_without_the_filter():
    r = ClimbRules()
    r.down(1, 200, 60)
    assert r.down(2, 149, 60)[0] == 5


def test_a_step_down_goes_to_the_last_good_level_if_lower():
    r = ClimbRules()
    r.held(T0 - 600, 30)
    r.held(T0 - 300, 50)
    r.down(T0, 200, 55)
    r.down(T0 + 1, 156, 55)
    new, why = r.down(T0 + 2, 156, 55)
    assert new == 50                                          # -5 A = 50 = the last good level
    r.down(T0 + 3, 200, 50)
    r.down(T0 + 4, 152, 50)
    new, why = r.down(T0 + 5, 152, 50)
    assert new == 30 and "останнього стабільного 30" in why   # -10 A = 40, the last good below 50 is 30


def test_never_under_5_a():
    r = ClimbRules()
    r.down(1, 156, 10)
    assert r.down(2, 152, 10)[0] == 5


# ---- 18 early step-down --------------------------------------------------------------------------------------------
def test_a_fast_fall_near_the_limit_takes_5_a_at_once():
    r = ClimbRules()
    r.down(T0, 175, 40)
    new, why = r.down(T0 + 30, 166, 40)                       # -9 V, within 10 V of 158
    assert new == 35 and "швидке падіння" in why
    r2 = ClimbRules()
    r2.down(T0, 200, 40)
    assert r2.down(T0 + 30, 190, 40)[0] is None               # -10 V but far above the limit


# ---- 8 cool-down / 3 ceiling --------------------------------------------------------------------------------------
def test_a_failed_level_cools_down_5_min_and_two_failures_cap_it_30_min():
    p = _policy(40)
    p.rules.failed(T0, 45)
    end = _hold(p, 0, 200, n=8)
    verdict, _, why = p.decide(K, 95, T0 + end)
    assert verdict == "hold" and "охолодження" in why
    end = _hold(p, 300, 200, n=8)
    assert p.decide(K, 95, T0 + end)[0] == "clamp"
    p.rules.failed(T0 + 400, 45)                              # twice within 60 min
    assert p.rules.cap(T0 + 500)[0] == 40
    end = _hold(p, 800, 200, n=8)
    verdict, _, why = p.decide(K, 95, T0 + end)
    assert verdict == "hold" and "2 збої на 45 А" in why
    assert p.rules.cap(T0 + 400 + 1801) is None


def test_the_ceiling_needs_two_episodes_and_slows_the_hold_near_it():
    r = ClimbRules()
    r.failed(T0 - 86400, 50)                                  # yesterday, same hour
    assert r.ceiling(T0) is None
    r.failed(T0 - 600, 50)
    assert r.ceiling(T0) == 50
    assert r.slow_near_ceiling(40, T0) and not r.slow_near_ceiling(35, T0)
    p = _policy(35)
    p.rules = r
    end = _hold(p, 0, 200, n=4)
    need, _, fast = p.hold_needed(K, T0 + end)
    assert need == 100 and not fast                           # 40 A is within 10 A of 50 A: the slow hold
    r.failed(T0 + 60, 50)                                     # a new failure at the ceiling: 45 A for 30 min
    assert r.cap(T0 + 100)[0] == 45 and any("стеля ~50 А" in c[2] for c in r.caps)


# ---- 19 after a step down ------------------------------------------------------------------------------------------
def test_after_a_step_down_the_next_step_needs_3_min():
    p = _policy(40)
    p.rules.down(T0 + 5, 200, 40)
    p.rules.down(T0 + 10, 156, 40)
    p.rules.down(T0 + 20, 156, 40)
    p.sent(K, 35, T0 + 20)
    end = _hold(p, 30, 200, n=6, every=20)                    # 120 s of good readings
    verdict, _, why = p.decide(K, 95, T0 + end)
    assert verdict == "hold" and "of 180 s" in why
    assert p.hold_needed(K, T0 + end)[0] == 180
    end = _hold(p, end, 200, n=4, every=20)                   # 3 min held; 40 A failed 4 min ago: cooling
    assert "охолодження" in p.decide(K, 95, T0 + end)[2]
    end = _hold(p, end, 200, n=5, every=20)
    assert p.decide(K, 95, T0 + end)[0] == "clamp"


# ---- never more than +5 A -----------------------------------------------------------------------------------------
def test_random_walk_with_all_rules_never_more_than_5_a_up():
    rnd = random.Random(2412)
    for trial in range(30):
        p = StepPolicy(None, hold_s=100)
        t = 0.0
        for _ in range(300):
            t += rnd.choice([10, 20, 30, 60])
            v = rnd.choice([149, 155, 157, 160, 166, 175, 185, 195, 205])
            relay = rnd.random() > 0.05
            _obs(p, t, v, relay)
            have = p.last.get(K)
            new, _ = p.rules.down(T0 + t, v, have)
            if new is not None and have is not None and new < have:
                assert new >= 5 and (v < 150 and new == 5 or have - new <= 10 or new in [g[1] for g in p.rules.good])
                p.sent(K, new, T0 + t)
                continue
            verdict, amps, _ = p.decide(K, rnd.choice([10, 50, 95]), T0 + t)
            if verdict == "hold":
                continue
            if have is not None and amps > have:
                assert amps - have <= 5 and p.window(K, T0 + t) and len(p.window(K, T0 + t)) >= MIN_FRESH
                assert all(x >= 158 for _, x in p.window(K, T0 + t))
            p.sent(K, amps, T0 + t)


# ---- 9 the charge ETA ---------------------------------------------------------------------------------------------
def test_eta_unknown_when_not_charging_or_f56_and_zero_when_reached():
    base = dict(now=T0, soc=40, target=80, batt_w=-1000, amps=20, kwh=10, top_amps=20, hold_s=100)
    assert cf.estimate(**{**base, "f56": True})["basis"] == "f56"
    assert cf.estimate(**{**base, "batt_w": 0})["at"] is None
    assert cf.estimate(**{**base, "batt_w": 400})["basis"] == "not charging"
    assert cf.estimate(**{**base, "soc": 80})["basis"] == "reached"


def test_eta_taper_and_climb():
    base = dict(now=T0, soc=40, target=60, batt_w=-1040, amps=20, kwh=10, top_amps=20, hold_s=100)
    flat = cf.estimate(**base)
    assert 110 <= flat["minutes"] <= 120                      # 20 % of 10 kWh = 2 kWh at ~1 kW ≈ 115 min
    high = cf.estimate(**{**base, "soc": 75, "target": 95})
    assert high["minutes"] > flat["minutes"] * 1.2            # the BMS taper above 65 %
    mid = cf.estimate(**{**base, "soc": 50, "target": 60})
    tail = cf.estimate(**{**base, "soc": 90, "target": 100})
    assert tail["minutes"] > mid["minutes"] * 1.5              # steep from 95 % (same watts measured now)
    climb = cf.estimate(**{**base, "top_amps": 60})
    assert climb["minutes"] < flat["minutes"] and "climb" in climb["basis"]


def test_eta_smoothing_does_not_jump_around():
    s = cf.Smoother()
    a = s.feed({"target": 80, "at": T0 + 3600, "minutes": 60, "basis": "watts"}, T0)
    b = s.feed({"target": 80, "at": T0 + 3000, "minutes": 50, "basis": "watts"}, T0 + 60)
    assert a["at"] == T0 + 3600 and T0 + 3400 < b["at"] < T0 + 3600
    c = s.feed({"target": 80, "at": T0 + 9000, "minutes": 150, "basis": "watts"}, T0 + 120)
    assert c["at"] == T0 + 9000                               # a real change (> 30 min) shows at once


def test_bot_eta_in_live_and_status_and_rules_reasons(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        b.cfg.battery_kwh = 10
        r = _reading(200, soc=40, batt=-1040, relay="Pull-in")
        await b.safety_tick(Ctx(), r, 200, time.time(), time.time())
        _steady(b, 20)
        b._applied_amps = 20
        eta = b.charge_forecast(r)
        assert eta["target"] == 100 and eta["at"] and "оцінка" in eta["text"]
        b.presets.set_target(80, None)
        assert b.charge_forecast(r)["target"] == 80
        b._hold = {"label": "F56"}
        assert "невідомо" in b.charge_forecast(r)["text"]
        b._hold = None
        b.steps.rules.relay_opens = [[time.time() - 60, 183.0]]
        b._cache = (time.time(), r)
        txt = b.preset_status_text()
        # plain Ukrainian (design audit 2026-12-18 §3.4)
        assert "Інвертор відключається ≈ 183 В" in txt and "Просідання" in txt and "→ 80% ≈" in txt
        b.write_live()
        live = json.loads((tmp_path / "live.json").read_text()) if (tmp_path / "live.json").exists() else None
        if live is not None:
            assert "eta" in live["charge"]
        await b.deye.close()
    asyncio.run(go())


def test_ramp_bands_get_the_blip_filter_too(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path, charge_floor_volts=160, charge_hard_volts=150)
        b.ramp.level = 2
        t = time.time()
        assert b._ramp_volts(200, t) == 200
        assert b._ramp_volts(159, t + 30) == 200                 # one low reading: the bands see the previous one
        assert b._ramp_volts(159, t + 60) == 159                 # two in a row: passed on
        assert b._ramp_volts(200, t + 90) == 200
        assert b._ramp_volts(149, t + 120) == 149                # under 150 V: always at once
        await b.deye.close()
    asyncio.run(go())
