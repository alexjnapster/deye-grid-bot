"""Tri-state grid from the home Wi-Fi (grid_sense.py, 2026-12-18)."""
from __future__ import annotations

import asyncio
import time

import grid_sense as gs
from charge import Decision
from test_bot import Ctx, server  # noqa: F401  (pytest fixture)
from test_charge_now import _live_bot


def test_classify_never_calls_a_dead_or_odd_reading_off():
    assert gs.classify(220, 500) == "on" and gs.classify(150, None) == "on"
    assert gs.classify(0, 0) == "off" and gs.classify(3.4, 12) == "off"
    assert gs.classify(0, None) == "unknown"            # volts without watts: not off
    assert gs.classify(60, 0) == "unknown"              # a floating line
    assert gs.classify(None, None) == "unknown" and gs.classify("x", 0) == "unknown"
    assert gs.classify(0, 400) == "unknown"             # 0 V but power flowing: not off


def test_a_change_needs_two_readings_2_s_apart_and_flapping_never_confirms():
    g = gs.GridSense()
    assert g.feed(100, 220, 300) is None and g.feed(101, 220, 300) is None    # 1 s apart: not yet
    assert g.feed(103, 220, 300) == "on"
    for i, (v, w) in enumerate([(0, 0), (220, 300), (0, 0), (220, 300), (0, 0), (220, 300)]):
        assert g.feed(110 + i * 5, v, w) is None                              # flapping: each one resets the count
    assert g.state == "on"
    assert g.feed(140, 0, 0) is None and g.feed(145, 0, 0) == "off"           # two in a row: confirmed


def test_a_gap_resets_the_baseline_and_a_lost_link_is_unknown_not_off():
    g = gs.GridSense()
    g.feed(0, 0, 0)
    assert g.feed(5, 0, 0) == "off"
    g.feed(10, 220, 300)
    assert g.feed(40, 220, 300) is None                   # 30 s gap: the 10 s reading doesn't count
    assert g.state == "unknown"
    assert g.feed(45, 220, 300) == "on"
    assert g.current(45 + 26) == "unknown" and g.current(45 + 26) != "off"


def test_disagreement_with_the_cloud_is_timed():
    g = gs.GridSense()
    g.feed(0, 220, 300)
    g.feed(5, 220, 300)
    assert g.disagreement("on", 5) == 0
    assert g.disagreement("off", 6) == 0 and g.disagreement("off", 10) == 4
    assert g.disagreement("on", 11) == 0                  # agree again: the clock resets


def test_bot_off_sends_the_5_a_outage_order_at_once_and_unknown_vetoes_steps(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        b.state.grid = "on"
        sent, polls = [], []

        async def apply(ctx, d):
            sent.append((d.amps, d.reason))
            b._applied_amps = d.amps

        async def poll(ctx):
            polls.append(1)
        b.apply_charge, b.poll = apply, poll
        b._applied_amps = 40
        now = time.time()
        assert not await b.local_grid_sense(Ctx(), now - 5, {"GridVoltageL1L2": 0.0, "TotalGridPower": 0})
        assert await b.local_grid_sense(Ctx(), now, {"GridVoltageL1L2": 0.0, "TotalGridPower": 0})
        assert sent == [(5, "outage")] and polls == [1]
        # a live feed saying "60 V": steps up wait; the cloud's own "on" is not overruled
        b._gsense = gs.GridSense()
        b._gsense.feed(now - 4, 220, 300)
        b._gsense.feed(now - 1, 220, 300)
        assert b.local_grid_veto() is None
        b._gsense.feed(now, 60, 0)
        assert b.local_grid_veto()
        # the Wi-Fi feed stopped (the Mac asleep): no veto, the cloud alone decides
        b._gsense = gs.GridSense()
        b._gsense.feed(now - 100, 60, 0)
        assert b.local_grid_veto() is None
        await b.deye.close()
    asyncio.run(go())
