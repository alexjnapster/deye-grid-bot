"""Round E (2026-12-18): idle pace, learned trip line, drop report, climb-curve ETA."""
from __future__ import annotations

import asyncio
import json
import time

import bot
import charge_forecast
import drop_report
import trip_line
from test_bot import Ctx, server  # noqa: F401  (pytest fixture)
from test_features import _bot, _reading

T0 = 1_800_000_000.0


# ---- #2 the learned trip line ---------------------------------------------------------------------------------
def _feed(t, start, seq, closed=True, dt=3.0):
    at = start
    out = []
    for v in seq:
        out.append(t.observe(at, v, closed))
        at += dt
    return at, out


def test_trip_line_starts_at_the_default_and_follows_a_ride_through():
    t = trip_line.TripLine(185.0)
    assert t.line == 185.0
    _feed(t, T0, [190, 186, 184])                         # one reading below: not yet
    assert t.line == 185.0
    _, out = _feed(t, T0 + 20, [179.0, 177.5, 176.0, 178.0])   # held closed below 185 for 9 s
    assert t.line == 176.0 and 176.0 in out


def test_trip_line_never_below_155():
    t = trip_line.TripLine(185.0)
    _feed(t, T0, [150.0, 149.0, 148.0, 151.0])
    assert t.line == trip_line.MIN_LINE_V


def test_an_open_near_the_line_raises_it_again_an_outage_or_high_open_does_not():
    t = trip_line.TripLine(185.0)
    _feed(t, T0, [176.0, 175.0, 175.0, 176.0])
    assert t.line == 175.0
    at, _ = _feed(t, T0 + 100, [200.0, 205.0], closed=True)
    t.observe(at, 210.0, False)                           # opened from 205 V: not the protection, ignored
    assert t.line == 175.0
    at, _ = _feed(t, at + 60, [190.0, 181.0])
    t.observe(at, 40.0, False)                            # outage: the grid is gone, not a trip
    assert t.line == 175.0
    at, _ = _feed(t, at + 60, [182.0, 180.0])
    assert t.observe(at, 195.0, False) == 180.0           # opened at 180 V with the grid still there
    assert t.line == 180.0


def test_trip_line_state_round_trips_and_forgets_old_evidence():
    t = trip_line.TripLine(185.0)
    _feed(t, time.time(), [176.0, 175.0, 175.0, 176.0])
    t2 = trip_line.TripLine(185.0, json.loads(json.dumps(t.state())))
    assert t2.line == 175.0
    old = {"floor": [time.time() - 8 * 86400, 170.0], "opens": []}
    assert trip_line.TripLine(185.0, old).line == 185.0


def test_the_bot_lowers_its_step_guard_and_saves_it(server, tmp_path):
    b = _bot(server, tmp_path, charge_mode="on")
    b.state.grid = "on"
    assert b.trip.line == 185.0 and b.steps.trip_v == 185.0
    b._relay_ver = {"ok": 99}
    b.local_relay = lambda vals: vals.get("GridRelayLocal") == 1
    for i, v in enumerate([180.0, 178.0, 177.0, 179.0]):
        b.learn_trip(T0 + 3 * i, {"GridVoltageL1L2": v, "GridRelayLocal": 1})
    assert b.steps.trip_v == 177.0
    saved = json.loads((tmp_path / "trip_line.json").read_text()) if (tmp_path / "trip_line.json").exists() else \
        json.loads(b.cfg.state_file.with_name("trip_line.json").read_text())
    assert saved["line"] == 177.0
    b2 = _bot(server, tmp_path, charge_mode="on")
    assert b2.trip.line == 177.0                          # survives a restart
    b3 = _bot(server, tmp_path, charge_mode="on", trip_learn="off")
    b3.learn_trip(T0, {"GridVoltageL1L2": 170.0, "GridRelayLocal": 1})
    assert b3.steps.trip_v in (0.0, 185.0)                 # off: learns nothing


# ---- #3 the drop report -----------------------------------------------------------------------------------------
def test_the_1415_drop_reads_as_a_bot_step():
    w = drop_report.DropWatch()
    step = T0
    p = w.start(at=T0 + 2, kind="relay", amps_before=95, v_before=185.8, v_after=202.1, step_at=step, day="2026-12-18")
    assert p["by_bot"] and p["step_s"] == 2
    assert w.check(T0 + 60, 5, True) is None
    assert w.check(T0 + 100, None, True) is None          # held / relay open: still recovering
    done = w.check(T0 + 2 + 150, 95, True)
    assert done and done["back_s"] == 150
    line = drop_report.DropWatch.text(done, True, lambda t: "14:15")
    assert "186 → 202 В" in line and "після кроку бота за 2 с" in line and "95 А за 2 хв 30 с" in line
    assert w.tally["2026-12-18"] == {"n": 1, "bot": 1}
    w.start(at=T0 + 9000, kind="F56", amps_before=40, v_before=190, v_after=190, step_at=step, day="2026-12-18")
    assert w.tally["2026-12-18"] == {"n": 2, "bot": 1}
    assert "2" in w.day_line("2026-12-18") and w.day_line("2026-12-17") is None
    assert w.check(T0 + 9000 + 3700, 10, True)["back_s"] is None    # gave up after an hour


def test_the_bot_sends_one_silent_line_when_back(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_mode="on")
        sent = []

        async def no(ctx, text, **kw):
            sent.append((text, kw.get("silent")))
        b.notify_owners = no
        b.state.grid = "on"
        b._applied_amps = 95
        b._relay_open = {"at": time.time() - 5, "v_before": 185.8, "v_after": 202.1}
        b.steps.up_at[b.steps.norm("MAX_CHARGE_CURRENT")] = time.time() - 7
        b.drop_start("relay", time.time(), 205.0)
        b._applied_amps = 5
        await b.drop_check(Ctx(), time.time())
        assert not sent
        b._applied_amps = 95
        await b.drop_check(Ctx(), time.time() + 90)
        assert len(sent) == 1 and sent[0][1] is True and "кроку бота" in sent[0][0]
        assert any("Вчора" in x or "Yesterday" in x for x in [b.drops.day_line(drop_report.day_key(time.time(), b.cfg.tz))])
    asyncio.run(go())


# ---- #4 the forecast from the real climb ---------------------------------------------------------------------
# server log 2026-12-18 14:19-14:28 Kyiv: the live climb after the 14:15 drop, +5 A per 1-2 min
LIVE_STEPS = [("14:19:10", 5), ("14:21:10", 5), ("14:22:10", 5), ("14:24:10", 5), ("14:25:10", 5), ("14:27:07", 5),
              ("14:28:10", 5)]


def _ts(hms):
    h, m, s = map(int, hms.split(":"))
    return T0 + h * 3600 + m * 60 + s


def test_climb_pace_from_todays_steps_predicts_the_real_climb():
    steps = [(_ts(t), a) for t, a in LIVE_STEPS]
    now = steps[-1][0]
    pace = charge_forecast.climb_pace(steps, now)
    assert pace and pace[0] == 5 and 55 <= pace[1] <= 125

    def amps_after(seconds, step_a, step_s):        # the forecast's climb model alone
        a, t, since = 10.0, 0.0, 0.0
        while t < seconds:
            if since >= step_s:
                a, since = a + step_a, 0.0
            t += charge_forecast.TICK_S
            since += charge_forecast.TICK_S
        return a
    real_s = _ts("14:28:10") - _ts("14:19:10")          # 10 -> 40 A took 9 min
    learned = amps_after(real_s, *pace)
    old = amps_after(real_s, charge_forecast.STEP_A, 20 + charge_forecast.TICK_S)   # 20 s holds, no pace
    assert abs(learned - 40) <= 10
    assert abs(old - 40) > abs(learned - 40)


def test_climb_pace_needs_three_steps_and_skips_long_gaps():
    assert charge_forecast.climb_pace([(T0, 5), (T0 + 60, 5)], T0 + 60) is None
    steps = [(T0, 15), (T0 + 30, 15), (T0 + 60, 15), (T0 + 3000, 15), (T0 + 3030, 15)]
    assert charge_forecast.climb_pace(steps, T0 + 3030) == (15.0, 30.0)


def test_estimate_with_a_15_a_pace_is_sooner():
    kw = dict(now=T0, soc=20, target=100, batt_w=-260, amps=5, kwh=15.0, top_amps=95, hold_s=20)
    slow = charge_forecast.estimate(**kw)
    fast = charge_forecast.estimate(**kw, step_a=15, step_s=30)
    assert fast["at"] < slow["at"]


def test_the_bot_records_its_climb(server, tmp_path):
    b = _bot(server, tmp_path)
    for i, a in enumerate([5, 20, 35, 50, 30, 45]):
        b.note_climb(a, T0 + 30 * i)
    assert [x[1] for x in b._climb_steps] == [15, 15, 15, 15]


# ---- #1 idle: the 60 s pace and no needless live.json writes ---------------------------------------------------
def test_climb_active_only_while_climbing(server, tmp_path):
    b = _bot(server, tmp_path, charge_mode="on", charge_max_amps=95)
    b.state.grid = "on"
    b._applied_amps = 40
    assert b.ramp is not None
    b.ramp.level = 2
    assert b.climb_active()
    b._applied_amps = 95
    assert not b.climb_active()                            # at the cap
    b._applied_amps = 40
    b.state.grid = "off"
    assert not b.climb_active()
    b.state.grid = "on"
    b.cfg.charge_mode = "test"
    assert not b.climb_active()


def test_live_json_only_when_a_shown_value_moves(server, tmp_path):
    b = _bot(server, tmp_path)
    vals = {"GridVoltageL1L2": 205.2, "BatteryPower": -4000, "SOC": 40}
    assert b.live_changed(vals, T0)
    assert not b.live_changed({**vals, "GridVoltageL1L2": 205.4}, T0 + 10)
    assert b.live_changed({**vals, "GridVoltageL1L2": 207.0}, T0 + 20)
    assert not b.live_changed({**vals, "GridVoltageL1L2": 207.0}, T0 + 30)
    assert b.live_changed({**vals, "GridVoltageL1L2": 207.0}, T0 + 61)   # every 30 s anyway


def test_idle_bot_keeps_the_60_s_pace(server, tmp_path):
    b = _bot(server, tmp_path, charge_mode="on", charge_max_amps=95, fast_hold_local_s=20, charge_step_amps=5,
             charge_min_amps=5)
    b.state.grid = "on"
    b.local_values = lambda: (time.time(), {"GridVoltageL1L2": 205.0})
    b.charge_plan = lambda r, now: None
    b._applied_amps = 95                                   # at the top: idle
    hold0 = b.ramp.hold_seconds
    b.apply_charge_plan(_reading(205), time.time())
    assert b.ramp.hold_seconds == hold0
    b._applied_amps = 40                                   # climbing: the 20 s Wi-Fi pace
    b.ramp.level = 3
    b.apply_charge_plan(_reading(205), time.time())
    assert b.ramp.hold_seconds == 20
    b._applied_amps = 95                                   # reached the top: back to the normal pace
    b.apply_charge_plan(_reading(205), time.time())
    assert b.ramp.hold_seconds == b._step_hold(b.cfg.charge_hold_minutes)


# ---- the Charge-now log line: a real before/after, not «None → confirmed» --------------------------------------
def test_charge_now_log_shows_before_and_after(server, tmp_path):
    b = _bot(server, tmp_path, charge_mode="on", charge_max_amps=110)
    b._applied_amps = 40
    got = []
    b.control_action = lambda what, src, changed, detail, request_id=None: got.append(changed[0])
    b.cn.events = [{"kind": "requested", "minutes": 60, "id": "x"},
                   {"kind": "status", "status": "confirmed", "id": "x"},
                   {"kind": "cancelled", "by": "owner", "id": "x"}]
    b._charge_now_events()
    assert got[0] == {"key": "CHARGE_NOW", "old": "авто 40 А", "new": "зарядити зараз до 95 А, 60 хв"}
    assert got[1]["old"] == "зарядити зараз до 95 А, 60 хв" and got[1]["new"] == "зарядити зараз до 95 А (підтверджено)"
    assert got[2]["new"].startswith("авто 40 А") and None not in (got[2]["old"], got[2]["new"])
