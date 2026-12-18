"""🎛 Quick charging presets (2026-12-18): they set a goal or a lower limit only; every raise still goes +5 A after a
stable hold through charge_safety.StepPolicy, and no preset ever sends peak shaving. Nothing here talks to Deye."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import bot
import charge_now as chargenow
import charge_presets as cp
from test_bot import Ctx, server  # noqa: F401  (pytest fixture)
from test_charge_now import _fakes, _live_bot
from test_features import _reading, _steady

KYIV = ZoneInfo("Europe/Kyiv")


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


# ---- the module -------------------------------------------------------------------------------------------------
def test_every_preset_is_reachable_and_unique():
    keys = [p.key for p in cp.PRESETS]
    assert len(keys) == len(set(keys))
    grouped = [k for g in cp.GROUPS for k in g]
    assert sorted(grouped) == sorted(keys)
    for p in cp.PRESETS:
        assert len(f"cp:pin:{p.key}".encode()) <= 64           # Telegram's callback_data limit
        assert p.kind in ("now", "target", "outage", "cap_a", "cap_kw", "until", "min", "clear", "status")
        if p.kind == "cap_a":
            assert p.value >= cp.MIN_A


def test_amps_for_kw_keeps_the_house_and_never_goes_under_5_a():
    assert cp.amps_for_kw(3, 400, 52) == 50        # (3000 - 400) / 52 = 50
    assert cp.amps_for_kw(1.5, 2000, 52) == 5      # the house alone is over the cap: still 5 A, never 0
    assert cp.amps_for_kw(2, 0, 99) == 35          # a nonsense battery voltage falls back to 52 V


def test_until_morning_is_07_00_next_time():
    late = datetime(2026, 12, 18, 23, 30, tzinfo=KYIV).timestamp()
    early = datetime(2026, 12, 18, 3, 0, tzinfo=KYIV).timestamp()
    assert datetime.fromtimestamp(cp.until_morning(late, KYIV), KYIV) == datetime(2026, 12, 19, 7, 0, tzinfo=KYIV)
    assert datetime.fromtimestamp(cp.until_morning(early, KYIV), KYIV) == datetime(2026, 12, 18, 7, 0, tzinfo=KYIV)


def test_caps_expire_and_kw_never_above_the_grid_limit(tmp_path):
    clk = Clock(1_800_000_000.0)
    p = cp.Presets(tmp_path / "p.json", KYIV, clk)
    c = p.set_cap(cp.BY_KEY["kettle"])
    assert c["unit"] == "a" and c["value"] == 5 and c["ends"] == clk.t + 600
    assert p.cap_amps() == 5
    clk.t += 601
    assert p.cap_amps() is None and p.load()["cap"] is None          # expired and removed
    c = p.set_cap(cp.BY_KEY["kw63"], limit_kw=4.5)
    assert c["value"] == 4.5                                         # the owner's grid draw limit wins
    assert c["ends"] == clk.t + cp.CAP_MAX_S                         # "until cleared" still ends after 12 h
    assert p.cap_amps(house_w=500, batt_v=52) == 75
    p.clear("cap")
    assert p.cap_amps() is None
    q = p.set_cap(cp.BY_KEY["quiet"])
    assert q["unit"] == "kw" and q["value"] == 1.5
    assert p.set_cap(cp.BY_KEY["night"])["unit"] == "a"


def test_pins_and_recent(tmp_path):
    p = cp.Presets(tmp_path / "p.json", KYIV)
    for k in ("n30", "s80", "kettle", "n30", "status"):
        p.remember(k)
    assert p.load()["recent"] == ["n30", "kettle", "s80"]           # newest first, 3 at most, status not kept
    assert p.toggle_pin("wash") is True and p.toggle_pin("wash") is False
    assert p.toggle_pin("nope") is False
    for k in ("n30", "n60", "n120", "s30", "s50", "s80", "s100"):
        p.toggle_pin(k)
    assert len(p.load()["pins"]) == cp.MAX_PINS


def test_target_reached(tmp_path):
    p = cp.Presets(tmp_path / "p.json", KYIV)
    assert p.target_reached(50) is None
    p.set_target(80, "abc")
    assert p.target_reached(79.5) is None and p.target_reached(None) is None
    assert p.target_reached(80)["soc"] == 80


def test_a_broken_file_is_an_empty_state(tmp_path):
    f = tmp_path / "p.json"
    f.write_text("{not json")
    p = cp.Presets(f, KYIV)
    assert p.load() == {"cap": None, "target": None, "pins": [], "recent": [], "low_soc_hold": True}   # on by default (owner 2026-12-18)
    assert p.cap_amps() is None


# ---- in the bot -------------------------------------------------------------------------------------------------
def test_time_presets_make_a_charge_now_request(server, tmp_path):
    b = _live_bot(server, tmp_path)
    msg = b.preset_apply("n60")
    req = b.cn.load()
    assert msg.startswith("✓") and req.minutes == 60 and req.source == "telegram"
    assert b.presets.load()["recent"] == ["n60"]
    assert b.preset_apply("bogus").startswith("Невідомий")
    asyncio.run(b.deye.close())


def test_outage_preset_runs_until_the_scheduled_outage(server, tmp_path):
    b = _live_bot(server, tmp_path)
    b.next_outage = lambda: None
    assert "немає" in b.preset_apply("out") and b.cn.load() is None       # nothing changed without a schedule
    b.next_outage = lambda: (time.time() + 45 * 60 + 5, time.time() + 4 * 3600)
    b.preset_apply("out")
    assert b.cn.load().minutes == 45
    b.next_outage = lambda: (time.time() + 10 * 3600, time.time() + 12 * 3600)
    b.preset_apply("out")
    assert b.cn.load().minutes == chargenow.MAX_MINUTES                   # never longer than 2 h
    asyncio.run(b.deye.close())


def test_target_preset_ends_charge_now_at_the_target(server, tmp_path):
    b = _live_bot(server, tmp_path)
    b.preset_apply("s50")
    rid = b.cn.load().id
    assert b.presets.load()["target"]["request_id"] == rid
    b.charge_now_tick(_reading(220, soc=40, relay="Pull-in"))
    assert not b.cn.load().ended
    b.charge_now_tick(_reading(220, soc=50, relay="Pull-in"))
    req = b.cn.load()
    assert req.ended and req.reason == "target" and b.presets.load()["target"] is None
    assert chargenow.status_text(req, time.time()) == "Ціль досягнута ✓"
    # a target whose request was cancelled some other way is dropped
    b.preset_apply("s80")
    b.charge_now_cancel("widget")
    b.charge_now_tick(_reading(220, soc=60, relay="Pull-in"))
    assert b.presets.load()["target"] is None
    asyncio.run(b.deye.close())


def test_cap_lowers_at_once_and_the_climb_back_is_5_a_steps(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        calls = []
        _fakes(b, calls)
        ctx = Ctx()
        _steady(b, 40)
        b._applied_amps, b._applied_at = 40, time.time() - 3600
        b.ramp.level = len(b.ramp.bands)                      # the voltage band allows the maximum
        r = _reading(220, soc=40, batt=-2000, load=300, relay="Pull-in")
        b.preset_apply("kettle")                              # 5 A for 10 min
        await b.steer_charge(ctx, None, r, 220, time.time())
        assert ("MAX_CHARGE_CURRENT", 5) in calls and b._applied_amps == 5    # lower: at once
        calls.clear()
        b.preset_apply("clear")
        _steady(b, 5)
        await b.steer_charge(ctx, None, r, 220, time.time())
        assert [c for c in calls if c[0] == "MAX_CHARGE_CURRENT"] == [("MAX_CHARGE_CURRENT", 10)]   # +5 A, no jump
        assert not [c for c in calls if c[0] == "peak"]
        await b.deye.close()
    asyncio.run(go())


def test_kw_cap_and_min_preset(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        calls = []
        _fakes(b, calls)
        ctx = Ctx()
        _steady(b, 80)
        b._applied_amps, b._applied_at = 80, time.time() - 3600
        b.ramp.level = len(b.ramp.bands)
        r = _reading(220, soc=40, batt=-2000, load=400, relay="Pull-in")
        b.preset_apply("kw2")                                 # (2000 - 400) / 52 -> 30 A
        await b.steer_charge(ctx, None, r, 220, time.time())
        assert b._applied_amps == 30
        b.preset_apply("n30")
        msg = b.preset_apply("min")                           # cancels Charge now, holds 5 A
        assert "5 А" in msg and b.cn.load().ended
        await b.steer_charge(ctx, None, r, 220, time.time())
        assert b._applied_amps == 5
        assert not [c for c in calls if c[0] == "peak"]
        await b.deye.close()
    asyncio.run(go())


def test_presets_never_bypass_the_step_rule_or_send_peak(server, tmp_path):
    """Every preset in turn, then steer: never more than +5 A at a time and never a peak-shaving order."""
    async def go():
        b = _live_bot(server, tmp_path)
        calls = []
        _fakes(b, calls)
        ctx = Ctx()
        b.next_outage = lambda: (time.time() + 3600, time.time() + 7200)
        _steady(b, 20)
        b._applied_amps, b._applied_at = 20, time.time() - 3600
        b.ramp.level = len(b.ramp.bands)
        r = _reading(220, soc=40, batt=-1000, load=300, relay="Pull-in")
        for p in cp.PRESETS:
            prev = b._applied_amps
            b.preset_apply(p.key)
            _steady(b, prev)
            await b.steer_charge(ctx, None, r, 220, time.time())
            assert b._applied_amps - prev <= 5, p.key
        assert not [c for c in calls if c[0] == "peak"]
        await b.deye.close()
    asyncio.run(go())


def test_status_text_and_keyboards(server, tmp_path):
    b = _live_bot(server, tmp_path)
    b._cache = (time.time(), _reading(190, soc=13, batt=-500, relay="Pull-in"))
    b._applied_amps = 15
    b.preset_apply("night")
    txt = b.preset_status_text()
    assert "13%" in txt and "190 В" in txt and "15 А" in txt and "158" in txt and "обмеження 15 А" in txt
    kb = b.presets_kb()
    datas = [btn.callback_data for row in kb.inline_keyboard for btn in row]
    assert "cp:pin" in datas and datas[0] == "cp:night"            # recent first
    assert all(len(d.encode()) <= 64 for d in datas)
    pins = [btn.callback_data for row in b.presets_kb("pin").inline_keyboard for btn in row]
    assert "cp:pin:kettle" in pins and "cp:menu" in pins
    live = b.presets.live()
    assert live["cap"]["label"].startswith("🌙")
    asyncio.run(b.deye.close())


def test_callbacks_owner_only_and_undo(server, tmp_path):
    class Q:
        def __init__(self, data, uid):
            self.data, self.answered, self.edited = data, [], []
            self.message = None

        async def answer(self, *a, **k):
            self.answered.append((a, k))

        async def edit_message_text(self, text, **k):
            self.edited.append(text)

    class U:
        def __init__(self, data, uid):
            self.callback_query = Q(data, uid)
            self.effective_user = type("X", (), {"id": uid})()

    async def go():
        b = _live_bot(server, tmp_path)
        u = U("cp:n30", 999)                                          # not an owner
        await b.on_preset(u, None)
        assert b.cn.load() is None and u.callback_query.answered[0][1].get("show_alert")
        u = U("cp:n30", 1)
        await b.on_preset(u, None)
        assert b.cn.load().minutes == 30 and "<b>Заряджаю 30 хв</b>" in u.callback_query.edited[0]
        await b.on_preset(U("cp:kettle", 1), None)
        await b.on_preset(U("cp:undo", 1), None)
        assert b.cn.load().ended and b.presets.load()["cap"] is None
        await b.on_preset(U("cp:pin:wash", 1), None)
        assert b.presets.load()["pins"] == ["wash"]
        await b.deye.close()
    asyncio.run(go())
