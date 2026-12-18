"""Telegram design pass (owner 2026-12-18 «ultra premium design», audit patches/design-20261218/telegram-audit.md):
one ETA source, the decimal comma, one meaning per emoji, the 2-level presets menu, «Як зараз?» answer first."""
from __future__ import annotations

import asyncio
import re
import time

import bot
import charge_presets as cp
from test_bot import Ctx, server  # noqa: F401  (pytest fixture)
from test_charge_now import _live_bot
from test_features import _reading, _steady


def _charging_bot(server, tmp_path):
    b = _live_bot(server, tmp_path)
    b.cfg.battery_kwh = 10
    b.state.grid, b.state.since = "on", time.time() - 3600
    r = _reading(200, soc=40, batt=-1040, relay="Pull-in")
    b._cache = (time.time(), r)
    _steady(b, 20)
    b._applied_amps = 20
    return b, r


def test_one_eta_everywhere(server, tmp_path):
    b, r = _charging_bot(server, tmp_path)
    fc = b.charge_forecast(r)
    when = b.clock(fc["at"])
    assert fc["at"] and "⏱ Повна ≈ " + when in fc["text"]
    for name, txt in (("panel", b.status_line(r)), ("voltage", b.voltage_report(r)), ("battery", b.battery_forecast(r)),
                      ("status", b.preset_status_text()), ("presets", b.presets_title())):
        times = set(re.findall(r"(?:повна|Повна) ≈ (?:<b>)?(\d\d:\d\d)", txt))
        assert times == {when}, (name, txt)                                  # the same time on every screen
    assert "🔌 До 100%" not in b.voltage_report(r) and "≈ о" not in b.status_line(r)
    q = b.quick_answer("коли зарядиться до 100?")
    if q:
        assert when in q or b.charge_eta(r)["short"] in q
    asyncio.run(b.deye.close())


def test_no_charging_eta_in_an_outage_message(server, tmp_path):
    b, r = _charging_bot(server, tmp_path)
    b.state.grid = "off"
    assert not [x for x in b.battery_lines(r, True) if "Повна" in x or "До 100" in x]
    asyncio.run(b.deye.close())


def test_decimal_comma_and_percent(server, tmp_path):
    b, r = _charging_bot(server, tmp_path)
    assert b.fmt_w(1400) == "1,4 кВт" and b.fmt_w(950) == "950 Вт" and bot.num(16.25) == "16,2"
    assert b.ng(6.3) == "6,3" and b.ng(50.0) == "50"
    rep = b.voltage_report(r)
    assert "50 Гц" in rep and "50.0" not in rep and not re.search(r"\d\.\d кВт", rep)
    assert not re.search(r"\d %", b.preset_status_text())                    # «40%», never «40 %»
    assert cp.fmt_cap({"value": 1.5, "unit": "kw", "ends": time.time()}, True, b.clock).startswith("обмеження 1,5 кВт")
    asyncio.run(b.deye.close())


def test_presets_menu_has_two_levels_and_reaches_every_preset(server, tmp_path):
    b, r = _charging_bot(server, tmp_path)
    kb = b.presets_kb()
    datas = [x.callback_data for row in kb.inline_keyboard for x in row]
    main = [k for row in cp.MAIN for k in row]
    assert [d[3:] for d in datas if d[3:] in main] == main and len(main) == 6
    assert [d for d in datas if d.startswith("cp:more:")] == [f"cp:more:{m[0]}" for m in cp.MORE]
    assert datas[-1] == "cp:pin" and "cp:status" in datas and "cp:clear" in datas
    assert len(kb.inline_keyboard) <= 7 and all(len(row) <= 3 for row in kb.inline_keyboard)
    reach = {d[3:] for d in datas}
    for name, _uk, _en, keys in cp.MORE:
        sub = [x.callback_data for row in b.presets_kb(f"more:{name}").inline_keyboard for x in row]
        assert sub[-1] == "cp:menu"                                          # ← Назад
        reach |= {d[3:] for d in sub}
        assert "<b>" in b.presets_title(name)
    b._amode = "manual"                                                    # 🎚 «✋ Вручну» on the same screen: the a-keys
    reach |= {x.callback_data[3:] for row in b.presets_kb("more:amps").inline_keyboard for x in row}
    b._amode = None
    # every preset one tap away at most (the 🎚 values between the buttons are for the widget, /maxa N and «макс N»)
    assert {p.key for p in cp.PRESETS if p.key not in cp.AMP_KEYS} | {f"a{n}" for n in cp.AMP_CHOICES} <= reach
    labels = [x.text for row in kb.inline_keyboard for x in row]
    assert all(len(t) <= 16 for t in labels), labels
    title = b.presets_title()
    assert title.startswith("🎛 <b>Пресети зарядки</b>") and "+5 А" in title and "+15 А" in title and len(title.split("\n")) <= 3
    asyncio.run(b.deye.close())


def test_preset_reply_bolds_the_headline_and_keeps_the_flag_for_the_apps(server, tmp_path):
    b, r = _charging_bot(server, tmp_path)
    plain = b.preset_apply("kettle")
    assert plain.startswith("✓ ☕ Чайник: заряд ≤ 5 А · до ")                 # the Mini App and widget read the ✓
    assert b.preset_html(plain).startswith("☕ <b>Чайник: заряд ≤ 5 А</b> · до ")
    assert b.preset_html("✓ ♻️ Обмеження знято\nСтрум <5").endswith("Струм &lt;5")
    asyncio.run(b.deye.close())


def test_how_is_it_now_answers_first_in_plain_ukrainian(server, tmp_path):
    b, r = _charging_bot(server, tmp_path)
    h = b.preset_status_text(as_html=True)
    first = h.split("\n")[0]
    assert first.startswith("⬆️ <b>Заряджається ") and first.endswith("</b>") and len(re.sub("<[^>]+>", "", first)) <= 34
    assert "<b>Деталі</b>" in h
    for jargon in ("Max A", "F56", "реле", "relay", "Pause", "hold"):
        assert jargon not in h, jargon
    b._hold = {"label": "F56", "since": time.time(), "held_orders": 0}
    h = b.preset_status_text(as_html=True)
    assert h.startswith("🛡 <b>Захист інвертора: низька напруга батареї</b>") and "F56" not in h
    b._hold = None
    b.state.grid = "off"
    b._cache = (time.time(), _reading(0, soc=40, batt=500))
    assert b.preset_status_text().startswith("🔌 Світла немає")
    asyncio.run(b.deye.close())


def test_emoji_have_one_meaning_and_old_buttons_still_work(server, tmp_path):
    b, r = _charging_bot(server, tmp_path)
    t = bot.TEXTS["uk"]
    assert t["btn"] == "💡 Світло" and t["btn_chart"] == "📈 Динаміка" and t["btn_sched"] == "🗓 Графік"
    assert "⚡" not in b.voltage_report(r) and "⚡" not in b.status_line(r)
    labels = [x.text for row in b.dash_kb().inline_keyboard for x in row]
    assert sum("Графік" in x for x in labels) <= 1                           # no second «Графік»
    assert "⚡ Напруга" in bot.LEGACY_VOLTAGE_BTNS                            # old reply keyboards keep working
    assert b.charge_now_text().startswith("⚡ <b>Зарядити зараз</b>")
    cn = [x.text for x in b.charge_now_kb().inline_keyboard[0]]
    assert cn == ["30 хв", "1 год", "2 год"]                                 # the same durations as the presets
    asyncio.run(b.deye.close())
