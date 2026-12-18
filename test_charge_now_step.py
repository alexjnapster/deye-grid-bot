"""Owner 2026-12-18 03:03 «charge now need to have not 5A jumps but quickly climb by 15A»: while a Charge-now request is
active the step up is +15 A after the same stable hold; everything else stays +5 A, and every limit stays."""
from __future__ import annotations

import asyncio
import json
import time

from test_bot import Ctx, server  # noqa: F401  (pytest fixture)
from test_charge_now import _fakes, _good, _live_bot


def test_15_a_only_while_charge_now_is_active(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        _fakes(b, [])
        ctx = Ctx()
        b.state.grid = "on"
        b._cache = (time.time(), _good())
        assert b.charge_now_step() == 5
        (tmp_path / "charge_now.request").write_text(json.dumps({"id": "x", "minutes": 30, "source": "telegram"}))
        await b.run_inbox(ctx)
        b.charge_now_tick(_good())
        assert b.charge_now_live()["status"] in ("active", "confirmed") and b.charge_now_step() == 15
        await b.safety_tick(ctx, _good(), 200, time.time(), time.time())
        assert b.steps.step_a == 15 and b.steps.live()["step_a"] == 15
        b._cache = (time.time(), _good())
        assert "кроки +15 А" in b.preset_status_text()
        b.cfg.charge_now_step_amps = 5                                   # CHARGE_NOW_STEP_AMPS=5: off
        assert b.charge_now_step() == 5
        b.cfg.charge_now_step_amps = 15
        await b.pause_control(ctx, "owner")                              # paused -> blocked -> back to +5 A
        assert b.charge_now_step() == 5
        await b.deye.close()
    asyncio.run(go())


def test_cancel_goes_back_to_5_a(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        _fakes(b, [])
        ctx = Ctx()
        b.state.grid = "on"
        b._cache = (time.time(), _good())
        (tmp_path / "charge_now.request").write_text(json.dumps({"id": "y", "minutes": 30, "source": "telegram"}))
        await b.run_inbox(ctx)
        b.charge_now_tick(_good())
        assert b.charge_now_step() == 15
        b.cn.cancel("y", "telegram")
        b.charge_now_tick(_good())
        assert b.charge_now_step() == 5
        await b.safety_tick(ctx, _good(), 200, time.time(), time.time())
        assert b.steps.step_a == 5
        await b.deye.close()
    asyncio.run(go())



def test_the_automatic_low_soc_request_climbs_gently(server, tmp_path):
    """Server log 2026-12-18 10:53: the low-SOC reserve's own request (14%) went 5 -> 20 -> 30 A; it says "gentle"."""
    async def go():
        b = _live_bot(server, tmp_path)
        _fakes(b, [])
        b.state.grid = "on"
        b._cache = (time.time(), _good())
        b.charge_now_request(60, "auto")
        b.charge_now_tick(_good())
        assert b.charge_now_live()["status"] in ("active", "confirmed") and b.charge_now_step() == 5
        b.charge_now_cancel("telegram")
        b.charge_now_request(60, "telegram")
        b.charge_now_tick(_good())
        assert b.charge_now_step() == 15
        await b.deye.close()
    asyncio.run(go())
