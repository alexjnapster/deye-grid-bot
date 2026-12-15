"""Telegram Mini App: a small web server inside the bot plus an optional
Cloudflare quick tunnel, so Telegram can open it over https.

Every API call carries Telegram's signed initData; the server checks the
signature with the bot token, so only people the bot allows can see data,
and only owners can change charging."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path
from urllib.parse import parse_qsl

log = logging.getLogger("deye-grid-bot.webapp")
HERE = Path(__file__).parent
# home camera frames: the Mac mirror sends the latest one per camera up here while someone asks (cloud/hubweb.py)
CAMS = Path(os.getenv("HUB_CAMS_DIR") or str(HERE / "cloud" / "hub" / "cams"))
CAM_FRESH = 90            # s: an older frame is not shown
TUNNEL_RE = re.compile(r"https://(?!api\.)[a-z0-9-]+\.trycloudflare\.com")   # not the API host in error lines


def check_init_data(init_data: str, bot_token: str, max_age: int = 86400) -> dict | None:
    """Validate Telegram WebApp initData. Returns the user dict, or None."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    got = pairs.pop("hash", None)
    if not got:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    want = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, got):
        return None
    if max_age and time.time() - int(pairs.get("auth_date", "0")) > max_age:
        return None
    try:
        return json.loads(pairs.get("user", "{}"))
    except ValueError:
        return None


class MiniApp:
    def __init__(self, gridbot, port: int = 8787):
        self.bot = gridbot
        self.port = port
        self.url: str | None = None
        self._runner = None
        self._proc = None
        self._app = None  # telegram Application, for setting the menu button
        self._page: tuple[float, bytes, str] | None = None     # (mtime, gzip-ready bytes, etag)
        self._heavy: tuple[float, dict] | None = None          # history-derived parts, shared by all users
        self._hits: dict[int, list[float]] = {}                # per-user request times, for rate limiting
        self.served = 0

    def _limited(self, uid: int, per_10s: int = 40) -> bool:
        now = time.monotonic()
        q = [t for t in self._hits.get(uid, ()) if now - t < 10]
        q.append(now)
        self._hits[uid] = q
        if len(self._hits) > 500:      # forget idle users, keep memory bounded
            self._hits = {k: v for k, v in self._hits.items() if v and now - v[-1] < 60}
        return len(q) > per_10s

    # ---- auth -------------------------------------------------------------------
    def _user(self, request) -> dict | None:
        fam = request.headers.get("X-Family-Token", "")
        if fam and not request.headers.get("X-Init-Data"):
            name = self.bot.family_name(fam)
            if name is None:
                return None
            # a stable negative id per link, only for rate limiting; never an owner or a chat
            return {"id": -(int(hashlib.sha1(fam.encode()).hexdigest()[:8], 16) + 1), "first_name": name, "family": True}
        raw = request.headers.get("X-Init-Data", "")
        if not raw or len(raw) > 4096:
            return None
        user = check_init_data(raw, self.bot.cfg.telegram_token)
        if not user or not self.bot.allowed(int(user.get("id", 0)), int(user.get("id", 0))):
            return None
        return user

    # ---- handlers ---------------------------------------------------------------
    async def page(self, request):
        from aiohttp import web
        path = HERE / "miniapp.html"
        mtime = path.stat().st_mtime
        if not self._page or self._page[0] != mtime:          # read once, again only when the file changes
            body = path.read_bytes()
            self._page = (mtime, body, '"%s"' % hashlib.sha1(body).hexdigest()[:16])
        _, body, etag = self._page
        if request.headers.get("If-None-Match") == etag:
            return web.Response(status=304, headers={"ETag": etag})
        resp = web.Response(body=body, content_type="text/html", headers={"Cache-Control": "no-cache", "ETag": etag})
        resp.enable_compression()
        return resp

    async def healthz(self, request):
        from aiohttp import web
        return web.Response(text="ok")

    def _heavy_parts(self) -> dict:
        """History, week and outages change at most once a minute: build them once per 20 s for everyone."""
        now = time.time()
        if self._heavy and now - self._heavy[0] < 20:
            return self._heavy[1]
        b = self.bot
        d = {}
        rows = b.history.samples(now - 24 * 3600, now)
        step = max(1, len(rows) // 288)
        d["history"] = [[int(r[0]), r[1], r[2], r[3]] for r in rows[::step]]
        d["events"] = [[int(t), s] for t, s in b.history.events(now - 24 * 3600, now)]
        p = b.history.period(now - 7 * 86400, now)
        d["week"] = {"off_hours": round(p.off_seconds / 3600, 1), "outages": p.outages,
                     "v_min": p.v_min, "v_avg": p.v_avg, "v_max": p.v_max}
        ev = b.history.events(now - 7 * 86400, now)
        outs, off = [], None
        for ts, st in ev:
            if st == "off" and off is None:
                off = max(ts, now - 7 * 86400)
            elif st == "on" and off is not None:
                outs.append([int(off), int(ts)])
                off = None
        if off is not None:
            outs.append([int(off), None])
        d["outages"] = outs[-8:][::-1]
        self._heavy = (now, d)
        return d

    async def state(self, request):
        from aiohttp import web
        user = self._user(request)
        if not user:
            return web.json_response({"error": "forbidden"}, status=403)
        if self._limited(int(user.get("id", 0))):
            return web.json_response({"error": "slow down"}, status=429, headers={"Retry-After": "5"})
        self.served += 1
        b = self.bot
        d = b.live_dict()
        d.pop("values", None)        # ~200 raw inverter keys the app never shows: most of the payload
        d.update(self._heavy_parts())
        if b.sched:
            today, now_m, tomorrow = b._now_min()
            d["schedule"] = {"queue": b.cfg.schedule_queue, "today": today, "tomorrow": tomorrow,
                             "days": {k: b.sched.days.get(k, None) for k in (today, tomorrow)},
                             "next": _plain(b.schedule_next() or ""),
                             "emergency": _plain(b.emergency_banner() or "")}
        try:
            d["forecast"] = b.soc_forecast()
        except Exception as e:
            log.warning("Forecast failed: %s", e)
        fam = bool(user.get("family"))
        d["family"] = fam
        d["air_on_for_me"] = b.air_wants(int(user.get("id", 0))) if b.air and not fam else None
        if not fam:
            me = int(user.get("id", 0))
            d["notify"] = [{"key": k, "label": lab, "on": on} for k, lab, on in b.notify_kinds_for(me, me)]
        d["owner"] = (not fam) and int(user.get("id", 0)) in b.state.owners
        d.pop("proc", None)
        if d["owner"]:
            d["people"] = [{"id": k, "name": _plain(v)} for k, v in b.state.approved.items()]
            d["groups"] = len([c for c in b.state.chats if c < 0])
        d["name"] = user.get("first_name", "")
        d["quiet_hours"] = b.cfg.quiet_hours
        resp = web.json_response(d, dumps=lambda o: json.dumps(o, ensure_ascii=False, default=str,
                                                               separators=(",", ":")),
                                 headers={"Cache-Control": "no-store"})
        resp.enable_compression()
        return resp

    # ---- home cameras (user 2026-12-15: in the Mini App for him and the people he gave access) ----------
    def _cam_user(self, request) -> dict | None:
        """Telegram-signed users the bot allows (owners and approved people). Read-only family links: no."""
        user = self._user(request)
        if not user or user.get("family"):
            return None
        return user

    def _ask_home_for_frames(self) -> None:
        """wanted.json tells the Mac (through the mirror) to keep sending frames for the next ~45 s."""
        w = CAMS / "wanted.json"
        try:
            if w.exists() and time.time() - w.stat().st_mtime < 10:
                return
            tmp = CAMS / ".wanted.app.tmp"
            tmp.write_text(json.dumps({"at": time.time(), "by": "miniapp"}))
            os.replace(tmp, w)
        except OSError as e:
            log.debug("cams wanted: %s", e)

    async def cams(self, request):
        from aiohttp import web
        user = self._cam_user(request)
        if not user:
            return web.json_response({"error": "forbidden"}, status=403)
        if self._limited(int(user.get("id", 0))):
            return web.json_response({"error": "slow down"}, status=429, headers={"Retry-After": "5"})
        if not CAMS.is_dir():                       # e.g. the Mac standby: no camera feed here
            return web.json_response({"enabled": False, "cams": []}, headers={"Cache-Control": "no-store"})
        self._ask_home_for_frames()
        try:
            listed = json.loads((CAMS / "cams.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            listed = []
        now, out = time.time(), []
        for c in listed if isinstance(listed, list) else []:
            try:
                i = int(c["i"])
            except (KeyError, TypeError, ValueError):
                continue
            try:
                at = (CAMS / f"{i}.jpg").stat().st_mtime
            except OSError:
                at = None
            out.append({"i": i, "name": str(c.get("name") or f"Камера {i + 1}")[:40],
                        "at": at if at and now - at < CAM_FRESH else None})
        return web.json_response({"enabled": True, "cams": out, "owner": int(user.get("id", 0)) in self.bot.state.owners},
                                 dumps=lambda o: json.dumps(o, ensure_ascii=False), headers={"Cache-Control": "no-store"})

    async def cam(self, request):
        from aiohttp import web
        user = self._cam_user(request)
        if not user:
            return web.Response(status=403, text="forbidden")
        if self._limited(int(user.get("id", 0)), per_10s=60):
            return web.Response(status=429, text="slow down", headers={"Retry-After": "5"})
        try:
            i = int(request.match_info["i"])
        except ValueError:
            return web.Response(status=404)
        p = CAMS / f"{i}.jpg"
        try:
            st = p.stat()
            if time.time() - st.st_mtime > CAM_FRESH or not 0 <= i < 32:
                return web.Response(status=404, text="no fresh frame")
            body = p.read_bytes()
        except OSError:
            return web.Response(status=404, text="no frame")
        return web.Response(body=body, content_type="image/jpeg",
                            headers={"Cache-Control": "private, no-store", "X-Frame-At": str(int(st.st_mtime))})

    async def action(self, request):
        from aiohttp import web
        user = self._user(request)
        if not user:
            return web.json_response({"error": "forbidden"}, status=403)
        if user.get("family"):
            return web.json_response({"error": "read-only link"}, status=403)
        if self._limited(int(user.get("id", 0)), per_10s=10):
            return web.json_response({"error": "slow down"}, status=429, headers={"Retry-After": "5"})
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return web.json_response({"error": "bad request"}, status=400)
        if body.get("action") == "air_pref":   # any allowed user, for their own chat
            uid = int(user.get("id", 0))
            self.bot.set_air_pref(uid, bool(body.get("on")))
            if uid not in self.bot.state.chats:
                self.bot.state.chats.add(uid)
                self.bot.state.save()
            return web.json_response({"ok": True, "on": self.bot.air_wants(uid)})
        if body.get("action") == "notify_pref":   # any allowed user, for their own chat
            uid = int(user.get("id", 0))
            key = str(body.get("kind", ""))
            if key not in {k for k, _, _ in self.bot.notify_kinds_for(uid, uid)}:
                return web.json_response({"error": "bad kind"}, status=400)
            self.bot.set_notify(uid, key, bool(body.get("on")))
            return web.json_response({"ok": True, "on": self.bot.wants(uid, key)})
        if int(user.get("id", 0)) not in self.bot.state.owners:
            return web.json_response({"error": "owner only"}, status=403)
        what = body.get("action")
        b = self.bot
        if what == "restore":
            if not (b._live_mode and b.cfg.charge_mode == "on"):
                return web.json_response({"ok": False, "message": _plain(b.t["auto_state_off"])})
            msg = await b.restore_settings()
            return web.json_response({"ok": True, "message": _plain(msg)})
        if what == "ramp_reset":
            ctx = type("Ctx", (), {"bot": self._app.bot, "application": self._app})()   # what apply_charge needs
            msg = await b.reset_ramp(ctx)
            return web.json_response({"ok": True, "message": msg})
        if what == "revert":                 # change history: one-tap undo of a settings change
            ctx = type("Ctx", (), {"bot": self._app.bot, "application": self._app})()
            ok, msg = await b.revert_change(ctx, str(body.get("id", "")))
            return web.json_response({"ok": ok, "message": msg})
        if what == "invite":
            username = (await self._app.bot.get_me()).username
            return web.json_response({"ok": True, "link": b.new_invite(username)})
        if what == "revoke":
            uid = str(body.get("id", ""))
            if uid in b.state.approved:
                b.revoke(uid)
                return web.json_response({"ok": True})
            return web.json_response({"ok": False}, status=404)
        if what == "auto_on":
            if not b._live_mode:
                return web.json_response({"ok": False, "message": _plain(b.t["auto_not_live"])})
            b._pause_file.unlink(missing_ok=True)
            b.cfg.charge_mode = "on"
            b._limit_applied = False
            return web.json_response({"ok": True, "message": _plain(b.t["auto_on"])})
        return web.json_response({"error": "unknown action"}, status=400)

    # ---- lifecycle --------------------------------------------------------------
    async def start(self, app) -> None:
        from aiohttp import web
        self._app = app
        web_app = web.Application(client_max_size=64 * 1024)   # the app only ever posts tiny JSON
        web_app.router.add_get("/", self.page)
        web_app.router.add_get("/healthz", self.healthz)
        web_app.router.add_get("/api/state", self.state)
        web_app.router.add_post("/api/action", self.action)
        web_app.router.add_get("/api/cams", self.cams)
        web_app.router.add_get(r"/api/cam/{i:\d+}", self.cam)
        self._runner = web.AppRunner(web_app, access_log=None, keepalive_timeout=30)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", self.port).start()
        log.info("Mini App server on http://127.0.0.1:%s", self.port)
        fixed = self.bot.cfg.miniapp_url
        if fixed:
            await self.set_url(fixed)
        else:
            loop = asyncio.get_running_loop()
            self._task = loop.create_task(self.run_tunnel())
            self._watch = loop.create_task(self.watch_tunnel())

    async def watch_tunnel(self, every: int = 300) -> None:
        """Quick tunnels can go dead while cloudflared keeps running: probe from outside, restart if dead."""
        fails = 0
        while True:
            await asyncio.sleep(every)
            if not self.url or not self._proc or self._proc.returncode is not None:
                continue
            try:
                r = await self.bot.http.get(self.url + "healthz", timeout=15)
                fails = 0 if r.status_code == 200 else fails + 1
            except asyncio.CancelledError:
                raise
            except Exception:
                fails += 1
            if fails >= 3:
                log.warning("Mini App tunnel not answering from outside, restarting it")
                fails = 0
                try:
                    self._proc.terminate()
                except ProcessLookupError:
                    pass

    async def stop(self) -> None:
        if self._proc and self._proc.returncode is None:
            self._proc.terminate()
        for name in ("_task", "_watch"):
            if getattr(self, name, None):
                getattr(self, name).cancel()
        if self._runner:
            await self._runner.cleanup()

    async def run_tunnel(self) -> None:
        """Keep a Cloudflare quick tunnel up; re-point the menu button when its address changes."""
        exe = shutil.which("cloudflared") or next((p for p in ("/opt/homebrew/bin/cloudflared",
                                                              "/usr/local/bin/cloudflared") if Path(p).exists()), None)
        if not exe:
            log.warning("Mini App: cloudflared not found (brew install cloudflared); the Mini App button stays off")
            return
        delay = 5
        while True:
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.port}",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
                async for raw in self._proc.stderr:
                    m = TUNNEL_RE.search(raw.decode(errors="ignore"))
                    if m and m.group(0) != self.url:
                        await asyncio.sleep(3)  # give the new hostname a moment to resolve
                        await self.set_url(m.group(0))
                        delay = 5
                await self._proc.wait()
                log.warning("Mini App tunnel exited (%s), restarting", self._proc.returncode)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("Mini App tunnel failed: %s", e)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300)

    async def set_url(self, url: str) -> None:
        from telegram import MenuButtonWebApp, WebAppInfo
        old = self.url
        self.url = url.rstrip("/") + "/"
        log.info("Mini App at %s", self.url)
        if old and old != self.url:
            try:
                await self.bot.family_links_moved(self._app.bot)
            except Exception as e:
                log.warning("Could not send the new family links: %s", e)
        try:
            await self._app.bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text=self.bot.t["btn_app"], web_app=WebAppInfo(url=self.url)))
        except Exception as e:
            log.warning("Could not set the Mini App menu button: %s", e)


def _plain(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "")
