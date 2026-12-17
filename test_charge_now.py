"""Bot faults of Dec 16 (B1-B4) and ⚡ Charge now / grid-cap presets / measured history (2026-12-17).
No network beyond the local mock server; nothing here talks to Deye."""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sqlite3
import time
from pathlib import Path

import pytest

import bot
import charge_now as chargenow
import control_log
import settings
from history import History, input_source
from test_bot import Ctx, server  # noqa: F401  (pytest fixture)
from test_features import _async, _bot, _reading


def _fakes(b, calls, cur=None, order_id="777"):
    """Fake order methods (they go through control_log.OrderLog like the real ones)."""
    cur = cur if cur is not None else {"max": None}

    async def ps(sn, w):
        calls.append(("peak", w))
        return {"success": True, "orderId": order_id}

    async def bp(sn, param, value):
        calls.append((param, value))
        cur["max"] = value
        return {"success": True, "orderId": order_id}

    async def gc(sn, amps, allow_off=False):
        calls.append(("gc", amps))
        return {"success": True, "orderId": order_id}

    async def rb(sn):
        return {"maxChargeCurrent": cur["max"]}

    async def rd_cfg(sn):
        return {"ok": 1}
    b.deye.set_peak_shaving, b.deye.set_battery_param, b.deye.set_grid_charge = ps, bp, gc
    b.deye.read_battery = rb
    b.deye.read_system = b.deye.read_tou = rd_cfg
    b.ensure_sn = lambda: _async("INV1")
    return cur


def _live_bot(server, tmp_path, **kw):
    kw.setdefault("charge_setting", "max")
    b = _bot(server, tmp_path, **kw)
    b.cfg.charge_mode, b._live_mode = "on", True
    b.quiet_now = lambda: False
    b._verify_scale = 0.0001
    bot.safeio.write_json(b._backup_file, {"battery": {"maxChargeCurrent": 70}})
    return b


# ---- B1: the read-back never resends after a pause or a restore ---------------------------------------------
def test_b1_read_back_dropped_after_restore_and_pause(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        calls = []
        cur = _fakes(b, calls)
        ctx = Ctx()
        cur["max"] = 40                                  # the inverter does not show our 5 A yet
        b._read_back(ctx, 5)
        await b.restore_settings("widget")               # the owner restores before the read-back fires
        await asyncio.gather(*ctx.tasks)
        assert calls.count(("MAX_CHARGE_CURRENT", 5)) == 0          # never resent over the restore
        assert ("MAX_CHARGE_CURRENT", 70) in calls and b.cfg.charge_mode == "test"
        # pause: the same
        b.cfg.charge_mode = "on"
        calls.clear()
        cur["max"] = 40
        b._read_back(ctx, 95)
        await b.pause_control(ctx, "owner")
        await asyncio.gather(*ctx.tasks)
        assert ("MAX_CHARGE_CURRENT", 95) not in calls
        # a read-back already sleeping notices the pause by itself (charge_mode check)
        b.cfg.charge_mode = "on"
        calls.clear()
        seq = b._verify_seq = 41
        task = asyncio.ensure_future(b.verify_max(ctx, 95, seq))
        b.cfg.charge_mode = "test"
        await task
        assert not calls
        await b.deye.close()
    asyncio.run(go())


# ---- B2: every control action and order is logged with its source ------------------------------------------
def test_b2_orders_and_actions_logged_with_source(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path, grid_limit_kw=6.0)
        calls = []
        _fakes(b, calls, order_id="9001")
        ctx = Ctx()
        await b.restore_settings("miniapp")
        ch = b.changes()
        ctl = [e for e in ch if e.get("kind") == "control"]
        orders = [e for e in ch if e.get("kind") == "order"]
        assert ctl[-1]["what"] == "restore" and ctl[-1]["source"] == "miniapp"
        assert {o["changed"][0]["key"] for o in orders} >= {"MAX_CHARGE_CURRENT", "PEAK_SHAVING_W"}
        assert all(o["source"] == "miniapp" and o["order_id"] == "9001" for o in orders)
        # ramp reset from the widget (request file with a source field) and from the Hub
        b.cfg.charge_mode = "on"
        b.state.grid = "on"
        (tmp_path / "charge_ramp_reset.request").write_text(json.dumps({"id": "r1", "source": "hub"}))
        await b.check_ramp_reset_request(ctx)
        last_ctl = [e for e in b.changes() if e.get("kind") == "control"][-1]
        assert last_ctl["what"] == "ramp_reset" and last_ctl["source"] == "hub"
        assert [e for e in b.changes() if e.get("kind") == "order"][-1]["source"] == "hub"
        # timed pause end is a control entry too
        bot.safeio.write_json(b._pause_file, {"paused_at": time.time() - 4000, "resume_at": time.time() - 1})
        b.cfg.charge_mode = "test"
        await b.check_pause_end(ctx)
        assert [e for e in b.changes() if e.get("kind") == "control"][-1]["what"] == "resume"
        # the read-back's resend is marked "readback"
        b.cfg.charge_mode = "on"
        cur = {"max": 0}
        async def rb(sn):
            return {"maxChargeCurrent": cur["max"]}
        b.deye.read_battery = rb
        await b.verify_max(ctx, 25, b._verify_seq)
        assert any(e.get("kind") == "order" and e["source"] == "readback" for e in b.changes())
        # widget history keeps settings/control apart from orders; the DB has them all
        assert all(c["what"] != "order" for c in b.changes_summary(50))
        assert b.orders_summary(5)[0]["order_id"] == "9001"
        kinds = {e["actor"] for e in b.history.control_events(0, 500)}
        assert {"miniapp", "hub", "readback"} <= kinds
        await b.deye.close()
    asyncio.run(go())


def test_b2_order_log_proxy_keeps_test_swaps_and_failures():
    seen = []

    class Inner:
        async def set_peak_shaving(self, sn, w):
            raise RuntimeError("boom")
    p = control_log.OrderLog(Inner(), lambda *a: seen.append(a))

    async def go():
        with control_log.order_source("widget"):
            with pytest.raises(RuntimeError):
                await p.set_peak_shaving("SN", 3000)
    asyncio.run(go())
    assert seen[0][1:6] == ("PEAK_SHAVING_W", 3000, "widget", None, "failed")
    assert control_log.order_id({"data": {"orderId": 5}}) == ("5", None)


# ---- B3: grid-limit mode keeps "start from 5 A"; its own unconfirmed value is not a manual change -------------
def test_b3_grid_limit_holds_reset_and_no_false_manual(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path, charge_strategy="grid_limit", charge_max_amps=95, charge_min_amps=5,
                      charge_step_amps=5, grid_limit_kw=6.3)
        calls = []
        cur = _fakes(b, calls)
        ctx = Ctx()
        b.state.grid, b.state.since = "on", time.time() - 3600
        b._cache = (time.time(), _reading(200))
        await b.grid_limit_step(ctx, 200, time.time())
        assert ("MAX_CHARGE_CURRENT", 95) in calls
        calls.clear()
        msg = await b.reset_ramp(ctx, "widget")
        assert ("MAX_CHARGE_CURRENT", 5) in calls and "хв" in msg
        calls.clear()
        await b.grid_limit_step(ctx, 200, time.time() + 60)          # next tick: the hold keeps 5 A
        assert ("MAX_CHARGE_CURRENT", 95) not in calls and b._applied_amps == 5
        # five taps in a row: one order, not five
        calls.clear()
        await b.reset_ramp(ctx, "widget")
        assert not [c for c in calls if c[0] == "MAX_CHARGE_CURRENT"]
        # the hold ends: back to the fixed value
        await b.grid_limit_step(ctx, 200, time.time() + 3600)
        assert ("MAX_CHARGE_CURRENT", 95) in calls
        # inverter still shows the bot's own earlier 5 A, the 95 A is not confirmed: no pause
        cur["max"] = 5
        b._applied_at = time.time() - 400
        b._max_verified = {"amps": 5, "at": time.time() - 500, "ok": True}
        b._verify_pending = None
        b._manual_checked = 0
        await b.check_manual_override(ctx, time.time())
        assert b.cfg.charge_mode == "on"
        # a value the bot never wrote, after its own value was confirmed: that is manual
        b._max_verified = {"amps": 95, "at": time.time(), "ok": True}
        cur["max"] = 40
        b._manual_checked = 0
        await b.check_manual_override(ctx, time.time())
        assert b.cfg.charge_mode == "test"
        await b.deye.close()
    asyncio.run(go())


# ---- B4: grid-limit mode with a soft-start preset keeps Max A through an outage ------------------------------
def test_b4_outage_keeps_max_with_soft_preset(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path, charge_strategy="grid_limit", charge_max_amps=95, charge_min_amps=5,
                      charge_step_amps=5, grid_limit_kw=6.3, grid_soft_kw=1.0)
        calls = []
        _fakes(b, calls)
        assert b.outage_keeps_max() and not b.outage_keeps_max(need_preset=True)
        b._applied_amps = 95
        await b.grid_soft_prepare(Ctx())
        assert ("peak", 1000) in calls and b.outage_keeps_max(need_preset=True)
        # without the soft preset the old 5 A rule stays
        b.cfg.grid_soft_kw = 0
        assert not b.outage_keeps_max()
        b.cfg.grid_soft_kw, b.cfg.charge_strategy = 1.0, "voltage"
        assert not b.outage_keeps_max()
        await b.deye.close()
    asyncio.run(go())


# ---- ⚡ Charge now in the bot -------------------------------------------------------------------------------
def _good(**kw):
    r = _reading(200, soc=40, batt=kw.pop("batt", -2400))
    r.values["GridRelayStatus"] = ("Pull-in", "")
    r.values["ChargeCurrentLimit"] = ("138", "A")
    r.values["Temperature- Battery"] = ("20", "C")
    for k, v in kw.items():
        r.values[k] = (str(v), "")
    return r


def test_charge_now_request_status_and_cancel(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path, charge_strategy="grid_limit", grid_limit_kw=6.3)
        calls = []
        _fakes(b, calls)
        ctx = Ctx()
        b.state.grid = "on"
        r = _good()
        b._cache = (time.time(), r)
        (tmp_path / "charge_now.request").write_text(json.dumps({"id": "abc", "minutes": 30, "source": "hub"}))
        await b.run_inbox(ctx)
        d = b.charge_now_live()
        assert d["id"] == "abc" and d["source"] == "hub" and d["minutes"] == 30 and d["status"] == "confirmed"
        assert b.charge_now_priority() and b.gl_boost(time.time())          # the controller's fast pace, nothing more
        assert not calls                                                      # the request itself wrote nothing
        live = json.loads((tmp_path / "live.json").read_text())
        assert live["charge_now"]["status"] == "confirmed" and "Заряджається" in live["charge_now"]["text"]
        # not charging yet -> active
        b.charge_now_tick(_good(batt=10))
        assert b.charge_now_live()["status"] == "active"
        # paused bot -> blocked: bot paused
        await b.pause_control(ctx, "owner")
        d = b.charge_now_live()
        assert d["status"] == "blocked" and d["reason"] == "bot_paused" and "пауз" in d["text"]
        assert not b.charge_now_priority()
        b.cfg.charge_mode = "on"
        # F56 / alarm, relay, frequency, voltage, BMS, temperature, full
        for kw, why in ((dict(), "inverter_alarm"), ({"GridRelayStatus": "Break"}, "relay_open"),
                        ({"GridFrequency": 27.7}, "frequency"), ({"GridVoltageL1L2": 140}, "voltage_low"),
                        ({"ChargeCurrentLimit": 0}, "bms_limit"), ({"Temperature- Battery": 1}, "battery_temperature"),
                        ({"SOC": 100}, "battery_full")):
            rr = _good(**kw)
            if why == "inverter_alarm":
                rr.alarm = True
            b.charge_now_tick(rr)
            assert b.charge_now_live()["reason"] == why and not b.charge_now_priority(), why
        # stale data -> unknown, nothing forced
        old = _good()
        old.collected_at = time.time() - 600
        b.charge_now_tick(old)
        assert b.charge_now_live()["status"] == "unknown" and not b.charge_now_priority()
        # cancel removes only the request: no write, the mode stays
        (tmp_path / "charge_now_cancel.request").write_text(json.dumps({"source": "widget"}))
        await b.run_inbox(ctx)
        assert b.charge_now_live()["status"] == "cancelled" and b.cfg.charge_mode == "on" and not calls
        ev = [e for e in b.changes() if e.get("kind") == "control" and e["what"].startswith("charge_now")]
        assert ev[0]["what"] == "charge_now_requested" and ev[0]["source"] == "hub"
        assert ev[-1]["what"] == "charge_now_cancelled" and ev[-1]["source"] == "widget"
        await b.deye.close()
    asyncio.run(go())


def test_charge_now_minutes_clamped_and_expiry(tmp_path):
    clock = [1_800_000_000.0]
    c = chargenow.ChargeNow(tmp_path / "cn.json", lambda: clock[0])
    assert c.request("a", 500, "widget").minutes == 120
    assert c.request("b", 1, "nobody").minutes == chargenow.MIN_MINUTES and c.load().source == "widget"
    c.request("c", 15, "telegram")
    tel = chargenow.Telemetry(at=clock[0], grid_v=200, grid_hz=50, relay="Pull-in", soc=50, batt_w=-1000)
    assert c.objective(tel, chargenow.Protections())["priority"]
    clock[0] += 15 * 60
    assert c.objective(tel, chargenow.Protections())["status"] == "expired"
    clock[0] += chargenow.SHOW_ENDED_S + 1
    c.objective(tel, chargenow.Protections())
    assert c.load() is None


# ---- grid-cap presets ------------------------------------------------------------------------------------------
def test_grid_preset_setting_caps_and_never_above_limit(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path, charge_strategy="grid_limit", grid_limit_kw=4.5)
        _fakes(b, [])
        ctx = Ctx()
        sch = settings.schema(b)
        item = next(i for g in sch["groups"] for i in g["items"] if i["key"] == "GRID_PRESET_KW")
        assert item["presets"] == [2, 3, 4.5]                         # 6.3 is above GRID_LIMIT_KW: not offered
        res = await b.apply_settings(ctx, {"GRID_PRESET_KW": 6.3}, source="miniapp")
        assert not res["ok"] and "above" in res["error"]
        (tmp_path / "settings.request").write_text(json.dumps({"id": "s1", "changes": {"GRID_PRESET_KW": 3},
                                                               "source": "hub"}))
        await b.run_inbox(ctx)
        assert b.cfg.grid_preset_kw == 3 and b.gl_top(time.time()) == 3
        e = [x for x in b.changes() if x["what"] == "settings"][-1]
        assert e["source"] == "hub" and e["backup"] and e["changed"][0]["key"] == "GRID_PRESET_KW"
        assert b.grid_preset_live()["effective_kw"] == 3
        assert json.loads((tmp_path / "settings_override.json").read_text())["GRID_PRESET_KW"] == 3
        await b.deye.close()
    asyncio.run(go())


# ---- measured history: additive tables, statistics untouched -------------------------------------------------
def _hash(db, table):
    con = sqlite3.connect(db)
    rows = con.execute(f"SELECT * FROM {table} ORDER BY ts").fetchall()
    con.close()
    return len(rows), hashlib.sha256(repr(rows).encode()).hexdigest()


def test_history_migration_on_a_copy_keeps_samples_and_events(tmp_path):
    real = Path(__file__).with_name("history.db")
    src = tmp_path / "copy.db"
    if real.exists():                                 # a COPY of the real history (never the file itself)
        con = sqlite3.connect(f"file:{real}?mode=ro", uri=True)
        dst = sqlite3.connect(src)
        con.backup(dst)
        dst.close()
        con.close()
    else:
        h = History(str(src))
        h.add_sample(1.0, 200, 50, 500, -100, "on")
        h.add_event(1.0, "on")
        h.close()
    before = {t: _hash(src, t) for t in ("samples", "events")}
    for _ in range(2):                                # twice: idempotent
        h = History(str(src))
        h.close()
    assert {t: _hash(src, t) for t in ("samples", "events")} == before
    con = sqlite3.connect(src)
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    assert {"input_samples", "control_events", "energy_daily"} <= names


def test_input_source_and_daily_measured(tmp_path):
    g = _good()
    assert input_source(g) == "grid"
    gen = _good(GenVoltage=230, TotalGenPower=900)
    assert input_source(gen) == "generator"
    assert input_source(_good(GridRelayStatus="Break")) == "unknown"
    h = History(str(tmp_path / "h.db"))
    assert h.add_input_sample(1000.0, g, 12) == "grid"
    assert h.add_input_sample(1010.0, g, 12) is None             # at most one a minute
    h.set_energy_daily("2026-12-17", 3.2, 2.5, None)
    h.set_estimated_savings("2026-12-17", 41.0, "tariff x kWh")
    h.set_energy_daily("2026-12-17", None, None, 1.1)
    d = h.energy_days(1)[0]
    assert (d["meas_grid_kwh"], d["meas_charge_kwh"], d["meas_discharge_kwh"], d["est_savings"]) == (3.2, 2.5, 1.1, 41.0)
    h.close()


# ---- F56 hold (owner's choice 2026-12-17) -------------------------------------------------------------------
def test_f56_hold_blocks_orders_resumes_and_restore_still_runs(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path, charge_strategy="grid_limit", charge_max_amps=95, charge_min_amps=5,
                      charge_step_amps=5, grid_limit_kw=6.3, grid_soft_kw=1.0)
        calls = []
        _fakes(b, calls)
        alerts = [{"alertName": "F56DC_VoltLow_Fault", "alertStartTime": time.time() - 60, "alertEndTime": None}]

        async def al(sn, a, z):
            return alerts
        b.deye.alert_list = al
        ctx = Ctx()
        b.state.grid, b.state.since = "on", time.time() - 3600
        r = _good()
        r.alarm = True
        await b.update_alarm_hold(r, time.time())
        assert b.hold_reason() == "F56" and "F56" in b.hold_live()["text"]
        # every automatic path sends nothing: grid-limit rule, ramp order, soft preset, grid limit, ramp reset
        await b.grid_limit_step(ctx, 200, time.time())
        from charge import Decision
        await b.apply_charge(ctx, Decision(0, 5, "reset", 200))
        b.state.grid = "off"
        await b.grid_soft_prepare(ctx)
        b.state.grid = "on"
        await b.reset_ramp(ctx, "widget")
        assert not calls and b.hold_live()["held_orders"] >= 1
        assert not [e for e in b.changes() if e.get("kind") == "order"]         # held orders are counted, not spammed
        live = json.loads(json.dumps(b.live_dict(), default=str))
        assert live["hold"]["label"] == "F56"
        assert b.charge_status_line(200).startswith("⏸ Утримую")
        # the owner's explicit restore still runs during the hold
        await b.restore_settings("widget")
        assert ("MAX_CHARGE_CURRENT", 70) in calls and ("peak", None) in calls
        # another alarm (not F56): no hold
        b._alert_cache = None
        alerts[:] = [{"alertName": "F13_Grid_Mode_Change", "alertStartTime": time.time() - 30}]
        await b.update_alarm_hold(r, time.time())
        assert b.hold_reason() is None
        # an alarm Deye does not name: the safe side, hold
        b._alert_cache = None
        alerts[:] = []
        await b.update_alarm_hold(r, time.time())
        assert b.hold_reason() == "alarm"
        # cleared on a fresh reading: the normal rules resume and send again
        b.cfg.charge_mode = "on"
        calls.clear()
        clear = _good()
        await b.update_alarm_hold(clear, time.time())
        assert b.hold_reason() is None and b._applied_amps is None
        await b.grid_limit_step(ctx, 200, time.time())
        # the owner's "start from 5 A" asked during the hold is carried out now, with the grid limit
        assert ("MAX_CHARGE_CURRENT", 5) in calls and ("peak", 4000) in calls
        ev = [e["what"] for e in b.changes() if e.get("kind") == "control" and e["what"].startswith("hold")]
        assert ev == ["hold_start", "hold_end", "hold_start", "hold_end"]
        await b.deye.close()
    asyncio.run(go())
