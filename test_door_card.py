"""door_card.py (the bot's doorbell card), hubweb.RemoteDoor, snapshot --up-pi door files.
Run: .venv/bin/python -m pytest test_door_card.py -q"""
import asyncio
import io
import json
import tarfile
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

import door_card as dc

KYIV = ZoneInfo("Europe/Kyiv")


def at_hour(h: int) -> float:
    n = datetime.now(KYIV)
    return n.replace(hour=h, minute=10, second=0, microsecond=0).timestamp()


def jpg(color=(200, 120, 40)) -> bytes:
    from PIL import Image
    b = io.BytesIO()
    Image.new("RGB", (640, 360), color).save(b, "JPEG")
    return b.getvalue()


# ---- rules ----
def test_ring_always_sent_silent_at_night():
    d = dc.decide("ring", at_hour(14), at_hour(14) + 1, KYIV, air=True, last_quiet={})
    assert d["send"] and not d["silent"] and d["chime"]                      # air alert never mutes a ring
    d = dc.decide("ring", at_hour(2), at_hour(2) + 1, KYIV, air=False, last_quiet={})
    assert d["send"] and d["silent"] and not d["chime"]


def test_person_motion_quiet_lines_filtered():
    t = at_hour(14)
    assert dc.decide("person", t, t, KYIV, False, {}, {"person"})["send"]
    assert dc.decide("person", t, t, KYIV, False, {}, {"person"})["silent"]
    assert not dc.decide("motion", t, t, KYIV, False, {}, {"person"})["send"]       # motion off by default
    assert dc.decide("person", t, t, KYIV, True, {}, {"person"})["why"] == "air"
    assert dc.decide("person", at_hour(3), at_hour(3), KYIV, False, {}, {"person"})["why"] == "night"
    assert dc.decide("person", t, t, KYIV, False, {"person": t - 60}, {"person"})["why"] == "repeat"
    assert dc.decide("ring", t - 900, t, KYIV, False, {})["why"] == "old"


def test_texts_ukrainian_and_grid_aware():
    card = {"id": "a", "kind": "ring", "at": at_hour(9), "name": "Вхідні <двері>", "snap": 0}
    c = dc.caption(card, KYIV)
    assert "Дзвінок у двері" in c and "&lt;двері&gt;" in c and "Знімок за мить" in c
    assert "Проігноровано" in dc.caption(card, KYIV, "ignored")
    now = time.time()
    assert "відключення" in dc.offline_text("lan", now - 700, now, "off")
    assert "світло є" in dc.offline_text("lan", now - 700, now, "on")
    assert "11 хв" in dc.offline_text("sdm", now - 660, now, "on")


def test_timeline_text_plurals():
    ev = [{"kind": "ring", "at": at_hour(9)}, {"kind": "ring", "at": at_hour(10)}, {"kind": "person", "at": at_hour(11)}]
    t = dc.timeline_text(ev, KYIV)
    assert "2 дзвінки" in t and "1 людина" in t
    assert "Нікого не було" in dc.timeline_text([], KYIV)


def test_images_small():
    assert len(dc.placeholder()) < 60_000
    assert len(dc.thumb(jpg())) < 25_000
    c = dc.collage([(jpg(), "RING 09:10"), (None, "MOTION 10:00")])
    assert c.startswith(b"\xff\xd8") and len(c) < 120_000


def test_visitor_log_keeps_7_days(tmp_path):
    v = dc.VisitorLog(tmp_path)
    old = {"id": "o", "kind": "ring", "at": time.time() - 9 * 86400}
    new = {"id": "n", "kind": "ring", "at": time.time()}
    v.add(old, KYIV, True)
    v.add(new, KYIV, True)
    v.add(new, KYIV, True)                                                   # a re-read never doubles
    v.add_thumb(new, KYIV, jpg())
    v.prune(time.time(), KYIV)
    day = v.day(time.time(), KYIV)
    assert [e["id"] for e in day] == ["n"] and day[0]["jpg"]
    assert len(list(tmp_path.iterdir())) == 1


# ---- the live card with a fake Telegram ----
class FakeTG:
    def __init__(self, fail_first=0):
        self.sent, self.edits, self.n, self.fail = [], [], 100, fail_first

    async def send_photo(self, chat, photo, **kw):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("telegram timeout")
        self.n += 1
        self.sent.append(("photo", chat, photo, kw))
        return SimpleNamespace(message_id=self.n)

    async def send_message(self, chat, text, **kw):
        self.sent.append(("text", chat, text, kw))
        return SimpleNamespace(message_id=1)

    async def edit_message_media(self, **kw):
        self.edits.append(("media", kw))

    async def edit_message_caption(self, **kw):
        self.edits.append(("caption", kw))


def make(tmp_path, grid="on"):
    cams = tmp_path / "cams"
    cams.mkdir()
    state = SimpleNamespace(chats={11, -5}, owners={11}, grid=grid)
    bot = SimpleNamespace(cfg=SimpleNamespace(tz=KYIV, state_file=str(tmp_path / "state.json"), allowed_chats=set()),
                          state=state, wants=lambda c, k: True, air=None, miniapp=SimpleNamespace(url="https://app.example/"),
                          allowed=lambda c, u=None: u == 11 or c == 11)
    return dc.DoorCards(bot, cams=cams, data=tmp_path), cams, SimpleNamespace(bot=FakeTG())


def put(cams, card, img=None):
    if img:
        (cams / "door.jpg").write_bytes(img)
    (cams / "door.json").write_text(json.dumps(card))


def run(c):
    return asyncio.run(c)


def test_ring_one_card_placeholder_then_real_photo(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "is_night", lambda ts, tz: False)
    d, cams, ctx = make(tmp_path)
    card = {"id": "abc", "kind": "ring", "at": time.time(), "name": "Двері", "snap": 0}
    put(cams, card)
    run(d.tick(ctx))
    assert len(ctx.bot.sent) == 1                                            # owner's private chat only
    kind, chat, photo, kw = ctx.bot.sent[0]
    assert chat == 11 and photo == dc.placeholder() and kw["disable_notification"] is False
    rows = kw["reply_markup"].inline_keyboard
    assert rows[0][0].web_app.url == "https://app.example/?door=abc" and rows[0][1].callback_data == "door:ign:abc"
    time.sleep(0.01)
    put(cams, dict(card, snap=time.time()), jpg())
    run(d.tick(ctx))
    assert len(ctx.bot.sent) == 1 and ctx.bot.edits[0][0] == "media"            # edited in place, never a 2nd send
    ring = json.loads((tmp_path / "door_ring.json").read_text())
    assert ring["id"] == "abc" and ring["jpg"] and ring["dismissed"] is False
    # a bot restart re-reads the same file: nothing is sent again
    d2 = dc.DoorCards(d.bot, cams=cams, data=tmp_path)
    run(d2.tick(ctx))
    assert len(ctx.bot.sent) == 1


def test_send_retries_on_telegram_error(tmp_path, monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr(dc.asyncio, "sleep", lambda s: real(0))
    d, cams, ctx = make(tmp_path)
    ctx.bot.fail = 2
    put(cams, {"id": "r", "kind": "ring", "at": time.time(), "name": "Двері", "snap": 0})
    run(d.tick(ctx))
    assert len(ctx.bot.sent) == 1 and d.cards["r"]["msgs"] == {"11": 101}


def test_ignore_closes_everywhere(tmp_path):
    d, cams, ctx = make(tmp_path)
    put(cams, {"id": "x", "kind": "ring", "at": time.time(), "name": "Двері", "snap": 0})
    run(d.tick(ctx))
    answers = []

    async def answer(*a, **k):
        answers.append(a)
    q = SimpleNamespace(from_user=SimpleNamespace(id=11), message=SimpleNamespace(chat=SimpleNamespace(id=11)),
                        data="door:ign:x", answer=answer)
    run(d.on_button(SimpleNamespace(callback_query=q), ctx))
    assert json.loads((cams / "door_dismiss.json").read_text())["id"] == "x"
    assert json.loads((tmp_path / "door_ring.json").read_text())["dismissed"] is True
    assert ctx.bot.edits[-1][0] == "caption" and "Проігноровано" in ctx.bot.edits[-1][1]["caption"]


def test_live_button_expires_after_two_minutes(tmp_path):
    d, cams, ctx = make(tmp_path)
    put(cams, {"id": "e", "kind": "ring", "at": time.time(), "name": "Двері", "snap": 0})
    run(d.tick(ctx))
    d.cards["e"]["card"]["at"] -= dc.LIVE_S + 1
    run(d.expire(ctx, time.time()))
    rows = ctx.bot.edits[-1][1]["reply_markup"].inline_keyboard
    assert len(rows) == 1 and rows[0][0].callback_data == "door:log"


def test_motion_not_sent_but_logged(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "is_night", lambda ts, tz: False)
    d, cams, ctx = make(tmp_path)
    put(cams, {"id": "m", "kind": "motion", "at": time.time(), "name": "Двері", "snap": 0})
    run(d.tick(ctx))
    assert ctx.bot.sent == [] and d.vlog.day(time.time(), KYIV)[0]["kind"] == "motion"


def test_offline_warned_once_per_outage(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "is_night", lambda ts, tz: True)
    d, cams, ctx = make(tmp_path, grid="off")
    since = time.time() - 700
    for i in range(3):
        (cams / "door_state.json").write_text(json.dumps({"lan": False, "lan_off_since": since, "n": i}))
        run(d.tick(ctx))
    texts = [s for s in ctx.bot.sent if s[0] == "text"]
    assert len(texts) == 1 and "відключення" in texts[0][2] and texts[0][3]["disable_notification"] is True
    (cams / "door_state.json").write_text(json.dumps({"lan": True, "lan_off_since": None}))
    run(d.tick(ctx))
    assert "знову" in ctx.bot.sent[-1][2]


def test_timeline_collage(tmp_path):
    d, cams, ctx = make(tmp_path)
    put(cams, {"id": "t", "kind": "ring", "at": time.time(), "name": "Двері", "snap": time.time()}, jpg())
    run(d.tick(ctx))
    run(d.send_timeline(ctx, 11))
    last = ctx.bot.sent[-1]
    assert last[0] == "photo" and "Сьогодні біля дверей" in last[3]["caption"]


# ---- Hub (server page) ----
def test_remote_door_rings_only_60s_and_dismiss(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(Path(__file__).parent / "cloud"))
    monkeypatch.setenv("HUB_CAMS_DIR", str(tmp_path))
    import importlib
    try:
        import hubweb
    except Exception as e:                      # the server copy of hubcast lives in cloud/hub (pushed by the mirror)
        pytest.skip(f"hubweb needs cloud/hub/hubcast.py: {e}")
    monkeypatch.setattr(hubweb, "CAMS", tmp_path)
    r = hubweb.RemoteDoor(None)
    (tmp_path / "door.json").write_text(json.dumps({"id": "a", "kind": "motion", "at": time.time()}))
    assert r.info() is None
    (tmp_path / "door.json").write_text(json.dumps({"id": "a", "kind": "ring", "at": time.time(), "snap": 1}))
    assert r.info()["snap"] == 1 and "quiet" in r.info()
    (tmp_path / "door_dismiss.json").write_text(json.dumps({"id": "a"}))
    assert r.info() is None
    (tmp_path / "door.json").write_text(json.dumps({"id": "b", "kind": "ring", "at": time.time() - 61}))
    assert r.info() is None


# ---- the Pi's upload gate ----
def test_up_pi_accepts_door_clip_and_state_only(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(Path(__file__).parent / "cloud"))
    import snapshot
    monkeypatch.setattr(snapshot, "CAMS", tmp_path)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for n, b in [("cams/door.mp4", b"\0\0\0\x18ftypisom" + b"0" * 50), ("cams/door_state.json", b'{"lan": true}'),
                     ("cams/evil.mp4", b"\0\0\0\x18ftyp"), ("cams/door.jpg", b"notjpeg")]:
            ti = tarfile.TarInfo(n)
            ti.size = len(b)
            tar.addfile(ti, io.BytesIO(b))
    got = snapshot.take_up(buf.getvalue(), only=snapshot.PI_UP)
    assert sorted(got) == ["cams/door.mp4", "cams/door_state.json"]
    assert "door_ring.json" in snapshot.SHARED


# ---- the Mini App door page: answers only 2 min after a ring ----
def test_miniapp_door_page_ttl(tmp_path, monkeypatch):
    import webapp
    monkeypatch.setattr(webapp, "CAMS", tmp_path)
    m = webapp.MiniApp(SimpleNamespace(cfg=SimpleNamespace(miniapp_url="")))
    (tmp_path / "door.json").write_text(json.dumps({"id": "a", "kind": "ring", "at": time.time() - 10}))
    assert m._door_card()["id"] == "a"
    (tmp_path / "door.json").write_text(json.dumps({"id": "a", "kind": "ring", "at": time.time() - 130}))
    assert m._door_card() is None
    (tmp_path / "door.json").write_text(json.dumps({"id": "p", "kind": "person", "at": time.time()}))
    assert m._door_card() is None
