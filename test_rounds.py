"""Rounds 2026-12-18: stuck-climb watchdog and the self-check after a start."""
from __future__ import annotations

import asyncio
import logging
import time

from test_bot import Ctx, server  # noqa: F401  (pytest fixture)
from test_charge_now import _live_bot


def test_stuck_climb_is_logged_and_the_owner_told_only_when_data_stalled(server, tmp_path, caplog):
    async def go():
        b = _live_bot(server, tmp_path)
        b.state.grid = "on"
        b._grid_bad = None
        b.hold_reason = lambda: None
        ctx = Ctx()
        b.steps.live = lambda at=None: {"fresh_readings": 2, "stable_s": 30, "hold_needed_s": 100}
        await b.stuck_climb_check(ctx, 20, 95, "напруга гуляє 15 В")        # first sight: start the clock
        b._stuck["since"] -= 700
        with caplog.at_level(logging.WARNING, logger="deye-grid-bot"):
            await b.stuck_climb_check(ctx, 20, 95, "напруга гуляє 15 В")
            await b.stuck_climb_check(ctx, 20, 95, "напруга гуляє 15 В")
        assert sum("Climb stuck at 20 A" in r.getMessage() for r in caplog.records) == 1
        assert ctx.bot.sent == []                                            # a known voltage reason: log only
        b.steps.live = lambda at=None: {"fresh_readings": 0, "stable_s": 0, "hold_needed_s": 100}
        await b.stuck_climb_check(ctx, 25, 95, "holding: stable 0 of 100 s")
        b._stuck["since"] -= 700
        await b.stuck_climb_check(ctx, 25, 95, "holding: stable 0 of 100 s")
        await b.stuck_climb_check(ctx, 25, 95, "holding: stable 0 of 100 s")
        notes = [t for _, t in ctx.bot.sent if "Заряд стоїть на 25 А" in t]
        assert len(notes) == 1                                               # data stalled: told once
        b.state.grid = "off"
        b._stuck = {"have": 30, "since": time.time() - 900, "logged": False, "told": False}
        await b.stuck_climb_check(ctx, 30, 95, "holding")
        assert not b._stuck["logged"]                                        # grid off: not a stuck climb
        await b.deye.close()
    asyncio.run(go())


def test_self_check_reports_the_charging_state(server, tmp_path):
    b = _live_bot(server, tmp_path)
    d = b.self_check()
    assert d["mode"] == "on" and d["low_soc_hold"] is True and d["fast_min_v"] == 175
    assert {"step_a", "last_sent", "restart_return_to", "local_holds", "wifi_age_s"} <= set(d)
    asyncio.run(b.deye.close())
