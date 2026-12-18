"""Owner 2026-12-18: «Повернути мої налаштування» was pressed 4 times in 25 min and auto charging stayed paused unnoticed.
Restore asks plainly, the pause is visible everywhere with a one-tap ▶ resume (normal safe path: 5 A, then +5 A),
and a paused bot reminds the owner once after 30 min while the grid is on and the battery is under 90 %."""
from __future__ import annotations

import asyncio
import json
import time

import bot
from test_bot import Ctx, server  # noqa: F401  (pytest fixture)
from test_charge_now import _fakes, _live_bot
from test_features import _reading


def _paused(b, ago=0.0, **extra):
    b.cfg.charge_mode = "test"
    bot.safeio.write_json(b._pause_file, {"paused_at": time.time() - ago, "why": "restore", "source": "widget", **extra})


def test_restore_asks_what_it_will_pause_and_write(server, tmp_path):
    b = _live_bot(server, tmp_path)
    q = b.restore_question()
    assert "призупинить авто-зарядку" in q and "70 А" in q and q.endswith("Продовжити?")
    assert b.t["restore_yes"] == "Так" and b.t["restore_no"] == "Скасувати"
    asyncio.run(b.deye.close())


def test_the_pause_is_shown_with_since_and_why_and_a_resume_button(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        _fakes(b, [])
        await b.restore_settings("widget")
        pz = b.pause_live()
        assert pz and pz["why"] == "restore" and "Авто-зарядка на паузі з" in pz["text"] and "відновлення налаштувань" in pz["text"]
        b._cache = (time.time(), _reading(200, soc=40, batt=-500, relay="Pull-in"))
        assert "Авто-зарядка на паузі" in b.preset_status_text()
        kb = b.preset_done_kb()
        assert kb.inline_keyboard[0][0].callback_data == "autoresume"
        d = b.live_dict()
        assert d["pause"]["paused"] is True and "Продовжити?" in d["restore_question"]
        await b.deye.close()
    asyncio.run(go())


def test_resume_goes_through_the_safe_path(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        _paused(b)
        b._applied_amps = 70
        msg = b.resume_auto("telegram")
        assert b.cfg.charge_mode == "on" and not b._pause_file.exists() and "5 А" in msg
        assert b.pause_live() is None
        r = _reading(200, soc=40, batt=-500, relay="Pull-in")
        b._safety_mode = "test"
        await b.safety_tick(Ctx(), r, 200, time.time(), time.time())
        assert b._applied_amps is None and b.ramp.level == 0          # the next reading starts again from 5 A
        assert b.preset_done_kb().inline_keyboard[0][0].callback_data != "autoresume"
        await b.deye.close()
    asyncio.run(go())


def test_one_reminder_per_pause_after_30_min_grid_on_battery_under_90(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        sent = []

        async def note(context, text, markup=None, **kw):
            sent.append((text, markup))
        b.notify_owners = note
        bat = lambda soc: bot.battery_info(_reading(200, soc=soc, batt=-500), b.cfg)   # noqa: E731
        _paused(b, ago=20 * 60)
        await b.pause_reminder_tick(Ctx(), bat(40), True)
        assert not sent                                               # only 20 min
        _paused(b, ago=31 * 60)
        await b.pause_reminder_tick(Ctx(), bat(95), True)
        await b.pause_reminder_tick(Ctx(), bat(40), False)
        assert not sent                                               # battery full enough / no grid
        await b.pause_reminder_tick(Ctx(), bat(40), True)
        await b.pause_reminder_tick(Ctx(), bat(40), True)
        assert len(sent) == 1 and "на паузі" in sent[0][0]
        assert sent[0][1].inline_keyboard[0][0].callback_data == "autoresume"
        _paused(b, ago=40 * 60, resume_at=time.time() + 600)          # a timed pause ends by itself: no note
        sent.clear()
        await b.pause_reminder_tick(Ctx(), bat(40), True)
        assert not sent
        await b.deye.close()
    asyncio.run(go())


def test_resume_button_is_owner_only(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        _paused(b)
        answered = []

        class Q:
            data = "autoresume"

            async def answer(self, text=None, show_alert=False):
                answered.append(text)

            async def edit_message_text(self, text, parse_mode=None):
                answered.append(text)

        class U:
            callback_query = Q()

            class effective_user:
                id = 999_999

        await b.on_autoresume(U(), Ctx())
        assert b.cfg.charge_mode == "test" and answered == [b.t["restore_owner_only"]]
        U.effective_user.id = next(iter(b.state.owners))
        answered.clear()
        await b.on_autoresume(U(), Ctx())
        assert b.cfg.charge_mode == "on" and any("5 А" in (a or "") for a in answered)
        await b.deye.close()
    asyncio.run(go())


def test_card_shows_the_pause(server, tmp_path):
    async def go():
        b = _live_bot(server, tmp_path)
        _paused(b)
        b.state.grid = "on"
        c = b.card_data(_reading(200, soc=40, batt=-500, relay="Pull-in"))
        assert c.charge and "авто на паузі з" in c.charge
        await b.deye.close()
    asyncio.run(go())


def test_miniapp_shows_the_pause_and_uses_the_real_question():
    html = open("miniapp.html", encoding="utf-8").read()
    assert 'id="pauseBox"' in html and "D.restore_question" in html
    assert html.index('id="restoreBtn"') > html.index('id="rampResetBtn"')     # moved down, below the other actions
    assert json.dumps("▶ Відновити авто-зарядку", ensure_ascii=False).strip('"') in html
