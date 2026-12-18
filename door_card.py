"""The doorbell card: the bot is the ONE Telegram sender for the Nest doorbell (Dec 2026).

The Orange Pi (orangepi/doorbell/pi_door.py) pulls Google's SDM events and uploads, within a second or two:
    cloud/hub/cams/door.json   {"id", "kind": ring|person|motion, "at", "name", "snap"}   (snap > 0: door.jpg is ready)
    cloud/hub/cams/door.jpg    a frame of the event's preview clip, ~0.8 s in
    cloud/hub/cams/door.mp4    the ring's preview clip (for the Mini App page)
    cloud/hub/cams/door_state.json   Wi-Fi presence + the SDM link (outage-aware warnings)
This module turns them into:
  * one Telegram photo card per ring (a placeholder at once, the real frame edited in when it lands), with
    «📹 Відкрити наживо» (the Mini App door page, valid 2 min) and «🔕 Ігнорувати» (closes it on Hub / widget too);
    silent 00:00-06:00; a person / motion entry only as an optional quiet line, never at night or in an air alert;
  * door_ring.json next to state.json (goes down to the Mac widget) and cams/door_dismiss.json (Hub);
  * a 7-day visitor log (small JPEGs) and /door: today's timeline as one collage photo;
  * one Wi-Fi / link warning per outage, phrased with the grid state.
Dedupe by the event id, persisted, so a bot restart or a re-upload never sends a card twice.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path

log = logging.getLogger("deye-grid-bot.door")
HERE = Path(__file__).resolve().parent
CAMS = Path(os.getenv("HUB_CAMS_DIR") or str(HERE / "cloud" / "hub" / "cams"))
LIVE_S = 120          # «Відкрити наживо» and the Mini App door page: only this long after a ring
FRESH_S = 180         # an older door.json (e.g. after a bot restart) is logged, never sent
KEEP_DAYS = 7
QUIET_GAP = 600       # person / motion lines: one per kind per 10 min
NIGHT = (0, 6)        # 00:00-06:00 Kyiv: silent cards, no Hub chime
QUIET_KINDS = {k.strip() for k in os.getenv("DOOR_QUIET_EVENTS", "person").split(",") if k.strip()}
WORD = {"ring": "Дзвінок у двері", "person": "Людина біля дверей", "motion": "Рух біля дверей"}
ICON = {"ring": "🔔", "person": "👤", "motion": "👁"}


# ---- pure rules (tests) ---------------------------------------------------------------------------------
def is_night(ts: float, tz) -> bool:
    h = datetime.fromtimestamp(ts, tz).hour
    return NIGHT[0] <= h < NIGHT[1]


def decide(kind: str, at: float, now: float, tz, air: bool, last_quiet: dict, quiet_kinds=None) -> dict:
    """{send, silent, chime, why}. Rings always go (silent at night); person / motion are optional quiet lines."""
    quiet_kinds = QUIET_KINDS if quiet_kinds is None else quiet_kinds
    night = is_night(at, tz)
    if now - at > FRESH_S:
        return {"send": False, "silent": True, "chime": False, "why": "old"}
    if kind == "ring":
        return {"send": True, "silent": night, "chime": not night, "why": "night" if night else "ring"}
    if kind not in quiet_kinds:
        return {"send": False, "silent": True, "chime": False, "why": "off"}
    if night or air:
        return {"send": False, "silent": True, "chime": False, "why": "night" if night else "air"}
    if now - last_quiet.get(kind, 0) < QUIET_GAP:
        return {"send": False, "silent": True, "chime": False, "why": "repeat"}
    return {"send": True, "silent": True, "chime": False, "why": kind}


def hm(ts: float, tz) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%H:%M")


def caption(card: dict, tz, state: str = "new", at_now: float | None = None) -> str:
    kind = card.get("kind", "ring")
    name = str(card.get("name") or "Двері")[:40]
    head = f"{ICON.get(kind, '🔔')} <b>{WORD.get(kind, 'Дзвінок у двері')}</b>"
    line = f"{_h(name)} · {hm(card['at'], tz)}"
    if state == "ignored":
        return f"{head}\n{line}\n<i>🔕 Проігноровано о {hm(at_now or time.time(), tz)}</i>"
    if state == "expired":
        return f"{head}\n{line}"
    if not card.get("snap"):
        return f"{head}\n{line}\n<i>Знімок за мить…</i>"
    return f"{head}\n{line}"


def offline_text(kind: str, since: float, now: float, grid: str | None) -> str:
    mins = max(1, int((now - since) / 60))
    if kind == "lan":
        if grid == "off":
            return (f"📶 <b>Дзвінок без Wi-Fi</b> уже {mins} хв: під час відключення світла роутер, мабуть, без живлення. "
                    "Дзвінки не дійдуть, доки не повернеться мережа.")
        return (f"📶 <b>Дзвінок без Wi-Fi</b> уже {mins} хв, хоча світло є. "
                "Перевірте роутер біля дверей або заряд дзвінка в Google Home.")
    if grid == "off":
        return (f"☁️ <b>Події дзвінка не доходять</b> уже {mins} хв: під час відключення, мабуть, немає інтернету. "
                "Дзвінки прийдуть, щойно він повернеться.")
    return f"☁️ <b>Google не передає події дзвінка</b> уже {mins} хв. Слідкую й напишу, коли відновиться."


def _h(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _read_json(p: Path, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(p: Path, obj) -> None:
    tmp = p.with_name("." + p.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


# ---- images (PIL ships with matplotlib) ---------------------------------------------------------------------
def thumb(jpg: bytes, width: int = 320, q: int = 70) -> bytes:
    from PIL import Image
    im = Image.open(io.BytesIO(jpg)).convert("RGB")
    im.thumbnail((width, width * 2))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=q, optimize=True)
    return out.getvalue()


_PLACEHOLDER: bytes | None = None


def placeholder() -> bytes:
    """A dark 16:9 card with a bell, sent at once so the ring needs no second message when the frame lands."""
    global _PLACEHOLDER
    if _PLACEHOLDER:
        return _PLACEHOLDER
    from PIL import Image, ImageDraw
    w, h = 960, 540
    im = Image.new("RGB", (w, h), (18, 18, 22))
    d = ImageDraw.Draw(im)
    for r, a in ((150, 26), (110, 44), (74, 70)):
        d.ellipse((w / 2 - r, h / 2 - r - 20, w / 2 + r, h / 2 + r - 20), fill=(255, 196, 110) if r == 74 else
                  (18 + a // 2, 18 + a // 3, 22))
    # a simple bell
    cx, cy = w / 2, h / 2 - 20
    d.pieslice((cx - 34, cy - 40, cx + 34, cy + 28), 180, 360, fill=(30, 24, 18))
    d.rectangle((cx - 34, cy - 6, cx + 34, cy + 22), fill=(30, 24, 18))
    d.rectangle((cx - 44, cy + 22, cx + 44, cy + 30), fill=(30, 24, 18))
    d.ellipse((cx - 9, cy + 30, cx + 9, cy + 46), fill=(30, 24, 18))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=80)
    _PLACEHOLDER = out.getvalue()
    return _PLACEHOLDER


def collage(items: list[tuple[bytes | None, str]], cols: int = 3, tile=(320, 200)) -> bytes:
    """Thumbnails in a grid, each with its «🔔 09:12»-style label strip (text only: no emoji font on servers)."""
    from PIL import Image, ImageDraw
    rows = max(1, (len(items) + cols - 1) // cols)
    tw, th = tile
    strip = 30
    im = Image.new("RGB", (cols * tw + (cols + 1) * 8, rows * (th + strip) + (rows + 1) * 8), (14, 14, 17))
    d = ImageDraw.Draw(im)
    for n, (jpg, label) in enumerate(items):
        x = 8 + (n % cols) * (tw + 8)
        y = 8 + (n // cols) * (th + strip + 8)
        box = Image.new("RGB", (tw, th), (32, 32, 38))
        if jpg:
            try:
                t = Image.open(io.BytesIO(jpg)).convert("RGB")
                t.thumbnail((tw * 2, th * 2))
                s = max(tw / t.width, th / t.height)
                t = t.resize((max(tw, int(t.width * s)), max(th, int(t.height * s))))
                box = t.crop(((t.width - tw) // 2, (t.height - th) // 2, (t.width - tw) // 2 + tw, (t.height - th) // 2 + th))
            except Exception:
                pass
        im.paste(box, (x, y))
        d.rectangle((x, y + th, x + tw, y + th + strip), fill=(28, 28, 33))
        d.text((x + 10, y + th + 8), label, fill=(245, 245, 247))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=78, optimize=True)
    return out.getvalue()


# ---- the visitor log --------------------------------------------------------------------------------------
class VisitorLog:
    def __init__(self, root: Path):
        self.root = root

    def _day(self, ts: float, tz) -> Path:
        return self.root / datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d")

    def add(self, card: dict, tz, sent: bool) -> None:
        d = self._day(card["at"], tz)
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "events.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"id": card["id"], "kind": card["kind"], "at": card["at"], "sent": sent}) + "\n")

    def add_thumb(self, card: dict, tz, jpg: bytes) -> None:
        d = self._day(card["at"], tz)
        d.mkdir(parents=True, exist_ok=True)
        try:
            (d / f"{card['id']}.jpg").write_bytes(thumb(jpg))
        except Exception as e:
            log.info("door thumb: %s", e)

    def day(self, ts: float, tz) -> list[dict]:
        d = self._day(ts, tz)
        out, seen = [], set()
        try:
            for line in (d / "events.jsonl").read_text(encoding="utf-8").splitlines():
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("id") in seen:
                    continue
                seen.add(e.get("id"))
                p = d / f"{e.get('id')}.jpg"
                e["jpg"] = p if p.exists() else None
                out.append(e)
        except OSError:
            pass
        return sorted(out, key=lambda e: e["at"])

    def prune(self, now: float, tz) -> None:
        import shutil
        if not self.root.is_dir():
            return
        cut = datetime.fromtimestamp(now - KEEP_DAYS * 86400, tz).strftime("%Y-%m-%d")
        for p in self.root.iterdir():
            if p.is_dir() and p.name < cut:
                shutil.rmtree(p, ignore_errors=True)


def timeline_text(events: list[dict], tz) -> str:
    if not events:
        return "🚪 <b>Сьогодні біля дверей</b>\nНікого не було."
    n = {k: sum(1 for e in events if e["kind"] == k) for k in ("ring", "person", "motion")}
    parts = []
    if n["ring"]:
        parts.append(f"{n['ring']} {_plural(n['ring'], 'дзвінок', 'дзвінки', 'дзвінків')}")
    if n["person"]:
        parts.append(f"{n['person']} {_plural(n['person'], 'людина', 'людини', 'людей')}")
    if n["motion"]:
        parts.append(f"{n['motion']} {_plural(n['motion'], 'рух', 'рухи', 'рухів')}")
    lines = [f"{ICON.get(e['kind'], '•')} {hm(e['at'], tz)}" for e in events[-14:]]
    more = f"\n… і ще {len(events) - 14} раніше" if len(events) > 14 else ""
    return f"🚪 <b>Сьогодні біля дверей</b>: {', '.join(parts)}\n" + "  ".join(lines) + more


def _plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


# ---- the live part ----------------------------------------------------------------------------------------
class DoorCards:
    def __init__(self, bot, cams: Path = CAMS, data: Path | None = None):
        self.bot = bot
        self.cams = cams
        self.data = data or Path(bot.cfg.state_file).resolve().parent
        self.store = self.data / "door_cards.json"
        self.vlog = VisitorLog(self.data / "door_log")
        st = _read_json(self.store, {}) or {}
        self.cards: dict = st.get("cards", {})          # id -> {"card", "msgs": {chat: msg_id}, "photo": bool, "state"}
        self.last_quiet: dict = st.get("last_quiet", {})
        self.alerts: dict = st.get("alerts", {})        # "lan"/"sdm" -> the outage start we already warned about
        self._mt = (0, 0)
        self._state_mt = 0
        self._busy = False             # one tick at a time (no asyncio.Lock: made before the loop exists)

    @property
    def tz(self):
        return self.bot.cfg.tz

    def save(self) -> None:
        if len(self.cards) > 60:
            for k in sorted(self.cards, key=lambda k: self.cards[k]["card"]["at"])[:-60]:
                del self.cards[k]
        _write_json(self.store, {"cards": self.cards, "last_quiet": self.last_quiet, "alerts": self.alerts})

    def targets(self) -> list[int]:
        b = self.bot
        return [c for c in b.state.chats if c > 0 and (c in b.state.owners or c in b.cfg.allowed_chats)
                and b.wants(c, None)]

    def air(self) -> bool:
        a = getattr(self.bot, "air", None)
        try:
            return bool(a and a.state.active)
        except Exception:
            return False

    def live_url(self, cid: str) -> str | None:
        m = getattr(self.bot, "miniapp", None)
        if m and m.url:
            return f"{m.url}{'&' if '?' in m.url else '?'}door={cid}"
        return None

    def markup(self, cid: str, live: bool):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
        rows = []
        if live:
            url = self.live_url(cid)
            first = [InlineKeyboardButton("📹 Відкрити наживо", web_app=WebAppInfo(url=url))] if url else []
            rows.append(first + [InlineKeyboardButton("🔕 Ігнорувати", callback_data=f"door:ign:{cid}")])
        rows.append([InlineKeyboardButton("📜 Сьогодні біля дверей", callback_data="door:log")])
        return InlineKeyboardMarkup(rows)

    # files for Hub / widget
    def ring_files(self, card: dict, quiet: bool, dismissed: bool = False, jpg: bytes | None = None) -> None:
        """door_ring.json (Mac widget, through the down stream) and, on «Ігнорувати», cams/door_dismiss.json (Hub)."""
        d = {"id": card["id"], "at": card["at"], "name": card.get("name"), "kind": "ring", "quiet": quiet,
             "dismissed": dismissed}
        if jpg:
            try:
                d["jpg"] = base64.b64encode(thumb(jpg, 480, 72)).decode()
            except Exception:
                pass
        else:
            old = _read_json(self.data / "door_ring.json", {}) or {}
            if old.get("id") == card["id"] and old.get("jpg"):
                d["jpg"] = old["jpg"]
        try:
            _write_json(self.data / "door_ring.json", d)
            if dismissed:
                _write_json(self.cams / "door_dismiss.json", {"id": card["id"], "at": time.time()})
        except OSError as e:
            log.warning("door files: %s", e)

    def _jpg_for(self, card: dict) -> bytes | None:
        if not card.get("snap"):
            return None
        try:
            p = self.cams / "door.jpg"
            if p.stat().st_mtime >= card["at"] - 2:
                b = p.read_bytes()
                return b if b.startswith(b"\xff\xd8") else None
        except OSError:
            pass
        return None

    # the job (every 0.5 s)
    async def tick(self, context) -> None:
        if self._busy:
            return
        self._busy = True
        try:   # its own job task, bounded: a slow Telegram call can never hold anything else up
            await asyncio.wait_for(self._tick(context), timeout=25)
        except Exception as e:
            log.warning("door tick: %s", e)
        finally:
            self._busy = False

    async def _tick(self, context) -> None:
        now = time.time()
        p = self.cams / "door.json"
        try:
            st = p.stat()
            mt = (st.st_mtime_ns, st.st_size)
        except OSError:
            mt = None
        if mt and mt != self._mt:
            self._mt = mt
            card = _read_json(p)
            if isinstance(card, dict) and card.get("id") and card.get("at"):
                await self.on_card(context, card, now)
        await self.expire(context, now)
        await self.health(context, now)

    async def on_card(self, context, card: dict, now: float) -> None:
        cid = str(card["id"])[:24]
        kind = card.get("kind", "ring")
        known = self.cards.get(cid)
        jpg = self._jpg_for(card)
        if known is None:
            dec = decide(kind, float(card["at"]), now, self.tz, self.air(), self.last_quiet)
            self.vlog.add(card, self.tz, dec["send"])
            rec = {"card": card, "msgs": {}, "photo": bool(jpg), "state": "new", "why": dec["why"]}
            self.cards[cid] = rec
            if dec["send"]:
                if kind == "ring":
                    await asyncio.to_thread(self.ring_files, card, dec["silent"], False, jpg)
                    await self.send_ring(context, rec, dec["silent"], jpg)
                else:
                    self.last_quiet[kind] = now
                    await self.send_quiet(context, rec)
            log.info("door %s %s: %s", kind, cid, dec["why"])
            self.save()
        else:
            known["card"].update(snap=card.get("snap"))
        if jpg:
            rec = self.cards[cid]
            if not rec.get("thumb"):
                rec["thumb"] = True
                await asyncio.to_thread(self.vlog.add_thumb, card, self.tz, jpg)
            if kind == "ring" and not rec["photo"] and rec["msgs"]:
                rec["photo"] = True
                await self.upgrade_photo(context, rec, jpg)
                await asyncio.to_thread(self.ring_files, rec["card"], is_night(card["at"], self.tz),
                                        rec["state"] == "ignored", jpg)
            self.save()

    async def send_ring(self, context, rec: dict, silent: bool, jpg: bytes | None) -> None:
        card = rec["card"]
        for chat in self.targets():
            for attempt in range(3):
                try:
                    m = await context.bot.send_photo(chat, photo=jpg or await asyncio.to_thread(placeholder), caption=caption(card, self.tz),
                                                     parse_mode="HTML", reply_markup=self.markup(card["id"], True),
                                                     disable_notification=silent)
                    rec["msgs"][str(chat)] = m.message_id
                    break
                except Exception as e:
                    log.warning("door card to %s (try %d): %s", chat, attempt + 1, e)
                    await asyncio.sleep(1.5 * (attempt + 1))

    async def send_quiet(self, context, rec: dict) -> None:
        card = rec["card"]
        text = f"{ICON[card['kind']]} {WORD[card['kind']]} · {hm(card['at'], self.tz)}"
        for chat in self.targets():
            try:
                await context.bot.send_message(chat, text, disable_notification=True,
                                               reply_markup=self.markup(card["id"], False))
            except Exception as e:
                log.warning("door line to %s: %s", chat, e)

    async def upgrade_photo(self, context, rec: dict, jpg: bytes) -> None:
        from telegram import InputMediaPhoto
        card = rec["card"]
        live = rec["state"] == "new" and time.time() - card["at"] < LIVE_S
        st = "new" if live else rec["state"] if rec["state"] == "ignored" else "expired"
        for chat, mid in rec["msgs"].items():
            try:
                await context.bot.edit_message_media(
                    chat_id=int(chat), message_id=mid,
                    media=InputMediaPhoto(jpg, caption=caption(card, self.tz, st), parse_mode="HTML"),
                    reply_markup=self.markup(card["id"], live))
            except Exception as e:
                log.info("door photo edit %s: %s", chat, e)

    async def expire(self, context, now: float) -> None:
        """The live button lives LIVE_S; then the card keeps only «Сьогодні біля дверей»."""
        for cid, rec in list(self.cards.items()):
            if rec["state"] == "new" and rec["msgs"] and now - rec["card"]["at"] > LIVE_S:
                rec["state"] = "expired"
                for chat, mid in rec["msgs"].items():
                    try:
                        await context.bot.edit_message_caption(chat_id=int(chat), message_id=mid,
                                                               caption=caption(rec["card"], self.tz, "expired"),
                                                               parse_mode="HTML", reply_markup=self.markup(cid, False))
                    except Exception as e:
                        log.info("door expire %s: %s", chat, e)
                self.save()

    async def health(self, context, now: float) -> None:
        p = self.cams / "door_state.json"
        try:
            mt = p.stat().st_mtime_ns
        except OSError:
            return
        if mt == self._state_mt:
            return
        self._state_mt = mt
        st = _read_json(p, {}) or {}
        grid = getattr(self.bot.state, "grid", None)
        changed = False
        for kind, field in (("lan", "lan_off_since"), ("sdm", "sdm_off_since")):
            since = st.get(field)
            if since and self.alerts.get(kind) != since:
                self.alerts[kind] = since
                changed = True
                await self.tell(context, offline_text(kind, since, now, grid), silent=is_night(now, self.tz))
            elif not since and self.alerts.get(kind):
                self.alerts.pop(kind, None)
                changed = True
                await self.tell(context, "✅ Дзвінок знову на зв'язку." if kind == "lan" else
                                "✅ Події дзвінка знову доходять.", silent=True)
        if changed:
            self.save()

    async def tell(self, context, text: str, silent: bool) -> None:
        for chat in self.targets():
            try:
                await context.bot.send_message(chat, text, parse_mode="HTML", disable_notification=silent)
            except Exception as e:
                log.warning("door note to %s: %s", chat, e)

    # buttons + command
    async def on_button(self, update, context) -> None:
        q = update.callback_query
        uid = q.from_user.id if q.from_user else 0
        if not self.bot.allowed(q.message.chat.id if q.message else uid, uid):
            return await q.answer()
        data = q.data or ""
        if data == "door:log":
            await q.answer()
            return await self.send_timeline(context, q.message.chat.id)
        if data.startswith("door:ign:"):
            cid = data.split(":", 2)[2]
            rec = self.cards.get(cid)
            if not rec:
                return await q.answer("Цей дзвінок уже неактуальний")
            rec["state"] = "ignored"
            self.ring_files(rec["card"], quiet=True, dismissed=True)
            await q.answer("Закрито на екранах")
            now = time.time()
            for chat, mid in rec["msgs"].items():
                try:
                    await context.bot.edit_message_caption(chat_id=int(chat), message_id=mid,
                                                           caption=caption(rec["card"], self.tz, "ignored", now),
                                                           parse_mode="HTML", reply_markup=self.markup(cid, False))
                except Exception as e:
                    log.info("door ignore edit %s: %s", chat, e)
            self.save()
            return
        await q.answer()

    async def cmd_door(self, update, context) -> None:
        chat = update.effective_chat.id
        if not self.bot.allowed(chat, update.effective_user.id if update.effective_user else None):
            return
        await self.send_timeline(context, chat)

    async def send_timeline(self, context, chat: int) -> None:
        now = time.time()
        self.vlog.prune(now, self.tz)
        events = self.vlog.day(now, self.tz)
        text = timeline_text(events, self.tz)
        shots = [e for e in events if e.get("jpg")][-12:]
        try:
            if shots:
                items = [(e["jpg"].read_bytes(), f"{'RING' if e['kind'] == 'ring' else e['kind'].upper()}  {hm(e['at'], self.tz)}")
                         for e in shots]
                img = await asyncio.to_thread(collage, items)
                await context.bot.send_photo(chat, photo=img, caption=text[:1024], parse_mode="HTML",
                                             disable_notification=True)
            else:
                await context.bot.send_message(chat, text, parse_mode="HTML", disable_notification=True)
        except Exception as e:
            log.warning("door timeline: %s", e)


def install(bot, app) -> DoorCards | None:
    """Called once from GridBot.run(). Off with DOOR_CARDS=off or when no camera folder exists (the Mac standby)."""
    if os.getenv("DOOR_CARDS", "on").strip().lower() in ("off", "0", "no", "false"):
        return None
    from telegram.ext import CallbackQueryHandler, CommandHandler
    CAMS.mkdir(parents=True, exist_ok=True)
    dc = DoorCards(bot)
    app.add_handler(CommandHandler("door", dc.cmd_door))
    app.add_handler(CallbackQueryHandler(dc.on_button, pattern=r"^door:"))
    app.job_queue.run_repeating(dc.tick, interval=0.5, first=3, name="door")
    log.info("Doorbell cards on (%s)", CAMS)
    return dc
