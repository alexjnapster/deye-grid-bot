"""Reliability round 2026-12-18, from the server log of the last 24 h."""
from __future__ import annotations

import asyncio

import bot

from charge import Decision
from test_bot import Ctx, server  # noqa: F401  (pytest fixture)
from test_features import _async, _bot, _steady


def test_an_old_read_back_never_reverts_a_newer_order(server, tmp_path):
    """Server log 10:42: 5 A sent, its read-back running; the ramp sent 10 A; the read-back read 10 A while the
    10 A order was still on its way, called it wrong and sent 5 A again: the climb went backwards."""
    async def go():
        b = _bot(server, tmp_path, charge_step_amps=5, charge_min_amps=5, charge_setting="max")
        b.cfg.charge_mode, b._live_mode, b._confirmed_once = "on", True, True
        b._verify_scale = 0.01
        b.quiet_now = lambda: False
        inverter = {"max": 5}
        sent = []
        slow = asyncio.Event()

        async def bp(sn, param, value):
            sent.append(value)
            inverter["max"] = value                 # Deye shows the new value before the order call returns
            if value == 10:
                await slow.wait()                   # the order takes a few seconds to be confirmed
            return {"orderId": len(sent)}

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
        b._verify_seq = 1
        old = asyncio.ensure_future(b.verify_max(ctx, 5, b._verify_seq))   # read-back of the earlier 5 A
        _steady(b, 5)
        new = asyncio.ensure_future(b.apply_charge(ctx, Decision(1, 10, "up", 190)))
        await asyncio.sleep(0.8)                    # the old read-back wakes while the 10 A order is in flight
        slow.set()
        await new
        await old
        assert sent == [10] and inverter["max"] == 10
        await b.deye.close()
    asyncio.run(go())


class _Err(Exception):
    pass


def _named(name, text):
    return type(name, (Exception,), {})(text)


def test_telegram_hiccups_are_one_warning_and_a_plain_tap_again(server, tmp_path):
    from telegram.error import BadRequest, NetworkError, TimedOut
    b = _bot(server, tmp_path)
    lvl, text = b.error_reply(NetworkError("Bad Gateway"))
    assert lvl == "warning" and "Натисніть ще раз" in text and "Gateway" not in text
    assert b.error_reply(TimedOut())[0] == "warning"
    assert b.error_reply(BadRequest("Message is not modified: specified new message content ..."))  == ("debug", None)
    assert b.error_reply(BadRequest("Query is too old and response timeout expired"))[1] is None
    lvl, text = b.error_reply(KeyError("soc"))
    assert lvl == "error" and "soc" not in text and "Щось пішло не так" in text
    lvl, text = b.error_reply(BadRequest("Can't parse entities"))      # a real bug in our HTML: logged in full
    assert lvl == "error" and "parse" not in text
    asyncio.run(b.deye.close())


def test_every_update_is_timed_and_slow_ones_are_logged(server, tmp_path, caplog):
    import logging
    b = _bot(server, tmp_path)

    class Q:
        data = "cp:menu"

    class U:
        update_id = 7
        callback_query = Q()
        effective_message = None

    async def go():
        b.SLOW_REPLY_S = 0.05
        await b._timing_start(U(), None)
        await asyncio.sleep(0.08)
        with caplog.at_level(logging.INFO, logger="deye-grid-bot"):
            await b._timing_end(U(), None)
    asyncio.run(go())
    assert len(b._reply_ms) == 1 and b._reply_ms[0] >= 80
    assert any("Slow reply: button cp:menu" in r.getMessage() for r in caplog.records)

    class M:
        text = bot.TEXTS["uk"]["btn_evening"]

    class U2:
        update_id = 8
        callback_query = None
        effective_message = M()
    assert b.update_label(U2()) == "menu " + bot.TEXTS["uk"]["btn_evening"]
    M.text = "що буде ввечері?"
    assert b.update_label(U2()) == "message"                    # questions are not written to the log
    asyncio.run(b.deye.close())


def test_nightly_review_asks_the_llm_once_more_on_an_empty_answer(server, tmp_path):
    b = _bot(server, tmp_path)
    b.cfg.deepseek_key = "test"
    b._review_retry_s = 0
    calls = []

    async def llm(facts):
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return {"summary": "Все гаразд", "suggestions": []}
    b.review_llm = llm
    rv = asyncio.run(b.nightly_review(Ctx()))
    assert len(calls) == 2 and rv["source"] == "deepseek"
    asyncio.run(b.deye.close())
