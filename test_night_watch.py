"""Round 2 (2026-12-18): F56 cycles note, the morning summary, quick words, the owner-only low-SOC 5 A hold and the
widget's preset.request. Nothing here talks to Deye."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import charge_presets as cp
import night_watch as nw
from test_bot import Ctx, server  # noqa: F401  (pytest fixture)
from test_charge_now import _fakes, _live_bot
from test_features import _reading, _steady

KYIV = ZoneInfo("Europe/Kyiv")


# ---- F56 cycles -------------------------------------------------------------------------------------------------
def test_f56_cycles_tell_once_per_episode_and_only_under_shutdown():
    f = nw.F56Cycles()
    t = 1_800_000_000.0
    assert f.start(t, 13, 15) is False                     # one F56 is not a cycle
    assert f.start(t + 600, 13, 15) is True                # the second within 30 min at SOC < shutdown: tell
    assert f.start(t + 900, 13, 15) is False               # once per episode
    f.soc_back(16, 15)                                     # SOC back over the shutdown %: a new episode may tell again
    assert f.start(t + 1000, 13, 15) is False and f.start(t + 1100, 13, 15) is True
    g = nw.F56Cycles()
    assert g.start(t, 40, 15) is False and g.start(t + 60, 40, 15) is False      # SOC fine: never
    h = nw.F56Cycles()
    h.start(t, 13, 15)
    assert h.start(t + 31 * 60, 13, 15) is False           # too far apart
    k = nw.F56Cycles(nw.F56Cycles().state())
    k.start(t, 12, 15)
    k.start(t + 60, 12, 15)
    assert k.start(t + 2 * 3600, 12, 15) is False          # after 60 quiet min: a new episode, needs 2 again
    assert k.start(t + 2 * 3600 + 60, 12, 15) is True
    assert k.tonight(t + 2 * 3600 + 120) == 4


# ---- the night log ----------------------------------------------------------------------------------------------
def _at(h, m=0, day=18):
    return datetime(2026, 12, day, h, m, tzinfo=KYIV)


def test_morning_summary_after_an_outage_night_once():
    n = nw.NightLog()
    assert n.tick(_at(1), 60, False, 0, 20, 0) is None                 # grid off at 01:00
    for i in range(30):                                                # then 30 min of charging at ~190 V
        n.tick(_at(3, i), 60, True, -600, 13 + i / 10, 190 - (i == 5) * 20)
    n.f56(_at(3, 40))
    n.f56(_at(3, 45))
    d = n.tick(_at(7, 1), 60, True, -600, 20, 200)
    assert d and int(d["charge_s"] // 60) == 30 and d["off_s"] == 60 and d["f56"] == 2 and d["v_min"] == 170
    assert d["soc_min"] == 13 and d["soc_last"] == 20
    txt = nw.morning_text(d)
    assert "30 хв" in txt and "13 → 20" in txt and "F56" in txt and "170 В" in txt
    assert n.tick(_at(7, 2), 60, True, -600, 20, 200) is None          # once


def test_no_summary_without_an_outage_and_gaps_are_capped():
    n = nw.NightLog()
    for h in range(0, 7):
        n.tick(_at(h), 3600, True, -100, 50, 220)                      # a gap counts at most 10 min
    assert n.d["charge_s"] == 7 * 600
    assert n.tick(_at(7, 5), 60, True, -100, 60, 220) is None          # grid was never off: no message


def test_store_round_trip(tmp_path):
    s = nw.Store(tmp_path / "n.json")
    f, n = s.load()
    f.start(1.0, 10, 15)
    n.tick(_at(2), 60, False, None, 10, None)
    s.save(f, n)
    f2, n2 = s.load()
    assert f2.starts == [1.0] and n2.night == "2026-12-18"
    (tmp_path / "n.json").write_text("garbage")
    f3, n3 = s.load()
    assert f3.starts == [] and n3.night is None


# ---- quick words + low-SOC hold ------------------------------------------------------------------------------
def test_quick_words():
    m = cp.match_words
    assert m("тихо") == "quiet" and m("Чайник") == "kettle" and m("стоп зарядку") == "min"
    assert m("заряд до 80") == "s80" and m("до 100%") == "s100" and m("30 хв") == "n30" and m("2 год") == "n120"
    assert m("пресети") == "menu" and m("як заряджається?") == "status" and m("прання") == "wash"
    assert m("коли буде світло завтра і чому так довго не було?") is None      # a question is not a command
    assert m("привіт") is None and m("") is None


def test_low_soc_hold_is_on_by_default_and_caps_at_shutdown(tmp_path):
    # owner 2026-12-18 11:21: on by default; an explicit "off" is saved and stays off
    p = cp.Presets(tmp_path / "p.json", KYIV)
    assert p.load()["low_soc_hold"] is True
    assert p.cap_amps(0, 52, soc=12, shutdown=15) == 5
    p.set_low_soc_hold(False)
    assert p.load()["low_soc_hold"] is False
    assert p.cap_amps(0, 52, soc=12, shutdown=15) is None              # off: no cap
    assert cp.Presets(tmp_path / "p.json", KYIV).load()["low_soc_hold"] is False   # stays off after a restart
    p.set_low_soc_hold(True)
    assert p.cap_amps(0, 52, soc=12, shutdown=15) == 5
    assert p.cap_amps(0, 52, soc=16, shutdown=15) is None              # above the shutdown %: the normal climb
    p.set_cap(cp.BY_KEY["wash"])
    assert p.cap_amps(0, 52, soc=12, shutdown=15) == 5 and p.cap_amps(0, 52, soc=40, shutdown=15) == 10


# ---- in the bot ---------------------------------------------------------------------------------------------------
def test_f56_note_once_with_owner_button_and_protection_line(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        ctx = Ctx()
        now = time.time()
        b.f56_started(now - 600, 13)
        b.f56_started(now, 13)
        b._hold = {"reason": "alarm", "label": "F56", "since": now, "held_orders": 0}
        r = _reading(186, soc=13, batt=30, relay="Pull-in")
        from bot import battery_info
        await b.f56_note_tick(ctx, battery_info(r, b.cfg))
        await b.f56_note_tick(ctx, battery_info(r, b.cfg))
        sent = [(c, t, k) for c, t, k in ctx.bot.sent_full] if hasattr(ctx.bot, "sent_full") else ctx.bot.sent
        texts = [x[1] for x in sent]
        assert len([t for t in texts if "F56" in t]) == 1 and "не бот" in texts[0]
        nl = b.night_live(r)
        assert nl["f56_tonight"] == 2 and "не бот" in nl["protection"]
        b._cache = (time.time(), r)
        st = b.preset_status_text()
        assert "🛡" in st and "Захист інвертора за ніч: 2" in st          # no "F56" jargon (design audit 2026-12-18)
        await b.deye.close()
    asyncio.run(go())


def test_low_soc_hold_button_owner_only_and_steer_holds_5_a(server, tmp_path):
    class Q:
        def __init__(self, data):
            self.data, self.answered, self.edited = data, [], []

        async def answer(self, *a, **k):
            self.answered.append(k)

        async def edit_message_text(self, text, **k):
            self.edited.append(text)

    class U:
        def __init__(self, data, uid):
            self.callback_query = Q(data)
            self.effective_user = type("X", (), {"id": uid})()

    async def go():
        b = _live_bot(server, tmp_path)
        b.presets.set_low_soc_hold(False)
        await b.on_preset(U("cp:lowsoc:on", 999), None)
        assert b.presets.load()["low_soc_hold"] is False
        await b.on_preset(U("cp:lowsoc:on", 1), None)
        assert b.presets.load()["low_soc_hold"] is True
        calls = []
        _fakes(b, calls)
        _steady(b, 20)
        b._applied_amps, b._applied_at = 20, time.time() - 3600
        b.ramp.level = len(b.ramp.bands)
        await b.steer_charge(Ctx(), None, _reading(200, soc=12, batt=-500, relay="Pull-in"), 200, time.time())
        assert b._applied_amps == 5 and not [c for c in calls if c[0] == "peak"]
        await b.on_preset(U("cp:lowsoc:off", 1), None)
        assert b.presets.load()["low_soc_hold"] is False
        await b.deye.close()
    asyncio.run(go())


def test_widget_preset_request(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        assert await b._h_preset(None, json.dumps({"key": "n30", "source": "widget"})) == ("applied", None)
        assert b.cn.load().minutes == 30 and b.cn.load().source == "widget"
        st, err = await b._h_preset(None, json.dumps({"key": "nope"}))
        assert st == "failed"
        assert (await b._h_preset(None, "{bad"))[0] == "failed"
        assert (await b._h_preset(None, json.dumps({"key": "undo"})))[0] == "applied" and b.cn.load().ended
        assert "preset.request" in b.INBOX
        await b.deye.close()
    asyncio.run(go())


def test_quick_words_in_chat_owner_only(server, tmp_path):
    class Msg:
        def __init__(self, text):
            self.text, self.replies = text, []

        async def reply_html(self, text, **k):
            self.replies.append(text)

    class U:
        def __init__(self, text, uid):
            self.effective_chat = type("C", (), {"id": uid})()
            self.effective_user = type("X", (), {"id": uid})()
            self.effective_message = Msg(text)

    async def go():
        b = _live_bot(server, tmp_path)
        b.state.approved = getattr(b.state, "approved", {}) or {}
        u = U("чайник", 1)
        await b.on_question(u, Ctx())
        assert "☕ <b>Чайник" in u.effective_message.replies[0] and b.presets.load()["cap"]["key"] == "kettle"
        u = U("пресети", 1)
        await b.on_question(u, Ctx())
        assert "пресети" in u.effective_message.replies[0].lower()
        await b.deye.close()
    asyncio.run(go())
