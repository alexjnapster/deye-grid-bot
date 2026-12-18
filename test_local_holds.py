"""Holds on home Wi-Fi readings (2026-12-18): Deye Cloud gives ~1 reading a minute, so "2 fresh readings" meant
~2 min per step. The Mac forwards the logger's readings every ~5 s; they count for holds only (read-only), when
younger than 20 s, not in the first 15 s after a step, with the relay/alarm view of the newest cloud reading."""
from __future__ import annotations

import asyncio
import json
import time

from charge_safety import StepPolicy
from test_bot import Ctx, server  # noqa: F401  (pytest fixture)
from test_charge_now import _live_bot
from test_features import _reading

K = "MAX_CHARGE_CURRENT"


def _p():
    p = StepPolicy(None, hold_s=100)
    p.rules_on = False
    return p


def _loc(p, at, v=190.0, relay=True):
    p.observe(grid_on=True, relay_closed=relay, volts=v, hz=50.0, at=at, source="local")


def test_a_real_40_s_hold_on_local_readings():
    p = _p()
    p.observe(grid_on=True, relay_closed=True, volts=190, hz=50, at=1000)
    p.sent(K, 20, 1000)
    for t in range(1005, 1041, 5):
        _loc(p, t)
    assert p.ready(K, 1040) and p.decide(K, 95, 1040) == ("clamp", 25, "+5 A per step (20 -> 25 A, asked 95 A)")
    assert p.live(1040)["fresh_sources"] == ["local"]


def test_local_readings_right_after_a_step_dont_count():
    p = _p()
    p.observe(grid_on=True, relay_closed=True, volts=190, hz=50, at=1000)
    p.sent(K, 20, 1000)
    _loc(p, 1005)
    _loc(p, 1012)
    assert p.hold_needed(K, 1012)[1] == 0                      # the order may not have reached the inverter yet
    _loc(p, 1020)
    _loc(p, 1030)
    assert p.hold_needed(K, 1030)[1] == 2


def test_late_cloud_news_of_an_open_relay_voids_the_local_hold():
    p = _p()
    p.observe(grid_on=True, relay_closed=True, volts=190, hz=50, at=1000)
    p.sent(K, 20, 1000)
    for t in range(1020, 1061, 5):
        _loc(p, t)
    assert p.ready(K, 1060)
    p.observe(grid_on=True, relay_closed=False, volts=190, hz=50, at=1030)   # the cloud, a minute late: relay open
    assert not p.ready(K, 1060) and p.decide(K, 95, 1060)[0] == "hold"


def test_the_highest_level_that_held_in_30_min_is_kept():
    p = _p()
    p.observe(grid_on=True, relay_closed=True, volts=200, hz=50, at=1000)
    p.sent(K, 55, 1000)
    for t in range(1020, 1061, 10):
        _loc(p, t, 200)
    assert p.decide(K, 95, 1060)[1] == 60 and p.held[K]["amps"] == 55
    p.sent(K, 20, 1070)                                         # dropped, climbing again
    for t in range(1090, 1131, 10):
        _loc(p, t, 200)
    p.decide(K, 95, 1130)
    assert p.held[K]["amps"] == 55                              # 20 A holding doesn't overwrite 55 A
    p.sent(K, 20, 1140)
    for t in range(1000 + 31 * 60, 1000 + 31 * 60 + 41, 10):
        _loc(p, t, 200)
    p.decide(K, 95, 1000 + 31 * 60 + 40)
    assert p.held[K]["amps"] == 20                              # 55 A is older than 30 min now


def _write_local(tmp_path, at, v=190.0, relay=1):
    (tmp_path / "local.json").write_text(json.dumps({
        "at": at, "ok": True, "verified": True, "by": "livelan",
        "values": {"GridVoltageL1L2": v, "GridFrequency": 50.0, "GridRelayLocal": relay, "BatteryPower": -1000}}))


def test_bot_relay_register_is_trusted_only_after_it_agrees(server, tmp_path):
    b = _live_bot(server, tmp_path)
    assert b.local_relay({"GridRelayLocal": 0}) is False         # "open" always counts
    assert b.local_relay({"GridRelayLocal": 1}) is None          # "closed" only once verified
    _write_local(tmp_path, time.time())
    r = _reading(190, relay="Pull-in")
    for _ in range(b.RELAY_VERIFY_NEED):
        b.verify_local_relay(r)
    assert b.local_relay({"GridRelayLocal": 1}) is True
    b.verify_local_relay(_reading(190, relay="Break"))           # one disagreement: not trusted again
    assert b.local_relay({"GridRelayLocal": 1}) is None
    asyncio.run(b.deye.close())


def test_bot_feeds_only_fresh_local_readings_while_the_grid_is_on(server, tmp_path):
    b = _live_bot(server, tmp_path)
    now = time.time()
    b.state.grid = "on"
    r = _reading(190, relay="Pull-in")
    r.collected_at = now - 30
    b._cache = (now, r)
    vals = {"GridVoltageL1L2": 191.0, "GridFrequency": 50.0, "GridRelayLocal": 1}
    assert not b.local_hold_reading(now - 25, vals, now)          # older than 20 s
    assert b.local_hold_reading(now - 3, vals, now)
    assert b.steps.sources.get(now - 3) == "local" and b.steps.connected
    assert b.local_hold_reading(now - 2, {**vals, "GridRelayLocal": 0}, now) and not b.steps.connected   # open
    b.state.grid = "off"
    assert not b.local_hold_reading(now - 1, vals, now)
    b.state.grid = "on"
    r.collected_at = now - 400                                    # no recent cloud view of relay/alarms
    assert not b.local_hold_reading(now - 1, vals, now)
    asyncio.run(b.deye.close())


def test_a_finished_hold_polls_at_once_but_not_more_than_every_30_s(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        b.cfg.charge_mode = "on"
        b.state.grid = "on"
        now = time.time()
        r = _reading(190, relay="Pull-in")
        r.collected_at = now - 20
        b._cache = (now, r)
        b._step_wait = {"want": 30, "have": 25}
        polls = []

        async def poll(ctx):
            polls.append(time.time())
            b._polled_at = time.time()
        b.poll = poll
        b.steps.ready = lambda k, at=None: True
        _write_local(tmp_path, time.time() - 1)
        await b.local_tick(Ctx())
        _write_local(tmp_path, time.time())
        await b.local_tick(Ctx())
        assert len(polls) == 1
        b.cfg.local_holds = "off"
        b._polled_at = 0
        _write_local(tmp_path, time.time() + 0.5)
        await b.local_tick(Ctx())
        assert len(polls) == 1                                    # LOCAL_HOLDS=off: cloud readings only
        await b.deye.close()
    asyncio.run(go())
