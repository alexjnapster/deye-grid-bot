#!/usr/bin/env python3
"""Read-only data feed on the server for screens and the menu bar (systemd deye-dataapi, 127.0.0.1:8791).

Caddy publishes it as https://<host>/v1/... next to the screens' page (deye-hubweb). It only reads the
bot's files; it never writes them and never talks to the inverter.

    GET /healthz                      "ok" (no key)
    GET /v1/live      ?k=KEY          live.json as the bot wrote it
    GET /v1/settings  ?k=KEY          settings.json
    GET /v1/schedule  ?k=KEY          schedule.json
    GET /v1/health    ?k=KEY          cloud-health.json
    GET /v1/all       ?k=KEY          {"live": …, "settings": …, "schedule": …, "health": …}
    GET /v1/widget    ?k=KEY|WKEY     compact phone-widget summary (light, battery, next outage, alert, church);
                      &format=html    the same as a small page that refreshes every minute
    GET /v1/stream    ?k=KEY          Server-Sent Events: "live" with live.json each time it changes
                                      (checked every 0.5 s), a comment every 15 s to keep the line open;
                      &patch=1        first a full "live", then small "patch" events with the changed keys

The key (header "Authorization: Bearer KEY" or ?k=KEY) is the screens' key in cloud/hub/hub_token.txt.
Answers carry an ETag (If-None-Match -> 304); Caddy compresses them. A file that is missing or half
written keeps its last good copy.
WKEY is the widget's own key (widget.derive_key of the screens' key, or cloud/hub/widget_token.txt when
present): it opens /v1/widget only. The service exits when its own code changes; systemd starts it again.
At most 120 requests a minute per address, 4 open streams per address.
"""
from __future__ import annotations
import asyncio, hmac, json, os, time
from collections import defaultdict, deque
from pathlib import Path

from aiohttp import web

import widget

HERE = Path(__file__).resolve().parent
BOT = Path(os.getenv("DEYE_BOT_DIR", str(HERE.parent)))
KEY_FILE = Path(os.getenv("DATAAPI_KEY_FILE", str(HERE / "hub" / "hub_token.txt")))
PORT = int(os.getenv("DATAAPI_PORT", "8791"))
FILES = {"live": "live.json", "settings": "settings.json", "schedule": "schedule.json", "health": "cloud-health.json"}
RATE, STREAMS_PER_IP, HEARTBEAT, LOOK = 120, 4, 15.0, 0.5


class Files:
    """mtime-cached reads: (mtime_ns, raw bytes, etag) per file, last good copy kept."""

    def __init__(self):
        self.cache: dict[str, tuple[int, bytes, str]] = {}

    def get(self, name: str) -> tuple[bytes, str] | None:
        p = BOT / name
        try:
            mt = p.stat().st_mtime_ns
        except OSError:
            mt = None
        c = self.cache.get(name)
        if c and (mt is None or c[0] == mt):
            return c[1], c[2]
        if mt is None:
            return None
        try:
            raw = p.read_bytes()
            json.loads(raw)
        except (OSError, ValueError):
            return (c[1], c[2]) if c else None
        tag = f'"{mt:x}-{len(raw):x}"'
        self.cache[name] = (mt, raw, tag)
        return raw, tag


FILES_CACHE = Files()
HITS: dict[str, deque] = defaultdict(deque)
OPEN: dict[str, int] = defaultdict(int)


def key() -> str:
    try:
        return KEY_FILE.read_text().strip()
    except OSError:
        return ""


def widget_key() -> str:
    try:
        w = (KEY_FILE.parent / "widget_token.txt").read_text().strip()
        if w:
            return w
    except OSError:
        pass
    k = key()
    return widget.derive_key(k) if k else ""


def _ok(k: str, want: str) -> bool:
    return bool(want) and hmac.compare_digest(k.encode(), want.encode())


def client_ip(req: web.Request) -> str:
    # Caddy on the same machine sets X-Forwarded-For; anything else is the peer itself
    xf = req.headers.get("X-Forwarded-For", "") if req.remote in ("127.0.0.1", "::1") else ""
    return (xf.split(",")[0].strip() or req.remote or "?")


@web.middleware
async def guard(req: web.Request, handler):
    if req.path == "/healthz":
        return await handler(req)
    ip = client_ip(req)
    now = time.monotonic()
    q = HITS[ip]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= RATE:
        return web.Response(status=429, text="slow down", headers={"Retry-After": "30"})
    q.append(now)
    if len(HITS) > 5000:
        HITS.clear()
    k = req.query.get("k") or req.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if not (_ok(k, key()) or (req.path == "/v1/widget" and _ok(k, widget_key()))):
        return web.Response(status=403, text="forbidden")
    resp = await handler(req)
    resp.headers.setdefault("Access-Control-Allow-Origin", "*")
    resp.headers.setdefault("Cache-Control", "no-store")
    return resp


async def healthz(_req):
    return web.Response(text="ok")


def one(name: str):
    async def h(req: web.Request):
        got = FILES_CACHE.get(FILES[name])
        if not got:
            return web.Response(status=404, text="not yet")
        raw, tag = got
        if req.headers.get("If-None-Match") == tag:
            return web.Response(status=304, headers={"ETag": tag})
        return web.Response(body=raw, content_type="application/json", headers={"ETag": tag})
    return h


async def all_(req: web.Request):
    parts, tags = {}, []
    for n, f in FILES.items():
        got = FILES_CACHE.get(f)
        parts[n] = json.loads(got[0]) if got else None
        tags.append(got[1] if got else "-")
    tag = '"' + "|".join(t.strip('"') for t in tags) + '"'
    if req.headers.get("If-None-Match") == tag:
        return web.Response(status=304, headers={"ETag": tag})
    return web.json_response(parts, headers={"ETag": tag}, dumps=lambda o: json.dumps(o, ensure_ascii=False))


def _json(name: str):
    got = FILES_CACHE.get(name)
    try:
        return json.loads(got[0]) if got else None
    except ValueError:
        return None


async def widget_(req: web.Request):
    s = widget.summary(_json("live.json"), _json("church.json"))
    if req.query.get("format") == "html":
        return web.Response(text=widget.html(s), content_type="text/html", charset="utf-8")
    return web.json_response(s, dumps=lambda o: json.dumps(o, ensure_ascii=False))


async def self_reload(_app):
    """Exit when dataapi.py or widget.py changes on disk (a code push); systemd Restart=always brings it back."""
    files = [Path(__file__).resolve(), HERE / "widget.py"]

    def stamp():
        out = []
        for f in files:
            try:
                out.append(f.stat().st_mtime_ns)
            except OSError:
                out.append(None)
        return out

    first = stamp()

    async def watch():
        while True:
            await asyncio.sleep(10)
            if stamp() != first:
                await asyncio.sleep(3)            # let the push finish
                os._exit(0)
    task = asyncio.ensure_future(watch())
    yield
    task.cancel()


async def stream(req: web.Request):
    """SSE. Each event has an id (live.json's mtime) and the stream starts with "retry: 2000".
    Default: "live" events with the whole live.json. With ?patch=1: one full "live" event, then "patch" events
    {"set": {changed top-level keys}, "del": [removed keys]} (about 0.5 KB instead of 7 KB); a reconnect with
    Last-Event-ID gets a full "live" again, so a client never has to guess."""
    ip = client_ip(req)
    if OPEN[ip] >= STREAMS_PER_IP:
        return web.Response(status=429, text="too many streams")
    patch = req.query.get("patch") == "1"
    OPEN[ip] += 1
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store",
                                       "X-Accel-Buffering": "no", "Access-Control-Allow-Origin": "*"})
    try:
        await resp.prepare(req)
        await resp.write(b"retry: 2000\n\n")
        last_tag, last_obj, last_beat = None, None, time.monotonic()
        while True:
            got = FILES_CACHE.get(FILES["live"])
            if got and got[1] != last_tag:
                last_tag = got[1]
                eid = last_tag.strip('"').encode()
                obj = None
                if patch and last_obj is not None:
                    try:
                        obj = json.loads(got[0])
                    except ValueError:
                        obj = None
                if obj is not None:
                    d = {"set": {k: v for k, v in obj.items() if last_obj.get(k) != v},
                         "del": [k for k in last_obj if k not in obj]}
                    body = b"event: patch\nid: " + eid + b"\ndata: " + \
                        json.dumps(d, ensure_ascii=False, separators=(",", ":")).encode() + b"\n\n"
                    last_obj = obj
                else:
                    body = b"event: live\nid: " + eid + b"\ndata: " + got[0].replace(b"\n", b" ") + b"\n\n"
                    if patch:
                        try:
                            last_obj = json.loads(got[0])
                        except ValueError:
                            last_obj = None
                await resp.write(body)
                last_beat = time.monotonic()
            elif time.monotonic() - last_beat > HEARTBEAT:
                await resp.write(b": beat\n\n")
                last_beat = time.monotonic()
            await asyncio.sleep(LOOK)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        OPEN[ip] -= 1
    return resp


def app() -> web.Application:
    a = web.Application(middlewares=[guard], client_max_size=1024)
    a.router.add_get("/healthz", healthz)
    for n in FILES:
        a.router.add_get(f"/v1/{n}", one(n))
    a.router.add_get("/v1/all", all_)
    a.router.add_get("/v1/stream", stream)
    a.router.add_get("/v1/widget", widget_)
    if os.getenv("DATAAPI_NO_RELOAD") != "1":
        a.cleanup_ctx.append(self_reload)
    return a


if __name__ == "__main__":
    web.run_app(app(), host="127.0.0.1", port=PORT, access_log=None, print=None)
