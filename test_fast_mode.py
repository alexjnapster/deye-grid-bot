"""Fast mode (owner 2026-12-18 12:01 «Do all that»): each part has its own switch."""
from charge_safety import StepPolicy

K = "MAX_CHARGE_CURRENT"
T0 = 1_800_000_000.0


def _obs(p, at, v=190.0, relay=True, alarm=False, source="local", grid=True):
    p.observe(grid_on=grid, relay_closed=relay, volts=v, hz=50.0, alarm=alarm, at=T0 + at, source=source)


def _start(p, amps=20, at=0, v=190.0):
    _obs(p, at, v)
    p.sent(K, amps, T0 + at)


def _feed(p, a, b, every=5, v=190.0, source="local"):
    t = a
    while t <= b:
        _obs(p, t, v, source=source)
        t += every
    return t


def test_20_s_hold_on_wifi_readings_at_175_v_and_over():
    p = StepPolicy(None, hold_s=100)
    _start(p)
    _feed(p, 5, 25)
    assert p.decide(K, 25, T0 + 25)[0] != "hold"


def test_20_s_hold_switch_off_keeps_the_40_s_hold():
    p = StepPolicy(None, hold_s=100)
    p.fm_hold_s = 0
    _start(p)
    _feed(p, 5, 25)
    assert p.decide(K, 25, T0 + 25)[0] == "hold"


def test_cloud_readings_alone_keep_the_40_s_hold():
    p = StepPolicy(None, hold_s=100)
    _start(p)
    _feed(p, 5, 25, source="cloud")
    assert p.decide(K, 25, T0 + 25)[0] == "hold"


def test_under_175_v_the_100_s_hold_stays():
    p = StepPolicy(None, hold_s=100)
    _start(p, v=170)
    _feed(p, 5, 60, v=170)
    assert p.decide(K, 25, T0 + 60)[0] == "hold"


def test_still_only_5_a_per_step_normally():
    p = StepPolicy(None, hold_s=100)
    _start(p)
    _feed(p, 5, 25, v=185)   # under 190 V: +5 A
    assert p.decide(K, 60, T0 + 25)[1] == 25


def test_short_relay_drop_climbs_back_in_15_a_steps_to_the_last_good_level():
    p = StepPolicy(None, hold_s=100)
    _start(p, 40)
    _feed(p, 5, 400)                                  # 40 A held > 5 min: the last good level
    _obs(p, 401, v=165.0, relay=False)                         # relay opens, grid still there
    p.sent(K, 5, T0 + 402)
    _feed(p, 460, 480)                                # back within 10 min
    t = 480
    act, nxt, _ = p.decide(K, 60, T0 + t)
    assert (act, nxt) == ("clamp", 20)
    p.sent(K, 20, T0 + t)
    _feed(p, t + 5, t + 25)
    act, nxt, _ = p.decide(K, 60, T0 + t + 25)
    assert (act, nxt) == ("clamp", 35)
    p.sent(K, 35, T0 + t + 25)
    _feed(p, t + 30, t + 50)
    assert p.decide(K, 60, T0 + t + 50)[1] == 40      # never past the last good level


def test_recover_switch_off_climbs_in_5_a():
    p = StepPolicy(None, hold_s=100)
    p.fm_recover_s = 0
    _start(p, 40)
    _feed(p, 5, 400)
    _obs(p, 401, v=165.0, relay=False)
    p.sent(K, 5, T0 + 402)
    _feed(p, 460, 480, v=185)
    assert p.decide(K, 60, T0 + 480)[1] == 10


def test_a_real_outage_climbs_in_5_a():
    p = StepPolicy(None, hold_s=100)
    _start(p, 40)
    _feed(p, 5, 400)
    _obs(p, 401, v=0.0, relay=False, grid=False)
    p.sent(K, 5, T0 + 402)
    _feed(p, 460, 480, v=185)
    assert p.decide(K, 60, T0 + 480)[1] == 10


# part 4: F56 alone with the relay closed all along -> no repeat order at the hold's end
import asyncio  # noqa: E402
from test_bot import server  # noqa: E402,F401  (pytest fixture)
from test_charge_now import _live_bot  # noqa: E402


def test_f56_alone_keeps_the_applied_level_and_a_relay_drop_resends(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        b._grid_bad = None
        b._applied_amps = 20
        b._hold = {"reason": "alarm", "label": "F56", "since": 0, "held_orders": 0}
        b._end_hold(60, "alarm cleared")
        assert b._applied_amps == 20
        b._hold = {"reason": "alarm", "label": "F56", "since": 0, "held_orders": 0, "trip": True}
        b._end_hold(60, "alarm cleared")
        assert b._applied_amps is None
        b._applied_amps = 20
        b.cfg.fast_f56_keep = "off"
        b._hold = {"reason": "alarm", "label": "F56", "since": 0, "held_orders": 0}
        b._end_hold(60, "alarm cleared")
        assert b._applied_amps is None
    asyncio.run(go())


def test_under_180_v_the_extra_waits_still_apply():
    p = StepPolicy(None, hold_s=100)
    assert p.fm_rules_volts == 180
    _start(p, v=178)
    for t, v in ((20, 190), (40, 178), (60, 176), (80, 190), (100, 178), (120, 190)):
        _obs(p, t, v=v)                                  # a 14 V swing with readings under 180 V: steadiness wait
    assert p.decide(K, 25, T0 + 120)[0] == "hold"


def test_strong_grid_190_v_climbs_15_a_and_under_190_stays_5_a():
    p = StepPolicy(None, hold_s=100)
    p.high_min_v = 190
    _start(p, 20)
    _feed(p, 5, 25, v=195)
    assert p.decide(K, 95, T0 + 25)[1] == 35
    q = StepPolicy(None, hold_s=100)
    q.high_min_v = 190
    _start(q, 20, v=185)
    _feed(q, 5, 25, v=185)
    assert q.decide(K, 95, T0 + 25)[1] == 25
    r = StepPolicy(None, hold_s=100)
    r.high_min_v = 0
    _start(r, 20)
    _feed(r, 5, 25, v=195)
    assert r.decide(K, 95, T0 + 25)[1] == 25


def test_15_a_never_past_the_wanted_level():
    p = StepPolicy(None, hold_s=100)
    p.high_min_v = 190
    _start(p, 85)
    _feed(p, 5, 25, v=200)
    act, nxt, _ = p.decide(K, 95, T0 + 25)
    assert nxt == 95
