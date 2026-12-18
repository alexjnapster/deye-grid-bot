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


# ---- Live on home Wi-Fi (livelan.py on the Mac) ---------------------------------------------------------------
# The Mini App is https; the Mac's live service is plain http on the home LAN, so the page cannot fetch it (mixed
# content; browsers also upgrade or block mixed images, so an image probe is unreliable). Instead: this server says
# whether the viewer is probably at home (same public IP as the Mac's mirror link, cloud/snapshot.py --up writes
# home_ip.json), and hands out a short-lived signed link that the app opens in the phone's browser
# (Telegram.WebApp.openLink), where a top-level http page on the LAN is allowed. The home check is only a hint
# for the UI: access itself needs the ticket, and livelan.py answers only LAN clients.
LIVELAN_TTL = 600


def live_ticket(secret: str, uid: int, ttl: int = LIVELAN_TTL, now: float | None = None) -> str:
    """Same format as livelan.mint (test_livelan.py checks both agree)."""
    import base64
    import secrets as _s
    b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731
    p = {"u": int(uid), "exp": int((now or time.time()) + ttl), "n": _s.token_hex(4), "s": "live"}
    body = b64(json.dumps(p, separators=(",", ":")).encode())
    sig = b64(hmac.new(secret.encode(), b"livelan.v1." + body.encode(), hashlib.sha256).digest())
    return "v1." + body + "." + sig


def client_ip(request) -> str:
    """The viewer's address: Caddy (X-Forwarded-For) or the quick tunnel (CF-Connecting-IP) in front of us."""
    remote = request.remote or ""
    if remote in ("127.0.0.1", "::1"):
        fwd = request.headers.get("CF-Connecting-IP") or (request.headers.get("X-Forwarded-For") or "").split(",")[0]
        return fwd.strip() or remote
    return remote


def home_ip(max_age: float = 900) -> str | None:
    try:
        d = json.loads((HERE / "home_ip.json").read_text())
        if time.time() - float(d.get("at", 0)) < max_age:
            return str(d.get("ip") or "") or None
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return None


LAN_URL_RE = re.compile(r"^http://([A-Za-z0-9-]{1,63}\.local|(?:10|192\.168|172\.(?:1[6-9]|2\d|3[01]))(?:\.\d{1,3}){2,3})"
                        r":\d{2,5}$")


def lan_urls(max_age: float = 1800) -> list:
    """Where phones on the home network reach livelan: livelan_status.json (written by livelan.py on the Mac, sent up
    by the mirror): the Mac's .local name first, then its current LAN addresses (cable and/or Wi-Fi, whatever DHCP
    gave). Falls back to LIVELAN_URL. Only http://<name>.local:port or private addresses are ever handed out."""
    urls = []
    try:
        d = json.loads((HERE / "livelan_status.json").read_text())
        if time.time() - float(d.get("at", 0)) < max_age:
            urls = [u for u in (d.get("urls") or []) if isinstance(u, str) and LAN_URL_RE.match(u)]
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    fixed = os.getenv("LIVELAN_URL", "").strip().rstrip("/")
    if fixed and LAN_URL_RE.match(fixed) and fixed not in urls:
        urls.append(fixed)
    return urls[:6]


def energy_source(d: dict, local: dict | None, fresh: float = 30) -> dict:
    """Which source the shown numbers are from: "local" when the reading is the home Wi-Fi one (bot.merge_local
    stamps collected_at with local.json's time), else "cloud"; with the reading's age in seconds."""
    at = d.get("collected_at")
    src = "cloud"
    if local and local.get("ok") and local.get("verified") and local.get("at") and at:
        if abs(float(local["at"]) - float(at)) < 1.5 and time.time() - float(at) <= fresh:
            src = "local"
    return {"source": src, "at": at, "age_s": round(time.time() - float(at), 1) if at else None}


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
        if (getattr(request, "query", None) or {}).get("stations") and b.stations.enabled:
            import anker_wanted                    # a stations card is on screen: live Anker values for ~90 s
            anker_wanted.mark(b.stations.dir, "miniapp")
        d = b.live_dict()
        d.pop("values", None)        # ~200 raw inverter keys the app never shows: most of the payload
        d.update(self._heavy_parts())
        if b.sched:
            today, now_m, tomorrow = b._now_min()
            d["schedule"] = {"queue": b.cfg.schedule_queue, "today": today, "tomorrow": tomorrow,
                             "days": {k: b.sched.days.get(k, None) for k in (today, tomorrow)},
                             "next": _plain(b.schedule_next() or ""),
                             "emergency": _plain(b.emergency_banner() or ""),
                             "stale": b.sched.stale_text(b.cfg.tz, b.cfg.lang)}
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
        if not d["owner"]:
            d.pop("orders", None)                    # inverter orders and control history: owner only
            (d.get("measured") or {}).pop("controls", None)
        if d["owner"]:
            try:
                d["restore_question"] = _plain(b.restore_question())     # the real confirm text (owner 2026-12-18)
            except Exception:
                pass
            d["people"] = [{"id": k, "name": _plain(v)} for k, v in b.state.approved.items()]
            d["groups"] = len([c for c in b.state.chats if c < 0])
        d["name"] = user.get("first_name", "")
        d["quiet_hours"] = b.cfg.quiet_hours
        try:
            d["energy_src"] = energy_source(d, json.loads((HERE / "local.json").read_text()))
        except (OSError, ValueError):
            d["energy_src"] = energy_source(d, None)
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

    # ---- the doorbell page («📹 Відкрити наживо» on a ring card, door_card.py) ---------------------------------
    DOOR_TTL = 120     # the page and its media answer only this long after a ring (privacy: no lasting archive here)

    def _door_card(self) -> dict | None:
        try:
            d = json.loads((CAMS / "door.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(d, dict) or d.get("kind", "ring") != "ring" or time.time() - float(d.get("at") or 0) > self.DOOR_TTL:
            return None
        return d

    async def door(self, request):
        """GET /api/door: the current ring (id, at, name, has_jpg, has_mp4, left) or {"ring": null} after 2 min.
        Battery Nest has no always-on stream: the page shows the ring's frame and its preview clip (live video
        stays in the Google Home app), so nothing here ever wakes the doorbell."""
        from aiohttp import web
        user = self._cam_user(request)
        if not user:
            return web.json_response({"error": "forbidden"}, status=403)
        if self._limited(int(user.get("id", 0)), per_10s=20):
            return web.json_response({"error": "slow down"}, status=429, headers={"Retry-After": "5"})
        d = self._door_card()
        if not d:
            return web.json_response({"ring": None}, headers={"Cache-Control": "no-store"})
        def fresh(n):
            try:
                return (CAMS / n).stat().st_mtime >= float(d["at"]) - 2
            except OSError:
                return False
        out = {"id": d.get("id"), "at": d.get("at"), "name": str(d.get("name") or "Двері")[:40],
               "has_jpg": bool(d.get("snap")) and fresh("door.jpg"), "has_mp4": fresh("door.mp4"),
               "left": int(self.DOOR_TTL - (time.time() - float(d["at"])))}
        return web.json_response({"ring": out}, dumps=lambda o: json.dumps(o, ensure_ascii=False),
                                 headers={"Cache-Control": "no-store"})

    async def door_media(self, request):
        from aiohttp import web
        user = self._cam_user(request)
        if not user:
            return web.Response(status=403, text="forbidden")
        if self._limited(int(user.get("id", 0)), per_10s=20):
            return web.Response(status=429, text="slow down", headers={"Retry-After": "5"})
        d = self._door_card()
        ext = request.match_info["ext"]
        if not d:
            return web.Response(status=410, text="expired")
        p = CAMS / f"door.{ext}"
        try:
            if p.stat().st_mtime < float(d["at"]) - 2:
                return web.Response(status=404, text="not yet")
            body = p.read_bytes()
        except OSError:
            return web.Response(status=404, text="not yet")
        return web.Response(body=body, content_type="image/jpeg" if ext == "jpg" else "video/mp4",
                            headers={"Cache-Control": "private, no-store"})

    async def live(self, request):
        """GET /api/live: Live on home Wi-Fi for camera users (same rule as the snapshots: _cam_user).
        {"enabled", "home": true/false/null, "url": LAN base, "ticket", "exp", "ttl"}; no ticket off home Wi-Fi."""
        from aiohttp import web
        user = self._cam_user(request)
        if not user:
            return web.json_response({"error": "forbidden"}, status=403)
        if self._limited(int(user.get("id", 0)), per_10s=10):
            return web.json_response({"error": "slow down"}, status=429, headers={"Retry-After": "5"})
        urls = lan_urls()
        url = urls[0] if urls else ""
        secret = os.getenv("LIVELAN_SECRET", "").strip()
        if not url or len(secret) < 16:
            return web.json_response({"enabled": False}, headers={"Cache-Control": "no-store"})
        home = home_ip()
        me = client_ip(request)
        at_home = None if not home or not me else (home == me)
        out = {"enabled": True, "home": at_home, "url": url, "urls": urls}
        if at_home is not False:
            out.update(ticket=live_ticket(secret, int(user.get("id", 0))), ttl=LIVELAN_TTL,
                       exp=int(time.time()) + LIVELAN_TTL)
        return web.json_response(out, headers={"Cache-Control": "no-store"})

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
            msg = await b.restore_settings("miniapp")
            return web.json_response({"ok": True, "message": _plain(msg)})
        if what == "ramp_reset":
            ctx = type("Ctx", (), {"bot": self._app.bot, "application": self._app})()   # what apply_charge needs
            msg = await b.reset_ramp(ctx, "miniapp")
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
            return web.json_response({"ok": True, "message": _plain(b.resume_auto("miniapp"))})   # 5 A, then +5 A
        if what == "auto_off":
            ctx = type("Ctx", (), {"bot": self._app.bot, "application": self._app})()
            msg = await b.pause_control(ctx, "miniapp")
            return web.json_response({"ok": True, "message": _plain(msg)})
        if what == "peak_test":              # safe peak shaving: the owner's one watched test (2026-12-17)
            return web.json_response({"ok": True, "message": _plain(await b.peak_test_start("miniapp"))})
        if what == "charge_now":             # ⚡ a time-limited priority request (never manual, never a direct write)
            d = b.charge_now_request(body.get("minutes", 30), "miniapp")
            return web.json_response({"ok": True, "charge_now": d, "message": (d or {}).get("text")})
        if what == "preset":                 # 🎛 quick presets: the same path as Telegram (goal or lower limit only)
            key = str(body.get("key", ""))
            if key not in __import__("charge_presets").BY_KEY:
                return web.json_response({"error": "unknown preset"}, status=400)
            msg = b.preset_apply(key, "miniapp")
            return web.json_response({"ok": msg.startswith("✓") or key == "status", "message": msg,
                                      "presets": b.presets.live(b.cfg.lang == "uk")})
        if what == "charge_now_cancel":
            ok = b.charge_now_cancel("miniapp")
            return web.json_response({"ok": ok, "charge_now": b.charge_now_live()})
        if what == "grid_preset":            # the same path as the widget's settings.request: backup + history
            ctx = type("Ctx", (), {"bot": self._app.bot, "application": self._app})()
            try:
                kw = float(body.get("kw", 0))
            except (TypeError, ValueError):
                return web.json_response({"error": "bad kw"}, status=400)
            res = await b.apply_settings(ctx, {"GRID_PRESET_KW": kw}, source="miniapp")
            return web.json_response({"ok": res["ok"], "error": res.get("error"), "grid_preset": b.grid_preset_live()})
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
        web_app.router.add_get("/api/live", self.live)
        web_app.router.add_get("/api/door", self.door)
        web_app.router.add_get(r"/api/door.{ext:(jpg|mp4)}", self.door_media)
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
