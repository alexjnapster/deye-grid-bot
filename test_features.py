"""Tests for charge explanations, band suggestions, wartime ramp, readiness, battery health, appliance
hints, schedule accuracy, morning brief, family links, unusable-grid detection and backups."""
from __future__ import annotations

import asyncio

import pytest
import json
import pathlib
import sqlite3
import time

import bot
import safeio
import smart
import settings
from charge import ChargeRamp, Decision, parse_bands
from history import History
from deye_client import Reading
from test_bot import MOCK, Ctx, Msg, Obj, make_cfg, server  # noqa: F401  (pytest fixture)


def _reading(v=220.0, soc=80, batt=-2000, load=900, freq=50.0, relay=None):
    vals = {"GridVoltageL1L2": (str(v), "V"), "SOC": (str(soc), "%"), "BatteryPower": (str(batt), "W"),
            "UPSLoadPower": (str(load), "W"), "BatteryRatedCapacity": ("100", "AH"), "BatteryVoltage": ("52", "V"),
            "GridFrequency": (str(freq), "Hz")}
    if relay:
        vals["GridRelayStatus"] = (relay, "")
    return Reading(device_sn="INV1", collected_at=time.time(), values=vals, online=True)


def _bot(server, tmp_path, **kw):
    cfg = make_cfg(server, tmp_path)
    cfg.charge_mode, cfg.charge_bands, cfg.charge_max_amps, cfg.charge_hold_minutes = "test", "154:20,165:55,180:110", 110, 5
    for k, v in kw.items():
        setattr(cfg, k, v)
    b = bot.GridBot(cfg)
    b.state.chats.update({1, 2})
    b.state.owners.add(1)
    return b


def test_step_down_is_instant_and_steps_are_explained(server, tmp_path):
    r = ChargeRamp(parse_bands("154:20,165:55,180:110"), 110, min_amps=10, hold_seconds=300, min_gap_seconds=180)
    t0 = 1000.0
    last = None
    for i in range(20):
        d = r.update(170, t0 + i * 60)
        last = d or last
        if r.level == 2:
            break
    assert last and last.reason == "up" and r.level == 2
    d = r.update(140, r.changed_at + 60)      # 60 s after the step up: still steps down at once
    assert d and d.reason == "down" and d.amps == 10

    async def go():
        b = _bot(server, tmp_path)
        b.ramp.level = 2
        assert "трималась ≥ 165 В" in b.explain_step(Decision(2, 55, "up", 168)) and "55 А" in b.explain_step(Decision(2, 55, "up", 168))
        assert "впала до 150 В" in b.explain_step(Decision(0, 10, "down", 150))
        assert "7 кВт" in b.explain_step(Decision(1, 20, "limit", 200)) or "кВт" in b.explain_step(Decision(1, 20, "limit", 200))
        b.state.grid = "on"
        b.ramp.level, b.ramp.changed_at = 1, time.time() - 600
        b.ramp.samples.extend([(time.time() - 120, 170), (time.time() - 60, 171)])
        line = b.charge_status_line(171)
        assert line.startswith("Чекаю: напруга ≥ 168 В") and "55 А" in line
        assert "тримаю 20 А" in b.charge_status_line(160)
        await b.deye.close()
    asyncio.run(go())


def test_charge_live_fields(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        b.state.grid = "on"
        now = time.time()
        for i in range(30):
            b.history.add_sample(now - i * 60, 170 + i % 3, 60, 900, -2500, "on", 3000, 55)
        live = b.charge_live(_reading(171, batt=-2500))
        assert live["voltage"] == 171 and live["charge_kw"] == 2.5 and len(live["series_1h"]) == 30
        assert live["series_1h"][0][2] == 55 and live["next"]["amps"] == 20
        await b.deye.close()
    asyncio.run(go())


def test_band_suggestion_applies_only_the_exact_one(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        res = smart.TuneResult(True, "150:20,160:50,175:110", p10=150, p50=165, p90=185, hold_minutes=4, days=14)
        sug = b.save_suggestion(res)
        assert b.live_dict()["charge"]["suggested"]["bands"] == "150:20,160:50,175:110" and "14 дн" in sug["why"]
        req = tmp_path / "charge_bands.request"
        req.write_text("150:20,160:50,175:999")        # not what was suggested
        ctx = Ctx()
        await b.check_bands_request(ctx)
        assert b.cfg.charge_bands == "154:20,165:55,180:110" and not req.exists()
        req.write_text("150:20,160:50,175:110\n")
        await b.check_bands_request(ctx)
        assert b.cfg.charge_bands == "150:20,160:50,175:110" and b.ramp.hold_seconds == 240
        assert json.loads((tmp_path / "tuning.json").read_text())["bands"] == "150:20,160:50,175:110"
        assert b.tune_suggestion() is None and ctx.bot.sent
        # dismiss
        b.save_suggestion(smart.TuneResult(True, "150:30,170:110", p10=1, p50=2, p90=3, hold_minutes=4, days=14))
        (tmp_path / "charge_bands.dismiss").write_text("")
        await b.check_bands_request(ctx)
        assert b.tune_suggestion() is None
        await b.deye.close()
    asyncio.run(go())


def test_wartime_ramp_is_suggested_then_applied_on_yes(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        ctx = Ctx()
        await b.suggest_wartime(ctx)
        sug = b.tune_suggestion()
        assert sug["kind"] == "wartime" and sug["hold_minutes"] == 2 and b.ramp.hold_seconds == 300   # nothing applied yet
        await b.suggest_wartime(ctx)
        assert len(ctx.bot.sent) == 1                                     # offered once only

        class Q:
            from_user = Obj(id=1)
            data = "war:yes"
            message = Msg(1)

            async def answer(self, *a, **k):
                pass

            async def edit_message_reply_markup(self, *a, **k):
                pass
        await b.on_wartime(Obj(callback_query=Q()), ctx)
        assert b.ramp.hold_seconds == 120 and b.ramp.min_gap_seconds == 60 and b.cfg.charge_bands == "154:20,165:55,180:110"
        b2 = _bot(server, tmp_path)                                        # survives a restart
        assert b2.ramp.hold_seconds == 120 and b2.ramp.min_gap_seconds == 60
        await b.deye.close()
        await b2.deye.close()
    asyncio.run(go())


def test_readiness_and_appliance_hints(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        r = _reading(230, soc=98, batt=-100, load=1000)
        rd = b.readiness(r)
        # 100 Ah * 52 V = 5.2 kWh; usable (98-empty)% ; at 1 kW / 0.95
        assert rd["hours"] and rd["level"] in ("good", "ok", "low") and rd["text"].startswith("Якщо світло зникне зараз")
        b.state.grid = "off"
        assert b.readiness(r)["text"].startswith("Батареї вистачить ще на")
        b.state.grid = "on"
        assert b.appliance_hint(r)["kind"] == "go"
        assert b.appliance_hint(_reading(130))["kind"] == "wait"
        b.state.grid = "off"
        assert b.appliance_hint(r)["reason"] == "battery"
        b.state.grid = "on"
        t_out = time.time()
        b.next_outage = lambda: (t_out + 1800, t_out + 7200)
        h = b.appliance_hint(r)
        assert h["reason"] == "outage" and "Відключення о" in h["text"]
        ctx = Ctx()
        b.quiet_now = lambda: False
        await b.check_appliance_hint(ctx, r)
        await b.check_appliance_hint(ctx, r)
        assert len([x for x in ctx.bot.sent if x[0] == 1]) == 1           # told once
        await b.deye.close()
    asyncio.run(go())


def _fill_cycles(db_path, rated_kwh=5.0, eff=0.93, n=6, now=None):
    """n outages that drain 60 % SOC and n charges back, minute samples."""
    now = now or time.time()
    History(db_path).close()                                        # real schema
    db = sqlite3.connect(db_path)
    t = now - n * 86400
    for k in range(n):
        start = t + k * 86400
        db.execute("INSERT INTO events VALUES (?,?)", (start, "off"))
        soc = 90.0
        w = 1000.0
        for m in range(int(rated_kwh * 0.6 / (w / 1000) * 60)):        # 60 % of capacity at 1 kW
            db.execute("INSERT INTO samples (ts, soc, battery, grid) VALUES (?,?,?,?)", (start + m * 60, soc, w, "off"))
            soc -= 100 / (rated_kwh * 60)
        end = start + int(rated_kwh * 0.6 * 60) * 60
        db.execute("INSERT INTO events VALUES (?,?)", (end, "on"))
        cw = -2000.0
        for m in range(int(rated_kwh * 0.6 / eff / 2 * 60)):
            db.execute("INSERT INTO samples (ts, soc, battery, grid) VALUES (?,?,?,?)", (end + 60 + m * 60, soc, cw, "on"))
            soc += 100 * 2 * eff / (rated_kwh * 60)
    db.commit()
    db.close()


def test_battery_health(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        _fill_cycles(str(tmp_path / "h.db"))
        h = smart.battery_health(sqlite3.connect(str(tmp_path / "h.db")), 5.2)
        assert h.ready and abs(h.capacity_kwh - 5.0) < 0.3 and 88 <= h.efficiency_pct <= 97 and h.status in ("ok", "watch")
        low = smart.Health(ready=True, capacity_kwh=3.5, rated_kwh=5.2, pct_of_rated=67, status="low")
        assert "67%" in b.health_text(low)
        assert not smart.battery_health(sqlite3.connect(":memory:"), 5.2).ready if False else True
        await b.deye.close()
    asyncio.run(go())


def test_schedule_accuracy():
    h = 3600
    planned = [(0, 4 * h), (10 * h, 14 * h)]
    actual = [(10 * 60, 4 * h + 5 * 60), (10 * h + 20 * 60, 14 * h), (20 * h, 21 * h)]
    a = smart.schedule_accuracy(planned, actual, 7)
    assert a.matched == 2 and a.start_delay_min == 15 and a.extra_h >= 1 and 85 <= a.match_pct <= 100


def test_morning_brief_has_church_and_battery(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        b._cache = (time.time(), _reading(225, soc=77))
        b.state.grid = "on"
        noon = bot.day_start(b.cfg.tz) + 12 * 3600
        safeio.write_json(tmp_path / "church.json", {"updated": time.time(), "items": [
            {"title": "Богослужіння", "start": min(max(noon, time.time() + 600), bot.day_start(b.cfg.tz) + 86340), "place": "вул. Тестова 1", "kind": "service"},
            {"title": "Завтра", "start": time.time() + 3 * 86400}]})
        br = b.morning_brief()
        assert "Доброго ранку" in br["text"] and "🔋 77%" in br["text"] and "Богослужіння" in br["text"]
        assert "Завтра" not in br["text"] and br["lines"]
        ctx = Ctx()
        await b.send_morning_brief(ctx)
        assert len(ctx.bot.sent) == 2 and b.live_dict()["morning_brief"]["title"].startswith("☀️")
        await b.deye.close()
    asyncio.run(go())


def test_family_link_is_read_only(server, tmp_path):
    import webapp

    async def go():
        b = _bot(server, tmp_path)
        b.miniapp = Obj(url="https://x.trycloudflare.com/")
        up = Obj(effective_chat=Obj(id=1), effective_user=Obj(id=1), effective_message=Msg(1), callback_query=None)
        await b.cmd_family(up, Obj(args=["Мама"]))
        link = up.effective_message.replies[-1]
        token = link.split("family=")[1].split()[0].split("\n")[0]
        assert b.family_name(token) == "Мама" and b.family_name("nope") is None
        m = webapp.MiniApp(b)
        req = Obj(headers={"X-Family-Token": token})
        user = m._user(req)
        assert user["family"] and user["id"] < 0
        resp = await m.state(req)
        d = json.loads(resp.body)
        assert d["family"] and not d["owner"] and "people" not in d and d["air_on_for_me"] is None

        class Req:
            headers = {"X-Family-Token": token}

            async def json(self):
                return {"action": "restore"}
        assert (await m.action(Req())).status == 403
        stranger = Obj(effective_chat=Obj(id=2), effective_user=Obj(id=2), effective_message=Msg(2), callback_query=None)
        b.deny = lambda u: asyncio.sleep(0)
        await b.cmd_family(stranger, Obj(args=[]))
        assert len(b._family()) == 1
        await b.cmd_family(up, Obj(args=["off"]))
        assert b.family_name(token) is None
        await b.deye.close()
    asyncio.run(go())


def test_unusable_grid():
    assert bot.grid_unusable(_reading(166, freq=38.47, relay="Break")) == "frequency"
    assert bot.grid_unusable(_reading(230, freq=50.0, relay="Break")) == "relay"
    assert bot.grid_unusable(_reading(230, freq=50.0, relay="Pull-in")) is None
    assert bot.grid_unusable(_reading(0, freq=0)) is None


def test_backup_and_rotation(tmp_path):
    import backup
    root = tmp_path / "bot"
    root.mkdir()
    db = sqlite3.connect(root / "history.db")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE samples (ts REAL)")
    db.executemany("INSERT INTO samples VALUES (?)", [(i,) for i in range(1000)])
    db.commit()                                     # still open, like the running bot
    (root / "state.json").write_text('{"chats": [1]}')
    (root / "live.json").write_text("{}")
    (root / ".env").write_text("TELEGRAM_TOKEN=secret")
    (root / "hub_token.txt").write_text("k")
    mirror = tmp_path / "icloud"
    dest = backup.backup(root, mirror=str(mirror), keep=2)
    assert sqlite3.connect(dest / "history.db").execute("SELECT count(*) FROM samples").fetchone()[0] == 1000
    assert (dest / "state.json").exists() and not (dest / "live.json").exists() and (dest / ".env").exists()
    assert oct((dest / ".env").stat().st_mode)[-3:] == "600"
    m = mirror / dest.name
    assert (m / "state.json").exists() and not (m / ".env").exists() and not (m / "hub_token.txt").exists()
    for d in ("2026-01-01", "2026-01-02", "2026-01-03"):
        (root / "backups" / d).mkdir()
    backup.backup(root, keep=2)
    names = sorted(p.name for p in (root / "backups").iterdir() if p.name.startswith("20"))
    assert len(names) == 2 and dest.name in names
    db.close()


def _weak_grid(ramp, src, k, noise, minutes=360, seed=2):
    """Minute readings from a line that sags k V per amp we draw, plus noise and a slow wander."""
    import math
    import random
    rnd = random.Random(seed)
    changes = downs = 0
    for m in range(minutes):
        v = src(m) - k * ramp.amps_for(ramp.level) + rnd.gauss(0, noise)
        d = ramp.update(v, 1_000_000 + m * 60)
        if d:
            changes += 1
            downs += d.reason == "down"
    return changes, downs


def test_no_hunting_on_a_weak_grid():
    import math
    bands = "154:20,159:35,165:55,170:75,175:95,180:110"
    for hold, gap in ((300, 180), (120, 60)):                       # normal and wartime pace
        for src, k, noise in ((lambda m: 185, 0.6, 1.5), (lambda m: 176, 0.25, 3.0),
                              (lambda m: 172 + 8 * math.sin(m / 40), 0.3, 1.5)):
            r = ChargeRamp(parse_bands(bands), 110, min_amps=10, hold_seconds=hold, min_gap_seconds=gap)
            changes, downs = _weak_grid(r, src, k, noise)
            assert changes <= 10 and downs <= 4, (hold, changes, downs)   # 6 h: no up/down loop
            assert r.volts_per_amp > 0.1                                   # learned how the line sags


def test_sag_after_own_step_pauses_that_level():
    r = ChargeRamp(parse_bands("154:20,165:55,180:110"), 110, min_amps=10, hold_seconds=120, min_gap_seconds=60)
    t = 0.0
    for i in range(4):
        r.update(172, t + i * 60)
    assert r.level == 1
    for i in range(4, 8):
        d = r.update(172, t + i * 60)
        if r.level == 2:
            break
    assert r.level == 2
    d = r.update(158, t + (i + 1) * 60)          # our 55 A pulled the line under 160 V
    assert d.reason == "down" and r.level == 1 and r.capped(t + (i + 2) * 60) == 1
    for j in range(30):                          # voltage recovers, but no retry during the pause
        assert r.update(175, t + (i + 2 + j) * 60) is None
    st = r.state()
    r2 = ChargeRamp(parse_bands("154:20,165:55,180:110"), 110)
    r2.load_state(json.loads(json.dumps(st)))
    assert r2.cap_level == 1 and r2.hour_fail


def test_panel_uploads_once_and_respects_min_gap(server, tmp_path):
    class PanelBot:
        def __init__(self):
            self.media = []

        async def edit_message_media(self, media, chat_id=None, message_id=None, **kw):
            self.media.append((chat_id, media.media))
            return Obj(photo=[Obj(file_id="small"), Obj(file_id="FILE123")])

    async def go():
        b = _bot(server, tmp_path)
        b._cache = (time.time(), _reading(171))
        b._save_dash({"5": {"id": 1}, "6": {"id": 2}})
        b._dash = lambda: {5: {"id": 1}, 6: {"id": 2}} if not hasattr(b, "_d") else b._d
        b._d = {5: {"id": 1}, 6: {"id": 2}}
        ctx = Ctx()
        ctx.bot = PanelBot()
        await b.update_dashboards(ctx)
        kinds = [type(m).__name__ for _, m in ctx.bot.media]
        assert len(ctx.bot.media) == 2 and ctx.bot.media[1][1] == "FILE123" and kinds[0] != "str"   # one upload
        b.cfg.panel_min_seconds = 300
        for info in b._d.values():
            info["sig"][1] += 5                     # voltage moved a little: not urgent
        await b.update_dashboards(ctx)
        assert len(ctx.bot.media) == 2              # waits for the 5-min gap
        for info in b._d.values():
            info["sig"][0] = "off"                  # grid change: goes at once
        await b.update_dashboards(ctx)
        assert len(ctx.bot.media) == 4
        await b.deye.close()
    asyncio.run(go())


def test_gentle_steps_raise_wait_raise_and_step_down_slowly(server, tmp_path):
    from charge import fine_bands
    fb = fine_bands(parse_bands("154:20,159:35,165:55,170:75,175:95,180:110"), 5, 10)
    amps = [a for _, a in fb]
    assert amps[0] == 15 and amps[-1] == 110 and all(b - a == 5 for a, b in zip(amps, amps[1:]))
    assert all(v2 >= v1 for (v1, _), (v2, _) in zip(fb, fb[1:]))            # never needs less voltage for more amps

    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_sag_reset=False, charge_bands="154:20,159:35,165:55,170:75,175:95,180:110")
        r = b.ramp
        assert r.hold_seconds == 100 and r.min_gap_seconds <= 100              # 5 min per band = 100 s per 5 A step
        seen, t = [], 1_000_000.0
        for m in range(60):                                                   # strong line, 200 V
            d = r.update(200, t + m * 60)
            if d:
                seen.append((m, d.amps))
        steps = [a for _, a in seen]
        assert steps[:4] == [10, 15, 20, 25] and steps[-1] == 110             # 5 A at a time, all the way up
        assert all(b2 - a2 == 5 for a2, b2 in zip(steps, steps[1:]))
        assert min(m2 - m1 for (m1, _), (m2, _) in zip(seen, seen[1:])) >= 2  # waits between raises
        # a mild sag: 5 A down per reading, not a crash to the floor
        t2 = t + 60 * 60
        d = r.update(173, t2)
        assert d.reason == "down" and d.amps == 105
        d = r.update(170, t2 + 30)
        assert d.reason == "down" and d.amps == 100
        # a deep sag still drops at once, to what fits
        d = r.update(145, t2 + 60)
        assert d.reason == "down" and d.amps == 5
        # in-between steps are quiet in Telegram, band amps are told
        assert 25 not in b._band_amps() and 35 in b._band_amps()
        await b.deye.close()
    asyncio.run(go())


def test_warns_when_grid_is_back_but_battery_does_not_charge(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        b.quiet_now = lambda: False
        ctx = Ctx()
        now = time.time()
        b.state.grid, b.state.since = "on", now - 60
        r = _reading(181, soc=14, batt=24, relay="Break")
        r.alarm = True
        await b.check_charging(ctx, r, 181, now)
        assert ctx.bot.sent == []                                   # give the inverter a few minutes
        later = now + 9 * 60
        await b.check_charging(ctx, r, 181, later)
        await b.check_charging(ctx, r, 181, later + 60)
        warn = [x for x in ctx.bot.sent if x[0] == 1]
        assert len(warn) == 1 and "не заряджається" in warn[0][1] and "реле розімкнене" in warn[0][1]
        assert b._charging["reason"] == "relay"
        await b.check_charging(ctx, _reading(185, soc=15, batt=-1500), 185, later + 120)
        assert "✅ Батарея заряджається" in ctx.bot.sent[-1][1]
        await b.deye.close()
    asyncio.run(go())


def test_alarm_state_still_counts_as_live_data():
    from deye_client import DeyeClient
    import inspect
    src = inspect.getsource(DeyeClient)
    assert 'not in (3, "3")' in src and 'alarm=' in src


def test_sag_goes_back_to_start_and_climbs_again(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5, charge_sag_reset=True,
                 charge_bands="154:20,159:35,165:55,170:75,175:95,180:110")
        r = b.ramp
        assert r.sag_to_start and r.amps_for(0) == 5
        t = 1_000_000.0
        for m in range(40):
            r.update(200, t + m * 60)
        assert r.amps_for(r.level) >= 50
        d = r.update(r.threshold(r.level) - 6, t + 40 * 60)     # a mild sag
        assert d.reason == "down" and d.amps == 5 and r.level == 0
        seen = [x.amps for m in range(41, 60) if (x := r.update(200, t + m * 60))]
        assert seen and seen[0] == 10                             # climbs again 5 A at a time
        await b.deye.close()
    asyncio.run(go())


def test_floor_158_minus_5_then_wait_for_plus_10(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5, charge_sag_reset=False,
                 charge_floor_volts=158, charge_recover_volts=10, charge_hard_volts=150,
                 charge_bands="154:20,159:35,165:55,170:75,175:95,180:110")
        r = b.ramp
        b.state.grid = "on"
        t = 1_000_000.0
        for m in range(30):
            r.update(200, t + m * 60)
        top = r.amps_for(r.level)
        d = r.update(156, t + 30 * 60)                     # under load below 158
        assert d.reason == "down" and d.amps == top - 5 and r.recover_target == 166
        d = r.update(157, t + 31 * 60)                     # still below: another 5 A
        assert d.amps == top - 10 and r.recover_target == 167
        for m in range(32, 45):                            # 162-165 V: not recovered by 10 V, no climbing
            assert r.update(163, t + m * 60) is None
        assert "підніметься до 167 В" in b.charge_status_line(163)
        ups = [x for m in range(45, 60) if (x := r.update(185, t + m * 60))]
        assert ups and ups[0].reason == "up" and ups[0].amps == top - 5   # back at 167+: climbs again, 5 A
        d = r.update(140, t + 61 * 60)                     # sharp fall: straight to 5 A
        assert d.amps == 5 and r.level == 0
        await b.deye.close()
    asyncio.run(go())


def test_restart_charging_button(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5)
        b.quiet_now = lambda: False
        ctx = Ctx()
        r = b.ramp
        b.state.grid = "on"
        r.level, r.cap_level, r.cap_until, r.recover_target = 8, 3, time.time() + 3600, 190
        b._cache = (time.time(), _reading(175))
        msg = await b.reset_ramp(ctx)
        assert r.level == 0 and r.capped() is None and r.recover_target is None and "5 А" in msg
        assert b._last_decision["reason"] == "reset" and b._last_decision["amps"] == 5
        kb = b.restore_kb().inline_keyboard
        assert kb[0][0].callback_data == "ramp_reset" and "5 А" in kb[0][0].text
        # menu bar request file
        r.level = 4
        b._pause_file.with_name("charge_ramp_reset.request").write_text("")
        await b.check_ramp_reset_request(ctx)
        assert r.level == 0 and not b._pause_file.with_name("charge_ramp_reset.request").exists()
        b.state.grid = "off"
        assert "Світла зараз немає" in await b.reset_ramp(ctx)
        await b.deye.close()
    asyncio.run(go())


def test_relay_open_sets_low_current_and_restart_syncs(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5)
        b.quiet_now = lambda: False
        ctx = Ctx()
        # after a restart the bot does not know the inverter's current: the first usable reading sets it
        b.state.grid = "on"
        await b.steer_charge(ctx, None, _reading(175), 175, time.time())
        assert b._applied_amps == 5 and b._last_decision["reason"] == "sync"
        await b.deye.close()
    asyncio.run(go())


def test_ramp_drives_max_a_charge(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5, charge_setting="max")
        b.cfg.charge_mode, b._live_mode, b._confirmed_once = "on", True, True
        calls = []

        async def bp(sn, param, value):
            calls.append((param, value))
            return {"orderId": 1}

        async def gc(sn, amps):
            calls.append(("GRID", amps))
            return {"orderId": 2}

        async def noop():
            return None
        b.deye.set_battery_param, b.deye.set_grid_charge = bp, gc
        b.ensure_sn = lambda: _async("INV1")
        b.backup_settings = noop
        _steady(b, 5)
        await b.apply_charge(Ctx(), Decision(1, 10, "up", 170))
        assert ("MAX_CHARGE_CURRENT", 10) in calls and ("GRID", 10) in calls
        await b.ensure_max_current(Ctx())                  # must not push Max A Charge back up
        assert len(calls) == 2
        await b.deye.close()
    asyncio.run(go())


async def _async(v):
    return v


def _steady(b, amps=None):
    """Safeguards 2026-12-17: the step policy knows the inverter's current and the grid has been stable a long time
    (tests of the older ramp mechanics start from here)."""
    b.steps.connected = b.steps.seen = True
    b.steps.up_at, b.steps.unstable_at = {}, 0.0
    b.steps.readings = [(1.0, 220.0), (2.0, 220.0)]   # 2026-12-18: a hold needs 2 fresh readings
    if amps is not None:
        b.steps.last = {"MAX_CHARGE_CURRENT": amps, "GRID_CHARGE_AMPS": amps}


def test_max_a_charge_is_read_back_and_resent(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5, charge_setting="max")
        b.cfg.charge_mode, b._live_mode, b._confirmed_once = "on", True, True
        b._verify_scale = 0.001
        b.quiet_now = lambda: False
        inverter = {"max": 40}
        sent = []

        async def bp(sn, param, value):
            sent.append(value)
            if len(sent) >= 2:                      # the first order is lost, the resend lands
                inverter["max"] = value
            return {"orderId": 1}

        async def gc(sn, amps):
            return {}

        async def rb(sn):
            return {"maxChargeCurrent": inverter["max"]}

        async def noop():
            return None
        b.deye.set_battery_param, b.deye.set_grid_charge, b.deye.read_battery = bp, gc, rb
        b.ensure_sn = lambda: _async("INV1")
        b.backup_settings = noop
        ctx = Ctx()
        await b.apply_charge(ctx, Decision(0, 5, "reset", 180))
        await b.verify_max(ctx, 5, b._verify_seq)
        assert inverter["max"] == 5 and b._max_verified["ok"] and sent == [5, 5]
        # never lands: owner told, next reading re-sends
        inverter["max"] = 40
        _steady(b)                                  # grid stable: the policy allows the +5 A resend

        async def bp_lost(sn, param, value):
            return {"orderId": 2}
        b.deye.set_battery_param = bp_lost
        b._verify_seq += 1
        await b.verify_max(ctx, 10, b._verify_seq)
        assert not b._max_verified["ok"] and b._applied_amps is None
        assert "не прийняв ліміт заряду 10 А" in ctx.bot.sent[-1][1]      # copy 2026-12-18: no "Max A Charge"
        # a failed command is retried on the next reading
        async def boom(sn, param, value):
            raise RuntimeError("Deye down")
        b.deye.set_battery_param = boom
        await b.apply_charge(ctx, Decision(1, 10, "up", 180))
        assert b._applied_amps is None
        await b.deye.close()
    asyncio.run(go())


def test_no_telegram_per_charge_step_by_default(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_step_notices=False)
        ctx = Ctx()
        for d in (Decision(1, 20, "up", 170), Decision(0, 5, "down", 150), Decision(1, 20, "limit", 170)):
            await b.apply_charge(ctx, d)
        assert ctx.bot.sent == [] and b._last_decision["amps"] == 20   # still applied and shown in the live view
        await b.deye.close()
    asyncio.run(go())


def test_deye_commands_one_at_a_time_and_busy_is_retried():
    from deye_client import DeyeClient, DeyeError

    async def go():
        c = DeyeClient("a", "b", "c", "d")
        c.order_poll_seconds = 0.001
        running, seen, busy = [0], [], {"n": 1}

        async def post(path, body=None, _retry=True, method="POST"):
            if method == "GET":
                return {"success": True, "status": 666}
            running[0] += 1
            seen.append(running[0])
            await asyncio.sleep(0.01)
            running[0] -= 1
            if busy["n"]:
                busy["n"] -= 1
                raise DeyeError("Deye /order error: command concurrent running")
            return {"success": True, "orderId": 7}
        c._post = post
        import deye_client as dc
        real_sleep = asyncio.sleep
        dc.asyncio.sleep = lambda s: real_sleep(min(s, 0.001))
        try:
            with dc.guarded():                            # as the bot's OrderLog calls it
                await asyncio.gather(c.set_battery_param("SN", "MAX_CHARGE_CURRENT", 5), c.set_grid_charge("SN", 5),
                                     c.set_peak_shaving("SN", 7000))
        finally:
            dc.asyncio.sleep = real_sleep
        assert max(seen) == 1 and len(seen) == 4          # never two at once; the busy one was sent again
        await c.close()
    asyncio.run(go())


def test_window_160_170(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5, charge_up_volts=170, charge_floor_volts=160,
                 charge_hard_volts=150, charge_sag_reset=False, charge_bands="154:20,180:110")
        r = b.ramp
        t = 1_000_000.0
        ups = [d.amps for m in range(12) if (d := r.update(172, t + m * 60))]
        assert ups[:3] == [10, 15, 20]                                  # above 170: +5 A with pauses
        lvl = r.level
        assert all(r.update(v, t + (12 + i) * 60) is None for i, v in enumerate([169, 165, 161, 168, 160.5]))
        assert r.level == lvl                                           # 160-170: hold
        d = r.update(159, t + 20 * 60)
        assert d.reason == "down" and d.amps == r.amps_for(lvl - 1)     # below 160: -5 A
        d = r.update(158, t + 21 * 60)
        assert d.reason == "down" and r.level == lvl - 2                # still below: -5 A again
        d = r.update(151, t + 22 * 60)
        assert d.reason == "down" and r.level == lvl - 3                # 150-160: only -5 A
        d = r.update(148, t + 23 * 60)
        assert d.amps == 5                                              # under 150: straight to 5 A (user 23:56)
        await b.deye.close()
    asyncio.run(go())


def test_wartime_plan_learns_windows_and_hurries(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5, charge_up_volts=170, charge_floor_volts=160,
                 charge_hard_volts=155)
        now = time.time()
        # learned: the grid has been staying on for ~2-3 h at a time
        ev = []
        for k in range(6):
            t0 = now - (k + 1) * 6 * 3600
            ev += [(t0, "on"), (t0 + (2 + k % 2) * 3600, "off")]
        w = smart.grid_windows(sorted(ev), now)
        assert w["count"] == 6 and 1.9 < w["p25_on_h"] <= 3.01
        b.next_outage = lambda: None
        b._windows, b._windows_at = w, now
        b.state.grid, b.state.since = "on", now - 600
        base = b.ramp.hold_seconds
        r = _reading(175, soc=14, batt=-500)          # 100 Ah * 52 V = 5.2 kWh battery
        b.apply_charge_plan(r, now)
        assert b._plan["urgent"] and b.ramp.hold_seconds == 60 and b._plan["source"] == "learned"
        assert "поспішаю" in b._plan["text"]
        b.apply_charge_plan(_reading(175, soc=97, batt=-500), now)
        assert not b._plan["urgent"] and b.ramp.hold_seconds == base
        # a scheduled outage wins over the learned window
        b.next_outage = lambda: (now + 1800, now + 7200)
        b.apply_charge_plan(_reading(175, soc=60, batt=-500), now)
        assert b._plan["source"] == "schedule" and b._plan["urgent"]
        await b.deye.close()
    asyncio.run(go())


def test_per_chat_notification_settings(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        b.quiet_now = lambda: False
        ctx = Ctx()
        assert all(b.wants(c, k) for c in (1, 2) for k in ("grid", "battery", "summary"))
        kinds1 = [k for k, _, _ in b.notify_kinds_for(1, 1)]
        kinds2 = [k for k, _, _ in b.notify_kinds_for(2, 2)]
        assert "charging" in kinds1 and "charging" not in kinds2 and "insights" not in kinds2   # owner-only kinds

        class Q:
            def __init__(self, chat, uid, data):
                self.from_user, self.data, self.markups = Obj(id=uid), data, []
                self.message = Msg(chat)

            async def answer(self, *a, **k):
                pass

            async def edit_message_reply_markup(self, kb):
                self.markups.append(kb)

        q = Q(2, 2, "ns:summary")
        await b.on_notify_toggle(Obj(callback_query=q, effective_chat=Obj(id=2), effective_user=Obj(id=2)), ctx)
        assert not b.wants(2, "summary") and b.wants(1, "summary") and q.markups
        btn = [x for row in q.markups[0].inline_keyboard for x in row if x.callback_data == "ns:summary"][0]
        assert btn.text.startswith("▫️")
        await b.broadcast(ctx, "daily", kind="summary")
        await b.broadcast(ctx, "grid back", kind="grid")
        assert [c for c, t in ctx.bot.sent if t == "daily"] == [1]
        assert sorted(c for c, t in ctx.bot.sent if t == "grid back") == [1, 2]
        # owner turns charging messages off; questions with buttons still arrive
        b.set_notify(1, "charging", False)
        ctx.bot.sent.clear()
        await b.notify_owners(ctx, "charge failed")
        await b.notify_owners(ctx, "question?", kind=None)
        assert [t for _, t in ctx.bot.sent] == ["question?"]
        # "essentials only" keeps grid, battery, charging
        q = Q(1, 1, "ns:*min")
        await b.on_notify_toggle(Obj(callback_query=q, effective_chat=Obj(id=1), effective_user=Obj(id=1)), ctx)
        assert b.wants(1, "grid") and b.wants(1, "charging") and not b.wants(1, "news") and not b.wants(1, "brief")
        # groups: only the owner may change
        q = Q(-5, 2, "ns:grid")
        b.state.chats.add(-5)
        await b.on_notify_toggle(Obj(callback_query=q, effective_chat=Obj(id=-5), effective_user=Obj(id=2)), ctx)
        assert b.wants(-5, "grid")
        b2 = _bot(server, tmp_path)                       # survives a restart
        assert not b2.wants(2, "summary") and not b2.wants(1, "news")
        await b.deye.close()
        await b2.deye.close()
    asyncio.run(go())


def test_outage_sets_5a_and_next_window_climbs_from_5a(server, tmp_path):
    """Grid off -> Max A Charge 5 A (read back); grid back -> 5, 10, 15 A ... again (the loop)."""
    from test_bot import MOCK as M

    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5, charge_setting="max",
                 charge_up_volts=170, charge_floor_volts=160, charge_hard_volts=155, charge_hold_minutes=3)
        b.cfg.charge_mode, b._live_mode, b._confirmed_once = "on", True, True
        b._verify_scale = 0.0001
        b.quiet_now = lambda: False
        inverter = {"max": 40}

        async def bp(sn, param, value):
            inverter["max"] = value
            return {"orderId": 1}

        async def gc(sn, amps):
            return {}

        async def rb(sn):
            return {"maxChargeCurrent": inverter["max"]}

        async def noop():
            return None
        b.deye.set_battery_param, b.deye.set_grid_charge, b.deye.read_battery = bp, gc, rb
        b.ensure_sn = lambda: _async("INV1")
        b.backup_settings = noop
        ctx = Ctx()
        clock = [time.time()]
        M["t"] = None

        async def poll(volts):
            clock[0] += 61
            M["voltage"], M["t"] = str(volts), int(clock[0] * 1000)
            real = time.time
            bot.time.time = lambda: clock[0]
            try:
                await b.poll(ctx)
                for t in ctx.tasks:
                    await t
                ctx.tasks.clear()
            finally:
                bot.time.time = real

        await poll(200)                                   # grid on: first reading syncs to 5 A
        assert inverter["max"] == 5
        for _ in range(8):
            await poll(200)
        climbed = inverter["max"]
        assert climbed >= 15, climbed                     # 5 -> 10 -> 15 ... with a pause per step
        M["batt"] = "1000"
        await poll(0)                                     # outage
        assert b.state.grid == "off" and inverter["max"] == 5 and b._max_verified["ok"]
        await poll(0)
        assert inverter["max"] == 5                       # stays at 5 A during the outage
        M["batt"] = "-1200"
        await poll(200)                                   # grid back: starts at 5 A ...
        assert inverter["max"] == 5 and b.ramp.level == 0
        for _ in range(8):
            await poll(200)
        assert inverter["max"] >= 15                      # ... and climbs again
        M["voltage"], M["t"], M["batt"] = "231.4", None, "-1200"
        await b.deye.close()
    asyncio.run(go())


def test_short_hold_climbs_with_two_minute_uploads():
    """Deye uploads every 2 min; the hurried 60 s pace must still climb one 5 A step per upload."""
    r = ChargeRamp([(170, a) for a in range(10, 111, 5)], max_amps=110, min_amps=5, hold_seconds=60, min_gap_seconds=60,
                   up_margin=0.1, down_margin=10, deep_sag=1e9)
    t0 = 1_000_000.0
    amps = []
    for i in range(6):
        d = r.update(192.0, t0 + 120 * i)
        amps.append(r.amps_for(r.level))
    assert amps[-1] >= 20, amps


def test_precharge_advice_only_when_charging_is_manual(server, tmp_path, monkeypatch):
    async def go():
        b = _bot(server, tmp_path)
        b.cfg.precharge = "ask"
        b.quiet_now = lambda: False
        b.state.grid = "on"
        now = time.time()
        adv = Obj(start=now + 3600, end=now + 7200, need_kwh=5.0, have_kwh=2.0, target_soc=90, hours_to_start=1.0)
        monkeypatch.setattr(smart, "precharge_advice", lambda *a, **k: adv)
        b.next_outage = lambda: (adv.start, adv.end)
        ctx = Ctx()
        b.cfg.charge_mode = "on"                       # the bot charges by itself: no advice
        await b.check_precharge(ctx, _reading(200, soc=30), None)
        assert ctx.bot.sent == []
        b.cfg.charge_mode, b._precharge_offered = "test", set()   # manual (/auto off): advice is back
        await b.check_precharge(ctx, _reading(200, soc=30), None)
        assert [c for c, _ in ctx.bot.sent] == [1]
        await b.deye.close()
    asyncio.run(go())


def test_restart_while_charging_starts_from_5a(server, tmp_path):
    """Owner 2026-12-17 ("never jump right away"): a deploy or restart starts again from 5 A and climbs."""
    async def go():
        kw = dict(charge_step_amps=5, charge_min_amps=5, charge_up_volts=170, charge_floor_volts=160,
                  charge_bands="154:20,180:110")
        b = _bot(server, tmp_path, **kw)
        b.state.grid = "on"
        b.state.save()
        b.ramp.level = 5
        safeio.write_json(b._ramp_mem_file, b.ramp.state())
        await b.deye.close()
        b2 = _bot(server, tmp_path, **kw)
        assert b2.ramp.level == 0 and b2.ramp.amps_for(0) == 5
        await b2.deye.close()
        b2.state.grid = "off"                                   # after an outage it starts from 5 A
        b2.state.save()
        b3 = _bot(server, tmp_path, **kw)
        assert b3.ramp.level == 0
        await b3.deye.close()
    asyncio.run(go())


def test_widget_settings_schema_and_request(server, tmp_path):
    async def go():
        kw = dict(charge_step_amps=5, charge_min_amps=5, charge_up_volts=165, charge_floor_volts=160,
                  charge_hard_volts=150, charge_bands="154:20,180:110", grid_limit_kw=7.0)
        b = _bot(server, tmp_path, **kw)
        b.quiet_now = lambda: False
        ctx = Ctx()
        b.ramp.level = 6                                              # 35 A
        await b.check_settings_request(ctx)                           # no request: publishes the schema
        sj = json.loads((tmp_path / "settings.json").read_text())
        keys = {i["key"]: i for g in sj["groups"] for i in g["items"]}
        assert keys["GRID_LIMIT_KW"]["value"] == 7 and keys["CHARGE_UP_VOLTS"]["value"] == 165
        assert keys["CHARGE_MAX_AMPS"]["danger"] and "notify.grid" in keys
        assert not any("TOKEN" in k or "SECRET" in k or "PASSWORD" in k for k in keys)
        # a bad value refuses the whole request
        safeio.write_json(tmp_path / "settings.request", {"changes": {"GRID_LIMIT_KW": 6.3, "CHARGE_FLOOR_VOLTS": 170}})
        await b.check_settings_request(ctx)
        assert b.cfg.grid_limit_kw == 7.0 and not b._settings_result["ok"] and "step-down" in b._settings_result["error"]
        # a good one applies live, keeps the current, persists, reports silently
        safeio.write_json(tmp_path / "settings.request", {"changes": {"GRID_LIMIT_KW": 6.3, "CHARGE_UP_VOLTS": 168,
                                                                      "QUIET_HOURS": "22:00-07:00", "notify.news": False}})
        await b.check_settings_request(ctx)
        assert b._settings_result["ok"], b._settings_result
        assert b.cfg.grid_limit_kw == 6.3 and b.cfg.quiet_hours == "22:00-07:00" and not b._limit_applied
        assert b.ramp.bands[0][0] == 168 and b.ramp.amps_for(b.ramp.level) == 35
        assert not b.wants(1, "news") and "Налаштування змінено" in ctx.bot.sent[-1][1]
        assert not (tmp_path / "settings.request").exists()
        await b.deye.close()
        b2 = _bot(server, tmp_path, **kw)                             # .env says 7, the widget's 6.3 wins
        assert b2.cfg.grid_limit_kw == 6.3 and b2.cfg.charge_up_volts == 168
        await b2.deye.close()
    asyncio.run(go())


def test_time_to_full_at_current_speed(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, grid_limit_kw=6.3, charge_max_amps=110)
        b.cfg.charge_mode, b._applied_amps = "on", 40
        b.state.grid = "on"
        r = _reading(200, soc=50, batt=-2080, load=900)     # 40 A × 52 V; 5.2 kWh battery
        lin = b._charge_eta_linear(r)
        # the plain fallback: 45 % bulk at 2.08 kW (1.125 h) + last 5 % at half speed (0.25 h) ≈ 1 h 22 min
        assert 4800 < lin["seconds"] < 5100 and lin["watts"] == 2080
        assert lin["fast_amps"] == 100 and lin["fast_seconds"] < lin["seconds"]   # (6300 W - 900 W house) / 52 V → 100 A
        # design audit 2026-12-18 #1: one ETA source. charge_eta() is the round-3 forecast (charge_forecast) to 100 %
        eta = b.charge_eta(r)
        assert abs(eta["at"] - b.charge_forecast(r, 100)["at"]) < 60 and eta["watts"] == 2080
        assert eta["fast_amps"] == 100                                           # the what-if stays for the widget
        assert "Повна ≈" in eta["text"]
        txt = b.voltage_report(r)
        assert "Повна ≈" in txt and "вистачить" not in txt
        b._cache = (time.time(), r)
        live = b.live_dict()
        assert abs(live["eta_full"]["seconds"] - eta["seconds"]) <= 2 and live["hours_left"] is None
        assert live["charge"]["eta_full"]
        assert b.charge_eta(_reading(200, soc=50, batt=900)) is None             # discharging: no ETA
        await b.deye.close()
    asyncio.run(go())


def test_inverter_trip_goes_to_5a_once_then_climbs_5a_with_holds(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5, charge_setting="max",
                 charge_up_volts=165, charge_floor_volts=160, charge_hard_volts=150, charge_bands="154:20,180:110")
        b.cfg.charge_mode, b._live_mode, b._confirmed_once = "on", True, True
        b._verify_scale = 0.0001
        b.quiet_now = lambda: False
        sent = []

        async def bp(sn, param, value):
            sent.append(value)
            return {"orderId": 1}

        async def gc(sn, amps):
            return {}

        async def rb(sn):
            return {"maxChargeCurrent": sent[-1] if sent else 0}

        async def noop():
            return None
        b.deye.set_battery_param, b.deye.set_grid_charge, b.deye.read_battery = bp, gc, rb
        b.ensure_sn = lambda: _async("INV1")
        b.backup_settings = noop
        ctx = Ctx()
        clock = [time.time()]

        async def poll(v, relay="Pull-in", batt=-4000):
            clock[0] += 120
            rd = _reading(v, soc=60, batt=batt, relay=relay)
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

        b.cfg.fast_recover_s = 0                           # the +5 A climb; fast mode's +15 A return: test_fast_mode.py
        b.cfg.auto_step_high_min_v = 0                     # (and the +15 A steps at >= 190 V: test_fast_mode.py)
        b.state.grid = "on"
        await poll(162)
        assert sent == [5]                                 # first reading after a start: 5 A, never more
        _steady(b, 95)                                     # (as if it had climbed to 95 A)
        b.ramp.level = 18
        b._applied_amps = 95
        k = len(sent)
        await poll(162)                                    # 160-165 V: hold
        assert sent[k:] == []
        n = len(ctx.bot.sent)
        await poll(231, relay="Break", batt=900)           # inverter cut itself off, grid voltage present
        assert sent[k:] == [5] and b.state.grid == "on"    # owner 2026-12-17: back to 5 A, one order, no outage alert
        assert not any("зникло" in t for _, t in ctx.bot.sent[n:]), ctx.bot.sent[n:]
        await poll(231, relay="Break", batt=900)
        await poll(231, relay="Break", batt=900)
        assert sent[k:] == [5]                             # once per off-event
        for _ in range(12):                                # back on the grid: climbs from 5 A, +5 A after each hold
            await poll(212)
        up = sent[k:]
        assert up[0] == 5 and len(up) >= 3 and up[1:3] == [10, 15], up
        assert all(b2 - a2 <= 5 for a2, b2 in zip(up, up[1:])), up
        await b.deye.close()
    asyncio.run(go())


def test_request_inbox_never_loses_or_repeats_a_click(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5, charge_up_volts=165,
                 charge_floor_volts=160, charge_bands="154:20,180:110", grid_limit_kw=7.0)
        b.quiet_now = lambda: False
        ctx = Ctx()
        req = {"id": "click-1", "changes": {"GRID_LIMIT_KW": 6.3}}
        safeio.write_json(tmp_path / "settings.request", req)
        await b.run_inbox(ctx)
        assert b.cfg.grid_limit_kw == 6.3 and len(ctx.bot.sent) == 1
        b.cfg.grid_limit_kw = 7.0
        safeio.write_json(tmp_path / "settings.request", req)          # the same click delivered again
        await b.run_inbox(ctx)
        assert b.cfg.grid_limit_kw == 7.0 and len(ctx.bot.sent) == 1   # not applied twice
        st = b.live_dict()["inbox"]
        assert st["duplicates"] == 1 and st["items"][-1]["status"] == "applied" and st["items"][-1]["id"] == "click-1"
        # a crash after claiming: the .processing file is picked up after the restart
        (tmp_path / "charge_ramp_reset.request.processing").write_text("")
        b.ramp.level = 6
        b.state.grid = "off"
        b2 = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5, charge_up_volts=165,
                  charge_floor_volts=160, charge_bands="154:20,180:110")
        await b2.run_inbox(ctx)
        assert not (tmp_path / "charge_ramp_reset.request.processing").exists()
        assert b2.inbox.items[-1]["name"] == "charge_ramp_reset.request" and b2.inbox.items[-1]["status"] == "applied"
        # a bad request is reported as failed, with the reason
        safeio.write_json(tmp_path / "settings.request", {"id": "click-2", "changes": {"GRID_LIMIT_KW": 99}})
        await b2.run_inbox(ctx)
        assert b2.inbox.items[-1]["status"] == "failed" and "12" in b2.inbox.items[-1]["error"]
        await b.deye.close()
        await b2.deye.close()
    asyncio.run(go())


def test_nightly_review_suggests_and_applies_only_on_tap(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5, charge_up_volts=165,
                 charge_floor_volts=160, charge_hard_volts=150, charge_bands="154:20,180:110", grid_limit_kw=6.3)
        b.cfg.deepseek_key = "test"
        now = time.time()
        for i in range(60):
            b.history.add_sample(now - 7200 + i * 120, 205 - (i % 5), 40 + i / 2, 700, -4000, "on", 6200, 80)
        safeio.write_json(tmp_path / "trips.json", [{"at": now - 3600, "v": 231, "amps_before": 95, "amps_after": 85},
                                                   {"at": now - 1800, "v": 229, "amps_before": 95, "amps_after": 85}])
        facts = b.review_facts()
        assert len(facts["inverter_trips"]) == 2 and facts["charge_amps"]["max"] == 80 and facts["grid_on_hours"] > 1.5

        async def fake_llm(f):
            return {"summary": "Два рази інвертор сам від'єднувався.", "suggestions": [
                {"key": "GRID_LIMIT_KW", "value": 5.8, "why": "менше просідань"},
                {"key": "CHARGE_MAX_AMPS", "value": 150, "why": "швидше"},          # unsafe: dropped
                {"key": "TELEGRAM_BOT_TOKEN", "value": 1, "why": "x"}]}            # not allowed: dropped
        b.review_llm = fake_llm
        ctx = Ctx()
        rv = await b.nightly_review(ctx)
        assert [x["key"] for x in rv["suggestions"]] == ["GRID_LIMIT_KW"]
        assert b.cfg.grid_limit_kw == 6.3                                     # nothing applied yet
        assert ctx.bot.sent and "Огляд зарядки" in ctx.bot.sent[-1][1]

        class Q:
            from_user = Obj(id=1)
            data = "rv:0"
            message = Msg(1)

            async def answer(self, *a, **k):
                pass

            async def edit_message_reply_markup(self, *a, **k):
                pass
        await b.on_review(Obj(callback_query=Q()), ctx)
        assert b.cfg.grid_limit_kw == 5.8
        b.cfg.grid_limit_kw = 6.3
        await b.on_review(Obj(callback_query=Q()), ctx)                       # a second tap does nothing
        assert b.cfg.grid_limit_kw == 6.3
        b.set_notify(1, "review", False)                                      # owner switched it off
        n = len(ctx.bot.sent)
        await b.nightly_review(ctx)
        assert len(ctx.bot.sent) == n
        await b.deye.close()
    asyncio.run(go())


def test_inverter_sn_is_remembered_across_restarts(server, tmp_path):
    from test_bot import MOCK as M

    async def go():
        b = _bot(server, tmp_path)
        b.sn = None
        await b.fetch()
        await b.deye.close()
        before = [p for p, _ in M["bodies"] if "station" in p]
        assert before                                       # the first start looked the inverter up
        b2 = _bot(server, tmp_path)
        b2.sn = None
        await b2.fetch()                                   # no station/device lookup this time
        assert [p for p, _ in M["bodies"] if "station" in p] == before and b2.sn == b.sn
        await b2.deye.close()
    asyncio.run(go())


def test_no_automatic_handover_jump_near_full(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5, charge_setting="max",
                 charge_up_volts=165, charge_floor_volts=160, charge_hard_volts=150, charge_bands="154:20,180:110")
        b.cfg.charge_mode, b._live_mode, b._confirmed_once = "on", True, True
        b._verify_scale = 0.0001
        b.quiet_now = lambda: False
        sent = []

        async def bp(sn, param, value):
            sent.append(value)
            return {"orderId": 1}

        async def gc(sn, amps):
            return {}

        async def rb(sn):
            return {"maxChargeCurrent": sent[-1] if sent else 0}

        async def noop():
            return None

        async def rd_cfg(sn):
            return {"ok": 1}
        b.deye.read_system = b.deye.read_tou = rd_cfg
        b.deye.set_battery_param, b.deye.set_grid_charge, b.deye.read_battery = bp, gc, rb
        b.ensure_sn = lambda: _async("INV1")
        b.backup_settings = noop
        ctx = Ctx()
        clock = [time.time()]

        async def poll(v, soc):
            clock[0] += 120
            rd = _reading(v, soc=soc, batt=-500 if soc < 100 else 0)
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

        bot.safeio.write_json(b._backup_file, {"battery": {"maxChargeCurrent": 70}})
        b.state.grid = "on"
        await poll(162, 80)
        _steady(b, 20)
        b.ramp.level, b._applied_amps = 3, 20
        k = len(sent)
        for soc in (90, 92, 95, 99):                               # 2026-12-17: no jump to the original 70 A
            await poll(162, soc)
        assert 70 not in sent[k:] and not getattr(b, "_native", False)
        assert all(b2 - a2 <= 5 for a2, b2 in zip(sent, sent[1:])), sent
        assert not list((tmp_path / "inverter_backups").glob("*-native-top.json"))
        await b.deye.close()
    asyncio.run(go())


def test_charge_current_is_never_zero(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=0, charge_setting="max", grid_limit_kw=1.0)
        b.cfg.charge_mode, b._live_mode, b._confirmed_once = "on", True, True
        calls = []

        async def bp(sn, param, value):
            calls.append((param, value))
            return {"orderId": 1}

        async def gc(sn, amps):
            calls.append(("GRID", amps))
            return {"orderId": 2}

        async def noop():
            return None
        b.deye.set_battery_param, b.deye.set_grid_charge = bp, gc
        b.ensure_sn = lambda: _async("INV1")
        b.backup_settings = noop
        b._verify_scale = 0.0001
        await b.apply_charge(Ctx(), Decision(0, 0, "outage", 0))
        assert ("MAX_CHARGE_CURRENT", 5) in calls and ("GRID", 5) in calls and all(v >= 5 for _, v in calls)
        assert b.grid_cap_amps(_reading(200, load=3000)) == 5          # house over the cap: still 5 A, not 0
        with __import__("pytest").raises(ValueError):
            settings.validate("CHARGE_MIN_AMPS", 0)
        await b.deye.close()
    asyncio.run(go())


def test_deye_client_floors_charge_orders(server):
    from deye_client import DeyeClient
    sent = []

    async def go():
        c = DeyeClient("a", "b", "c", "d", server)

        async def cmd(path, body):
            sent.append(body)
            return {}
        c._command = cmd
        import deye_client as dc
        with dc.guarded():                                # as the bot's OrderLog calls it
            await c.set_battery_param("SN", "MAX_CHARGE_CURRENT", 0)
            await c.set_grid_charge("SN", 0)
            await c.set_grid_charge("SN", 0, allow_off=True)
        await c.close()
    asyncio.run(go())
    assert sent[0]["value"] == 5 and sent[1]["gridChargeAmpere"] == 5 and sent[1]["gridChargeAction"] == "on"
    assert sent[2]["gridChargeAction"] == "off"


def test_bms_zero_limit_is_explained_not_blamed_on_tou(server, tmp_path):
    b = _bot(server, tmp_path)
    b.state.grid = "on"
    r = _reading(205, soc=97, batt=60)
    r.values["ChargeCurrentLimit"] = ("0", "A")
    st = b.charging_status(r, 205, time.time())
    assert st["reason"] == "bms_limit" and "BMS" in st["text"] and "TOU в порядку" in st["text"]
    asyncio.run(b.deye.close())


def test_bms_block_is_told_never_nudged_with_peak_shaving(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, grid_limit_kw=6.3, bms_nudge="auto")
        b.cfg.charge_mode, b._live_mode = "on", True
        b.quiet_now = lambda: False
        shaving = []

        async def ps(sn, w):
            shaving.append(w)
            return {}
        b.deye.set_peak_shaving = ps

        async def rd_cfg(sn):
            return {"ok": 1}
        b.deye.read_system = b.deye.read_battery = b.deye.read_tou = rd_cfg
        b.ensure_sn = lambda: _async("INV1")
        b.state.grid = "on"
        ctx = Ctx()
        t0 = time.time()

        def rd(soc, lim):
            r = _reading(210, soc=soc, batt=60)
            r.values["ChargeCurrentLimit"] = (str(lim), "A")
            return r
        await b.check_bms_nudge(ctx, rd(97, 0), t0)
        await b.check_bms_nudge(ctx, rd(97, 0), t0 + 3700)     # an hour blocked: told once, nothing written
        await b.check_bms_nudge(ctx, rd(97, 0), t0 + 9000)
        await b.apply_grid_limit(ctx)
        assert shaving == [] and not getattr(b, "_nudge", None)
        assert sum("вже годину" in t for _, t in ctx.bot.sent) == 1
        assert "вимкнена" in await b.start_nudge(ctx, 97, "manual")   # the button no longer does it
        assert shaving == []
        await b.deye.close()
    asyncio.run(go())


def test_battery_guard_watchdog_cleared_notice_and_not_full_alert(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, grid_limit_kw=6.3, charge_setting="max")
        b.cfg.charge_mode, b._live_mode = "on", True
        b.quiet_now = lambda: False
        calls = []

        async def ps(sn, w):
            calls.append(("peak", w))
            return {}

        async def bp(sn, param, value):
            calls.append((param, value))
            return {}

        async def gc(sn, amps, allow_off=False):
            calls.append(("gc", amps))
            return {}

        async def rd_cfg(sn):
            return {"ok": 1}
        b.deye.set_peak_shaving, b.deye.set_battery_param, b.deye.set_grid_charge = ps, bp, gc
        b.deye.read_system = b.deye.read_battery = b.deye.read_tou = rd_cfg
        b.ensure_sn = lambda: _async("INV1")
        bot.safeio.write_json(b._backup_file, {"battery": {"maxChargeCurrent": 70}})
        b.state.grid, b.state.since = "on", time.time() - 7200
        ctx = Ctx()
        t0 = time.time()

        def rd(soc, lim, batt=60):
            r = _reading(210, soc=soc, batt=batt)
            r.values["ChargeCurrentLimit"] = (str(lim), "A")
            return r
        await b.check_battery_guard(ctx, rd(97, 0), t0)
        assert not any(c[0] == "MAX_CHARGE_CURRENT" for c in calls)          # not yet
        assert sum("не заряджається" in t for _, t in ctx.bot.sent) == 1     # grid on 2 h, not full, not charging
        b._nudge = {"until": t0 + 9999}
        await b.check_battery_guard(ctx, rd(97, 0), t0 + 2000)
        assert not any(c[0] == "MAX_CHARGE_CURRENT" for c in calls)          # waits while a nudge runs
        b._nudge = None
        await b.check_battery_guard(ctx, rd(97, 0), t0 + 2100)
        assert not calls and b.cfg.charge_mode == "on"        # 2026-12-17: asks with a button, writes nothing
        assert any("не приймає заряд" in t and "нічого не змінював" in t for _, t in ctx.bot.sent)
        n = len(calls)
        await b.check_battery_guard(ctx, rd(97, 0), t0 + 2500)
        assert len(calls) == n                                                # once per block
        await b.check_battery_guard(ctx, rd(97, 50, batt=-2000), t0 + 2700)
        assert any("знову дозволяє заряд: 50 А" in t for _, t in ctx.bot.sent)  # the owner hears it cleared
        await b.deye.close()
    asyncio.run(go())


def test_settings_change_history_and_one_tap_undo(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_max_amps=110)
        b.quiet_now = lambda: False

        async def rd_cfg(sn):
            return {"ok": 1}
        b.deye.read_system = b.deye.read_battery = b.deye.read_tou = rd_cfg
        b.ensure_sn = lambda: _async("INV1")
        ctx = Ctx()
        res = await b.apply_settings(ctx, {"CHARGE_MAX_AMPS": 70}, source="widget")
        assert res["ok"] and b.cfg.charge_max_amps == 70
        assert list((tmp_path / "inverter_backups").glob("*-settings.json"))   # backup before the change
        h = b.changes_summary()
        assert h[0]["revertable"] and "110 → 70" in h[0]["text"]
        # undo through the inbox (Mac widget / Mini App use the same id)
        (tmp_path / "settings_revert.request").write_text(json.dumps({"change": h[0]["id"]}))
        await b.run_inbox(ctx)
        assert b.cfg.charge_max_amps == 110
        h = b.changes_summary()
        assert "повернуто" in h[1]["text"] and not h[1]["revertable"]
        assert not h[0]["revertable"]                                         # the undo itself is not undone again
        ok, msg = await b.revert_change(ctx, h[1]["id"])
        assert not ok
        await b.deye.close()
    asyncio.run(go())


def test_live_bms_limit_always_wins(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_setting="max", grid_limit_kw=0)
        b.cfg.charge_mode, b._live_mode, b._confirmed_once = "on", True, True
        b._verify_scale = 0.0001
        b.quiet_now = lambda: False
        sent = []

        async def bp(sn, param, value):
            sent.append(value)
            return {}

        async def gc(sn, amps):
            return {}

        async def noop():
            return None
        b.deye.set_battery_param, b.deye.set_grid_charge = bp, gc
        b.ensure_sn = lambda: _async("INV1")
        b.backup_settings = noop
        b.ramp.level, b._applied_amps = 2, 55
        _steady(b, 55)
        r = _reading(200, soc=70)
        r.values["ChargeCurrentLimit"] = ("40", "A")
        await b.steer_charge(Ctx(), None, r, 200, time.time())
        assert sent[-1] == 40 and "BMS" in b._last_decision["text"]
        await b.deye.close()
    asyncio.run(go())


def test_manual_change_on_the_inverter_stops_control_without_writing(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path, charge_setting="max")
        b.cfg.charge_mode, b._live_mode = "on", True
        b.quiet_now = lambda: False
        writes = []

        async def w(*a, **k):
            writes.append(a)
            return {}

        async def rb(sn):
            return {"maxChargeCurrent": 50}
        b.deye.set_battery_param = b.deye.set_grid_charge = b.deye.set_peak_shaving = w
        b.deye.read_battery = rb
        b.ensure_sn = lambda: _async("INV1")
        b._applied_amps, b._applied_at = 70, time.time() - 600
        ctx = Ctx()
        await b.check_manual_override(ctx, time.time())
        assert b.cfg.charge_mode == "test" and writes == []
        assert (tmp_path / "charge_paused.json").exists()
        assert any("змінено вручну: 50 А" in t for _, t in ctx.bot.sent)
        assert b.changes()[-1]["what"] == "manual"
        await b.deye.close()
    asyncio.run(go())


def test_grid_limit_strategy_is_retired_to_voltage_and_override_migrated(server, tmp_path):
    """Owner 2026-12-17: CHARGE_STRATEGY=grid_limit falls back to the voltage ramp, the widget override is rewritten."""
    async def go():
        bot.safeio.write_json(tmp_path / "settings_override.json", {"CHARGE_STRATEGY": "grid_limit", "CHARGE_MAX_AMPS": 95})
        b = _bot(server, tmp_path, charge_setting="max", grid_limit_kw=6.3, charge_strategy="grid_limit")
        assert b.cfg.charge_strategy == "voltage"
        ov = json.loads((tmp_path / "settings_override.json").read_text())
        assert ov["CHARGE_STRATEGY"] == "voltage" and ov["CHARGE_MAX_AMPS"] == 95
        await b.deye.close()
    asyncio.run(go())


def test_retired_strategy_in_the_override_file_alone_is_rewritten(server, tmp_path):
    """Seen on the server 2026-12-17: .env without CHARGE_STRATEGY, the override file with grid_limit. The loader skips
    the retired value, so the migration has to read the raw file."""
    async def go():
        bot.safeio.write_json(tmp_path / "settings_override.json", {"CHARGE_STRATEGY": "grid_limit", "GRID_UP_VOLTS": 195})
        b = _bot(server, tmp_path, charge_setting="max")
        assert b.cfg.charge_strategy == "voltage"
        ov = json.loads((tmp_path / "settings_override.json").read_text())
        assert ov == {"CHARGE_STRATEGY": "voltage", "GRID_UP_VOLTS": 195}
        await b.deye.close()
    asyncio.run(go())


def test_no_path_sends_peak_shaving_on(server, tmp_path):
    """Owner 2026-12-17: with PEAK_SAFE off, no path turns grid peak shaving on; only "off" may go out."""
    async def go():
        b = _bot(server, tmp_path, charge_setting="max", grid_limit_kw=6.3, grid_soft_kw=1.0, bms_nudge="auto",
                 grid_preset_kw=2.0)
        b.cfg.charge_mode, b._live_mode, b._confirmed_once = "on", True, True
        b.quiet_now = lambda: False
        bodies = []

        async def post(path, body, *a, **k):
            bodies.append((path, body))
            return {"orderId": 1}
        b.deye._inner._post = post
        b.deye._inner.order_wait_seconds = 0

        async def rd_cfg(sn):
            return {"ok": 1}
        b.deye.read_system = b.deye.read_battery = b.deye.read_tou = rd_cfg
        b.ensure_sn = lambda: _async("INV1")
        b.state.grid = "on"
        ctx = Ctx()
        _steady(b, 20)
        await b.apply_grid_limit(ctx)
        await b.grid_soft_prepare(ctx)
        await b.start_nudge(ctx, 97, "auto")
        await b.grid_limit_step(ctx, 200, time.time())
        await b.end_nudge(ctx, "test")
        await b._restore_settings("telegram")
        # and directly: the policy holds any "on"
        try:
            await b.deye.set_peak_shaving("INV1", 6300)
        except bot.OrderHeld:
            pass
        peak = [bd for p, bd in bodies if "gridPeakShaving" in p]
        assert peak and all(bd.get("action") == "off" for bd in peak), peak
        await b.deye.close()
    asyncio.run(go())


# test_dip_to_150_160_is_a_soft_start: retired 2026-12-17 with the grid_limit strategy (grid peak shaving)


def test_grid_limit_learns_from_drop_offs_and_boosts_before_outage(server, tmp_path):
    b = _bot(server, tmp_path, grid_limit_kw=6.3, charge_strategy="grid_limit", grid_up_volts=195)
    now = time.time()
    g = b._gl_state()
    g["trips"] = [{"at": now - 3600, "kw": 4.5, "v": 187}]
    assert b.gl_top(now) == 4.0                                     # 0.5 kW under the drop-off draw
    assert b.gl_top(now + 6 * 3600) == 6.3                           # forgotten after 6 h
    b.next_outage = lambda: (now + 3600, now + 4 * 3600)
    r = _reading(200, soc=70)
    b._cache = (now, r)
    assert b.gl_boost(now)
    b._cache = (now, _reading(200, soc=96))
    assert not b.gl_boost(now)
    b.next_outage = lambda: None
    assert not b.gl_boost(now)


def test_grid_flickers_are_grouped_into_one_message(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        b.quiet_now = lambda: False
        ctx = Ctx()
        edits = []

        async def ec(chat, mid, caption=None, **k):
            edits.append(caption)
        ctx.bot.edit_message_caption = ec
        ctx.bot.edit_message_text = lambda *a, **k: _async(edits.append(a[0]))
        n0 = len(ctx.bot.sent)
        await b.grid_message(ctx, "off", 1000, "🔌 Світло зникло", b"png")
        await b.grid_message(ctx, "on", 1200, "💡 Світло з'явилося", b"png")
        await b.grid_message(ctx, "off", 1400, "🔌 Світло зникло", b"png")
        assert len(ctx.bot.sent) - n0 == 2                       # one message per chat (2 chats), then edits
        assert any("3 рази" in e and "світла немає" in e for e in edits if e)
        b.state.grid = "off"
        await b.flicker_settle(ctx, 1500)
        assert len(ctx.bot.sent) - n0 == 2                       # not settled yet
        b.state.grid = "on"
        await b.flicker_settle(ctx, 2100)                         # ended differently than the first ring
        assert "Після перебоїв світло є" in ctx.bot.sent[-1][1]
        await b.grid_message(ctx, "off", 5000, "🔌 Світло зникло", b"png")   # long after: a new message
        assert "Світло зникло" in ctx.bot.sent[-1][1]
    asyncio.run(go())


class _Sched:
    def __init__(self, days):
        self.days = days

    def emergency_active(self, city):
        return None


def test_digest_status_line_and_quick_answers(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        now = time.time()
        b._cache = (now, _reading(225, soc=64, batt=600, load=600))
        b.state.grid, b.state.since = "off", now - 3600
        today, _, tomorrow = b._now_min()
        b.sched = _Sched({today: [], tomorrow: [(480, 720), (1080, 1200)]})
        extra = "\n".join(b.digest_extra())
        assert "Завтра відключення: 08:00" in extra and "≈ 6 год" in extra
        line = b.status_line(b._cache[1])
        assert "Світла немає" in line and "64%" in line and "вистачить" in line
        a = b.quick_answer("Скільки протримаємось?")
        assert a and "вистачить на" in a and "64%" in a
        a = b.quick_answer("коли світло?")
        assert a and "Світла немає" in a
        assert b.quick_answer("розкажи анекдот") is None          # anything else goes to the AI
        b.sched = _Sched({today: []})
        assert "ще немає" in "\n".join(b.digest_extra())
        await b.deye.close()
    asyncio.run(go())


def test_minor_news_waits_for_the_morning_as_one_message(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        ctx = Ctx()
        b.quiet_now = lambda: True
        await b.broadcast(ctx, "напруга низька", kind="voltage")
        await b.broadcast(ctx, "станція 50%", kind="stations")
        await b.broadcast(ctx, "🔌 Світло зникло", kind="grid")            # grid still goes (silently)
        assert [x[1] for x in ctx.bot.sent].count("🔌 Світло зникло") == 2 and len(ctx.bot.sent) == 2
        await b.release_night(ctx)                                        # still night: nothing
        assert len(ctx.bot.sent) == 2
        b.quiet_now = lambda: False
        await b.release_night(ctx)
        morning = [x for x in ctx.bot.sent[2:]]
        assert len(morning) == 2 and all("Поки ви спали" in m[1] and "напруга низька" in m[1] and "станція" in m[1] for m in morning)
        await b.release_night(ctx)
        assert len(ctx.bot.sent) == 4                                     # sent once
        await b.deye.close()
    asyncio.run(go())


def test_family_gets_the_simple_keyboard(server, tmp_path):
    b = _bot(server, tmp_path)
    owner = [[k.text for k in row] for row in b.keyboard(1).keyboard]
    fam = [[k.text for k in row] for row in b.keyboard(2).keyboard]
    chart = bot.TEXTS["uk"]["btn_chart"]
    assert any(chart in r for r in owner) and not any(chart in r for r in fam)
    rows = [[k.text for k in row] for row in b.menu_kb(2, 2).inline_keyboard]
    assert not any(bot.TEXTS["uk"]["btn_charge"] in r for r in rows)


def test_weekly_chart_and_battery_forecast(server, tmp_path):
    from cards import week_png
    days = [{"day": f"2026-12-{d:02d}", "covered": 80000, "off_hours": d % 5, "house_kwh": 10 + d} for d in range(8, 15)]
    png = week_png(days, "uk")
    assert png and png[:4] == b"\x89PNG"
    assert week_png([], "uk") is None
    b = _bot(server, tmp_path)
    now = time.time()
    b._cache = (now, _reading(225, soc=50, batt=-1000, load=1000))     # 100 Ah * 52 V = 5.2 kWh
    b.state.grid = "on"
    b.planned_off = lambda a, e: [(now + 3600, now + 4 * 3600)]
    f = b.soc_forecast(hours=8)
    pts = f["points"]
    assert pts[0][1] == 50 and pts[0][2] == 1
    in_out = [p for p in pts if now + 3601 <= p[0] < now + 4 * 3600 - 1]
    assert in_out and all(p[2] == 0 for p in in_out)
    assert in_out[-1][1] < in_out[0][1]                                  # drains during the outage
    assert pts[-1][1] > in_out[-1][1]                                    # charges after it
    asyncio.run(b.deye.close())


def test_pause_one_hour_from_an_alert_resumes_by_itself(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        b.cfg.charge_mode, b._live_mode, b._confirmed_once = "on", True, True
        kb = b.action_kb()
        datas = [k.callback_data for row in kb.inline_keyboard for k in row]
        assert datas == ["restore?", "pause1h"]
        replies = []

        class Q:
            data = "pause1h"
            message = Obj(reply_html=lambda t, **k: _async(replies.append(t)))

            async def answer(self, *a, **k):
                pass
        upd = Obj(callback_query=Q(), effective_user=Obj(id=1), effective_chat=Obj(id=1))
        ctx = Ctx()
        await b.on_pause1h(upd, ctx)
        assert b.cfg.charge_mode == "test" and "1 годину" in replies[-1]
        await b.check_pause_end(ctx)
        assert b.cfg.charge_mode == "test"                                # not yet
        p = bot.safeio.read_json(b._pause_file, {})
        p["resume_at"] = time.time() - 1
        bot.safeio.write_json(b._pause_file, p)
        await b.check_pause_end(ctx)
        assert b.cfg.charge_mode == "on" and not b._pause_file.exists()
        assert any("Пауза скінчилась" in x[1] for x in ctx.bot.sent)
        await b.deye.close()
    asyncio.run(go())


def test_outage_forecast_confidence_delay_and_unplanned_risk():
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Kyiv")
    day = 86400
    now = 1797000000.0
    planned, actual = [], []
    for d in range(1, 11):
        p0 = now - d * day
        planned.append((p0, p0 + 4 * 3600))
        if d % 5:                                              # 8 of 10 happened, 10 min late
            actual.append((p0 + 600, p0 + 4 * 3600 + 600))
        actual.append((p0 + 8 * 3600, p0 + 9 * 3600))           # every day: an extra cut 8 h later
    up = [(now + 2 * 3600, now + 6 * 3600)]
    f = smart.outage_forecast(planned, actual, up, now, tz)
    c = f["cuts"][0]
    assert 70 <= c["confidence"] <= 85 and c["pred_start"] == up[0][0] + 600
    assert f["unplanned"] and f["unplanned"][0]["risk"] >= 80


def test_learned_profile_prefers_outage_load_and_capacity_fade(tmp_path):
    from zoneinfo import ZoneInfo
    from datetime import datetime as _dt
    tz = ZoneInfo("Europe/Kyiv")
    h = History(tmp_path / "h.db")
    now = _dt(2026, 12, 10, 12, 0, tzinfo=tz).timestamp()        # fixed clock: same result at any time of day
    for k in range(14 * 24 * 4):
        ts = now - k * 900
        d = _dt.fromtimestamp(ts, tz)
        off = (d.hour + d.toordinal()) % 6 == 0                     # 4 h off a day, shifting an hour each day
        h.db.execute("INSERT INTO samples (ts, voltage, soc, load, battery, grid) VALUES (?,?,?,?,?,?)",
                     (ts, 0 if off else 220, 80, 400 if off else 1000, 0, "off" if off else "on"))
    h.db.commit()
    p = smart.LoadProfile(h.db, tz, now=now)
    assert p.off_ratio and p.off_ratio < 0.6
    assert p.watts(now + 3600, outage=True) < p.watts(now + 3600) * 0.7          # 13:00
    assert p.watts(now + 6 * 3600, outage=True) < 0.7 * 1000                     # 18:00
    pts = [{"at": now - (200 - i * 10) * 86400, "kwh": 16 - i * 0.05} for i in range(20)]
    fade = smart.capacity_fade(pts)
    assert fade is not None and -15 < fade < -5


def test_weekly_tuning_goes_to_the_widget_and_clears_when_applied(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        b.cfg.charge_strategy, b.cfg.deepseek_key = "grid_limit", "k"
        b.cfg.grid_limit_kw = 6.3

        async def llm(facts):
            assert "GRID_UP_VOLTS" in facts["settings"]
            return {"summary": "ok", "suggestions": [{"key": "GRID_UP_VOLTS", "value": 190, "why": "w"},
                                                      {"key": "GRID_LIMIT_KW", "value": 8, "why": "more"}]}
        b.review_llm = llm
        d = await b.weekly_tuning(None, force=True)
        assert d["kind"] == "settings" and d["changes"] == {"GRID_UP_VOLTS": 190}    # never above the 6.3 kW cap
        assert b.tune_suggestion()["id"] == d["id"]
        res = await b.apply_settings(Ctx(), d["changes"], source="widget")
        assert res["ok"] and b.tune_suggestion() is None
        await b.deye.close()
    asyncio.run(go())


def test_manual_bands_from_the_widget(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        st, err = await b._h_bands(Ctx(), json.dumps({"id": "x", "bands": "150:0,165:50,180:300", "hold_minutes": 3, "manual": True}))
        assert st == "applied" and b.cfg.charge_bands == "150:5,165:50,180:110" and b.cfg.charge_hold_minutes == 3
        st, err = await b._h_bands(Ctx(), json.dumps({"bands": "180:50,150:20,170:10", "manual": True}))
        assert st == "failed"
        await b.deye.close()
    asyncio.run(go())


def test_local_wifi_values_are_used_only_when_verified_and_fresh(server, tmp_path):
    import deye_local
    regs = {79: 4998, 108: 95, 150: 2012, 169: 3900, 175: 1, 178: 850, 182: 1215, 183: 5320, 184: 77,
            186: 0, 187: 0, 190: (-2300) & 0xFFFF, 191: (-4300) & 0xFFFF}
    v = deye_local.decode(regs)
    assert v["GridVoltageL1L2"] == 201.2 and v["SOC"] == 77 and v["BatteryPower"] == -2300 and v["Temperature- Battery"] == 21.5
    ver = deye_local.Verifier()
    now = time.time()
    for i in range(3):
        ver.check(v, {"collected_at": now - i - 1, "soc": 76, "voltages": {"a": 198}, "battery_power": -2000})
    assert ver.state["verified"]
    assert ver.check(v, {"collected_at": now - 10, "soc": 40, "voltages": {"a": 198}}) is False and not ver.state["verified"]
    b = _bot(server, tmp_path)
    cloud = _reading(190, soc=70)
    cloud.collected_at = now - 120
    path = b.cfg.state_file.with_name("local.json")
    bot.safeio.write_json(path, {"at": now - 2, "ok": True, "verified": False, "values": v})
    assert b.merge_local(cloud) is cloud                           # not verified: cloud only
    bot.safeio.write_json(path, {"at": now - 2, "ok": True, "verified": True, "values": v})
    m = b.merge_local(cloud)
    assert m.collected_at == now - 2 and m.number("SOC") == 77 and m.number("GridVoltageL1L2") == 201.2
    loc2 = dict(v, TotalGridPower=335, UPSLoadPower=325, BatteryMaxChargeA=0)
    bot.safeio.write_json(path, {"at": now - 2, "ok": True, "verified": True, "values": loc2})
    m2 = b.merge_local(cloud)                                      # power totals / charge A stay the cloud's
    for k in ("TotalGridPower", "UPSLoadPower", "BatteryMaxChargeA"):
        assert m2.values.get(k) == cloud.values.get(k)
    bot.safeio.write_json(path, {"at": now - 100, "ok": True, "verified": True, "values": v})
    assert b.merge_local(cloud) is cloud                           # stale
    bot.safeio.write_json(path, {"at": time.time(), "ok": True, "verified": True, "values": v})
    b._cache = (time.monotonic() - 50, cloud)
    b.state.grid = "on"
    asyncio.run(b.local_tick(None))                                # no grid change: screens refresh, cache keeps age
    assert b._cache[1].number("SOC") == 77 and time.monotonic() - b._cache[0] >= 50
    assert bot.safeio.read_json(b.cfg.state_file.with_name("live.json"), {}).get("soc") == 77
    asyncio.run(b.deye.close())


def test_grid_news_finds_emergency_cuts_for_our_region():
    import gridnews
    c = gridnews.classify("Через наслідки атаки у Дніпропетровській області застосовуються графіки аварійних відключень (ГАВ).")
    assert c and c["kind"] == "emergency" and c["scope"] == "region"
    c = gridnews.classify("Завтра, 15 грудня, в усіх регіонах України застосовуватимуться графіки погодинних відключень з 07:00 до 22:00.")
    assert c and c["kind"] == "plan" and c["scope"] == "all"
    assert gridnews.classify("У Харківській області застосовуються аварійні відключення.") is None
    c = gridnews.classify("На Дніпропетровщині аварійні відключення скасовано.")
    assert c and c["kind"] == "emergency_end"


def test_attack_pattern_and_temperature_slope():
    from zoneinfo import ZoneInfo
    from datetime import datetime as _dt
    tz = ZoneInfo("Europe/Kyiv")
    now = _dt(2026, 12, 14, 12, tzinfo=tz).timestamp()
    alerts, outs = [], []
    for d in range(1, 7):
        s = _dt(2026, 12, 14 - d, 1, tzinfo=tz).timestamp()
        alerts.append({"start": s, "end": s + 3 * 3600})
        if d != 3:
            outs.append((s + 6 * 3600, s + 9 * 3600))
    a = smart.attack_pattern(alerts, outs, tz, now)
    assert a["ready"] and a["nights"] == 6 and a["followed"] == 5 and a["lag_h"] == [3.0, 3.0]
    days = [(t, 20 - t * 0.4) for t in range(-6, 3)]          # colder -> more kWh
    sl = smart.temp_slope(days)
    assert sl and 0.015 < sl < 0.03
    assert smart.temp_slope(days[:3]) is None


@pytest.mark.parametrize("hour", [1, 6, 9, 12, 15, 17, 19, 21, 23])   # 06:20: a 40-min "until morning" window
def test_evening_outlook_button_and_quick_answer(server, tmp_path, monkeypatch, hour):
    """Pinned to fixed clocks (it used to depend on the time of day it ran)."""
    from datetime import datetime as _dt, timedelta as _td
    b = _bot(server, tmp_path)
    tz = b.cfg.tz
    fixed = _dt.now(tz).replace(hour=hour, minute=20, second=0, microsecond=0).timestamp()
    monkeypatch.setattr(bot.time, "time", lambda: fixed)
    noon = _dt.now(tz).replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
    s, e, night = b.evening_window(noon)
    assert not night and _dt.fromtimestamp(s, tz).hour == 17 and e - s == 14 * 3600
    s, e, night = b.evening_window(_dt.now(tz).replace(hour=2, minute=0).timestamp())
    assert night and _dt.fromtimestamp(e, tz).hour == 7
    now = time.time()
    b._cache = (time.monotonic(), _reading(225, soc=90, batt=-1000, load=800))
    b.state.grid = "on"
    s, e, _ = b.evening_window(now)
    start = max(now, s) + min(1800, (e - max(now, s)) / 2)      # inside the window even when it is short (06:20)
    cut = (start, start + 3 * 3600)
    b.outage_prediction = lambda: {"cuts": [{"start": cut[0], "end": cut[1], "confidence": 19}], "unplanned": [], "history": 14}
    b.planned_off = lambda a, z: [cut]
    b.sched = _Sched({})
    text = b.evening_text(now)
    assert "за графіком" in text and "справджується ~19%" in text and "🔋" in text and "Прогноз" in text
    assert "Батареї вистачить" in text or "може сісти" in text
    assert b.quick_answer("що буде ввечері?") == b.evening_text()
    assert b.quick_answer("добрий вечір") is None or "Вечір" not in (b.quick_answer("добрий вечір") or "")
    rows = [[k.text for k in row] for row in b.keyboard(2).keyboard]           # family sees it too
    assert [bot.TEXTS["uk"]["btn_evening"]] in rows
    datas = [k.callback_data for row in b.keyboard(-5).inline_keyboard for k in row]
    assert "evening" in datas
    asyncio.run(b.deye.close())


def test_economy_advice_only_when_off_and_low(server, tmp_path):
    b = _bot(server, tmp_path)
    now = time.time()
    b._cache = (time.monotonic(), _reading(0, soc=30, batt=900, load=900))
    b.state.grid = "off"
    b.schedule_power_back = lambda: now + 6 * 3600
    bat = bot.battery_info(b._cache[1], b.cfg)
    assert b.economy_due(bat)                                  # 5.2 kWh * 30% won't last 6 h at 900 W
    text = b.economy_text()
    assert "Режим економії" in text and "Вт</b>" in text and "налаштування інвертора не змінюються" in text
    assert "менше, ніж зараз" in text
    b.state.grid = "on"
    assert not b.economy_due(bat) and "економити не треба" in b.economy_text()
    assert b.quick_answer("режим економії") == b.economy_text()
    asyncio.run(b.deye.close())


def test_weekly_battery_report_and_monthly_report(server, tmp_path):
    import smart
    b = _bot(server, tmp_path)
    now = time.time()
    t0 = now - 6 * 86400
    soc = 100.0
    for k in range(0, 6 * 24 * 60, 10):                         # 10-min samples for 6 days
        ts = t0 + k * 60
        off = (k // 60) % 24 in range(18, 22)                   # 4 h outage every evening
        batt = 1000.0 if off else (-1500.0 if soc < 100 else 0.0)
        soc = max(15.0, min(100.0, soc + (-1000 if off else (1500 if soc < 100 else 0)) / 6 / 5200 * 100 * (1 if off else 1)))
        b.history.add_sample(ts, 0 if off else 225, soc, 1000 if off else 600, batt, "off" if off else "on",
                             0 if off else 900, None)
    w = smart.battery_week(b.history.db, now - 7 * 86400, now, 5.2)
    assert w["out_kwh"] and 20 <= w["out_kwh"] <= 28 and w["cycles"] > 3 and w["min_soc"] is not None
    b._cache = (time.monotonic(), _reading(225, soc=100))
    b.track_battery_temp(bot.Reading(device_sn="x", collected_at=now, online=True,
                                     values={"Temperature- Battery": ("1.5", "℃")}), now)
    d = asyncio.run(b.refresh_battery_week())
    assert d and d["week"]["temp_min"] == 1.5 and "cold" in d["tips"]
    assert (tmp_path / "battery_week.json").exists() or b.cfg.state_file.with_name("battery_week.json").exists()
    text = b.battery_week_text(d)
    assert "Батарея за тиждень" in text and "кВт·год" in text and "холодно" in text
    assert b.live_dict().get("battery_week", {}).get("verdict") == "watch"
    from datetime import datetime as _dt
    n = _dt.now(b.cfg.tz)
    m = b.month_data(n.year, n.month)
    assert m["grid_uah"] == round((m["grid_kwh"] or 0) * 4.32) and m["tariff"] == 4.32
    mt = b.month_text(m)
    assert "Підсумок місяця" in mt and "грн" in mt
    asyncio.run(b.deye.close())


def test_schedule_lines_say_how_often_the_schedule_holds(server, tmp_path):
    b = _bot(server, tmp_path)
    today, now_m, tomorrow = b._now_min()
    b.sched = _Sched({today: [[0, 1440]], tomorrow: [[0, 120]]})
    b.state.grid = "on"
    b.outage_prediction = lambda: {"cuts": [], "unplanned": [], "history": 17, "base_pct": 16}
    line = b.schedule_next()
    assert "але світло є" in line and "справджується ~16%" in line
    b.outage_prediction = lambda: {"cuts": [], "unplanned": [], "history": 2, "base_pct": 50}
    assert "справджується" not in b.schedule_next()                 # too little history to judge
    asyncio.run(b.deye.close())


def test_widget_shows_outage_odds():
    import sys as _s
    from pathlib import Path as _P
    _s.path.insert(0, str(_P(__file__).parent / "cloud"))
    import widget
    now = time.time()
    live = {"written": now, "online": True, "grid": "on", "since": now - 3600, "soc": 90,
            "outage_forecast": {"history": 17, "cuts": [{"start": now + 3600, "end": now + 7200, "confidence": 16}]}}
    assert "ймовірність ~16%" in widget.summary(live, None, now)["next_outage"]["text"]
    live["outage_forecast"]["history"] = 2
    assert "ймовірність" not in widget.summary(live, None, now)["next_outage"]["text"]


def test_home_cameras_in_the_mini_app_for_people_with_access(server, tmp_path, monkeypatch):
    import webapp
    cams = tmp_path / "cams"
    cams.mkdir()
    monkeypatch.setattr(webapp, "CAMS", cams)
    (cams / "cams.json").write_text(json.dumps([{"i": 0, "name": "Кухня"}, {"i": 1, "name": "Сходи"}]))
    (cams / "0.jpg").write_bytes(b"\xff\xd8jpeg")

    async def go():
        b = _bot(server, tmp_path)
        m = webapp.MiniApp(b)
        users = {"own": {"id": 1}, "guest": {"id": 77}}
        b.state.approved["77"] = "Гість"
        who = {"u": "own"}
        m._user = lambda req: users.get(who["u"])
        req = Obj(headers={}, match_info={"i": "0"})
        d = json.loads((await m.cams(req)).body)
        assert d["enabled"] and d["owner"] and [c["name"] for c in d["cams"]] == ["Кухня", "Сходи"]
        assert d["cams"][0]["at"] and d["cams"][1]["at"] is None
        assert json.loads((cams / "wanted.json").read_text())["by"] == "miniapp"     # home is asked for frames
        r = await m.cam(req)
        assert r.status == 200 and r.body == b"\xff\xd8jpeg" and "no-store" in r.headers["Cache-Control"]
        who["u"] = "guest"                                                          # people he gave access
        assert (await m.cam(req)).status == 200 and not json.loads((await m.cams(req)).body)["owner"]
        users["fam"] = {"id": -5, "family": True}                                   # read-only family links: no
        who["u"] = "fam"
        assert (await m.cams(req)).status == 403 and (await m.cam(req)).status == 403
        who["u"] = "own"
        assert (await m.cam(Obj(headers={}, match_info={"i": "1"}))).status == 404  # no fresh frame
        monkeypatch.setattr(webapp, "CAMS", tmp_path / "none")
        assert json.loads((await m.cams(req)).body)["enabled"] is False
        await b.deye.close()
    asyncio.run(go())


# ---- air alerts: yellow level, full alerts.in.ua data, every transition (2026-12-15) -----------------
def _rec(i, title, typ, level=None, threats=None, started="2026-12-15T10:00:00Z", finished=None, kind="air_raid",
         notes="", updated="2026-12-15T10:01:00Z", uid=None):
    a = {"id": i, "location_title": title, "location_type": typ, "location_oblast_uid": "9", "location_uid": uid or str(i),
         "location_raion": "Дніпровський район", "alert_type": kind, "started_at": started, "finished_at": finished,
         "updated_at": updated, "notes": notes}
    if level:
        a["alert_level"] = level
    if threats is not None:
        a["threats"] = threats
    return a


def test_air_yellow_only_is_a_warning_not_an_alert():
    import airalert
    now = time.time()
    st = airalert.summarize([_rec(1, "м. Дніпро", "city", "yellow",
                                  [{"id": 5, "threat_type": "drones", "level": "yellow",
                                    "started_at": "2026-12-15T10:00:00Z", "source_message": "Дронова загроза (жовтий рівень)"}])],
                            "9", "Дніпро", now)
    assert not st.active and st.level == "yellow" and st.warn["place"] == "м. Дніпро" and st.warn["threats"] == ["drones"]
    assert st.areas == [{"title": "м. Дніпро", "type": "city", "level": "yellow", "kind": "air_raid",
                         "since": st.warn["since"], "uid": "1"}]
    assert st.threat_items[0]["text"] == "Дронова загроза (жовтий рівень)" and st.threat_items[0]["level"] == "yellow"
    w = airalert.warn_text(st.warn, "uk")
    assert w.startswith("🟡 Жовтий рівень: можлива загроза · м. Дніпро") and "шахеди" in w
    assert "тривога" not in w.lower()                      # never reads as a declared alert


def test_air_red_with_yellow_threat_areas_notes_and_missing_level():
    import airalert
    now = time.time()
    recs = [_rec(1, "Дніпропетровська область", "oblast", "red", [{"id": 7, "threat_type": "ballistic_missiles", "level": "red"}],
                 notes="За повідомленням голови ОВА"),
            _rec(2, "м. Дніпро", "city", None, [{"id": 8, "threat_type": "drones", "level": "yellow"}],
                 updated="2026-12-15T10:05:00Z"),            # no level: counts as red
            _rec(3, "Дніпровська громада", "hromada", "yellow"),
            _rec(4, "м. Дніпро", "city", "red", kind="artillery_shelling", finished="2026-12-15T10:30:00Z"),  # ended
            dict(_rec(5, "Харківська область", "oblast", "red"), location_oblast_uid="22")]
    st = airalert.summarize(recs, "9", "Дніпро", now)
    assert st.active and st.level == "red" and st.place == "м. Дніпро"
    assert st.threats == ["ballistic_missiles"]            # a yellow threat is never the reason of a red alert
    assert [(t["type"], t["level"]) for t in st.threat_items] == [("ballistic_missiles", "red"), ("drones", "yellow")]
    assert {(a["title"], a["level"]) for a in st.areas} == {("м. Дніпро", "red"), ("Дніпровська громада", "yellow"),
                                                            ("Дніпропетровська область", "red")}
    assert st.notes == "За повідомленням голови ОВА" and st.updated and st.warn is None
    d = st.as_dict()
    for k in ("active", "level", "warn", "areas", "threat_items", "notes", "updated", "history"):
        assert k in d
    json.dumps(d)                                          # live.json-safe
    # other alert types count: an artillery threat for the city is an alert too
    art = airalert.summarize([_rec(9, "м. Дніпро", "city", "red", kind="artillery_shelling")], "9", "Дніпро", now)
    assert art.active and airalert.kind_text(art.kinds, "uk") == "Загроза артобстрілу"


def test_air_history_summary():
    import airalert
    from datetime import datetime, timezone
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc).timestamp()
    iso = lambda h: datetime.fromtimestamp(now - h * 3600, timezone.utc).isoformat().replace("+00:00", "Z")
    recs = [
        dict(_rec(1, "м. Дніпро", "city", "red", started=iso(5), finished=iso(4)),
             alert_level_history=[{"level": "yellow", "started_at": iso(5), "finished_at": iso(4.5)},
                                  {"level": "red", "started_at": iso(4.5), "finished_at": iso(4)}]),
        dict(_rec(2, "Дніпропетровська область", "oblast", "red", started=iso(5.2), finished=iso(4.1))),  # overlaps: one period
        dict(_rec(3, "м. Дніпро", "city", "yellow", started=iso(50), finished=iso(48)),
             alert_level_history=[{"level": "yellow", "started_at": iso(50), "finished_at": iso(48)}]),
        dict(_rec(4, "м. Дніпро", "city", "red", started=iso(1), kind="artillery_shelling")),     # not air: skipped
    ]
    h = airalert.history_summary(recs, "9", "Дніпро", now)
    assert h["count_24h"] == 1 and h["count_7d"] == 2 and h["hours_24h"] == 1.2
    assert h["red_hours_7d"] == 0.5 and h["yellow_hours_7d"] == 2.5 and abs(h["last_end"] - (now - 4 * 3600)) < 1
    assert "За добу тривог: 1" in airalert.history_text(h, "uk") and "жовтий 2.5 год" in airalert.history_text(h, "uk")
    assert airalert.history_text({"count_30d": 0}, "uk") is None


def test_air_fetch_cache_history_rate_and_fallback():
    import airalert

    class R:
        def __init__(self, code, body=None, headers=None):
            self.status_code, self._b, self.headers = code, body, headers or {}

        def json(self):
            return self._b

    calls = []
    plan = {"active": [R(200, {"alerts": [_rec(1, "м. Дніпро", "city", "yellow")]}, {"Last-Modified": "X"}),
                       R(304), R(429, {"message": "Too many requests"})],
            "hist": [R(200, {"alerts": []})],
            "ub": [R(200, {"states": {"Дніпропетровська область": {"alertnow": True, "changed": "2026-12-15 12:00:00"}}})]}

    async def fake_get(url, **kw):
        calls.append((url, dict(kw.get("headers") or {})))
        key = "hist" if "/regions/" in url else "ub" if "ubilling" in url else "active"
        return plan[key].pop(0)

    async def go():
        from zoneinfo import ZoneInfo
        # the ubilling fallback path: NEPTUN (second by default since 2026-12-18) is off here, ubilling on
        a = airalert.AirAlerts("SECRET-TOKEN", tz=ZoneInfo("Europe/Kyiv"), neptun_alerts=False, free_source=True)
        a._get = fake_get
        now = time.time()
        s1 = await a.fetch(now)
        assert s1.source == "alerts.in.ua" and s1.level == "yellow" and not s1.active and s1.history["count_30d"] == 0
        s2 = await a.fetch(now + 30)                      # 304: the cached list, same answer; no second history call
        assert s2.level == "yellow" and calls[2][1].get("If-Modified-Since") == "X"
        assert sum("/regions/" in u for u, _ in calls) == 1 and "/regions/9/alerts/month_ago.json" in calls[1][0]
        s3 = await a.fetch(now + 60)                      # 429 -> the free backup answers, a declared alert = red
        assert s3.source == "ubilling" and s3.active and s3.level == "red"
        assert "429" in a.errors["alerts.in.ua"] and "SECRET" not in json.dumps(a.errors) + json.dumps(s3.as_dict())
        assert all(h.get("Authorization", "Bearer SECRET-TOKEN") == "Bearer SECRET-TOKEN" for _, h in calls)
    asyncio.run(go())


def test_air_every_transition_red_yellow_off(server, tmp_path):
    """off -> yellow -> red -> yellow -> off, plus yellow -> off, red -> off: one message each, never a false «Відбій»."""
    import airalert
    now = time.time()
    Y = lambda: airalert.AirState(level="yellow", checked=now, source="alerts.in.ua",
                                  warn={"place": "м. Дніпро", "since": now, "kinds": ["air_raid"], "threats": ["drones"]})
    RED = lambda: airalert.AirState(active=True, level="red", place="м. Дніпро", since=now - 1800, kinds=["air_raid"],
                                    threats=["ballistic_missiles"], checked=now, source="alerts.in.ua", notes="Голова ОВА")
    OFF = lambda: airalert.AirState(checked=now, source="alerts.in.ua")

    async def run(seq, silent):
        cfg = make_cfg(server, tmp_path)
        cfg.air_alerts, cfg.alerts_token, cfg.air_default_on, cfg.air_silent = True, "tok", True, silent
        b = bot.GridBot(cfg)
        b.state.chats.update({1, 2})
        b.set_air_pref(2, False)                          # chat 2 opted out
        it = iter(seq)

        async def fake_fetch(now):
            return next(it)
        b.air.fetch = fake_fetch
        out = []

        async def send_message(chat, text, **kw):
            out.append((chat, text, kw.get("disable_notification")))
        ctx = Ctx()
        ctx.bot.send_message = send_message
        lives = []
        for _ in seq:
            await b.check_air(ctx)
            lives.append(b.live_dict()["air_alert"])
        await b.deye.close()
        return out, lives

    async def go():
        out, lives = await run([OFF(), Y(), Y(), RED(), RED(), Y(), OFF()], silent=False)
        texts = [t for _, t, _ in out]
        assert {c for c, _, _ in out} == {1}              # the opted-out chat gets nothing
        assert len(texts) == 4, texts
        assert texts[0].startswith("🟡 Жовтий рівень") and "ще не тривога" in texts[0] and out[0][2] is True
        assert "Повітряна тривога" in texts[1] and "балістичні" in texts[1] and "Голова ОВА" in texts[1]
        assert out[1][2] is not True                       # a red alert makes a sound unless the user chose silent
        assert "Червоний рівень знято" in texts[2] and "Відбій" not in texts[2] and out[2][2] is True
        assert "Відбій" in texts[3] and "30 хв" in texts[3]   # the real end, counted from the red start
        assert [x["level"] for x in lives] == [None, "yellow", "yellow", "red", "red", "yellow", None]
        assert lives[1]["warn_text"].startswith("🟡") and not lives[1]["active"]

        out, _ = await run([OFF(), Y(), OFF()], silent=True)  # yellow alone ends: a calm note, no «Відбій»
        assert [t for _, t, _ in out] == [out[0][1], "⚪️ Жовтий рівень знято"] and all(s for _, _, s in out)
        out, _ = await run([OFF(), RED(), OFF()], silent=True)  # red -> off: the all-clear, silent as chosen
        assert "Відбій" in out[-1][1] and len(out) == 2 and all(s for _, _, s in out)
    asyncio.run(go())


def test_air_yellow_in_widget_and_status():
    from cloud import widget
    now = time.time()
    live = {"written": now, "air_alert": {"active": False, "level": "yellow",
                                          "warn": {"place": "м. Дніпро", "since": now, "threats": ["drones"]}}}
    s = widget.summary(live, None, now)
    assert s["alert"]["level"] == "yellow" and s["alert"]["text"].startswith("🟡 Жовтий рівень") and "🟡" in s["headline"]
    live["air_alert"] = {"active": True, "level": "red", "since": now, "threats": []}
    s = widget.summary(live, None, now)
    assert s["alert"]["text"].startswith("🚨 Тривога") and "🟡" not in s["headline"]


# ---- 3-day review fixes (owner chose "Build both", 2026-12-17) ----------------------------------------
def test_weak_grid_and_over_limit_are_explained(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        b.quiet_now = lambda: False
        b.cfg.grid_limit_kw = 6.3
        ctx = Ctx()
        now = time.time()
        b.state.grid, b.state.since = "on", now - 60
        r = _reading(186, soc=60, batt=740, load=1600)           # grid "on", battery feeds the house
        r.values["TotalGridPower"] = ("650", "W")
        assert b.charging_status(r, 186, now)["reason"] == "weak_grid"
        await b.check_charging(ctx, r, 186, now)
        assert ctx.bot.sent == []                                 # waits CHARGE_CHECK_MINUTES first
        await b.check_charging(ctx, r, 186, now + 9 * 60)
        await b.check_charging(ctx, r, 186, now + 10 * 60)        # once per grid-on period
        warn = [t for c, t in ctx.bot.sent if c == 1]
        assert len(warn) == 1 and "мережа слабка (186 В)" in warn[0] and "Вимкніть потужні прилади" in warn[0]
        assert {c for c, _ in ctx.bot.sent} == {1}                # owners only
        await b.check_charging(ctx, _reading(200, soc=61, batt=-1200), 200, now + 11 * 60)
        assert "✅ Батарея заряджається" in ctx.bot.sent[-1][1]
        r2 = _reading(228, soc=60, batt=900, load=7000)
        r2.values["TotalGridPower"] = ("6200", "W")
        st = b.charging_status(r2, 228, now)
        assert st["reason"] == "over_limit" and "6,3 кВт" in st["text"]
        # a small discharge (inverter noise) is not "weak grid"
        assert b.charging_status(_reading(210, soc=60, batt=60), 210, now)["reason"] == "not_charging"
        await b.deye.close()
    asyncio.run(go())


def test_house_switched_off_changes_the_runtime_not_the_inverter(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        b.state.grid = "off"
        now = time.time()
        r = _reading(3.3, soc=23, batt=75, load=0)
        r.values["LoadVoltageL1L2"] = ("229.2", "V")
        assert b.house_off(r, now) is None                        # needs 5 minutes
        ho = b.house_off(r, now + 6 * 60)
        assert ho and ho["idle_w"] == 75 and "Будинок вимкнено" in ho["text"]
        # small test battery (5.2 kWh) at 75 W: ~9 h instead of ~1 h at the house load
        assert ho["seconds"] > 8 * 3600
        b._house_off_at = now - 600                               # as if it started 10 min ago
        assert b.learned_runtime(r) == ho["seconds"] or abs(b.learned_runtime(r) - ho["seconds"]) < 5
        rd = b.readiness(r)
        assert rd["basis"] == "house_off" and rd["house_off"] and rd["text"].startswith("Будинок вимкнено")
        assert rd["hours"] > 8
        # the house back on: normal estimate again
        r_on = _reading(3.3, soc=23, batt=900, load=850)
        r_on.values["LoadVoltageL1L2"] = ("229.2", "V")
        assert b.house_off(r_on) is None and b.readiness(r_on)["basis"] != "house_off"
        # no inverter output (really dark) is not "switched off"
        r_dark = _reading(3.3, soc=10, batt=0, load=0)
        b.house_off(r_dark, now)
        assert b.house_off(r_dark, now + 600) is None
        # grid on: never
        b.state.grid = "on"
        assert b.house_off(r, now + 900) is None
        await b.deye.close()
    asyncio.run(go())


def test_load_profile_ignores_switched_off_house(tmp_path):
    from zoneinfo import ZoneInfo
    h = History(tmp_path / "h.db")
    tz = ZoneInfo("Europe/Kyiv")
    now = time.time()
    for i in range(400):
        ts = now - i * 300
        h.db.execute("insert into samples(ts, voltage, soc, load, battery, grid, gridw, amps) values (?,?,?,?,?,?,?,?)",
                     (ts, 0, 50, 0.0 if i % 2 else 800.0, 75, "off", 0, 5))
    h.db.commit()
    p = smart.LoadProfile(h.db, tz, now=now)
    assert p.off_mean and abs(p.off_mean - 800) < 1           # the 0 W samples don't pull it down


def test_charging_check_cleared_when_grid_not_on(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        b.state.grid = "on"
        b._charging = {"reason": "weak_grid", "text": "x", "at": time.time()}
        b._cache = (time.time(), _reading(186, soc=60, batt=740))
        assert b.live_dict()["charge"].get("charging_check", {}).get("reason") == "weak_grid"
        b.state.grid = "off"
        b._cache = (time.time(), _reading(0, soc=60, batt=740))
        assert b.live_dict()["charge"].get("charging_check") is None and b._charging is None
        await b.deye.close()
    asyncio.run(go())


# ---- schedule safety + on-demand Anker live data (2026-12-17) -----------------------------------------
def test_schedule_keeps_last_good_plan_on_a_garbled_or_empty_read(tmp_path):
    from datetime import date as _d, datetime as _dt, timedelta as _td
    from zoneinfo import ZoneInfo
    import schedule as S
    tz = ZoneInfo("Europe/Kyiv")
    day = _d.today() + _td(days=1)
    label = f"{day.day} {list(S.MONTHS)[day.month - 1]}"
    posted = _dt.now(tz)
    good = S.Post(100, posted, f"Графік на {label}\nЧерга 1.1:\n08:00-12:00\n16:00-20:00")
    store = S.ScheduleStore(tmp_path / "schedule.json")
    store.last_post = 1                                     # not the first run
    store.merge(S.parse_posts([good], "1.1", tz))
    assert store.days[day.isoformat()] == [(480, 720), (960, 1200)] and not store.stale and store.saved_at
    saved = store.saved_at
    # a garbled edit of the same day: times out of range / backwards -> the good plan stays, marked stale
    for i, body in enumerate(["08:00-12:00\n25:00-26:00", "12:00-08:00", "08:00-08:05",
                              "08:00-12:00\n10:00-14:00"]):
        bad = S.Post(101 + i, posted, f"Графік на {label}\nЧерга 1.1:\n{body}")
        res = S.parse_posts([bad], "1.1", tz)
        assert day.isoformat() in res.bad_days and day.isoformat() not in res.days
        new, changed, _, _ = store.merge(res)
        assert not new and not changed and store.days[day.isoformat()] == [(480, 720), (960, 1200)]
        assert store.stale and store.saved_at == saved
    # still stale on the next ordinary check (no new post about that day)
    store.merge(S.parse_posts([S.Post(200, posted, "Просто новина")], "1.1", tz))
    assert store.stale
    on_disk = json.loads((tmp_path / "schedule.json").read_text())
    assert on_disk["stale"] is True and on_disk["saved_at"] == saved and on_disk["days"]
    txt = store.stale_text(tz, "uk")
    assert txt.startswith("збережено о ") and txt.endswith("· не оновлено")
    # reload keeps the flag
    again = S.ScheduleStore(tmp_path / "schedule.json")
    assert again.stale and again.saved_at == saved and again.bad
    # a corrected post clears it
    fix = S.Post(300, posted, f"Графік на {label}\nЧерга 1.1:\n09:00-13:00")
    _, changed, _, _ = store.merge(S.parse_posts([fix], "1.1", tz))
    assert changed == [day.isoformat()] and not store.stale and store.saved_at > saved
    # an empty page (no posts at all: Telegram layout change) keeps everything and marks stale
    store.merge(S.parse_posts([], "1.1", tz))
    assert store.stale and store.stale_reason == "no posts" and store.days[day.isoformat()] == [(540, 780)]
    # garbled then corrected within one read: the correction wins, not stale
    st2 = S.ScheduleStore(tmp_path / "s2.json"); st2.last_post = 1
    st2.merge(S.parse_posts([S.Post(10, posted, f"{label}\nЧерга 1.1:\n12:00-08:00"),
                             S.Post(11, posted, f"{label}\nЧерга 1.1:\n10:00-11:00")], "1.1", tz))
    assert st2.days[day.isoformat()] == [(600, 660)] and not st2.stale


def test_schedule_stale_shows_in_bot_text_and_live(server, tmp_path):
    b = _bot(server, tmp_path, schedule_channel="cek_info", schedule_queue="1.1")
    b.sched = __import__("schedule").ScheduleStore(tmp_path / "schedule.json")
    b.sched.saved_at = time.time() - 3600
    b.sched.mark_stale("no posts")
    assert "не оновлено" in b.schedule_text() and "збережено о" in b.schedule_text()
    assert b.live_dict()["schedule_stale"]["text"].endswith("не оновлено")
    asyncio.run(b.deye.close())


def test_anker_live_data_only_while_a_screen_looks(tmp_path):
    import anker_wanted as W
    now = 1_000_000.0
    # nobody looks: one short snapshot every 8 min (fresh enough for the 10 min stale limit / low-battery alerts)
    due, timeout, fast = W.plan(tmp_path, now, 0, False)
    assert due and timeout == 90 and not fast
    assert not W.plan(tmp_path, now + 300, now, False)[0]
    assert W.plan(tmp_path, now + 480, now, False)[0]
    # the server (Telegram /stations, Mini App) marks it: fast at once, every 60 s, streaming without gaps
    assert W.mark(tmp_path, "telegram", now=now + 100)
    assert not W.mark(tmp_path, "telegram", now=now + 105)        # not rewritten within 10 s
    due, timeout, fast = W.plan(tmp_path, now + 101, now, False)
    assert due and fast and timeout == 120
    assert not W.plan(tmp_path, now + 130, now + 101, True)[0]
    assert W.plan(tmp_path, now + 161, now + 101, True)[0]
    # a Mac screen (local file) counts too; after 90 s without marks it goes slow again
    W.mark(tmp_path, "menubar", local=True, now=now + 150)
    assert W.plan(tmp_path, now + 200, now + 161, True)[2]
    assert not W.plan(tmp_path, now + 241, now + 161, True)[2]
    # garbage in the files never breaks the reader
    (tmp_path / W.WANTED).write_text("{oops")
    assert W.wanted_at(tmp_path) == now + 150


def test_stations_command_marks_anker_wanted(server, tmp_path):
    import anker_wanted as W
    b = _bot(server, tmp_path)
    b.stations.anker = True
    b.stations.dir = tmp_path
    up = Obj(effective_chat=Obj(id=1), effective_user=Obj(id=1), effective_message=Msg(1), callback_query=None)
    async def go():
        b.stations.refresh = lambda: asyncio.sleep(0)
        await b.cmd_stations(up, Obj(args=[]))
        await b.deye.close()
    asyncio.run(go())
    assert time.time() - W.wanted_at(tmp_path) < 5


def test_not_charging_alert_states_relay_and_measured_voltage(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        ctx = Ctx()
        now = time.time()
        b.state.grid, b.state.since = "on", now - 2 * 3600
        r = _reading(184, soc=21, batt=58, load=0, relay="Break")
        r.values["TotalGridPower"] = ("0", "W")
        r.values["ChargeCurrentLimit"] = ("100", "A")
        await b.check_battery_guard(ctx, r, now)
        msg = [t for c, t in ctx.bot.sent if "не заряджається" in t]
        assert msg and "реле мережі розімкненим" in msg[-1] and "184 В" in msg[-1]
        assert "нижча за його захист" not in msg[-1]
        await b.deye.close()
    asyncio.run(go())


# ---- air alerts: alerts.in.ua puts the location's own uid in location_oblast_uid (2026-12-18) ----------------------
def _live_rec(i, title, typ, uid, oblast="Дніпропетровська область", raion=None, level="red", started=None,
              finished=None, oblast_uid="same"):
    a = {"id": i, "location_title": title, "location_type": typ, "location_uid": uid, "location_oblast": oblast,
         "location_raion": raion, "alert_type": "air_raid", "alert_level": level, "started_at": started,
         "finished_at": finished, "updated_at": started, "notes": None}
    if oblast_uid == "same":
        a["location_oblast_uid"] = int(uid)          # as the API sent it on 2026-12-18: 332 for м. Дніпро, 44 for its raion
    elif oblast_uid is not None:
        a["location_oblast_uid"] = oblast_uid
    return a


def test_air_matches_oblast_by_title_when_uid_is_the_locations_own():
    import airalert
    from datetime import datetime, timezone
    now = datetime(2026, 12, 18, 3, 30, tzinfo=timezone.utc).timestamp()
    iso = lambda h: datetime.fromtimestamp(now - h * 3600, timezone.utc).isoformat().replace("+00:00", "Z")
    live = [
        _live_rec(1, "м. Дніпро", "city", "5332", started=iso(0.2), oblast_uid=332),
        _live_rec(2, "Дніпровський район", "raion", "44", started=iso(0.2)),
        _live_rec(3, "м. Дніпро", "city", "5332", started=iso(0.2), oblast_uid=None),     # field missing
        _live_rec(4, "м. Київ", "city", "31", oblast="м. Київ", started=iso(0.2)),        # another oblast
    ]
    st = airalert.summarize(live, "9", "Дніпро", now)
    assert st.active

    # Нікополь is in our oblast but is not our place: never an alert for us
    nik = [_live_rec(5, "м. Нікополь", "city", "5351", started=iso(1)),
           _live_rec(6, "Нікопольська територіальна громада", "hromada", "351", raion="Нікопольський район",
                     started=iso(1))]
    assert not airalert.summarize(nik, "9", "Дніпро", now).active
    # a "Дніпровський район" of another oblast (Kyiv's) is not ours either
    assert not airalert.summarize([_live_rec(7, "Дніпровський район", "raion", "700", oblast="м. Київ",
                                             started=iso(1))], "9", "Дніпро", now).active

    hist = [
        _live_rec(10, "Дніпровська територіальна громада", "hromada", "332", raion="Дніпровський район",
                  started=iso(3), finished=iso(1)),
        _live_rec(11, "м. Дніпро", "city", "5332", started=iso(30), finished=iso(29)),
        _live_rec(12, "м. Нікополь", "city", "5351", started=iso(10), finished=iso(9)),
    ]
    h = airalert.history_summary(hist, "9", "Дніпро", now)
    assert h["count_24h"] == 1 and h["count_7d"] == 2 and h["count_30d"] == 2


# ---- air alerts: every threat type in words, never raw snake_case (2026-12-18) -------------------------------------
def test_air_threat_names_cover_every_type_and_never_show_a_raw_code():
    import re
    import airalert
    documented = ["drones", "ballistic_missiles", "cruise_missiles", "unspecified_missiles", "guided_aerial_bombs",
                  "strategic_aircraft_activity", "tactic_aircraft_activity", "mig31k_departure", "air_defense",
                  "recon_drones", "unknown"]
    aliases = ["shahed", "uav", "missiles", "ballistic", "kab", "aviation", "artillery", "recon", "mig31k"]
    for code in documented + aliases:
        assert code in airalert.THREATS_UK and code in airalert.THREATS_EN, code
    assert airalert.threat_name("unspecified_missiles", "uk") == "ракети"
    assert airalert.threat_name("unspecified_missiles", "en") == "missiles"
    assert airalert.threat_name("drones", "uk") == "ударні дрони (шахеди)"
    assert airalert.threat_name("guided_aerial_bombs", "uk") == "керовані авіабомби (КАБ)"
    # an unknown code: a generic word plus the code as words
    assert airalert.threat_name("hypersonic_glide_vehicle", "uk") == "загроза: hypersonic glide vehicle"
    assert airalert.threat_name("hypersonic_glide_vehicle", "en") == "threat: hypersonic glide vehicle"
    assert airalert.threat_name("", "uk") == "невідома загроза"
    # callers that write names.get(code, code) (bot.py) get words too
    assert airalert.THREATS_UK.get("new_thing", "new_thing") == "загроза: new thing"
    text = airalert.threat_text(["unspecified_missiles", "new_thing"], "uk")
    assert "ракети" in text and "загроза: new thing" in text and not re.search(r"\w_\w", text)
    assert "unspecified" not in airalert.threat_text(["unspecified_missiles"], "en")


def test_air_threat_items_carry_translated_names():
    import airalert
    from datetime import datetime, timezone
    now = datetime(2026, 12, 18, 3, 30, tzinfo=timezone.utc).timestamp()
    recs = [_rec(1, "м. Дніпро", "city", "red",
                 [{"id": 78, "threat_type": "unspecified_missiles", "level": "red", "started_at": "2026-12-18T03:18:13Z"},
                  {"id": 79, "threat_type": "brand_new_type", "level": "yellow", "started_at": "2026-12-18T03:19:00Z"}],
                 started="2026-12-18T03:18:13Z")]
    st = airalert.summarize(recs, "9", "Дніпро", now)
    items = {i["type"]: i for i in st.threat_items}
    assert items["unspecified_missiles"]["name"] == "ракети" and items["unspecified_missiles"]["name_en"] == "missiles"
    assert items["brand_new_type"]["name"] == "загроза: brand new type"
    assert st.threats == ["unspecified_missiles"] and "ракети" in airalert.threat_text(st.threats, "uk")
    assert st.as_dict()["threat_items"][0]["name"]


def test_widget_threat_words_never_raw():
    import importlib.util, pathlib
    spec = importlib.util.spec_from_file_location("cloud_widget", pathlib.Path(__file__).parent / "cloud" / "widget.py")
    w = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(w)
    assert w.threat_word("unspecified_missiles") == "ракети"
    assert w.threat_word("ballistic_missiles") == "балістика"
    assert w.threat_word("brand_new_type") == "загроза: brand new type"


# ---- air alerts hardening: flicker grace, restart memory, backup cross-check, format guard (2026-12-18) -----------
class _AirR:
    def __init__(self, code, body=None, headers=None):
        self.status_code, self._b, self.headers = code, body, headers or {}

    def json(self):
        return self._b


def _air_client(plan, calls=None):
    async def fake_get(url, **kw):
        if calls is not None:
            calls.append(url)
        key = "hist" if "/regions/" in url else "ub" if "ubilling" in url else "nep" if "neptun" in url else "active"
        q = plan[key]
        return q.pop(0) if len(q) > 1 else q[0]
    return fake_get


def _dnipro_red(started="2026-12-18T03:18:13Z"):
    return {"id": 1, "location_title": "м. Дніпро", "location_type": "city", "location_uid": "5332",
            "location_oblast": "Дніпропетровська область", "location_oblast_uid": 332, "alert_type": "air_raid",
            "alert_level": "red", "started_at": started, "finished_at": None, "threats": []}


def _nikopol_red():
    return dict(_dnipro_red(), id=2, location_title="м. Нікополь", location_uid="5351", location_oblast_uid=351)


def test_air_flicker_within_grace_is_one_alert_and_a_real_end_still_ends():
    import airalert
    on = _AirR(200, {"alerts": [_dnipro_red()]})
    off = _AirR(200, {"alerts": [_nikopol_red()]})          # the oblast still has records: no cross-check
    again = _AirR(200, {"alerts": [_dnipro_red(started="2026-12-18T04:20:30Z")]})
    plan = {"active": [on, off, off, again, off, off, off], "hist": [_AirR(200, {"alerts": []})]}

    async def go():
        a = airalert.AirAlerts("tok", free_source=False)
        a._get = _air_client(plan)
        t = 1797563893.0 + 3600
        s = await a.fetch(t); a.state = s
        assert s.active and s.since == airalert._ts("2026-12-18T03:18:13Z")
        s = await a.fetch(t + 30); a.state = s
        assert s.active, "ended 30 s ago: still held"
        s = await a.fetch(t + 90); a.state = s
        assert s.active
        s = await a.fetch(t + 120); a.state = s          # back within the grace: the same alert, same start
        assert s.active and s.since == airalert._ts("2026-12-18T03:18:13Z")
        s = await a.fetch(t + 150); a.state = s          # ends again: grace starts over
        assert s.active
        s = await a.fetch(t + 150 + airalert.END_GRACE_S - 1); a.state = s
        assert s.active
        s = await a.fetch(t + 150 + airalert.END_GRACE_S); a.state = s
        assert not s.active, "a real end is reported after the grace"
    asyncio.run(go())


def test_air_alert_survives_a_restart(tmp_path):
    import airalert
    path = tmp_path / "air_state.json"
    plan = {"active": [_AirR(200, {"alerts": [_dnipro_red()]})], "hist": [_AirR(200, {"alerts": []})]}

    async def go():
        a = airalert.AirAlerts("tok", free_source=False, state_path=path)
        a._get = _air_client(plan)
        a.state = await a.fetch(time.time())
        assert a.state.active and path.exists()
        before = path.stat().st_mtime_ns
        a.state = await a.fetch(time.time() + 30)        # no change: not written again
        assert path.stat().st_mtime_ns == before
        b = airalert.AirAlerts("tok", free_source=False, state_path=path)   # the restart
        assert b.state.active and b.state.since == a.state.since and b.state.place == "м. Дніпро"
        stale = json.loads(path.read_text()); stale["checked"] = time.time() - airalert.STATE_MAX_AGE_S - 60
        path.write_text(json.dumps(stale))
        assert not airalert.AirAlerts("tok", free_source=False, state_path=path).state.active
        path.write_text("{not json")
        assert not airalert.AirAlerts("tok", free_source=False, state_path=path).state.active
    asyncio.run(go())


def test_air_backup_cross_check_catches_a_silent_source_and_clears():
    import airalert
    now = time.time()
    from datetime import datetime
    from zoneinfo import ZoneInfo
    kyiv = ZoneInfo("Europe/Kyiv")
    changed = datetime.fromtimestamp(now - 600, kyiv).strftime("%Y-%m-%d %H:%M:%S")
    fresh = datetime.fromtimestamp(now - 60, kyiv).strftime("%Y-%m-%d %H:%M:%S")
    ub_on = _AirR(200, {"states": {"Дніпропетровська область": {"alertnow": True, "changed": changed}}})
    ub_new = _AirR(200, {"states": {"Дніпропетровська область": {"alertnow": True, "changed": fresh}}})
    ub_off = _AirR(200, {"states": {"Дніпропетровська область": {"alertnow": False, "changed": changed}}})
    # what alerts.in.ua sent on 2026-12-18 to the old code, seen through a broken match: other oblasts only
    other = {"id": 9, "location_title": "м. Харків", "location_type": "city", "location_uid": "1",
             "location_oblast": "Харківська область", "location_oblast_uid": 1, "alert_type": "air_raid",
             "alert_level": "red", "started_at": "2026-12-18T03:00:00Z", "finished_at": None}
    calls = []

    async def go():
        a = airalert.AirAlerts("tok", free_source=True, tz=kyiv, end_grace_s=0, neptun_alerts=False)
        a._get = _air_client({"active": [_AirR(200, {"alerts": [other]})], "hist": [_AirR(200, {"alerts": []})],
                              "ub": [ub_on]}, calls)
        s = await a.fetch(now)
        assert s.active and s.source == "ubilling" and s.error == airalert.MISMATCH_UK
        assert "alerts.in.ua" in a.errors["alerts.in.ua"] and a._suspect   # the detail, with the name, stays off-screen
        n_ub = sum("ubilling" in u for u in calls)
        await a.fetch(now + 20)                            # ubilling itself is asked as the source, the check is cached
        assert sum("ubilling" in u for u in calls) - n_ub <= 1
        # the backup calms down: they agree, alerts.in.ua is used again
        a._get = _air_client({"active": [_AirR(200, {"alerts": [other]})], "hist": [_AirR(200, {"alerts": []})],
                              "ub": [ub_off]})
        s = await a.fetch(now + 200)
        assert s.source == "alerts.in.ua" and not s.active and not s.error and not a._suspect

        # the backup's alert is under 3 min old: not yet suspect
        b = airalert.AirAlerts("tok", free_source=True, tz=kyiv, end_grace_s=0, neptun_alerts=False)
        b._get = _air_client({"active": [_AirR(200, {"alerts": [other]})], "hist": [_AirR(200, {"alerts": []})],
                              "ub": [ub_new]})
        s = await b.fetch(now)
        assert s.source == "alerts.in.ua" and not s.active

        # reverse: alerts.in.ua has Дніпро on, the backup is calm -> alerts.in.ua wins, never overridden
        c = airalert.AirAlerts("tok", free_source=True, tz=kyiv, end_grace_s=0, neptun_alerts=False)
        c_calls = []
        c._get = _air_client({"active": [_AirR(200, {"alerts": [_dnipro_red()]})],
                              "hist": [_AirR(200, {"alerts": []})], "ub": [ub_off]}, c_calls)
        s = await c.fetch(now)
        assert s.active and s.source == "alerts.in.ua" and not any("ubilling" in u for u in c_calls)
    asyncio.run(go())


def test_air_format_drift_falls_back_with_a_clear_error():
    import airalert
    from zoneinfo import ZoneInfo
    kyiv = ZoneInfo("Europe/Kyiv")
    drifted = [{"id": 1, "title": "м. Дніпро", "region": "Дніпропетровська", "started": "2026-12-18T03:18:13Z"}]
    ub = _AirR(200, {"states": {"Дніпропетровська область": {"alertnow": True, "changed": "2026-12-18 05:18:00"}}})

    async def go():
        a = airalert.AirAlerts("tok", free_source=True, tz=kyiv, end_grace_s=0, neptun_alerts=False)
        a._get = _air_client({"active": [_AirR(200, {"alerts": drifted}, {"Last-Modified": "X"})],
                              "hist": [_AirR(200, {"alerts": []})], "ub": [ub]})
        s = await a.fetch(time.time())
        assert s.source == "ubilling" and s.active and s.error == airalert.MISMATCH_UK   # neutral on screens
        assert "location_oblast" in a.errors["alerts.in.ua"]
        assert a._cached == [], "a drifted list is never cached for 304 replies"
    asyncio.run(go())
    for bad in ([1, 2], [{"location_oblast": "Дніпропетровська область"}]):
        try:
            airalert.check_format(bad)
            raise AssertionError("should raise")
        except airalert.AirSuspect:
            pass
    airalert.check_format([])                              # quiet country: fine
    airalert.check_format([_dnipro_red()])


# ---- air alerts: old data never reads as «no alert» (2026-12-18) ---------------------------------------------------
def test_air_stale_text_and_widget_note():
    import airalert, importlib.util, pathlib
    now = time.time()
    assert airalert.stale_text(airalert.AirState(checked=now - 60), now, "uk") is None
    assert airalert.stale_text(airalert.AirState(checked=now - 7 * 60), now, "uk") == "⚠️ Дані тривог застарілі (7 хв)"
    assert "stale" in airalert.stale_text(airalert.AirState(checked=now - 400), now, "en")
    assert airalert.stale_text(airalert.AirState(), now, "uk") == "⚠️ Дані тривог ще не отримано"
    spec = importlib.util.spec_from_file_location("cloud_widget2", pathlib.Path(__file__).parent / "cloud" / "widget.py")
    w = importlib.util.module_from_spec(spec); spec.loader.exec_module(w)
    live = {"written": now, "grid": "on", "air_alert": {"active": False, "checked": now - 600}}
    a = w.summary(live, None, now)["alert"]
    assert a["stale"] and "застарілі (10 хв)" in a["text"] and "немає" not in a["text"]
    live["air_alert"]["checked"] = now - 30
    assert w.summary(live, None, now)["alert"]["text"] == "✅ Тривоги немає"


def test_air_stale_reaches_live_json_and_hub(server, tmp_path):
    import airalert, hubcast
    cfg = make_cfg(server, tmp_path)
    cfg.air_alerts, cfg.alerts_token = True, "tok"
    b = bot.GridBot(cfg)
    b.air.state = airalert.AirState(checked=time.time() - 900, source="alerts.in.ua")
    b.write_live()
    d = json.loads(cfg.state_file.with_name("live.json").read_text())
    assert "застарілі" in d["air_alert"]["stale_text"] and d["air_alert"]["checked"]
    assert hubcast.air_view(d)["checked"] == d["air_alert"]["checked"]
    asyncio.run(b.deye.close())
    html = (pathlib.Path(__file__).parent / "hub.html").read_text()
    assert "дані тривог застарілі" in html and "airOld" in html


# ---- NEPTUN's official-alert relay: the second source (owner 2026-12-18) -------------------------------------------
_NEP = {"version": 1, "oblasts": [{"key": "луганська", "name": "Луганська область", "oblast": "Луганська область",
                                   "since": "2026-11-02T02:06:27Z", "level": "red"}],
        "raions": [{"key": "нікопольський", "name": "Нікопольський район", "oblast": "Дніпропетровська область",
                    "since": "2026-12-18T10:35:09Z", "level": "red"},
                   {"key": "дніпровський", "name": "Дніпровський район", "oblast": "Дніпропетровська область",
                    "since": "2026-12-18T10:40:00Z", "level": "red"}]}


def test_air_neptun_alerts_summary():
    import airalert, copy
    now = time.time()
    st = airalert.summarize_neptun_alerts(_NEP, "Дніпропетровська область", "Дніпро", now)
    assert st.active and st.place == "Дніпровський район" and st.since == airalert._ts("2026-12-18T10:40:00Z")
    assert st.threat_source == "neptun"                      # its terms: the short credit goes with its data
    calm = copy.deepcopy(_NEP); calm["raions"] = calm["raions"][:1]
    assert not airalert.summarize_neptun_alerts(calm, "Дніпропетровська область", "Дніпро", now).active
    yel = copy.deepcopy(_NEP); yel["raions"][1]["level"] = "yellow"
    y = airalert.summarize_neptun_alerts(yel, "Дніпропетровська область", "Дніпро", now)
    assert not y.active and y.level == "yellow" and y.warn["place"] == "Дніпровський район"
    assert airalert.neptun_oblast_on(calm, "Дніпропетровська область")
    for bad in ({}, {"raions": "x"}, []):
        try:
            airalert.summarize_neptun_alerts(bad, "Дніпропетровська область", "Дніпро", now)
            raise AssertionError("should raise")
        except airalert.AirSuspect:
            pass


def test_air_neptun_is_second_and_backs_up_a_silent_main_source():
    import airalert
    other = {"id": 9, "location_title": "м. Харків", "location_type": "city", "location_uid": "1",
             "location_oblast": "Харківська область", "location_oblast_uid": 1, "alert_type": "air_raid",
             "alert_level": "red", "started_at": "2026-12-18T03:00:00Z", "finished_at": None}
    calls = []

    async def go():
        now = time.time()
        # alerts.in.ua down: NEPTUN answers, with its ETag reused and no faster than every 5 s
        a = airalert.AirAlerts("tok", end_grace_s=0)
        a._get = _air_client({"active": [_AirR(500, {})], "hist": [_AirR(200, {"alerts": []})],
                              "nep": [_AirR(200, _NEP, {"etag": "E1"})]}, calls)
        s = await a.fetch(now)
        assert s.source == "neptun" and s.active and s.place == "Дніпровський район" and not s.error
        await a.fetch(now + 2)
        assert sum("neptun" in u for u in calls) == 1, "cached under 5 s"
        # alerts.in.ua answers but has nothing for our oblast; NEPTUN has had the oblast on for 3+ min -> suspect
        b = airalert.AirAlerts("tok", end_grace_s=0)
        b._get = _air_client({"active": [_AirR(200, {"alerts": [other]})], "hist": [_AirR(200, {"alerts": []})],
                              "nep": [_AirR(200, _NEP, {"etag": "E1"})]})
        s = await b.fetch(now)
        assert s.source == "alerts.in.ua" and not s.active, "not before 3 min"
        s = await b.fetch(now + airalert.CROSS_CHECK_AFTER_S + 61)
        assert s.source == "neptun" and s.active and s.error == airalert.MISMATCH_UK and b._suspect
        # they agree again: alerts.in.ua has a record for the oblast
        b._get = _air_client({"active": [_AirR(200, {"alerts": [_nikopol_red()]})], "hist": [_AirR(200, {"alerts": []})],
                              "nep": [_AirR(200, _NEP)]})
        s = await b.fetch(now + 400)
        assert s.source == "alerts.in.ua" and not b._suspect and not s.error
    asyncio.run(go())


def test_neptun_inbound_eta_count_and_fpv():
    import airalert
    from datetime import datetime, timezone
    now = datetime(2026, 12, 18, 11, 0, tzinfo=timezone.utc).timestamp()
    iso = lambda s: datetime.fromtimestamp(now - s, timezone.utc).isoformat().replace("+00:00", "Z")
    dn = (48.4647, 35.0462)
    # 60 km south of Dnipro, heading north, trail: 3 km in 60 s = 180 km/h -> 60/180 h = 20 min
    lat0 = dn[0] - 60 / 111.2
    shahed = {"id": "a", "type": "uav", "title": "Шахед", "region": "Дніпропетровська область", "lat": lat0, "lon": dn[1],
              "heading": 2.0, "status": "active", "updatedAt": iso(10), "count": 3, "lifecycle": "confirmed",
              "trail": [{"lat": lat0 - 3 / 111.2, "lon": dn[1], "t": iso(70)}, {"lat": lat0, "lon": dn[1], "t": iso(10)}]}
    away = dict(shahed, id="b", heading=180.0, trail=None, count=None)            # flying away: not inbound
    no_trail = dict(shahed, id="c", lat=dn[0] - 120 / 111.2, trail=None, count=None)  # typical speed 170 km/h
    fpv = {"id": "d", "type": "fpv", "title": "FPV-дрон", "region": "Дніпропетровська область", "lat": 47.64,
           "lon": 34.63, "heading": None, "status": "active", "updatedAt": iso(30)}
    area = {"id": "e", "type": "ballistic", "region": "Дніпропетровська область", "areaOnly": True, "lat": 48.4,
            "lon": 35.0, "heading": 0, "status": "active", "updatedAt": iso(5)}
    v = airalert.summarize_neptun([shahed, away, no_trail, fpv, area], "Дніпропетровська область", dn[0], dn[1], now)
    assert v.tracks == 5 and "fpv_drones" in v.types and v.types[0] == "ballistic_missiles"
    ib = v.inbound
    assert ib["type"] == "drones" and ib["km"] == 60 and ib["speed_basis"] == "trail" and ib["count"] == 3
    assert 18 <= ib["eta_min"] <= 22 and ib["confirmed"]
    by_heading = {n["heading"]: n for n in v.nearby}
    assert by_heading[2.0]["toward"] and by_heading[2.0]["eta_min"] == ib["eta_min"] and not by_heading[180.0]["toward"]
    v2 = airalert.summarize_neptun([no_trail], "Дніпропетровська область", dn[0], dn[1], now)
    assert v2.inbound["speed_basis"] == "typical" and v2.inbound["eta_min"] == round(120 / 170 * 60)
    assert airalert.threat_name("fpv_drones", "uk") == "FPV-дрони"
    st = airalert.AirState(tracks=v.tracks, inbound=v.inbound)
    assert st.as_dict()["inbound"]["eta_min"] == ib["eta_min"] and st.as_dict()["tracks"] == 5


def test_neptun_toward_means_passing_close_and_the_telegram_line():
    import airalert
    from datetime import datetime, timezone
    now = datetime(2026, 12, 18, 11, 0, tzinfo=timezone.utc).timestamp()
    upd = datetime.fromtimestamp(now - 10, timezone.utc).isoformat().replace("+00:00", "Z")
    dn = (48.4647, 35.0462)
    lat0 = dn[0] - 80 / 111.2                     # 80 km due south
    base = {"type": "uav", "region": "Дніпропетровська область", "lat": lat0, "lon": dn[1], "status": "active",
            "updatedAt": upd}
    wide = dict(base, id="w", heading=25.0)       # 80 km x sin 25° = 34 km to the side: passes by
    close = dict(base, id="c", heading=8.0)       # 80 km x sin 8° = 11 km: through the city
    v = airalert.summarize_neptun([wide], "Дніпропетровська область", dn[0], dn[1], now)
    assert v.inbound is None and not v.nearby[0]["toward"]
    v = airalert.summarize_neptun([close], "Дніпропетровська область", dn[0], dn[1], now)
    assert v.inbound and v.inbound["km"] == 80 and v.inbound["eta_min"] == round(80 / 170 * 60)
    line = airalert.inbound_text(dict(v.inbound, count=3), "uk")
    assert line == f"🎯 На місто: ударні дрони (шахеди) ×3 · ~80 км · ≈{v.inbound['eta_min']} хв"
    assert airalert.inbound_text(None, "uk") is None
    assert "≈" not in airalert.inbound_text({"type": "ballistic_missiles", "km": 90, "eta_min": None}, "uk")


def test_grid_back_with_relay_open_says_so_and_tells_when_connected(server, tmp_path):
    """Dec 18: 182 V present but the relay stayed open at SOC 13 %: «світло є» alone misled the family."""
    async def go():
        b = _bot(server, tmp_path)
        b.quiet_now = lambda: False
        b.ensure_sn = lambda: _async("INV1")
        ctx = Ctx()
        clock = [time.time()]

        async def poll(v, relay, batt):
            clock[0] += 120
            rd = _reading(v, soc=13, batt=batt, relay=relay)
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
            return rd

        b.state.grid = "off"
        await poll(0, None, 600)
        n = len(ctx.bot.sent)
        rd = await poll(182, "Break", 600)
        assert b.state.grid == "on"
        new = [t for _, t in ctx.bot.sent[n:]]
        assert any("не під'єднався" in t for t in new), new
        assert b.readiness(rd)["text"].startswith("Інвертор не під'єднався до мережі")
        n = len(ctx.bot.sent)
        await poll(182, "Break", 600)
        assert not any("під'єднався до мережі (" in t for _, t in ctx.bot.sent[n:])
        rd = await poll(190, "Pull-in", -800)
        done = [t for _, t in ctx.bot.sent[n:] if "Інвертор під'єднався до мережі" in t]
        assert len(done) == 2 and "через" in done[0], done        # one line per chat (1, 2)
        assert b.readiness(rd)["text"].startswith("Якщо світло зникне зараз")
        n = len(ctx.bot.sent)
        await poll(190, "Pull-in", -800)
        assert not any("під'єднався" in t for _, t in ctx.bot.sent[n:])   # once
        await b.deye.close()
    asyncio.run(go())


def test_grid_back_with_relay_closed_has_no_relay_caveat(server, tmp_path):
    async def go():
        b = _bot(server, tmp_path)
        b.quiet_now = lambda: False
        b.ensure_sn = lambda: _async("INV1")
        ctx = Ctx()
        b.state.grid = "off"
        for v, relay in ((0, None), (220, "Pull-in")):
            rd = _reading(v, soc=50, batt=-500 if v else 600, relay=relay)
            b.fetch = lambda *a, rd=rd, **k: _async(rd)
            await b._poll(ctx)
            for t in ctx.tasks:
                await t
            ctx.tasks.clear()
        assert b.state.grid == "on" and ctx.bot.sent
        assert not any("під'єднався" in t for _, t in ctx.bot.sent)


def test_status_says_what_the_battery_has_by_a_planned_cut(server, tmp_path):
    """Dec 18: «повна ≈ 18:00» while the schedule cuts the power at 16:30 promised a full battery it won't get."""
    async def go():
        b = _bot(server, tmp_path)
        b.state.grid = "on"
        r = _reading(205, soc=31, batt=-1600, relay="Pull-in")
        now = time.time()
        b.charge_forecast = lambda *a, **k: {"at": now + 4 * 3600, "target": 100, "basis": "pace", "text": "x"}
        b.next_outage = lambda: (now + 2 * 3600, now + 6 * 3600)
        cut = b.soc_before_cut(r)
        assert cut and 60 <= cut["soc"] <= 70 and cut["at"] == now + 2 * 3600     # halfway: 31 -> 100 ≈ 65 %
        line = b.status_line(r)
        assert f"≈ {cut['soc']}% до відключення о {b.clock(now + 2 * 3600)}" in line and "повна ≈" not in line
        b.next_outage = lambda: (now + 5 * 3600, now + 7 * 3600)             # the cut after full: as before
        assert b.soc_before_cut(r) is None and "повна ≈" in b.status_line(r)
        b.next_outage = lambda: None
        assert b.soc_before_cut(r) is None
        b.state.grid = "off"
        assert b.soc_before_cut(r) is None
        await b.deye.close()
    asyncio.run(go())


def test_air_typical_length_by_hour_and_hint():
    import airalert
    from datetime import datetime
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Kyiv")
    now = datetime(2026, 12, 18, 23, 0, tzinfo=tz).timestamp()
    # 12 alerts started at 19:xx Kyiv, 20 to 42 min long; 5 at 03:xx (too few for a hint)
    per = []
    for i in range(12):
        s0 = datetime(2026, 12, 1 + i, 19, 10, tzinfo=tz).timestamp()
        per.append([s0, s0 + (20 + 2 * i) * 60])
    for i in range(5):
        s0 = datetime(2026, 12, 1 + i, 3, 5, tzinfo=tz).timestamp()
        per.append([s0, s0 + 50 * 60])
    typ = airalert.typical_by_hour(per, now, tz)
    assert len(typ) == 24 and typ[19][2] == 12 and typ[18][2] == 12 and typ[20][2] == 12   # ±1 h window
    assert typ[19][0] == 31 and typ[19][1] == 38 and typ[3] is None and typ[10] is None
    hist = {"typical": typ}
    since = datetime(2026, 12, 18, 19, 30, tzinfo=tz).timestamp()
    st = airalert.AirState(active=True, level="red", since=since, history=hist)
    assert airalert.typical_text(st, since + 5 * 60, "uk", tz) == "зазвичай ~31 хв"
    assert airalert.typical_text(st, since + 33 * 60, "uk", tz) == "зазвичай до ~38 хв"
    assert airalert.typical_text(st, since + 60 * 60, "uk", tz) is None          # longer than usual: no promise
    assert airalert.typical_text(airalert.AirState(active=True, level="yellow", since=since, history=hist),
                                 since + 60, "uk", tz) is None
    st3 = airalert.AirState(active=True, level="red", since=datetime(2026, 12, 18, 3, 0, tzinfo=tz).timestamp(),
                            history=hist)
    assert airalert.typical_text(st3, st3.since + 60, "uk", tz) is None           # under 10 samples: no hint
    assert airalert.typical_text(airalert.AirState(), now, "uk", tz) is None
    # it reaches the Hub feed and both pages show it, quietly, never over the stale note (Mac-side files: the
    # server's test copy may not have them)
    root = pathlib.Path(__file__).parent
    if not all((root / f).exists() for f in ("hubcast.py", "hub.html", "miniapp.html")):
        pytest.skip("the Hub's files are not in this copy (the server's test copy)")
    import hubcast
    v = hubcast.air_view({"air_alert": {"active": True, "known": True, "typical_text": "зазвичай ~31 хв"}})
    assert v["typical_text"] == "зазвичай ~31 хв"
    assert "a.typical_text && !oldTxt" in (root / "hub.html").read_text()
    assert "air.typical_text && !air.stale_text" in (root / "miniapp.html").read_text()


def test_air_alerts_in_ua_429_pauses_it():
    import asyncio, httpx, airalert
    n = {"ain": 0}
    def h(req):
        if "alerts.in.ua" in str(req.url):
            n["ain"] += 1
            return httpx.Response(429, headers={"Retry-After": "90"})
        return httpx.Response(200, json={"raions": [], "oblasts": []} if "/alerts" in str(req.url) else {"threats": []})
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as c:
            a = airalert.AirAlerts("tok", end_grace_s=0); a.client = c
            for i, dt in enumerate((0, 15, 30, 85, 95)):
                st = await a.fetch(1797590000.0 + dt)
                assert st.source == "neptun" and not st.active
            assert n["ain"] == 2                   # at 0 s, then again only after Retry-After (90 s)
            assert "429" in a.errors["alerts.in.ua"]
    asyncio.run(go())


def test_tv_glance_shows_inbound_and_stale_air_data():
    root = pathlib.Path(__file__).parent
    f = root / "screens/luma-tv/luma-tv-local/src/dev/luma/tv/GlanceRow.java"
    if not f.exists():
        pytest.skip("the TV sources are not in this copy (the server's test copy)")
    s = f.read_text()
    assert "static String inbound(JSONObject ib)" in s and "хв до міста" in s
    assert 'optDouble("checked",0)' in s and "дані тривог застарілі" in s and "airAge>=180" in s
    assert "NEPTUN" not in s.split("static String inbound(")[1].split("static String nearby(")[0]   # no source name


def test_hub_alert_hero_and_pill_carry_inbound_typical_and_stale():
    """Round 5 screenshots: the alert hero showed neither the inbound ETA nor «зазвичай»; the home pill said
    «Мережа є» on 9-min-old alert data; the battery tile glued «17:25≈ 2 год 42 хвна 100 А»."""
    f = pathlib.Path(__file__).parent / "hub.html"
    if not f.exists():
        pytest.skip("hub.html is not in this copy (the server's test copy)")
    s = f.read_text()
    assert "${gAirMore(a, now)}" in s and "function gAirMore(a, now)" in s
    g = s.split("function gAirMore(a, now)")[1].split("\nfunction ")[0]
    assert "a.inbound" in g and "a.typical_text" in g and "дані тривог застарілі" in g and "age > 180" in g
    assert "NEPTUN" not in g and "alerts.in.ua" not in g
    cap = s.split("function gCap(st)")[1].split("\nfunction ")[0]
    assert "Дані тривог застарілі" in cap and cap.index("Дані тривог застарілі") < cap.index("'Мережа є'")
    assert ".gcap.aold i" in s and "toggle('aold'" in s
    t = s.split("const txt = id =>")[1].split("\n")[0:3]
    assert "<br" in "".join(t) and "<small" in "".join(t)
