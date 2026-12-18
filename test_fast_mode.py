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


# the climb-to-N preset (charge_presets "climb")
import time as _time  # noqa: E402
import charge_presets  # noqa: E402


def test_climb_target_contract(tmp_path):
    now = [1000.0]
    p = charge_presets.Presets(tmp_path / "p.json", clock=lambda: now[0])
    c = p.set_climb(60, "manual")
    assert c["climb_target_a"] == 60 and c["climb_mode"] == "manual" and c["climb_expires"] == 1000 + 12 * 3600
    assert p.climb_target()["climb_target_a"] == 60
    now[0] += 12 * 3600
    assert p.climb_target() is None                       # expired
    for bad in (3, 61, 100):
        try:
            p.set_climb(bad)
            assert False, bad
        except ValueError:
            pass
    p.set_climb(40)
    p.clear("cap")                                        # cap_clear ends it too
    assert p.climb_target() is None


def test_climb_want_auto_clears_on_reaching_n_and_manual_holds(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        b.presets.set_climb(60, "auto")
        assert b.climb_want(20, None) == (60, "climb")
        assert b.climb_want(20, 45) == (45, "climb")      # the grid cap still wins
        assert b.climb_want(60, None) is None             # reached: cleared, normal auto
        assert b.presets.climb_target() is None
        b.presets.set_climb(60, "manual")
        assert b.climb_want(60, None) == (60, "climb") and b._climb_manual
        b.presets.set_climb(30, "manual")                 # lowering applies at once
        assert b.climb_want(60, None) == (30, "climb")
    asyncio.run(go())


def test_climb_steps_never_more_than_15_a_and_15_only_at_190_v():
    p = StepPolicy(None, hold_s=100)
    p.high_min_v = 190
    _start(p, 5)
    t, cur, seen = 0, 5, []
    for _ in range(10):
        _feed(p, t + 5, t + 25, v=195)
        t += 25
        act, nxt, _ = p.decide(K, 60, T0 + t)
        if act == "hold":
            continue
        assert nxt - cur <= 15
        p.sent(K, nxt, T0 + t)
        seen.append(nxt)
        cur = nxt
    assert seen[:4] == [20, 35, 50, 60]


def test_outside_max_a_above_the_bots_grid_charge_current_is_flagged(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        b.steps.last["GRID_CHARGE_AMPS"] = 5
        assert b.grid_charge_gap([{"key": "maxChargeCurrent", "old": 5, "new": 95}]) == (95, 5)
        assert b.grid_charge_gap([{"key": "maxChargeCurrent", "old": 50, "new": 5}]) is None
        assert b.grid_charge_gap([{"key": "battLowCapacity", "old": 18, "new": 20}]) is None
    asyncio.run(go())


def test_amps_requests_and_live_dict(tmp_path):
    now = [1000.0]
    p = charge_presets.Presets(tmp_path / "p.json", clock=lambda: now[0])
    assert p.amps_live() == {"mode": "auto", "target": None, "manual": None, "ends": None,
                             "choices": [5, 10, 15, 20, 30, 40, 60, 80], "max": 95}
    assert p.amps_request({"preset": "start_a", "amps": 60}, "widget") == ("applied", None)
    lv = p.amps_live()
    assert lv["mode"] == "auto" and lv["target"] == 60 and lv["manual"] is None and lv["ends"] == 1000 + 2 * 3600
    assert p.amps_request({"preset": "fixed_a", "amps": 40}, "telegram") == ("applied", None)
    lv = p.amps_live()
    assert lv["mode"] == "manual" and lv["manual"] == 40 and lv["target"] is None and lv["ends"] == 1000 + 12 * 3600
    assert p.amps_request({"preset": "cap_clear"}, "miniapp") == ("applied", None)
    assert p.amps_live()["mode"] == "auto" and p.climb_target() is None
    assert p.amps_request({"preset": "start_a", "amps": 62}, "widget")[0] == "failed"
    assert p.amps_request({"preset": "start_a", "amps": 100}, "widget")[0] == "failed"
    assert p.amps_request({"preset": "fixed_a", "amps": 40}, "stranger")[0] == "failed"
    assert p.live()["amps"]["mode"] == "auto"


def test_preset_request_file_sets_the_climb(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        st = await b._h_preset(None, '{"preset": "fixed_a", "amps": 30, "source": "miniapp"}')
        assert st == ("applied", None) and b.presets.climb_target()["climb_mode"] == "manual"
        st = await b._h_preset(None, '{"preset": "cap_clear", "source": "miniapp"}')
        assert st == ("applied", None) and b.presets.climb_target() is None
    asyncio.run(go())


def test_amp_key_api(tmp_path):
    assert charge_presets.is_amp_key("a40") and charge_presets.is_amp_key("u60") and charge_presets.is_amp_key("amax")
    assert not charge_presets.is_amp_key("a41") and not charge_presets.is_amp_key("s80")
    assert charge_presets.mode("a40") == "manual" and charge_presets.mode("u60") == "auto"
    assert charge_presets.amps("a40") == 40 and charge_presets.amps("u60") == 60 and charge_presets.amps("amax") == 95
    p = charge_presets.Presets(tmp_path / "p.json")
    assert p.toggle_state() == "auto"
    assert p.apply_request({"preset": "a40"}, "telegram") == ("applied", None)
    assert p.toggle_state() == "manual" and p.climb_target()["climb_target_a"] == 40 and p.active_cap()["value"] == 40
    assert p.apply_request({"preset": "u60"}, "telegram") == ("applied", None)
    assert p.toggle_state() == "auto" and p.active_cap() is None and p.climb_target()["climb_mode"] == "auto"
    assert p.apply_request({"preset": "amax"}, "miniapp") == ("applied", None)
    assert p.climb_target() is None and p.toggle_state() == "auto"
    assert p.apply_request({"preset": "cap_a", "amps": 30}, "widget") == ("applied", None)
    assert p.toggle_state() == "manual"
    assert p.apply_request({"preset": "a40"}, "stranger")[0] == "failed"


def test_start_n_from_telegram(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        msg = b.preset_apply("u60", "telegram")
        assert msg.startswith("✓") and b.presets.climb_target()["climb_target_a"] == 60
        assert b.preset_apply("amax", "telegram").startswith("✓") and b.presets.climb_target() is None
    asyncio.run(go())


def test_climb_target_survives_a_restart_and_sag_backs_off(tmp_path):
    p = charge_presets.Presets(tmp_path / "p.json")
    p.set_climb(60, "auto")
    assert charge_presets.Presets(tmp_path / "p.json").climb_target()["climb_target_a"] == 60   # in the file
    q = StepPolicy(None, hold_s=100)
    q.high_min_v = 190
    _start(q, 35)
    _feed(q, 5, 25, v=195)
    _obs(q, 26, v=150)                                     # a sag in the hold: no step up
    assert q.decide(K, 60, T0 + 27)[0] == "hold"


def test_restart_with_the_grid_on_keeps_the_level(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        b.ramp.level = 0
        b.steps.last = {"MAX_CHARGE_CURRENT": 60}
        b.steps.connected = True
        b.steps.fast_return_to = lambda key, at=None: 60
        b.restart_keep_level(1.0)
        assert b.ramp.amps_for(b.ramp.level) <= 60 and b.ramp.amps_for(b.ramp.level) >= 50
        b2 = _live_bot(server, tmp_path / "x") if False else None
    asyncio.run(go())


def test_restart_with_the_grid_off_or_switch_off_starts_at_5_a(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        b.ramp.level = 0
        b.steps.last = {"MAX_CHARGE_CURRENT": 60}
        b.steps.connected = False
        b.steps.fast_return_to = lambda key, at=None: None
        b.restart_keep_level(1.0)
        assert b.ramp.level == 0
        b._restart_checked = False
        b.steps.connected = True
        b.cfg.restart_keep = "off"
        b.restart_keep_level(1.0)
        assert b.ramp.level == 0
    asyncio.run(go())


def test_live_timing_5_to_95_a_in_about_2_to_3_min():
    """Wi-Fi readings every 5 s at a steady 195 V, an order confirmed 10 s after it is sent, a poll every 20 s once
    the hold is done (local_tick). The step policy alone paces it: +15 A per 20 s hold."""
    p = StepPolicy(None, hold_s=100)
    p.high_min_v, p.trip_v = 190, 185
    t, cur = 0.0, 5
    p.observe(grid_on=True, relay_closed=True, volts=195.0, hz=50.0, at=T0, source="local")
    p.sent(K, 5, T0)
    sent_at, steps = 0.0, []
    while cur < 95 and t < 600:
        t += 5
        p.observe(grid_on=True, relay_closed=True, volts=195.0, hz=50.0, at=T0 + t, source="local")
        if t - sent_at < 10:                       # the order is not confirmed yet
            continue
        act, nxt, _ = p.decide(K, 95, T0 + t)
        if act != "hold" and nxt and nxt > cur:
            assert nxt - cur <= 15
            cur, sent_at = nxt, t
            p.sent(K, cur, T0 + t)
            steps.append(t)
    assert cur == 95
    assert 60 <= t <= 180, t
    assert all(b - a >= 20 for a, b in zip(steps, steps[1:]))
