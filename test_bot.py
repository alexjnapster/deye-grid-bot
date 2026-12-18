"""Tests: run with `python -m pytest -q` (no Deye account or Telegram needed)."""
from datetime import datetime
import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import bot
from deye_client import DeyeClient, Reading, sha256_hex
DeyeClient.order_poll_seconds = 0.01   # tests: orders finish at once

# ---------------------------------------------------------------- pure logic

def test_classify_hysteresis():
    assert bot.classify(230, None, 170, 100) == "on"
    assert bot.classify(0, "on", 170, 100) == "off"
    assert bot.classify(150, "on", 170, 100) == "on"    # between thresholds: keep
    assert bot.classify(150, "off", 170, 100) == "off"
    assert bot.classify(None, "on", 170, 100) == "on"


def test_state_alerts_only_on_change(tmp_path):
    s = bot.State(tmp_path / "s.json")
    assert s.observe("on", 100, 100, 1) is None          # first reading: no alert
    assert s.observe("on", 160, 160, 1) is None
    assert s.observe("off", 220, 220, 1) == "off"
    assert s.since == 220
    assert s.observe("on", 280, 280, 1) == "on"
    # restart keeps state, so no false alert
    s2 = bot.State(tmp_path / "s.json")
    assert s2.grid == "on" and s2.observe("on", 340, 340, 1) is None


def test_confirm_needs_distinct_uploads(tmp_path):
    s = bot.State(tmp_path / "s.json")
    s.observe("on", 0, 0, 2)
    assert s.observe("off", 60, 60, 2) is None
    assert s.observe("off", 120, 60, 2) is None   # same upload counted once
    assert s.observe("off", 180, 180, 2) == "off"
    # a single blip back is ignored
    assert s.observe("on", 240, 240, 2) is None
    assert s.observe("off", 300, 300, 2) is None
    assert s.grid == "off"


def test_grid_keys_ignore_load_voltage():
    r = Reading("sn", True, time.time(), {
        "GridVoltageL1L2": ("0", "V"), "LoadVoltageL1L2": ("230", "V"), "ACVoltageRUA": ("231", "V"),
    })
    assert bot.grid_voltages(r, []) == {"GridVoltageL1L2": 0.0}


def test_three_phase_uses_highest():
    r = Reading("sn", True, time.time(), {
        "GridVoltageL1": ("0", "V"), "GridVoltageL2": ("228", "V"), "GridVoltageL3": ("0", "V")})
    assert max(bot.grid_voltages(r, []).values()) == 228


def test_duration_text():
    t = bot.TEXTS["uk"]
    assert bot.fmt_duration(30, t) == "менше хвилини"
    assert bot.fmt_duration(3 * 3600 + 12 * 60, t) == "3 год 12 хв"
    assert bot.fmt_duration(45 * 60, t) == "45 хв"


# ---------------------------------------------------------------- mock Deye cloud

MOCK = {"voltage": "231.4", "soc": "80", "batt": "-1200", "logins": 0, "expire_next": False, "bodies": [], "t": None}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        MOCK["bodies"].append((self.path, body))
        if self.path.startswith("/v1.0/account/token"):
            MOCK["logins"] += 1
            ok = "appId=APP" in self.path and body.get("password") == sha256_hex("pw") and body.get("email") == "me@x.ua"
            return self.reply({"success": ok, "accessToken": "Bearer tok", "expiresIn": "5183999",
                               "msg": "ok" if ok else "bad login"})
        if self.headers.get("Authorization") != "bearer tok" or MOCK["expire_next"]:
            MOCK["expire_next"] = False
            return self.reply({"success": False, "msg": "token expired"}, 401)
        if self.path == "/v1.0/station/list":
            return self.reply({"success": True, "stationList": [{"id": 7, "name": "Home"}]})
        if self.path == "/v1.0/station/device":
            return self.reply({"success": True, "deviceListItems": [
                {"deviceSn": "COLL1", "deviceType": "COLLECTOR", "stationId": 7},
                {"deviceSn": "INV1", "deviceType": "INVERTER", "stationId": 7}]})
        if self.path == "/v1.0/device/latest":
            return self.reply({"success": True, "deviceDataList": [{
                "deviceSn": "INV1", "deviceState": 1, "collectionTime": MOCK["t"] or int(time.time() * 1000),
                "dataList": [{"key": "GridVoltageL1L2", "value": MOCK["voltage"], "unit": "V"},
                             {"key": "GridFrequency", "value": "50.01", "unit": "Hz"},
                             {"key": "LoadVoltageL1L2", "value": "230", "unit": "V"},
                             {"key": "SOC", "value": MOCK["soc"], "unit": "%"},
                             {"key": "BatteryPower", "value": MOCK["batt"], "unit": "W"},
                             {"key": "UPSLoadPower", "value": "950", "unit": "W"},
                             {"key": "BatteryRatedCapacity", "value": "100", "unit": "AH"},
                             {"key": "BatteryVoltage", "value": "52.0", "unit": "V"}]}]})
        if self.path == "/v1.0/strategy/dynamicControl" or self.path.startswith("/v1.0/order/"):
            return self.reply({"success": True, "orderId": 555})
        if self.path == "/v1.0/config/battery":
            return self.reply({"success": True, "maxChargeCurrent": 70, "gridChargeAmpere": 40, "gridCharge": True})
        if self.path.startswith("/v1.0/config/"):
            return self.reply({"success": True})
        self.reply({"success": False, "msg": "not found"}, 404)

    def do_GET(self):
        MOCK["bodies"].append((self.path, None))
        if self.path.startswith("/v1.0/order/"):
            return self.reply({"success": True, "status": 666})
        self.reply({"success": False, "msg": "not found"}, 404)


@pytest.fixture(scope="module")
def server():
    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/v1.0"
    srv.shutdown()


def test_client_against_mock(server):
    async def go():
        c = DeyeClient("APP", "SECRET", "me@x.ua", "pw", server)
        inv = await c.find_inverters()
        assert inv == [{"sn": "INV1", "station": "Home", "type": "INVERTER"}]
        r = await c.latest("INV1")
        assert r.number("GridVoltageL1L2") == 231.4 and r.grid_frequency() == 50.01
        assert r.age() < 5  # milliseconds converted
        MOCK["expire_next"] = True  # token rejected -> re-login and retry
        before = MOCK["logins"]
        await c.latest("INV1")
        assert MOCK["logins"] == before + 1
        await c.close()
    asyncio.run(go())


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat, text, **kw):
        self.sent.append((chat, text))

    async def send_photo(self, chat, photo, caption="", **kw):
        self.sent.append((chat, caption))
        return Obj(message_id=1)


class Ctx:
    def __init__(self):
        self.bot = FakeBot()
        self.tasks = []
        self.application = Obj(create_task=lambda c: self.tasks.append(asyncio.ensure_future(c)))


def make_cfg(server, tmp_path):
    cfg = _make_cfg(server, tmp_path)
    cfg.announce = False
    cfg.weather = False
    cfg.neptun = False
    cfg.charge_step_amps = 0      # band-to-band tests; gentle steps are tested in test_features
    cfg.charge_sag_reset = False
    cfg.charge_setting = "grid"
    cfg.charge_step_notices = True
    cfg.charge_floor_volts = cfg.charge_hard_volts = 0
    cfg.charge_up_volts = 0
    cfg.quiet_hours = ""           # tests must not depend on the time of day
    return cfg


def _make_cfg(server, tmp_path):
    return bot.Config(
        telegram_token="x", app_id="APP", app_secret="SECRET", login="me@x.ua", password="pw",
        base_url=server, device_sn="", voltage_keys=[], allowed_chats=set(), on_voltage=170,
        off_voltage=100, confirm=1, poll_seconds=60, max_data_age=900, stale_alert_seconds=1200,
        tz=bot.ZoneInfo("Europe/Kyiv"), lang="uk", state_file=tmp_path / "state.json")


def test_full_poll_cycle(server, tmp_path):
    async def go():
        b = bot.GridBot(make_cfg(server, tmp_path))
        b.state.chats.add(42)
        ctx = Ctx()
        MOCK["voltage"] = "231.4"
        MOCK["t"] = None
        await b.poll(ctx)                     # first reading: no alert
        assert ctx.bot.sent == [] and b.state.grid == "on"
        MOCK["voltage"], MOCK["batt"] = "0", "1000"
        await b.poll(ctx)
        assert "Світло зникло" in ctx.bot.sent[-1][1]
        assert "🔋 <b>80%</b> · ⬇️ віддає 1,0 кВт" in ctx.bot.sent[-1][1]   # decimal comma (design audit 2026-12-18)
        assert "вистачить ≈ на 3 год 38 хв" in ctx.bot.sent[-1][1]  # 5.2kWh*70%/1kW
        MOCK["voltage"] = "0.0"
        await b.poll(ctx)
        assert len(ctx.bot.sent) == 1         # no repeat
        MOCK["soc"] = "29"
        await b.poll(ctx)
        assert "Батарея 29%" in ctx.bot.sent[-1][1]   # 50 and 30 thresholds at once
        n = len(ctx.bot.sent)
        await b.poll(ctx)
        assert len(ctx.bot.sent) == n                 # not repeated
        MOCK["voltage"], MOCK["soc"], MOCK["batt"] = "224.9", "30", "-1500"
        await b.poll(ctx)
        assert "з'явилося" in ctx.bot.sent[-1][1] and "225 В" in ctx.bot.sent[-1][1]
        report = b.voltage_report(await b.fetch())
        assert "📶 <b>225 В</b> · 50 Гц" in report and "Світло є" in report
        print("\n" + "\n---\n".join(t for _, t in ctx.bot.sent) + "\n---\n" + report)
        await b.deye.close()
    asyncio.run(go())


class Msg:
    def __init__(self, chat):
        self.chat, self.replies = chat, []

    async def reply_html(self, text, **kw):
        self.replies.append(text)

    async def reply_photo(self, photo, caption="", **kw):
        assert photo[:4] == b"\x89PNG"
        self.replies.append(caption)

    async def reply_text(self, text, **kw):
        self.replies.append(text)


class Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def update(chat, user):
    m = Msg(chat)
    return Obj(effective_chat=Obj(id=chat), effective_user=Obj(id=user), effective_message=m, callback_query=None), m


def test_owner_can_add_group_and_group_members_can_ask(server, tmp_path):
    async def go():
        b = bot.GridBot(make_cfg(server, tmp_path))
        u, m = update(10, 10)                         # owner, private chat
        await b.cmd_start(u, None)
        assert 10 in b.state.chats and b.state.owners == {10}
        u, m = update(20, 20)                         # stranger, private chat
        await b.cmd_start(u, None)
        assert "надіслано власнику" in m.replies[0] and 20 not in b.state.chats
        u, m = update(-100555, 20)                    # stranger cannot add a group
        await b.cmd_start(u, None)
        assert -100555 not in b.state.chats
        u, m = update(-100555, 10)                    # owner adds the group
        await b.cmd_start(u, None)
        assert -100555 in b.state.chats
        u, m = update(-100555, 30)                    # any group member can check voltage
        await b.cmd_voltage(u, None)
        assert "📶 <b>" in m.replies[0]
        assert b.keyboard(-100555).inline_keyboard[0][0].callback_data == "voltage"
        assert b.keyboard(10).keyboard[0][0].text == "💡 Світло"   # design audit 2026-12-18; old label still routed
        ctx = Ctx()
        await b.broadcast(ctx, "hi")
        assert sorted(c for c, _ in ctx.bot.sent) == [-100555, 10]
        await b.deye.close()
    asyncio.run(go())


def test_old_state_owner_migrates(tmp_path):
    f = tmp_path / "s.json"
    f.write_text(json.dumps({"grid": "on", "since": 1, "chats": [10], "owner_claimed": True}))
    assert bot.State(f).owners == {10}


def test_voltage_alert_states():
    f = bot.voltage_alert_state
    assert f(230, None, 160, 250) is None
    assert f(155, None, 160, 250) == "low"
    assert f(162, "low", 160, 250) == "low"      # margin
    assert f(166, "low", 160, 250) is None
    assert f(252, None, 160, 250) == "high"
    assert f(100, None, 0, 0) is None            # disabled


def test_voltage_alerts_need_two_uploads(server, tmp_path):
    async def go():
        b = bot.GridBot(make_cfg(server, tmp_path))
        b.state.chats.add(1)
        ctx = Ctx()
        MOCK["soc"], MOCK["batt"] = "90", "0"
        for i, volts in enumerate(["220", "155", "155", "158", "170", "171"]):
            MOCK["voltage"], MOCK["t"] = volts, (int(time.time()) - 600 + i * 60) * 1000
            await b.poll(ctx)
        texts = [t for _, t in ctx.bot.sent]
        assert len(texts) == 2 and "Низька напруга" in texts[0] and "в нормі" in texts[1], texts
        MOCK["t"] = None
        await b.deye.close()
    asyncio.run(go())


def test_stats_and_chart(tmp_path):
    from history import History, chart_png, day_start
    h = History(str(tmp_path / "h.db"))
    tz = bot.ZoneInfo("Europe/Kyiv")
    now = time.time()
    h.add_event(now - 10 * 86400, "on")
    h.add_event(now - 3 * 3600, "off")
    h.add_event(now - 1 * 3600, "on")
    h.add_event(now - 1 * 3600, "on")  # duplicate ignored
    for i in range(0, 6 * 60, 5):
        ts = now - 6 * 3600 + i * 60
        off = now - 3 * 3600 <= ts < now - 3600
        h.add_sample(ts, 0 if off else 176 + (i % 7), 90 - i / 10, 900, 800 if off else -500, "off" if off else "on")
    p = h.period(now - 24 * 3600, now)
    assert abs(p.off_seconds - 7200) < 1 and p.outages == 1 and abs(p.longest - 7200) < 1
    assert 176 <= p.v_min and p.v_max <= 182
    from datetime import datetime as _dt
    planned = {_dt.now(tz).date().isoformat(): [(0, 120), (600, 840)]}
    png = chart_png(h, tz, 24, planned, 130, 100, "uk")
    assert png and png[:4] == b"\x89PNG"
    (tmp_path / "chart.png").write_bytes(png)
    print(tmp_path / "chart.png")


# ---------------------------------------------------------------- charge ramp

def test_ramp_climbs_one_band_at_a_time_and_drops_fast():
    from charge import ChargeRamp, parse_bands
    r = ChargeRamp(parse_bands("145:20,160:40,170:60,180:100"), max_amps=100, hold_seconds=600)
    t, out = 0, []

    def feed(volts, minutes):
        nonlocal t
        for _ in range(minutes):
            t += 60
            d = r.update(volts, t)
            if d:
                out.append((t // 60, d.amps, d.reason))

    feed(135, 15)                 # 135 V: stays off
    assert out == []
    feed(184, 35)                 # strong grid: 20 -> 40 -> 60 A, one step per 10 min
    assert [a for _, a, _ in out] == [20, 40, 60]
    feed(184, 10)
    assert out[-1][1] == 100
    feed(150, 1)                  # sag to 150: straight down to the 145 band
    assert out[-1][1:] == (20, "down")
    feed(120, 5)                  # sag below everything: off
    assert out[-1][1:] == (0, "down")
    r.grid_lost()
    feed(165, 9)
    assert out[-1][1] == 0        # after an outage it needs a full hold again


def test_ramp_respects_max_amps_and_bad_bands():
    from charge import ChargeRamp, parse_bands
    r = ChargeRamp(parse_bands("145:20,160:200"), max_amps=50, hold_seconds=60)
    assert r.amps_for(2) == 50
    with pytest.raises(ValueError):
        parse_bands("145:60,160:20")


def test_charge_test_mode_only_reports(server, tmp_path):
    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.charge_mode, cfg.charge_hold_minutes, cfg.grid_limit_kw, cfg.on_voltage = "test", 2, 7, 130
        b = bot.GridBot(cfg)
        b.state.chats |= {10, -100}
        b.state.owners = {10}
        ctx = Ctx()
        MOCK["soc"], MOCK["batt"] = "60", "0"
        start = int(time.time()) - 400
        for i in range(5):
            MOCK["voltage"], MOCK["t"] = "165", (start + i * 60) * 1000
            await b.poll(ctx)
        MOCK["t"] = None
        sent = [(c, t) for c, t in ctx.bot.sent if "Тест" in t]
        assert sent and all(c == 10 for c, _ in sent)          # owner only, not the group
        assert any("20 А" in t for _, t in sent)
        assert not any("/strategy" in p or "gridPeak" in p for p, _ in MOCK["bodies"])  # nothing sent to the inverter
        await b.deye.close()
    asyncio.run(go())


# ---------------------------------------------------------------- outage schedule

from pathlib import Path as _P

FIXTURE = (_P(__file__).parent / "tests_data" / "cek_info.html").read_text()


def test_schedule_parse_real_format():
    from schedule import parse_page, parse_posts
    tz = bot.ZoneInfo("Europe/Kyiv")
    posts = parse_page(FIXTURE)
    assert [p.id for p in posts] == [4583, 4584, 4585, 4589, 4593, 4594, 4596]
    res = parse_posts(posts, "1.1", tz)
    assert res.days == {"2026-12-11": [(0, 150), (360, 780), (990, 1380)],
                        "2026-12-12": [(180, 600), (810, 1230)]}
    # change notice about 3.1 is not ours; emergency posts are tracked separately
    ids = [n.post_id for n in res.notices]
    assert 4584 not in ids and 4583 not in ids and 4596 not in ids
    em = {e.post_id: e for e in res.emergencies}
    assert 4583 in em and 4596 in em
    res31 = parse_posts(posts, "3.1", tz)
    assert 4584 in [n.post_id for n in res31.notices]
    assert res31.days["2026-12-12"] == [(0, 180), (390, 810), (1020, 1440)]
    # city filter: only Dnipro emergency posts
    resd = parse_posts(posts, "1.1", tz, city="Дніпро")
    from schedule import city_matches
    assert [e.post_id for e in resd.emergencies if city_matches(e.city, "Дніпро")] == [4583]


def test_invert_and_store(tmp_path):
    from schedule import ParseResult, ScheduleStore, invert
    assert invert([(180, 600), (810, 1230)]) == [(0, 180), (600, 810), (1230, 1440)]
    assert invert([(0, 1440)]) == []
    st = ScheduleStore(tmp_path / "s.json")
    r = ParseResult(days={"2026-12-12": [(180, 600)]}, day_posts={"2026-12-12": 10})
    assert st.merge(r) == ([], [], [], [])                   # first run: silent
    r2 = ParseResult(days={"2026-12-12": [(180, 660)], "2026-12-13": [(0, 60)]},
                     day_posts={"2026-12-12": 12, "2026-12-13": 12})
    new, changed, _, _ = st.merge(r2)
    assert new == ["2026-12-13"] and changed == ["2026-12-12"]
    assert st.merge(r2) == ([], [], [], [])                  # same posts again: nothing
    assert ScheduleStore(tmp_path / "s.json").days["2026-12-12"] == [(180, 660)]


def test_schedule_texts(server, tmp_path):
    from datetime import datetime as _dt, timedelta as _td
    cfg = make_cfg(server, tmp_path)
    cfg.schedule_channel, cfg.schedule_file = "cek_info", tmp_path / "sched.json"
    b = bot.GridBot(cfg)
    now = _dt.now(cfg.tz)
    today, tomorrow = now.date().isoformat(), (now.date() + _td(days=1)).isoformat()
    m = now.hour * 60 + now.minute
    b.sched.days = {today: [(max(0, m - 10), m + 50)], tomorrow: [(180, 600)]}
    assert "зараз відключення до" in b.schedule_next()
    b.sched.days = {today: [(m + 20, min(1440, m + 80))] if m + 80 <= 1440 else [], tomorrow: [(180, 600)]}
    txt = b.schedule_text()
    assert "черга 1.1" in txt and "03:00–10:00" in txt and "00:00–03:00" in txt and "10:00–24:00" in txt


def test_schedule_reminder(server, tmp_path):
    from datetime import datetime as _dt
    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.schedule_channel, cfg.schedule_file = "cek_info", tmp_path / "sched.json"
        b = bot.GridBot(cfg)
        b.state.chats.add(1)
        b.state.grid = "on"
        now = _dt.now(cfg.tz)
        m = now.hour * 60 + now.minute
        if m > 1400:
            return
        b.sched.days = {now.date().isoformat(): [(m + 20, m + 30)]}
        ctx = Ctx()
        await b.check_schedule_reminder(ctx)
        await b.check_schedule_reminder(ctx)
        assert len(ctx.bot.sent) == 1 and "⏰" in ctx.bot.sent[0][1]
        await b.deye.close()
    asyncio.run(go())


# ---------------------------------------------------------------- access requests

class FakeBot2(FakeBot):
    async def get_chat(self, uid):
        return Obj(first_name="Іван", last_name=None, username="ivan")


class Query:
    def __init__(self, uid, data):
        self.from_user, self.data, self.edited = Obj(id=uid), data, None

    async def answer(self):
        pass

    async def edit_message_text(self, text, **kw):
        self.edited = text


def test_access_request_and_approve(server, tmp_path):
    async def go():
        b = bot.GridBot(make_cfg(server, tmp_path))
        b.state.chats.add(10); b.state.owners = {10}; b.state.owner_claimed = True
        ctx = Obj(bot=FakeBot2())
        u, m = update(55, 55)
        u.effective_user = Obj(id=55, first_name="Іван", last_name=None, username="ivan")
        await b.cmd_start(u, ctx)
        assert "надіслано власнику" in m.replies[0]
        assert ctx.bot.sent[0][0] == 10 and "Іван @ivan" in ctx.bot.sent[0][1]
        # a stranger cannot approve
        q = Query(77, "approve:55")
        await b.on_access_answer(Obj(callback_query=q), ctx)
        assert "55" not in b.state.approved
        q = Query(10, "approve:55")
        await b.on_access_answer(Obj(callback_query=q), ctx)
        assert "55" in b.state.approved and 55 in b.state.chats and "Доступ надано" in q.edited
        assert b.allowed(55, 55)
        u2, m2 = update(55, 55)
        await b.cmd_voltage(u2, None)
        assert "📶 <b>" in m2.replies[0]
        await b.deye.close()
    asyncio.run(go())


def test_poll_writes_live_json_for_menu_bar(server, tmp_path):
    async def go():
        b = bot.GridBot(make_cfg(server, tmp_path))
        MOCK["voltage"], MOCK["soc"], MOCK["batt"], MOCK["t"] = "187.2", "77", "-900", None
        await b.poll(Ctx())
        d = json.loads((tmp_path / "live.json").read_text())
        assert d["voltages"] == {"GridVoltageL1L2": 187.2} and d["soc"] == 77 and d["grid"] == "on"
        assert d["charge"]["mode"] == "off" and "password" not in json.dumps(d).lower()
        await b.deye.close()
    asyncio.run(go())


def test_outage_sets_min_amps_then_ramps_up():
    from charge import ChargeRamp, parse_bands
    r = ChargeRamp(parse_bands("145:20,160:40,170:60,180:100"), max_amps=100, min_amps=10, hold_seconds=600)
    assert r.amps_for(0) == 10
    t = 0
    for _ in range(25):
        t += 60
        r.update(182, t)
    assert r.level == 2
    d = r.grid_lost(0)
    assert d.amps == 10 and d.reason == "outage" and r.level == 0
    assert r.grid_lost(0) is None            # already at the floor
    out = []
    for _ in range(12):
        t += 60
        d = r.update(150, t)
        if d:
            out.append(d.amps)
    assert out == [20]                        # 10 A -> 20 A after the hold


def test_grid_limit_caps_charging(server, tmp_path):
    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.charge_mode, cfg.grid_limit_kw, cfg.on_voltage = "test", 7, 130
        b = bot.GridBot(cfg)
        b.ramp = bot.ChargeRamp(bot.parse_bands("154:25,163:50,171:75,180:105"), 105, min_amps=10, hold_seconds=60)
        b.ramp.level = 4
        b._applied_amps = 105
        b.state.chats.add(10); b.state.owners = {10}
        ctx = Ctx()
        # house 4.5 kW + charging 1 kW from 7 kW: spare 2.5 kW / 52 V = 48 -> 45 A
        r = Reading("INV1", True, time.time(), {"UPSLoadPower": ("4500", "W"), "BatteryPower": ("-1000", "W"),
                                                 "TotalGridPower": ("5500", "W"), "BatteryVoltage": ("52", "V")})
        assert b.grid_cap_amps(r) == 45
        await b.steer_charge(ctx, None, r, 185, time.time())
        assert b._applied_amps == 45 and "7 кВт" in ctx.bot.sent[-1][1]
        # small rise in spare: no change; big rise after 5 min: up
        r2 = Reading("INV1", True, time.time(), {"UPSLoadPower": ("4200", "W"), "BatteryVoltage": ("52", "V")})
        await b.steer_charge(ctx, None, r2, 185, time.time())
        assert b._applied_amps == 45
        b._applied_at -= 400
        r3 = Reading("INV1", True, time.time(), {"UPSLoadPower": ("1000", "W"), "BatteryVoltage": ("52", "V")})
        await b.steer_charge(ctx, None, r3, 185, time.time())
        assert b._applied_amps == 105                 # back to the band's current
        # house alone over the limit: still 5 A, never 0 (user, 2026-12-13)
        r4 = Reading("INV1", True, time.time(), {"UPSLoadPower": ("7600", "W")})
        assert b.grid_cap_amps(r4) == 5
        await b.deye.close()
    asyncio.run(go())


def test_backoff_after_repeated_failures(server, tmp_path):
    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.base_url = "http://127.0.0.1:9/v1.0"          # nothing listens here
        b = bot.GridBot(cfg)
        b.deye._http = __import__("httpx").AsyncClient(timeout=0.5)
        ctx = Ctx()
        for _ in range(3):
            b._skip_until = 0
            await b.poll(ctx)
        assert b._fails == 3 and b._skip_until > time.time() + 50
        before = b._fails
        await b.poll(ctx)                                  # inside the pause: no request
        assert b._fails == before
        await b.deye.close()
    asyncio.run(go())


def test_send_retries_network_errors(server, tmp_path):
    async def go():
        from telegram.error import NetworkError, Forbidden
        b = bot.GridBot(make_cfg(server, tmp_path))
        calls = []

        class Flaky:
            async def send_message(self, chat, text, **kw):
                calls.append(chat)
                if chat == 2:
                    raise Forbidden("blocked")
                if len(calls) < 2:
                    raise NetworkError("blip")

        orig = asyncio.sleep
        bot.asyncio.sleep = lambda s: orig(0)
        try:
            b.state.chats = {1, 2}
            await b.broadcast(Obj(bot=Flaky()), "hi")
        finally:
            bot.asyncio.sleep = orig
        assert calls.count(1) == 2 and 2 not in b.state.chats
        await b.deye.close()
    asyncio.run(go())


def test_schedule_png(tmp_path):
    from datetime import datetime as _dt, timedelta as _td
    from history import schedule_png
    tz = bot.ZoneInfo("Europe/Kyiv")
    d0 = _dt.now(tz).date()
    days = {d0.isoformat(): [(180, 600), (810, 1230)], (d0 + _td(days=1)).isoformat(): [(0, 150), (360, 780), (990, 1380)]}
    png = schedule_png(days, tz, "uk", "1.1")
    assert png[:4] == b"\x89PNG"
    (tmp_path / "sched.png").write_bytes(png)
    print(tmp_path / "sched.png")
    assert schedule_png({}, tz, "uk", "1.1") is None


def test_emergency_tracking_and_banner(server, tmp_path):
    from schedule import Emergency, ParseResult
    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.schedule_channel, cfg.schedule_file, cfg.schedule_city = "cek_info", tmp_path / "sched.json", "Дніпро"
        b = bot.GridBot(cfg)
        b.state.chats.add(1)
        st = b.sched
        assert st.merge(ParseResult(day_posts={"2026-12-12": 10})) == ([], [], [], [])
        t0 = time.time()
        res = ParseResult(emergencies=[Emergency(20, t0, "дніпро", True), Emergency(21, t0, "павлоград", True)])
        _, _, _, em = st.merge(res)
        assert [e.post_id for e in em] == [20, 21]
        assert st.emergency_active("Дніпро")["post"] == 20
        assert "аварійні" in b.schedule_text() and "аварійні" in b.schedule_next()
        _, _, _, em = st.merge(ParseResult(emergencies=[Emergency(22, t0, "дніпро", False)]))
        assert [e.active for e in em] == [False] and st.emergency_active("Дніпро") is None
        assert st.emergency_active("Павлоград")
        await b.deye.close()
    asyncio.run(go())


def test_real_mode_backup_confirm_and_restore(server, tmp_path):
    from charge import Decision
    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.charge_mode, cfg.grid_limit_kw = "on", 7
        b = bot.GridBot(cfg)
        b._order_wait = 0
        b.state.chats.add(10)
        b.state.owners = {10}
        ctx = Ctx()
        MOCK["bodies"].clear()
        cfg.charge_max_amps = 105
        await b.backup_settings()
        await b.ensure_max_current(ctx)                           # 2026-12-17: tells, never raises it itself
        assert [bd["value"] for p, bd in MOCK["bodies"] if p == "/v1.0/order/battery/parameter/update"] == []
        await b.apply_charge(ctx, Decision(1, 25, "up", 160.0))
        await asyncio.gather(*ctx.tasks)
        paths = [p for p, _ in MOCK["bodies"]]
        assert "/v1.0/config/battery" in paths and "/v1.0/strategy/dynamicControl" in paths
        assert paths.index("/v1.0/config/battery") < paths.index("/v1.0/strategy/dynamicControl")  # backup first
        assert b._backup_file.exists() and b._backup_grid_amps() == (True, 40)
        gc = [bd.get("gridChargeAmpere") for p, bd in MOCK["bodies"] if p == "/v1.0/strategy/dynamicControl"]
        assert gc == [5] and b._applied_amps == 5                 # unknown start: 5 A, never 25 at once
        texts = [t for _, t in ctx.bot.sent]
        assert any("5 А" in t for t in texts) and any("підтвердив" in t for t in texts)
        # restore via the menu bar request file: peak off at once, the raises climb in checked 5 A steps
        MOCK["bodies"].clear()
        (tmp_path / "charge_restore.request").write_text("")
        await b.check_restore_request(ctx)
        assert any(p == "/v1.0/order/gridPeakShaving/control" and bd.get("action") == "off" for p, bd in MOCK["bodies"])
        assert not [bd for p, bd in MOCK["bodies"] if p == "/v1.0/order/battery/parameter/update" and bd["value"] > 10]
        assert b._climb and b._climb["targets"] == {"MAX_CHARGE_CURRENT": 70, "GRID_CHARGE_AMPS": 40}
        assert cfg.charge_mode == "test" and b._pause_file.exists()
        assert not (tmp_path / "charge_restore.request").exists()
        b.steps.connected = b.steps.seen = True
        for _ in range(20):                                       # each hold passes: one +5 A step per key
            t = (b.steps.t or time.time()) + b.steps.hold_s + 1
            for dt in (1, 0):                                     # 2026-12-18: each hold needs 2 fresh readings
                b.steps.observe(grid_on=True, relay_closed=True, volts=200, hz=50, at=t - dt)
            await b.restore_climb_tick(ctx)
        mx = [bd["value"] for p, bd in MOCK["bodies"] if p == "/v1.0/order/battery/parameter/update"]
        gc = [bd["gridChargeAmpere"] for p, bd in MOCK["bodies"] if p == "/v1.0/strategy/dynamicControl"]
        assert mx[-1] == 70 and gc[-1] == 40 and b._climb is None
        assert all(y - x <= 5 for x, y in zip([5] + mx, mx)) and all(y - x <= 5 for x, y in zip([5] + gc, gc)), (mx, gc)
        # pause survives a restart
        cfg2 = make_cfg(server, tmp_path)
        cfg2.charge_mode = "on"
        assert bot.GridBot(cfg2).cfg.charge_mode == "test"
        await b.deye.close()
    asyncio.run(go())


def test_battery_forecast(server, tmp_path):
    async def go():
        b = bot.GridBot(make_cfg(server, tmp_path))
        MOCK["soc"], MOCK["batt"] = "60", "800"
        txt = b.battery_forecast(await b.fetch())
        assert "Батарея 60%" in txt and "вистачить на" in txt
        MOCK["batt"] = "-2000"
        b._cache = None
        txt = b.battery_forecast(await b.fetch())
        assert "Повна ≈" in txt                                  # one ETA source (design audit 2026-12-18)
        MOCK["soc"], MOCK["batt"] = "80", "-1200"
        await b.deye.close()
    asyncio.run(go())


def test_invite_link_gives_access(server, tmp_path):
    async def go():
        b = bot.GridBot(make_cfg(server, tmp_path))
        b.state.owners, b.state.owner_claimed, b.state.chats = {10}, True, {10}
        replies = []
        class Msg:
            async def reply_html(self, text, **kw):
                replies.append(text)

            async def reply_photo(self, photo, caption="", **kw):
                replies.append(caption)
        ctx = Ctx()
        ctx.bot.username = "mybot"
        ctx.args = []
        up = Obj(effective_user=Obj(id=10, first_name="O", last_name=None, username=None),
                 effective_chat=Obj(id=10), effective_message=Msg(), callback_query=None)
        await b.cmd_invite(up, ctx)
        code = replies[-1].split("start=")[1].split()[0]
        assert not b.allowed(77, 77)
        ctx.args = [code]
        up2 = Obj(effective_user=Obj(id=77, first_name="Іван", last_name=None, username=None),
                  effective_chat=Obj(id=77), effective_message=Msg(), callback_query=None)
        await b.cmd_start(up2, ctx)
        assert b.allowed(77, 77) and 77 in b.state.chats
        assert code not in b._invites()                      # one use only
        await b.deye.close()
    asyncio.run(go())


class DashBot(FakeBot):
    def __init__(self):
        super().__init__()
        self.photos, self.edits, self.pins = [], [], []

    async def send_photo(self, chat, photo, caption="", **kw):
        self.photos.append((chat, caption))
        return Obj(message_id=900 + len(self.photos))

    async def pin_chat_message(self, chat, mid, **kw):
        self.pins.append((chat, mid))

    async def unpin_chat_message(self, chat, mid, **kw):
        pass

    async def edit_message_media(self, media, chat_id=None, message_id=None, **kw):
        self.edits.append((chat_id, message_id))


def test_live_panel_pins_and_updates_only_on_change(server, tmp_path):
    async def go():
        b = bot.GridBot(make_cfg(server, tmp_path))
        b.state.chats, b.state.owners, b.state.owner_claimed = {5}, {5}, True
        ctx = Ctx()
        ctx.bot = DashBot()
        up = Obj(effective_user=Obj(id=5), effective_chat=Obj(id=5), effective_message=None, callback_query=None)
        MOCK["voltage"] = "231.4"
        await b.cmd_dashboard(up, ctx)
        assert ctx.bot.pins == [(5, 901)]
        await b.update_dashboards(ctx)
        await b.update_dashboards(ctx)                      # nothing changed: no second edit
        assert ctx.bot.edits == [(5, 901)]
        MOCK["voltage"] = "180"
        b._cache = None
        await b.fetch()
        await b.update_dashboards(ctx)
        assert len(ctx.bot.edits) == 2
        MOCK["voltage"] = "231.4"
        await b.deye.close()
    asyncio.run(go())


def test_quiet_hours(server, tmp_path):
    from datetime import datetime as _dt
    cfg = make_cfg(server, tmp_path)
    b = bot.GridBot(cfg)
    now = _dt.now(cfg.tz)
    h = now.hour
    cfg.quiet_hours = f"{h:02d}:00-{(h + 1) % 24:02d}:00"
    assert b.quiet_now()
    cfg.quiet_hours = f"{(h + 2) % 24:02d}:00-{(h + 3) % 24:02d}:00"
    assert not b.quiet_now()


def _init_data(token, uid):
    import hashlib, hmac, json as _j
    from urllib.parse import urlencode
    pairs = {"auth_date": str(int(time.time())), "user": _j.dumps({"id": uid, "first_name": "O"}), "query_id": "q"}
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


def test_miniapp_auth_and_api(server, tmp_path):
    import httpx
    from webapp import MiniApp, check_init_data
    assert check_init_data(_init_data("x", 5), "x")["id"] == 5
    assert check_init_data(_init_data("x", 5), "other") is None
    assert check_init_data(_init_data("x", 5).replace("first_name", "first_nam"), "x") is None

    class MB:
        async def set_chat_menu_button(self, **kw):
            MB.kw = kw

    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.miniapp_url = "https://example.test"
        b = bot.GridBot(cfg)
        b.state.chats, b.state.owners, b.state.owner_claimed = {5}, {5}, True
        await b.fetch()
        m = MiniApp(b, port=0)
        await m.start(Obj(bot=MB()))
        port = m._runner.addresses[0][1]
        assert MB.kw["menu_button"].web_app.url == "https://example.test/"
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            assert (await c.get("/api/state")).status_code == 403
            assert (await c.get("/api/state", headers={"X-Init-Data": _init_data("x", 99)})).status_code == 403
            r = await c.get("/api/state", headers={"X-Init-Data": _init_data("x", 5)})
            assert r.status_code == 200 and r.json()["owner"] is True and r.json()["soc"] is not None
            assert "<html" in (await c.get("/")).text
        await m.stop()
        await b.deye.close()
    asyncio.run(go())


def test_stranger_pressing_a_button_asks_the_owner(server, tmp_path):
    async def go():
        b = bot.GridBot(make_cfg(server, tmp_path))
        b.state.chats, b.state.owners, b.state.owner_claimed = {5}, {5}, True
        fb = FakeBot()
        b._tg_bot = fb
        m = Msg(77)
        up = Obj(effective_user=Obj(id=77, first_name="Іван", last_name=None, username=None),
                 effective_chat=Obj(id=77), effective_message=m, callback_query=None)
        await b.cmd_voltage(up, Ctx())
        assert "власнику" in m.replies[-1]
        assert fb.sent and fb.sent[0][0] == 5 and "Іван" in fb.sent[0][1]
        await b.deye.close()
    asyncio.run(go())


def test_upgrade_announced_once(server, tmp_path):
    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.announce = True
        b = bot.GridBot(cfg)
        b.state.chats.add(42)
        ctx = Ctx()
        await b.poll(ctx)
        await b.poll(ctx)
        assert sum("оновився" in t for _, t in ctx.bot.sent) == 1
        b2 = bot.GridBot(cfg)
        ctx2 = Ctx()
        await b2.poll(ctx2)
        assert not any("оновився" in t for _, t in ctx2.bot.sent)   # survives restarts
        await b.deye.close(); await b2.deye.close()
    asyncio.run(go())


def _fill_history(b, days=3, now=None):
    import math as _m
    now = now or time.time()
    t0 = now - days * 86400
    b.history.add_event(t0, "on")
    for i in range(int(days * 288)):
        ts = t0 + i * 300
        h = (ts % 86400) / 3600
        off = 8 <= h < 11
        if off and b.history.db.execute("SELECT state FROM events ORDER BY ts DESC LIMIT 1").fetchone()[0] == "on":
            b.history.add_event(ts, "off")
        if not off and b.history.db.execute("SELECT state FROM events ORDER BY ts DESC LIMIT 1").fetchone()[0] == "off":
            b.history.add_event(ts, "on")
        v = 0 if off else 165 + 15 * _m.sin(i / 20)
        soc = 90 - (h - 8) * 10 if off else 80
        load = 800 + 1200 * (18 <= h < 22)
        batt = load / 0.95 if off else -1500
        b.history.add_sample(ts, v, soc, load, batt, "off" if off else "on", None if off else load + 1500, 50)


def test_smart_features(server, tmp_path):
    import smart
    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.charge_mode, cfg.charge_bands, cfg.charge_max_amps, cfg.grid_limit_kw = "test", "154:20,180:110", 110, 7
        cfg.on_voltage = 130
        b = bot.GridBot(cfg)
        b.state.chats, b.state.owners, b.state.owner_claimed = {5}, {5}, True
        _fill_history(b)
        prof = smart.LoadProfile(b.history.db, cfg.tz)
        assert prof.ready and 700 < prof.mean < 1500
        assert prof.runtime(5000, time.time()) > 3600
        res = smart.tune_bands(b.history.db, 110, 140)
        assert res.ready and res.bands.endswith(":110") and len(res.bands.split(",")) == 6
        assert smart.unusual_load(prof, 9000, time.time()) is not None
        assert smart.unusual_load(prof, 900, time.time()) is None
        caps = smart.battery_capacity_estimates(b.history.db)
        assert caps and all(c > 0 for c in caps)
        adv = smart.precharge_advice(prof, 20, 10.0, 10, (time.time() + 3600, time.time() + 8 * 3600))
        assert adv and adv.target_soc > 20
        txt = b.week_text()
        assert "Підсумок тижня" in txt and "кВт·год" in txt
        await b.fetch()
        assert "звичним" in b.battery_forecast(b._cache[1])
        json.dumps(b.ask_context(), default=str)
        # tune suggestion -> apply
        ctx = Ctx()
        await b.suggest_tuning(ctx)
        assert any("Пропоную" in t for _, t in ctx.bot.sent)
        q = Query(5, "tune:yes")
        q.message = Obj(reply_html=lambda *a, **k: asyncio.sleep(0))
        async def _noop(*a, **k):
            pass
        q.edit_message_reply_markup = _noop
        q.answer = _noop
        await b.on_tune(Obj(callback_query=q), ctx)
        assert b.cfg.charge_bands == b._tune_pending.bands and b._tuning_file.exists()
        await b.deye.close()
    asyncio.run(go())


@pytest.mark.parametrize("clock", ["12:00:00", "23:00:00", "23:59:30", "00:00:30"])
def test_next_outage_and_precharge_toggle(server, tmp_path, monkeypatch, clock):
    """Frozen clock (a fixed Kyiv date): the real clock made this fail once at 23:59, when the made-up outage
    "30 min from now" was clamped to 23:59, already begun, so there was no next outage."""
    from datetime import datetime as _dt, timedelta as _td
    cfg = make_cfg(server, tmp_path)
    cfg.charge_mode, cfg.charge_bands, cfg.charge_max_amps = "on", "154:20,180:110", 110
    cfg.schedule_channel, cfg.schedule_file = "cek_info", tmp_path / "s.json"
    frozen = _dt.fromisoformat(f"2026-12-17T{clock}").replace(tzinfo=cfg.tz)

    class FrozenDatetime(_dt):
        @classmethod
        def now(cls, tz=None):
            return frozen.astimezone(tz) if tz else frozen.replace(tzinfo=None)
    monkeypatch.setattr(bot, "datetime", FrozenDatetime)
    monkeypatch.setattr(bot.time, "time", lambda: frozen.timestamp())
    b = bot.GridBot(cfg)

    # an outage from 30 min from now (whole minutes), 3 hours long, written per day the way the schedule keeps it
    start = (frozen + _td(minutes=30)).replace(second=0)
    end = start + _td(hours=3)
    days: dict[str, list] = {}
    t = start
    while t < end:
        midnight = _dt.combine(t.date() + _td(days=1), _dt.min.time(), tzinfo=cfg.tz)
        stop = min(end, midnight)
        a_m = t.hour * 60 + t.minute
        days.setdefault(t.date().isoformat(), []).append((a_m, a_m + round((stop - t).total_seconds() / 60)))
        t = stop
    b.sched.days = days
    assert b.next_outage() == (start.timestamp(), end.timestamp())   # joined across midnight when it crosses

    # one already under way is not "next"
    b.sched.days = {frozen.date().isoformat(): [(frozen.hour * 60 + frozen.minute, 1440)]}
    assert b.next_outage() is None

    b.start_precharge(frozen.timestamp() + 60, 80)
    assert b.ramp.hold_seconds == 0
    b.end_precharge()
    assert b.ramp.hold_seconds == cfg.charge_hold_minutes * 60


def test_air_alerts_parse_and_notify(server, tmp_path):
    import airalert
    now = time.time()
    alerts = [
        {"id": 1, "location_title": "Дніпропетровська область", "location_type": "oblast", "location_oblast_uid": 9,
         "alert_type": "air_raid", "started_at": "2026-12-12T10:00:00.000Z", "finished_at": None, "alert_level": "red",
         "threats": [{"threat_type": "ballistic_missiles", "level": "red"}]},
        {"id": 2, "location_title": "м. Дніпро", "location_type": "city", "location_oblast_uid": 9, "location_raion": "Дніпровський район",
         "alert_type": "air_raid", "started_at": "2026-12-12T10:05:00.000Z", "finished_at": None,
         "threats": [{"threat_type": "drones"}]},
        {"id": 3, "location_title": "Харківська область", "location_type": "oblast", "location_oblast_uid": 22,
         "alert_type": "air_raid", "started_at": "2026-12-12T10:00:00.000Z", "finished_at": None},
    ]
    st = airalert.summarize(alerts, "9", "Дніпро", now)
    assert st.active and st.place == "м. Дніпро" and set(st.threats) == {"ballistic_missiles", "drones"} and st.level == "red"
    assert not airalert.summarize(alerts[2:], "9", "Дніпро", now).active
    # a hromada elsewhere in the oblast is not ours
    other = [{"location_title": "Павлоградська громада", "location_type": "hromada", "location_oblast_uid": 9, "alert_type": "air_raid"}]
    assert not airalert.summarize(other, "9", "Дніпро", now).active

    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.air_alerts, cfg.alerts_token = True, "tok"
        cfg.air_default_on = True
        b = bot.GridBot(cfg)
        b.state.chats.add(1)
        seq = [st, airalert.summarize(alerts[:1], "9", "Дніпро", now), airalert.AirState(checked=now)]
        async def fake_fetch(now):
            return seq.pop(0)
        b.air.fetch = fake_fetch
        ctx = Ctx()
        await b.check_air(ctx)
        await b.check_air(ctx)   # still on, nothing new
        await b.check_air(ctx)   # all clear
        texts = [t for _, t in ctx.bot.sent]
        assert "Повітряна тривога" in texts[0] and "балістичні" in texts[0] and "шахеди" in texts[0]
        assert "Відбій" in texts[-1] and len(texts) == 2
        await b.deye.close()
    asyncio.run(go())


def test_air_alerts_per_chat_opt_out(server, tmp_path):
    import airalert
    now = time.time()
    on = airalert.AirState(active=True, place="м. Дніпро", threats=["drones"], since=now, checked=now)

    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.air_alerts, cfg.alerts_token = True, "tok"
        cfg.air_default_on = True
        b = bot.GridBot(cfg)
        b.state.chats.update({1, 2, -100})
        b.state.owners.add(1)
        b.state.approved["2"] = "Петро"
        # user 2 turns alerts off with /alerts off
        up, m = Obj(effective_chat=Obj(id=2), effective_user=Obj(id=2), effective_message=Msg(2), callback_query=None), None
        await b.cmd_alerts(up, Obj(args=["off"]))
        assert "вимкн" in up.effective_message.replies[-1].lower()
        assert b.air_subscribers() == {1, -100}
        # a non-owner cannot switch a group off
        await b.cmd_alerts(Obj(effective_chat=Obj(id=-100), effective_user=Obj(id=2),
                               effective_message=Msg(-100), callback_query=None), Obj(args=["off"]))
        assert -100 in b.air_subscribers()
        seq = [on]
        async def fake_fetch(now):
            return seq.pop(0) if seq else on
        b.air.fetch = fake_fetch
        ctx = Ctx()
        await b.check_air(ctx)
        assert {c for c, _ in ctx.bot.sent} == {1, -100}
        # and back on
        await b.cmd_alerts(up, Obj(args=["on"]))
        assert b.air_subscribers() == {1, 2, -100}
        await b.deye.close()
    asyncio.run(go())


def test_air_backup_sources_and_failover(server, tmp_path):
    import airalert
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Kyiv")
    now = time.time()
    ub = {"states": {"Дніпропетровська область": {"alertnow": True, "changed": "2026-12-12 12:07:21"},
                     "Харківська область": {"alertnow": False}}}
    st = airalert.summarize_ubilling(ub, "Дніпропетровська область", tz, now)
    assert st.active and st.kinds == ["air_raid"] and st.since < now
    assert not airalert.summarize_ubilling({"states": {"Дніпропетровська область": {"alertnow": False}}},
                                           "Дніпропетровська область", tz, now).active
    ua = [{"regionId": "9", "regionType": "State", "regionName": "Дніпропетровська область",
           "activeAlerts": [{"regionId": "9", "type": "AIR", "lastUpdate": "2026-12-12T10:00:00Z"}]},
          {"regionId": "22", "regionType": "State", "regionName": "Харківська область",
           "activeAlerts": [{"type": "AIR"}]}]
    st = airalert.summarize_ukrainealarm(ua, {"9"}, now)
    assert st.active and st.place == "Дніпропетровська область"
    assert not airalert.summarize_ukrainealarm(ua[1:], {"9"}, now).active

    a = airalert.AirAlerts("tok", ua_alarm_key="k", free_source=True, tz=tz)
    # owner 2026-12-18: alerts.in.ua, then NEPTUN's alert relay; Ukraine Alarm with a key; ubilling only if on
    assert a.sources == ["alerts.in.ua", "neptun", "ukrainealarm", "ubilling"]
    assert airalert.AirAlerts("tok", tz=tz).sources == ["alerts.in.ua", "neptun"]
    assert airalert.AirAlerts(free_source=False).sources == ["neptun"]    # no token: NEPTUN's relay alone still works
    assert airalert.AirAlerts(free_source=False, neptun_alerts=False).sources == []

    async def bad(now):
        raise RuntimeError("down")
    async def good(now):
        return airalert.AirState(active=True, place="Дніпропетровська область", checked=now)
    a._fetch_alerts_in_ua, a._fetch_neptun, a._fetch_ukrainealarm, a._fetch_ubilling = bad, bad, bad, good
    got = asyncio.run(a.fetch(now))
    assert got.active and got.source == "ubilling" and set(a.errors) == {"alerts.in.ua", "neptun", "ukrainealarm"}

    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.air_alerts, cfg.alerts_token = True, "tok"
        cfg.air_default_on = True
        b = bot.GridBot(cfg)
        b.state.chats.add(1)
        seq = [airalert.AirState(active=True, place="м. Дніпро", checked=now, source="alerts.in.ua"),
               airalert.AirState(active=False, checked=now, source="ubilling"),     # backup took over: no all-clear
               airalert.AirState(active=False, checked=now, source="ubilling")]
        async def fake_fetch(now):
            return seq.pop(0)
        b.air.fetch = fake_fetch
        sent = []
        async def send_message(chat, text, **kw):
            sent.append(kw.get("disable_notification"))
        ctx = Ctx()
        ctx.bot.send_message = send_message
        for _ in range(3):
            await b.check_air(ctx)
        assert sent == [True]          # one alert, and it is silent
        await b.deye.close()
    asyncio.run(go())


# ---- air alerts: restart memory, announcing across a source switch, the real end time (2026-12-18) ---------------
def _air_bot(server, tmp_path, seq):
    import airalert
    cfg = make_cfg(server, tmp_path)
    cfg.air_alerts, cfg.alerts_token, cfg.air_default_on = True, "tok", True
    b = bot.GridBot(cfg)
    b.state.chats.add(1)
    async def fake_fetch(now):
        return seq.pop(0)
    b.air.fetch = fake_fetch
    sent = []
    async def send_message(chat, text, **kw):
        sent.append(text)
    ctx = Ctx()
    ctx.bot.send_message = send_message
    return b, ctx, sent, airalert


def test_air_restart_during_an_alert_neither_repeats_nor_loses_the_all_clear(server, tmp_path):
    import airalert
    now = time.time()
    path = tmp_path / "air_state.json"
    path.write_text(json.dumps({"active": True, "level": "red", "since": now - 1800, "place": "м. Дніпро",
                                "kinds": ["air_raid"], "threats": [], "source": "alerts.in.ua", "checked": now - 60}))

    async def go():
        seq = [airalert.AirState(active=True, level="red", since=now - 1800, place="м. Дніпро", checked=now,
                                 source="alerts.in.ua", kinds=["air_raid"]),
               airalert.AirState(checked=now, source="alerts.in.ua", ended=now - 1800 + 3600)]
        b, ctx, sent, _ = _air_bot(server, tmp_path, seq)
        assert b.air.state_path == path and b.air.state.active   # the bot passes the path; the alert is restored
        await b.check_air(ctx)
        assert sent == [], "a restart during an alert does not repeat «тривога»"
        await b.check_air(ctx)
        assert len(sent) == 1 and "Відбій" in sent[0] and "1 год" in sent[0], sent
        await b.deye.close()
    asyncio.run(go())


def test_air_source_switch_announces_real_changes_only(server, tmp_path):
    async def go():
        import airalert
        now = time.time()
        on = dict(active=True, level="red", since=now - 600, place="м. Дніпро", kinds=["air_raid"], checked=now)
        seq = [airalert.AirState(**on, source="alerts.in.ua"),          # told: тривога
               airalert.AirState(checked=now, source="ubilling"),       # a blip to the backup: quiet
               airalert.AirState(checked=now, source="ubilling"),       # still the backup's quiet view
               airalert.AirState(checked=now, source="alerts.in.ua"),   # main is back, really over: the all-clear
               airalert.AirState(**dict(on, place="Дніпропетровська область"), source="ubilling"),   # blip, on: quiet
               airalert.AirState(checked=now, source="alerts.in.ua"),   # back, off: nothing was told, nothing to say
               # alerts.in.ua is suspect (the backup disagrees): the backup's alert is announced
               airalert.AirState(**dict(on, place="Дніпропетровська область"), source="ubilling",
                                 error=airalert.MISMATCH_UK)]
        b, ctx, sent, _ = _air_bot(server, tmp_path, seq)
        for n in range(7):
            await b.check_air(ctx)
        assert len(sent) == 3, sent
        assert "Відбій" not in sent[0] and "Відбій" in sent[1] and "Дніпропетровська область" in sent[2]
        await b.deye.close()
    asyncio.run(go())


def test_air_all_clear_uses_the_real_end_not_the_grace(server, tmp_path):
    async def go():
        import airalert
        now = time.time()
        seq = [airalert.AirState(active=True, level="red", since=now - 1500, place="м. Дніпро", checked=now,
                                 source="alerts.in.ua", kinds=["air_raid"]),
               airalert.AirState(checked=now, source="alerts.in.ua", ended=now - 1500 + 1200)]   # ended 5 min ago
        b, ctx, sent, _ = _air_bot(server, tmp_path, seq)
        await b.check_air(ctx)
        await b.check_air(ctx)
        assert "Тривала 20 хв" in sent[-1], sent[-1]
        log = json.loads((tmp_path / "air_log.json").read_text())
        assert abs(log[-1]["end"] - (now - 300)) < 1
        await b.deye.close()
    asyncio.run(go())


def test_weather_forecast_and_risks():
    import weather
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("Europe/Kyiv")
    data = {"hourly": {"time": ["2026-12-12T00:00", "2026-12-12T01:00", "2026-12-13T03:00"],
                       "temperature_2m": [-3.0, -4.5, -14.0], "weather_code": [3, 71, 75]},
            "daily": {"time": ["2026-12-12", "2026-12-13"], "temperature_2m_min": [-5.0, -14.0],
                      "temperature_2m_max": [1.0, -6.0], "weather_code": [71, 75],
                      "wind_gusts_10m_max": [30.0, 70.0], "precipitation_sum": [1.0, 8.0]}}
    now = datetime(2026, 12, 12, 1, 30, tzinfo=tz).timestamp()
    f = weather.parse(data, tz, now)
    assert f.now_temp == -4.5 and f.now_code == 71
    assert f.days[0].risks() == [] and set(f.days[1].risks()) == {"frost", "wind", "storm"}
    assert f.min_temp(now, now + 2 * 86400) == -14.0
    assert weather.cold_margin(5) == 1.0 and abs(weather.cold_margin(-10) - 1.2) < 1e-9 and weather.cold_margin(-40) == 1.35
    assert f.as_dict()["days"][1]["risks"]


def test_watchdog_ping(server, tmp_path, monkeypatch):
    hits = []
    class C:
        def __init__(self, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def post(self, url, content=None, **kw):
            hits.append(url)
    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.healthcheck_url = "https://hc-ping.com/abc/"
        b = bot.GridBot(cfg)
        real = b.http
        b.http = C()
        b._last_ok_poll = time.time()
        await b.ping_watchdog(Ctx())
        b._last_ok_poll = time.time() - 3600
        await b.ping_watchdog(Ctx())
        b.http = real
        await b.deye.close()
    asyncio.run(go())
    assert hits == ["https://hc-ping.com/abc", "https://hc-ping.com/abc/fail"]


def test_weather_text_and_menu(server, tmp_path):
    import weather
    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.weather = True
        b = bot.GridBot(cfg)
        now = time.time()
        day = datetime.fromtimestamp(now, cfg.tz).strftime("%Y-%m-%d")
        b.weather.forecast = weather.Forecast(fetched=now, now_temp=-3, now_code=71, days=[
            weather.Day(day, -5, 1, 71, 30, 1), weather.Day(day, -14, -6, 75, 70, 8)])
        txt = b.weather_text()
        assert "Погода" in txt and "Завтра" in txt and "мороз до -14" in txt
        kb = b.menu_kb(1, 1)
        assert all(len(r) <= 2 for r in kb.inline_keyboard)
        assert any(btn.callback_data == "weather" for r in kb.inline_keyboard for btn in r)
        await b.deye.close()
    asyncio.run(go())


def test_no_messages_about_mac_downtime(server, tmp_path):
    async def go():
        cfg = make_cfg(server, tmp_path)
        b = bot.GridBot(cfg)
        b.state.chats.add(1)
        now = time.time()
        b.state.last_ok = now - 5 * 3600          # Mac slept 5 hours
        b._last_tick = now - 5 * 3600
        b._skip_until = now + 60                  # first poll after waking still fails
        ctx = Ctx()
        await b._poll(ctx)
        assert ctx.bot.sent == [] and not b.state.stale_alerted
        # the inverter really going quiet while the Mac is awake still warns
        b._awake_since = now - 2 * 3600
        await b.check_stale(ctx, now)
        assert b.state.stale_alerted and len(ctx.bot.sent) == 1
        # and the "bot was offline" note is off by default
        b._prev_live, b._cache = now - 3600, (now, None)
        ctx2 = Ctx()
        try:
            await b.smart_tick(ctx2)
        except Exception:
            pass
        assert not any("offline" in t or "не працював" in t for _, t in ctx2.bot.sent)
        await b.deye.close()
    asyncio.run(go())


def test_air_alert_messages_are_opt_in_by_default(server, tmp_path):
    import airalert
    now = time.time()

    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.air_alerts, cfg.alerts_token = True, "tok"
        assert cfg.air_default_on is False
        b = bot.GridBot(cfg)
        b.state.chats.update({1, 2})
        b.state.owners.add(1)
        b.air.fetch = lambda now: asyncio.sleep(0, airalert.AirState(active=True, place="м. Дніпро", checked=now))
        ctx = Ctx()
        await b.check_air(ctx)
        assert ctx.bot.sent == []                  # nobody chose: no Telegram message
        assert b.live_dict()["air_alert"]["active"]   # the app, menu bar and Hub still see it
        up = Obj(effective_chat=Obj(id=1), effective_user=Obj(id=1), effective_message=Msg(1), callback_query=None)
        await b.cmd_alerts(up, Obj(args=["on"]))
        assert b.air_subscribers() == {1}
        await b.deye.close()
    asyncio.run(go())


def test_neptun_reason_for_dnipro(server, tmp_path):
    import airalert
    now = time.time()
    iso = lambda dt: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now - dt))
    tracks = [
        {"id": "a", "type": "uav", "region": "Дніпропетровська область", "lat": 48.50, "lon": 35.10,
         "status": "active", "updatedAt": iso(30), "explanationShort": "БпЛА курсом на Дніпро"},
        {"id": "b", "type": "ballistic", "region": "Дніпропетровська область", "lat": 48.0, "lon": 35.0,
         "areaOnly": True, "status": "active", "updatedAt": iso(10)},
        {"id": "c", "type": "mig31k", "region": "Дніпропетровська область", "advisory": True, "status": "active"},
        {"id": "d", "type": "uav", "region": "Одеська область", "lat": 46.3, "lon": 30.6, "status": "active"},
        {"id": "e", "type": "kab", "region": "Дніпропетровська область", "lat": 48.4, "lon": 35.0,
         "status": "resolved"},
        {"id": "f", "type": "missile", "region": "Запорізька область", "lat": 47.9, "lon": 35.2,
         "status": "active", "updatedAt": iso(5), "explanationShort": "Ракета на північ"},
        {"id": "g", "type": "uav", "region": "Дніпропетровська область", "status": "active", "updatedAt": iso(7200)},
    ]
    v = airalert.summarize_neptun(tracks, "Дніпропетровська область", 48.4647, 35.0462, now)
    assert v.types == ["ballistic_missiles", "cruise_missiles", "drones"]   # advisory, resolved, far, stale skipped
    assert [x["type"] for x in v.nearby] == ["drones", "cruise_missiles"] and v.nearby[0]["km"] < 10
    assert airalert.summarize_neptun([None, "x", {}], "Дніпропетровська область", 48.4, 35.0, now).types == []

    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.air_alerts, cfg.alerts_token, cfg.air_default_on, cfg.neptun = True, "", True, True
        b = bot.GridBot(cfg)
        b.state.chats.add(1)
        assert b.neptun is not None
        async def official(now):
            return airalert.AirState(active=True, place="Дніпропетровська область", kinds=["air_raid"],
                                     checked=now, source="ubilling")
        b.air.fetch = official
        async def nep(now):
            return v
        b.neptun.fetch = nep
        ctx = Ctx()
        await b.check_air(ctx)
        text = ctx.bot.sent[-1][1]
        # owner 2026-12-18 (decision card): the NEPTUN credit lives in Settings → About only, not in the alert
        assert "балістичні" in text and "NEPTUN" not in text
        d = b.live_dict()["air_alert"]
        assert d["threat_source"] == "neptun" and not d["threat_credit"] and d["nearby"]
        await b.check_air(ctx)          # same picture: nothing new sent
        assert len(ctx.bot.sent) == 1
        await b.deye.close()
    asyncio.run(go())


def test_air_screens_get_no_source_names(server, tmp_path):
    """Owner 2026-12-18: no source names on screens or in alert texts; NEPTUN's credit in Settings → About only."""
    import airalert
    async def go():
        now = time.time()
        seq = [airalert.AirState(active=True, level="red", since=now - 60, place="Дніпровський район", checked=now,
                                 kinds=["air_raid"], source="neptun", threat_source="neptun")]
        b, ctx, sent, _ = _air_bot(server, tmp_path, seq)
        await b.check_air(ctx)
        assert "NEPTUN" not in sent[0] and "neptun.in.ua" not in sent[0]
        assert "alerts.in.ua" not in sent[0] and "резерв" not in sent[0]
        async def boom(now):
            raise RuntimeError("alerts.in.ua HTTP 429")
        b.air.fetch = boom
        await b.check_air(ctx)
        assert b.air.state.error == airalert.NEUTRAL_FAIL_UK
        b.write_live()
        d = json.loads(b.cfg.state_file.with_name("live.json").read_text())["air_alert"]
        shown = " ".join(str(d.get(k) or "") for k in ("error", "threat_credit", "stale_text", "warn_text", "kind_text"))
        assert "alerts.in.ua" not in shown and "ubilling" not in shown and d["source"] == "neptun"   # kept for diagnostics
        await b.deye.close()
    asyncio.run(go())


def test_air_alert_message_names_the_inbound_threat(server, tmp_path):
    import airalert
    async def go():
        now = time.time()
        seq = [airalert.AirState(active=True, level="red", since=now - 30, place="м. Дніпро", checked=now,
                                 kinds=["air_raid"], source="alerts.in.ua", threats=["drones"])]
        b, ctx, sent, _ = _air_bot(server, tmp_path, seq)
        class V:
            nearby, tracks, types = [], 2, ["drones"]
            inbound = {"type": "drones", "km": 60, "eta_min": 21, "count": 2}
        class Nep:
            async def fetch(self, now):
                return V()
        b.neptun = Nep()                                   # the test config has NEPTUN off
        await b.check_air(ctx)
        assert "🎯 На місто: ударні дрони (шахеди) ×2 · ~60 км · ≈21 хв" in sent[0]
        assert "NEPTUN" not in sent[0]                     # the credit is in Settings → About only (owner 2026-12-18)
        await b.deye.close()
    asyncio.run(go())


def test_neptun_credit_only_in_settings_and_about():
    """Owner 2026-12-18 (decision card): the NEPTUN credit is in settings/about places, nowhere on alert screens."""
    from pathlib import Path
    root = Path(__file__).parent
    need = ("macapp/Sources/DeyeEnergy/BotSettingsPage.swift", "miniapp.html",
            "screens/luma-tv/luma-tv-local/src/dev/luma/tv/MainActivity.java")
    if not all((root / f).exists() for f in need):   # the server's test copy lacks some of them (macapp/ alone is no sign)
        pytest.skip("the server's test copy has no macapp/ or screens/: this check runs on the Mac")
    assert "neptun.in.ua" in (root / "macapp/Sources/DeyeEnergy/BotSettingsPage.swift").read_text()
    mini = (root / "miniapp.html").read_text()
    assert "neptun.in.ua" in mini[mini.index('id="airPrefCard"'):mini.index('id="airPrefCard"') + 1200]
    assert "NEPTUN" in (root / "screens/luma-tv/luma-tv-local/src/dev/luma/tv/MainActivity.java").read_text()
    assert "NEPTUN_CREDIT" not in (root / "bot.py").read_text()


def test_air_sources_failing_never_crash_spam_or_read_as_calm(server, tmp_path, monkeypatch):
    """Round 5 (2026-12-18): NEPTUN down, alerts.in.ua 500 / 429 / bad JSON, both down. The bot keeps running, the
    alert is announced once, the screens get «дані тривог застарілі» once nothing answered for 3 min, and a 429
    pauses alerts.in.ua (Retry-After) instead of asking every 15 s."""
    import httpx, airalert
    mode = {"m": "ok"}
    calls = {"ain": 0}
    active = {"alerts": [{"id": 1, "location_title": "м. Дніпро", "location_type": "city",
                          "location_oblast": "Дніпропетровська область", "location_oblast_uid": 332,
                          "alert_type": "air_raid", "started_at": "2026-12-18T10:00:00.000Z", "finished_at": None}]}
    nep = {"raions": [], "oblasts": [{"key": "dp", "name": "Дніпропетровська область",
                                      "since": "2026-12-18T10:00:00Z", "level": "red"}]}

    def handler(req):
        u, m = str(req.url), mode["m"]
        if "alerts.in.ua" in u:
            if "month_ago" in u:
                return httpx.Response(200, json={"alerts": []})
            calls["ain"] += 1
            if m == "429":
                return httpx.Response(429, headers={"Retry-After": "120"})
            if m in ("500", "both"):
                return httpx.Response(500)
            if m == "bad":
                return httpx.Response(200, content=b"<html>oops")
            return httpx.Response(200, json=active)
        if "neptun" in u:
            if m in ("nepdown", "both", "bad"):
                raise httpx.ConnectError("down")
            return httpx.Response(200, json=nep if "/alerts" in u else {"threats": []})
        return httpx.Response(404)

    async def go():
        cfg = make_cfg(server, tmp_path)
        cfg.air_alerts, cfg.alerts_token, cfg.air_default_on, cfg.neptun = True, "tok", True, True
        b = bot.GridBot(cfg)
        b.state.chats.add(1)
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        b.air.client = client
        if b.neptun is not None:
            b.neptun.client = client
        sent = []
        async def send_message(chat, text, **kw):
            sent.append(text)
        ctx = Ctx()
        ctx.bot.send_message = send_message
        t = {"now": 1797590000.0}
        monkeypatch.setattr(bot.time, "time", lambda: t["now"])
        steps = ["ok", "nepdown", "500", "429", "429", "429", "bad", "both", "both", "both", "both", "both",
                 "both", "both", "both", "both", "both", "both", "both", "both", "both", "ok"]
        stale_seen = None
        for i, m in enumerate(steps):
            mode["m"] = m
            n0 = calls["ain"]
            await b.check_air(ctx)                       # must never raise
            if m == "429" and steps[i - 1] == "429":
                assert calls["ain"] == n0                # paused after the first 429: no request
            d = b.live_dict()["air_alert"]
            if m == "both" and stale_seen is None and d.get("stale_text"):
                stale_seen = i
            if m == "both":
                assert d["active"]                       # old data never flips to «no alert»
                assert "alerts.in.ua" not in str(d.get("error")) and "NEPTUN" not in str(d.get("error"))
            t["now"] += 15
        assert len(sent) == 1 and "тривог" in sent[0].lower()   # announced once, no flapping messages
        # the last answer was at step 5 (NEPTUN, alerts.in.ua paused): the note comes once that is over 3 min old
        assert stale_seen is not None and (stale_seen - 5) * 15 in range(181, 181 + 15)
        assert not b.live_dict()["air_alert"].get("stale_text")  # back: the note goes away
        await client.aclose()
        await b.deye.close()
    asyncio.run(go())
