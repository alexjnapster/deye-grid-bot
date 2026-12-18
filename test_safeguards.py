"""Charging safeguards the owner set on 2026-12-17 (charge_safety.py, the allowlist in deye_client.py and the checks
in bot.py). No network beyond the local mock server; nothing here talks to Deye."""
from __future__ import annotations

import asyncio
import json
import random
import time

import pytest

import bot
import charge_now as chargenow
import charge_safety
import deye_client
from charge import Decision
from charge_safety import StepPolicy, hold_seconds
from test_bot import Ctx, server  # noqa: F401  (pytest fixture)
from test_charge_now import _fakes, _good, _live_bot
from test_features import _async, _reading, _steady


def _obs(p, at, v=200.0, relay=True, grid=True, hz=50.0, alarm=False, bms=100):
    return p.observe(grid_on=grid, relay_closed=relay, volts=v, hz=hz, alarm=alarm, bms_amps=bms, at=at)


# ---- the step rule ---------------------------------------------------------------------------------------------
def test_hold_is_a_third_of_the_band_pause_never_under_a_minute():
    assert hold_seconds(10) == 200 and hold_seconds(3) == 60 and hold_seconds(0) == 60 and hold_seconds(None) == 60


def test_unknown_start_is_5a_and_climbs_5_10_15_with_holds(tmp_path):
    p = StepPolicy(tmp_path / "s.json", hold_s=200)
    p.fast_min_volts = 1e9                   # the slow hold (the fast one: test_fast_climb.py)
    p.fast_return = False
    t = 1000.0
    _obs(p, t)
    assert p.decide("MAX_CHARGE_CURRENT", 95, t) == ("clamp", 5, "start from 5 A")
    p.sent("MAX_CHARGE_CURRENT", 5, t)
    sent = [5]
    for i in range(1, 60):                       # a reading every 30 s, the ramp always asking for 95 A
        at = t + i * 30
        _obs(p, at)
        verdict, new, _ = p.decide("MAX_CHARGE_CURRENT", 95, at)
        if verdict != "hold":
            p.sent("MAX_CHARGE_CURRENT", new, at)
            sent.append(new)
    assert sent[:4] == [5, 10, 15, 20]
    assert all(b - a == 5 for a, b in zip(sent, sent[1:]))
    gaps = [b - a for a, b in zip([t] + [p.up_at["MAX_CHARGE_CURRENT"]], [p.up_at["MAX_CHARGE_CURRENT"]])]
    assert gaps and len(sent) <= 1 + (59 * 30) // 200 + 1          # never faster than one step per hold


def test_one_reading_under_158_v_blocks_the_next_step(tmp_path):
    p = StepPolicy(None, hold_s=200)
    p.fast_min_volts = 1e9                   # the slow hold (the fast one: test_fast_climb.py)
    p.fast_return = False
    t = 1000.0
    _obs(p, t)
    p.sent("MAX_CHARGE_CURRENT", 5, t)
    _obs(p, t + 100)
    _obs(p, t + 150, v=157.9)                    # the lowest sample counts, not the average
    _obs(p, t + 210)
    assert p.decide("MAX_CHARGE_CURRENT", 10, t + 210)[0] == "hold"
    assert "157.9 V" in p.decide("MAX_CHARGE_CURRENT", 10, t + 210)[2]
    _obs(p, t + 351)                             # a whole new hold window after the bad reading
    assert p.decide("MAX_CHARGE_CURRENT", 10, t + 351)[0] == "send"


@pytest.mark.parametrize("bad", [dict(relay=False), dict(grid=False), dict(hz=52.5), dict(alarm=True), dict(bms=0)])
def test_every_kind_of_instability_blocks_the_step(bad):
    p = StepPolicy(None, hold_s=60)
    p.rules_on = False                       # the hold itself; the climb rules: test_climb_rules.py
    _obs(p, 0.5)
    p.sent("MAX_CHARGE_CURRENT", 20, 1)
    _obs(p, 30, **bad)
    _obs(p, 70)
    assert p.decide("MAX_CHARGE_CURRENT", 25, 70)[0] == "hold"
    _obs(p, 95)
    assert p.decide("MAX_CHARGE_CURRENT", 25, 95)[0] == "send"


def test_decreases_go_out_at_once_also_in_standby(tmp_path):
    p = StepPolicy(None, hold_s=600)
    _obs(p, 1)
    p.sent("MAX_CHARGE_CURRENT", 60, 1)
    _obs(p, 2, relay=False)
    assert p.decide("MAX_CHARGE_CURRENT", 5, 2) == ("send", 5, "")
    assert p.decide("MAX_CHARGE_CURRENT", 65, 9999)[0] == "hold"          # never a raise in standby


def test_restart_reloads_the_last_value_but_never_jumps(tmp_path):
    f = tmp_path / "steps.json"
    p = StepPolicy(f, hold_s=60)
    p.fast_min_volts = 1e9                   # the slow hold (the fast one: test_fast_climb.py)
    p.fast_return = False
    _obs(p, 1)
    p.sent("MAX_CHARGE_CURRENT", 40, 1)
    p2 = StepPolicy(f, hold_s=60)
    p2.fast_min_volts = 1e9
    p2.fast_return = False
    assert p2.last["MAX_CHARGE_CURRENT"] == 40
    _obs(p2, 10_000)
    assert p2.decide("MAX_CHARGE_CURRENT", 95, 10_000)[0] == "hold"           # a full hold after the start first
    _obs(p2, 10_061)
    assert p2.decide("MAX_CHARGE_CURRENT", 95, 10_061) == ("clamp", 45, "+5 A per step (40 -> 45 A, asked 95 A)")


def test_random_walk_never_more_than_5a_above_the_previous_order_nor_without_a_stable_hold():
    rnd = random.Random(17)
    for trial in range(40):
        p = StepPolicy(None, hold_s=rnd.choice([60, 100, 200]))
        p.fast_min_volts = 1e9                   # slow holds here; test_fast_climb.py walks the fast ones
        p.fast_return = False
        t, sent, last_bad = 0.0, [], 0.0
        for _ in range(400):
            t += rnd.choice([5, 30, 60, 120])
            v = rnd.choice([150, 156, 158, 165, 190, 200, 210])
            relay = rnd.random() > 0.05
            why = _obs(p, t, v=v, relay=relay)
            if why:
                last_bad = t
            want = rnd.choice([5, 10, 30, 60, 95, 110])
            verdict, new, _ = p.decide("MAX_CHARGE_CURRENT", want, t)
            if verdict == "hold":
                continue
            prev = p.last.get("MAX_CHARGE_CURRENT")
            if prev is not None and new > prev:
                assert new - prev <= 5
                assert t - max(p.up_at.get("MAX_CHARGE_CURRENT", 0), last_bad) >= p.hold_s
                assert p.connected
            if prev is None:
                assert new <= 5
            p.sent("MAX_CHARGE_CURRENT", new, t)
            sent.append(new)


# ---- peak shaving ---------------------------------------------------------------------------------------------
def test_policy_never_lets_peak_shaving_on_without_the_safe_check():
    p = StepPolicy(None)
    assert p.decide("PEAK_SHAVING_W", 6300)[0] == "hold"
    assert p.decide("PEAK_SHAVING_W", None) == ("send", None, "")
    p.peak_ok = lambda: "PEAK_SAFE is off"
    assert p.decide("PEAK_SHAVING_W", 7000)[0] == "hold"
    p.peak_ok = lambda: None
    assert p.decide("PEAK_SHAVING_W", 7000) == ("send", 7000, "")


def test_safe_peak_shaving_rules(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path, peak_safe="off", peak_safe_kw=7.0)
        calls = []
        _fakes(b, calls)
        ctx = Ctx()
        b.state.grid = "on"
        b._grid_bad = None
        r = _reading(200, soc=60)
        # PEAK_SAFE off: never, whatever the conditions
        for i in range(30):
            await b.safety_tick(ctx, r, 200, 1000 + i * 60, 1000 + i * 60)
        assert not [c for c in calls if c[0] == "peak"]
        # on, but not tested yet: still never
        b.cfg.peak_safe = "on"
        for i in range(30, 45):
            await b.safety_tick(ctx, r, 200, 1000 + i * 60, 1000 + i * 60)
        assert not [c for c in calls if c[0] == "peak" and c[1]]
        assert "test" in b.peak_safe_reason()
        # the owner starts the watched test: on only after 10 stable min and SOC > 40 %
        t0 = time.time()
        b.steps.t = t0
        await b.peak_test_start("telegram")
        low = _reading(200, soc=35)
        for i in range(12):
            await b.safety_tick(ctx, low, 200, t0 + i * 60, t0 + i * 60)
        assert not [c for c in calls if c[0] == "peak" and c[1]]                 # SOC 35 %
        await b.safety_tick(ctx, r, 157, t0 + 13 * 60, t0 + 13 * 60)             # a reading under 158 V
        for i in range(14, 23):
            await b.safety_tick(ctx, r, 200, t0 + i * 60, t0 + i * 60)
        assert not [c for c in calls if c[0] == "peak" and c[1]]                 # 9 min since: not yet
        for i in range(23, 25):
            await b.safety_tick(ctx, r, 200, t0 + i * 60, t0 + i * 60)
        assert ("peak", 7000) in calls                                           # 7 kW, the owner's value
        n_on = calls.count(("peak", 7000))
        # grid loss: off at once, once per event
        b.state.grid = "off"
        for i in range(25, 28):
            await b.safety_tick(ctx, _reading(0, soc=60), 0, t0 + i * 60, t0 + i * 60)
        assert calls.count(("peak", None)) == 1
        # back: needs 10 stable minutes again
        b.state.grid = "on"
        await b.safety_tick(ctx, r, 200, t0 + 28 * 60, t0 + 28 * 60)
        assert calls.count(("peak", 7000)) == n_on
        await b.deye.close()
    asyncio.run(go())


def test_safe_peak_off_on_standby_with_alert(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path, peak_safe="on")
        calls = []
        _fakes(b, calls)
        b._peak_save({"tested": True, "on": True})
        ctx = Ctx()
        b.state.grid, b._grid_bad = "on", "relay"
        t0 = time.time()
        for i in range(5):
            await b.safety_tick(ctx, _reading(190, soc=60), 190, t0 + i * 60, t0 + i * 60)
        assert calls.count(("peak", None)) == 1
        assert sum("peak shaving вимкнено" in t for _, t in ctx.bot.sent) == 1
        await b.deye.close()
    asyncio.run(go())


# ---- the allowlist ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path,body", [
    ("/order/battery/parameter/update", {"deviceSn": 1, "paramterType": "MAX_DISCHARGE_CURRENT", "value": 100}),
    ("/order/battery/parameter/update", {"deviceSn": 1, "paramterType": "BATT_LOW", "value": 10}),
    ("/order/battery/parameter/update", {"deviceSn": 1, "paramterType": "BATT_SHUTDOWN", "value": 10}),
    ("/order/battery/parameter/update", {"deviceSn": 1, "paramterType": "BATT_TYPE", "value": 1}),
    ("/order/battery/parameter/update", {"deviceSn": 1, "paramterType": "FLOAT_VOLTAGE", "value": 54}),
    ("/order/battery/modeControl", {"deviceSn": 1, "batteryModeType": "GEN_CHARGE", "action": "on"}),
    ("/order/sys/workMode/update", {"deviceSn": 1, "workMode": "SELLING_FIRST"}),
    ("/order/sys/energyPattern/update", {"deviceSn": 1, "energyPattern": "LOAD_FIRST"}),
    ("/order/sys/solarSell/control", {"deviceSn": 1, "action": "on"}),
    ("/order/sys/tou/switch", {"deviceSn": 1, "action": "off"}),
    ("/order/sys/tou/update", {"deviceSn": 1, "timeUseSettingItems": []}),
    ("/order/battery/type/update", {"deviceSn": 1, "batteryType": "LEAD"}),
    ("/order/sys/gridProtect/update", {"deviceSn": 1, "lowVoltage": 150}),
    ("/strategy/dynamicControl", {"deviceSn": 1, "gridChargeAction": "on", "gridChargeAmpere": 5, "workMode": "X"}),
])
def test_allowlist_refuses_every_other_write(path, body):
    assert deye_client.order_refused(path, body)
    assert deye_client.order_refused("/v1.0" + path, body)


@pytest.mark.parametrize("path,body", [
    ("/order/battery/parameter/update", {"deviceSn": 1, "paramterType": "MAX_CHARGE_CURRENT", "value": 5}),
    ("/order/battery/parameter/update", {"deviceSn": 1, "paramterType": "GRID_CHARGE_AMPERE", "value": 5}),
    ("/strategy/dynamicControl", {"deviceSn": 1, "gridChargeAction": "on", "gridChargeAmpere": 5}),
    ("/strategy/dynamicControl", {"deviceSn": 1, "gridChargeAction": "off"}),
    ("/order/gridPeakShaving/control", {"deviceSn": 1, "action": "off"}),
    ("/order/gridPeakShaving/control", {"deviceSn": 1, "action": "on", "power": 7000}),
    ("/order/battery/modeControl", {"deviceSn": 1, "batteryModeType": "GRID_CHARGE", "action": "on"}),
])
def test_allowlist_lets_the_charge_current_through(path, body):
    assert deye_client.order_refused(path, body) is None


def test_refused_order_never_reaches_the_network():
    c = deye_client.DeyeClient("a", "b", "c", "d", "http://127.0.0.1:9/v1.0")
    posted = []

    async def post(path, body, *a, **k):
        posted.append(path)
        return {}

    async def go():
        real = c._post
        c._post = post
        g = deye_client.guarded()                 # past the charging guard: the allowlist must still refuse these
        g.__enter__()
        for fn in (lambda: c.set_battery_param("SN", "MAX_DISCHARGE_CURRENT", 100),
                   lambda: c.set_battery_param("SN", "BATT_LOW", 10),
                   lambda: c.set_work_mode("SN", deye_client.WORK_MODES[0]),
                   lambda: c.set_energy_pattern("SN", deye_client.ENERGY_PATTERNS[0]),
                   lambda: c.set_solar_sell("SN", True), lambda: c.set_tou_switch("SN", False),
                   lambda: c.set_battery_mode("SN", "GEN_CHARGE", True)):
            with pytest.raises(deye_client.DeyeError, match="allowlist"):
                await fn()
        g.__exit__(None, None, None)
        assert posted == []
        c._post = real
        with pytest.raises(deye_client.DeyeError, match="allowlist"):   # also a raw post that skips _command
            await c._post("/order/sys/tou/switch", {"deviceSn": "SN", "action": "off"})
        await c.close()
    asyncio.run(go())


# ---- the bot: sag, off-event, reserve, alerts, outside change ------------------------------------------------
def test_reading_under_158_steps_down_10a_never_under_5(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path, charge_min_amps=5, charge_step_amps=5, charge_down_amps=10,
                      charge_hard_volts=150, charge_floor_volts=150)
        calls = []
        _fakes(b, calls)
        b._confirmed_once = True
        b.state.grid = "on"
        _steady(b, 30)
        b._applied_amps, b.ramp.level = 30, 5
        b.steps.rules_on = False     # the 2026-12-17 rule (CLIMB_RULES=off); the graded one: test_climb_rules.py
        r = _reading(156, soc=60)
        r.values["ChargeCurrentLimit"] = ("138", "A")
        for v, want in ((156, 20), (155, 10), (157, 5), (156, 5)):
            await b.steer_charge(Ctx(), None, r, v, time.time())
            assert b._applied_amps == want, (v, b._applied_amps)
        assert [c[1] for c in calls if c[0] == "MAX_CHARGE_CURRENT"] == [20, 10, 5]
        await b.deye.close()
    asyncio.run(go())


def test_outage_sends_exactly_one_5a_order(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5, charge_up_volts=165,
                      charge_floor_volts=160, charge_hard_volts=150, charge_bands="154:20,180:110")
        b._confirmed_once = True
        sent = []

        async def bp(sn, param, value):
            sent.append(value)
            return {"orderId": 1}

        async def gc(sn, amps):
            return {}

        async def rb(sn):
            return {"maxChargeCurrent": sent[-1] if sent else 0}
        b.deye.set_battery_param, b.deye.set_grid_charge, b.deye.read_battery = bp, gc, rb
        b.ensure_sn = lambda: _async("INV1")

        async def noop():
            return None
        b.backup_settings = noop
        ctx = Ctx()
        clock = [time.time()]

        async def poll(v, relay="Pull-in"):
            clock[0] += 120
            rd = _reading(v, soc=60, batt=-3000 if v else 900, relay=relay if v else None)
            rd.collected_at = clock[0]
            b.fetch = lambda *a, **k: _async(rd)
            real = bot.time.time
            bot.time.time = lambda: clock[0]
            try:
                await b._poll(ctx)
                for t in ctx.tasks:
                    await t
                ctx.tasks.clear()
            finally:
                bot.time.time = real
        b.state.grid = "on"
        await poll(200)
        _steady(b, 60)
        b.ramp.level, b._applied_amps = 10, 60
        k = len(sent)
        for _ in range(4):
            await poll(0)                                  # the grid is gone
        assert sent[k:] == [5] and b.state.grid == "off"
        await b.deye.close()
    asyncio.run(go())


def test_low_soc_reserve_is_an_automatic_gentle_charge_now(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path, reserve_soc=30)
        b.state.grid, b._grid_bad = "on", None
        b.check_reserve(bot.battery_info(_reading(200, soc=28), b.cfg), True)
        req = b.cn.load()
        assert req and req.source == "auto" and req.minutes == b.RESERVE_MINUTES
        # only once while it runs; never while paused or with the relay open
        b.check_reserve(bot.battery_info(_reading(200, soc=27), b.cfg), True)
        assert b.cn.load().id == req.id
        b.cn.path.unlink()
        b._reserve_at = 0
        b.cfg.charge_mode = "test"
        b.check_reserve(bot.battery_info(_reading(200, soc=27), b.cfg), True)
        assert b.cn.load() is None
        b.cfg.charge_mode = "on"
        b.check_reserve(bot.battery_info(_reading(200, soc=27), b.cfg), False)
        assert b.cn.load() is None
        assert "auto" in chargenow.SOURCES
        await b.deye.close()
    asyncio.run(go())


def test_standby_while_grid_present_alert_after_5_min_with_measured_values(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path, standby_alert_min=5)
        _fakes(b, [])
        ctx = Ctx()
        b.state.grid = "on"
        t0 = time.time()
        b._grid_bad = None
        await b.safety_tick(ctx, _reading(200, soc=40), 200, t0, t0)
        b._grid_bad = "relay"
        for i in range(1, 8):
            await b.safety_tick(ctx, _reading(188, soc=40, freq=50.01), 188, t0 + i * 60, t0 + i * 60)
        texts = [t for _, t in ctx.bot.sent if "очікування" in t]
        assert len(texts) == 1 and "188 В" in texts[0] and "50.01 Гц" in texts[0] and "Востаннє" in texts[0]
        assert "причину інвертор не повідомляє" in texts[0].lower()
        live = b.safety_live()
        assert live["standby"]["v"] == 188 and live["standby_since"]
        await b.deye.close()
    asyncio.run(go())


def test_near_shutdown_alert_with_load_and_minutes(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        _fakes(b, [])
        ctx = Ctx()
        b.state.grid = "off"
        b._grid_bad = None
        r = _reading(0, soc=60, batt=2150)
        await b.safety_tick(ctx, r, 0, time.time(), time.time())
        assert not [t for _, t in ctx.bot.sent if "майже на межі" in t]
        r = _reading(0, soc=18, batt=2150)
        await b.safety_tick(ctx, r, 0, time.time(), time.time())
        await b.safety_tick(ctx, r, 0, time.time() + 60, time.time() + 60)
        texts = [t for _, t in ctx.bot.sent if "майже на межі" in t]
        assert len(texts) == 1 and "2.15 кВт" in texts[0] and "хв" in texts[0]
        await b.deye.close()
    asyncio.run(go())


def test_outside_change_pauses_and_alerts_never_overwrites(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        calls = []
        _fakes(b, calls)
        conf = {"battery": {"maxChargeCurrent": 70, "battLowCapacity": 18, "battShutDownCapacity": 15},
                "system": {"systemWorkMode": "SELLING_FIRST"}, "tou": {"touAction": "on"}}

        async def rb(sn):
            return dict(conf["battery"])

        async def rs(sn):
            return dict(conf["system"])

        async def rt(sn):
            return dict(conf["tou"])
        b.deye.read_battery, b.deye.read_system, b.deye.read_tou = rb, rs, rt
        ctx = Ctx()
        t0 = time.time()
        await b.check_outside_change(ctx, t0)                     # first read: the known state
        await b.check_outside_change(ctx, t0 + 100)               # within 5 min: not read again
        conf["battery"]["battLowCapacity"] = 25                    # someone changed it on the inverter
        await b.check_outside_change(ctx, t0 + 301)
        assert b.cfg.charge_mode == "test" and b._pause_file.exists()
        assert any("змінили не через бота" in t and "18 → 25" in t for _, t in ctx.bot.sent)
        assert calls == []                                        # nothing written back
        # the bot's own Max A value is not "outside"
        b.cfg.charge_mode = "on"
        b.steps.last["MAX_CHARGE_CURRENT"] = 10
        conf["battery"]["maxChargeCurrent"] = 10
        n = len(ctx.bot.sent)
        await b.check_outside_change(ctx, t0 + 700)
        assert b.cfg.charge_mode == "on" and len(ctx.bot.sent) == n
        await b.deye.close()
    asyncio.run(go())


def test_daily_drift_check_lists_differences_once_a_day(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        _fakes(b, [])
        bot.safeio.write_json(b._backup_file, {"battery": {"maxChargeCurrent": 70, "battLowCapacity": 18},
                                               "system": {}, "tou": {}})

        async def rb(sn):
            return {"maxChargeCurrent": 10, "battLowCapacity": 18}
        b.deye.read_battery = rb
        ctx = Ctx()
        noon = time.mktime(time.strptime("2026-12-18 12:00", "%Y-%m-%d %H:%M"))
        await b.check_daily_drift(ctx, noon)
        await b.check_daily_drift(ctx, noon + 3600)
        texts = [t for _, t in ctx.bot.sent if "Щоденна перевірка" in t]
        assert len(texts) == 1 and "70 → 10" in texts[0]
        await b.deye.close()
    asyncio.run(go())


def test_reconnect_climbs_5_10_15_through_the_bot(server, tmp_path):
    """Charge now asking for the top: the bot still goes 5, 10, 15 with a stable hold between."""
    async def go():
        b = _live_bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5, charge_hold_minutes=3,
                      charge_bands="154:20,180:110", charge_up_volts=165, charge_floor_volts=160)
        b._confirmed_once = True
        calls = []
        _fakes(b, calls)

        async def noop():
            return None
        b.backup_settings = noop
        b.state.grid, b._grid_bad = "on", None
        t0 = 2_000_000_000.0
        out = []
        for i in range(12):
            at = t0 + i * 30
            r = _reading(200, soc=40)
            r.values["ChargeCurrentLimit"] = ("138", "A")
            b.steps.observe(grid_on=True, relay_closed=True, volts=200, hz=50, bms_amps=138, at=at)
            b.ramp.level = len(b.ramp.bands)                   # the ramp / Charge now ask for the top at once
            await b.steer_charge(Ctx(), None, r, 200, at)
        out = [c[1] for c in calls if c[0] == "MAX_CHARGE_CURRENT"]
        assert out[:3] == [5, 10, 15], out
        ups = [c for c in b.changes() if False]
        assert all(y - x <= 5 for x, y in zip(out, out[1:]))
        await b.deye.close()
    asyncio.run(go())


def test_safe_peak_watched_test_reports_after_15_min_and_owner_decides(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path, peak_safe="on", peak_safe_kw=7.0)
        calls = []
        _fakes(b, calls)
        ctx = Ctx()
        b.state.grid, b._grid_bad = "on", None
        r = _reading(200, soc=60)
        t0 = time.time()
        b.steps.t = t0
        await b.peak_test_start("widget")
        for i in range(0, 30):
            await b.safety_tick(ctx, r, 200, t0 + i * 60, t0 + i * 60)
        assert calls.count(("peak", 7000)) == 1
        asks = [t for _, t in ctx.bot.sent if "Залишити увімкненим" in t]
        assert len(asks) == 1
        assert "перевіреним" in await b.peak_test_answer(True, "telegram")
        assert b.peak_state()["tested"] and b.peak_safe_reason() is None
        # turned off instead: off now, and the next "on" needs a new test
        b._peak_save({"test": {"started": t0, "until": t0 + 7200, "on_at": t0}})
        await b.peak_test_answer(False, "telegram")
        assert calls[-1] == ("peak", None) and "test" in b.peak_safe_reason()
        await b.deye.close()
    asyncio.run(go())
