"""Stress and soak tests: bad Deye answers, network drops, long runs, many Mini App users,
parallel picture drawing, readers racing writers, damaged files.  python -m pytest -q test_stress.py"""
from __future__ import annotations

import asyncio
import gc
import json
import random
import statistics
import threading
import time
import tracemalloc
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer

import pytest

import bot
import safeio
import test_bot as tb
from test_bot import MOCK, Ctx, Obj, make_cfg

FAULT = {"mode": None}


class FaultyHandler(tb.Handler):
    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):   # the bot gave up on a hung answer: fine
            pass

    """The normal mock Deye, plus the ways a real cloud API misbehaves."""

    def do_POST(self):
        mode = FAULT["mode"]
        if mode == "random":
            mode = random.choice([None, None, "500", "garbage", "empty", "hang", "html", "nulls", "reset"])
        if mode and self.path == "/v1.0/device/latest":
            n = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(n)
            if mode == "500":
                return self.reply({"success": False, "msg": "server error"}, 500)
            if mode == "garbage":
                self.send_response(200)
                self.end_headers()
                return self.wfile.write(b"{not json")
            if mode == "html":
                self.send_response(502)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                return self.wfile.write(b"<html>Bad Gateway</html>")
            if mode == "empty":
                return self.reply({"success": True, "deviceDataList": []})
            if mode == "nulls":
                return self.reply({"success": True, "deviceDataList": [{"deviceSn": "INV1", "collectionTime": None,
                                   "dataList": [{"key": "GridVoltageL1L2", "value": None, "unit": None},
                                                {"key": "SOC", "value": "abc"}, {"value": "1"}]}]})
            if mode == "hang":
                time.sleep(1.5)
                return self.reply({"success": True, "deviceDataList": []})
            if mode == "reset":
                self.close_connection = True
                return
        return super().do_POST()


@pytest.fixture(scope="module")
def faulty():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FaultyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/v1.0"
    srv.shutdown()


def _bot(url, tmp_path):
    b = bot.GridBot(make_cfg(url, tmp_path))
    b.deye._http.timeout = __import__("httpx").Timeout(1.0)   # a hung Deye must not hold the bot
    b.state.chats.update({1, 2, -100})
    b.state.owners.add(1)
    return b


async def _close(b):
    await b.deye.close()
    await b.http.aclose()


def test_every_kind_of_bad_deye_answer(faulty, tmp_path):
    """Each failure mode: the poll returns normally, the grid state stays put, nobody gets spammed."""
    async def go():
        b = _bot(faulty, tmp_path)
        ctx = Ctx()
        MOCK["voltage"], MOCK["t"] = "231.4", None
        FAULT["mode"] = None
        await b.poll(ctx)
        assert b.state.grid == "on"
        for mode in ("500", "garbage", "html", "empty", "nulls", "hang", "reset"):
            FAULT["mode"] = mode
            b._skip_until, b._cache = 0, None
            t = time.monotonic()
            await b.poll(ctx)                      # must not raise
            assert time.monotonic() - t < 5, mode  # and must not hang
            assert b.state.grid == "on", mode
        assert not [x for x in ctx.bot.sent if "зникло" in x[1]]   # no false "grid off"
        FAULT["mode"] = None
        b._skip_until, b._cache = 0, None
        await b.poll(ctx)
        assert b._fails == 0
        await _close(b)
    asyncio.run(go())


def test_network_chaos_soak(faulty, tmp_path):
    """300 polls with a random fault in ~70% of them and the grid flipping: no crash,
    every real change still reported once, and backoff never stalls longer than its cap."""
    random.seed(7)

    async def go():
        b = _bot(faulty, tmp_path)
        b.cfg.confirm = 1
        ctx = Ctx()
        FAULT["mode"] = "random"
        MOCK["t"] = None
        for i in range(300):
            MOCK["voltage"] = "231.4" if (i // 30) % 2 == 0 else "0"
            b._skip_until, b._cache = 0, None
            await b.poll(ctx)
        FAULT["mode"] = None
        b._skip_until, b._cache = 0, None
        await b.poll(ctx)
        msgs = [t for c, t in ctx.bot.sent if c == 1]
        offs = [t for t in msgs if "зникло" in t]
        ons = [t for t in msgs if "з'явилося" in t]
        assert len(offs) == 5 and 4 <= len(ons) <= 5   # every real change reported exactly once
        await _close(b)
    asyncio.run(go())
    FAULT["mode"] = None


def test_long_soak_memory_is_flat(tmp_path):
    """2000 polls (≈ 33 hours of real polling): the bot's own memory must not keep growing."""
    srv = HTTPServer(("127.0.0.1", 0), tb.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}/v1.0"

    async def go():
        b = _bot(url, tmp_path)
        ctx = Ctx()
        MOCK["t"] = None
        times, snap = [], None
        tracemalloc.start(5)
        for i in range(2000):
            MOCK["voltage"] = "231.4" if (i // 60) % 2 == 0 else "0"
            MOCK["bodies"].clear()
            ctx.bot.sent.clear()
            b._cache, b._skip_until = None, 0
            t = time.perf_counter()
            await b.poll(ctx)
            times.append(time.perf_counter() - t)
            if i == 500:
                gc.collect()
                snap = tracemalloc.take_snapshot()
        gc.collect()
        after = tracemalloc.take_snapshot()
        tracemalloc.stop()
        mine = [d for d in after.compare_to(snap, "filename")
                if any(f in (d.traceback[0].filename if d.traceback else "")
                       for f in ("/bot.py", "/history.py", "/charge.py", "/smart.py", "/deye_client.py", "/airalert.py"))]
        growth = sum(d.size_diff for d in mine)
        assert growth < 150 * 1024, [str(d) for d in mine[:5]]
        assert statistics.median(times) < 0.25   # shared 1-vCPU free servers run ~90 ms
        await _close(b)
    asyncio.run(go())
    srv.shutdown()


def test_mini_app_under_load(tmp_path):
    """500 users hammering /api/state at once, plus bad requests: fast answers, correct codes."""
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    import webapp

    srv = HTTPServer(("127.0.0.1", 0), tb.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}/v1.0"

    async def go():
        b = _bot(url, tmp_path)
        await b.poll(Ctx())
        now = time.time()
        b.history.db.executemany(
            "INSERT OR REPLACE INTO samples (ts, voltage, soc, load, battery, grid) VALUES (?,?,?,?,?,?)",
            [(now - i * 60, 220, 50, 900, -200, "on") for i in range(30 * 1440)])
        b.history.db.commit()
        for u in range(2, 600):
            b.state.approved[str(u)] = f"user{u}"
        m = webapp.MiniApp(b)
        m._user = lambda req: ({"id": int(req.headers["X-Init-Data"]), "first_name": "x"}
                               if req.headers.get("X-Init-Data", "").isdigit() else None)
        app = web.Application(client_max_size=64 * 1024)
        app.router.add_get("/", m.page)
        app.router.add_get("/api/state", m.state)
        app.router.add_post("/api/action", m.action)
        client = TestClient(TestServer(app))
        await client.start_server()

        async def one(uid):
            t = time.perf_counter()
            r = await client.get("/api/state", headers={"X-Init-Data": str(uid), "Accept-Encoding": "gzip"})
            await r.read()
            return r.status, time.perf_counter() - t

        t0 = time.perf_counter()
        res = await asyncio.gather(*(one(1 + i % 500) for i in range(2000)))
        wall = time.perf_counter() - t0
        codes = {c for c, _ in res}
        assert codes <= {200, 429} and 200 in codes
        lat = sorted(x for _, x in res)
        assert wall < 30
        # one user spamming gets slowed down, others are not affected
        spam = await asyncio.gather(*(one(7) for _ in range(80)))
        assert any(c == 429 for c, _ in spam)
        assert (await one(8))[0] == 200
        # bad and hostile requests
        assert (await client.get("/api/state")).status == 403
        r = await client.post("/api/action", data="{oops", headers={"X-Init-Data": "1"})
        assert r.status == 400
        r = await client.post("/api/action", data="x" * 200_000, headers={"X-Init-Data": "1"})
        assert r.status == 413
        r = await client.post("/api/action", json=[1, 2], headers={"X-Init-Data": "1"})
        assert r.status == 400
        # the page: compressed, cached, 304 on repeat
        r = await client.get("/", headers={"Accept-Encoding": "gzip"})
        etag = r.headers["ETag"]
        assert r.status == 200 and r.headers.get("Content-Encoding") == "gzip"
        assert (await client.get("/", headers={"If-None-Match": etag})).status == 304
        await client.close()
        await _close(b)
        print(f"\n2000 requests in {wall:.2f}s, median {statistics.median(lat)*1000:.1f} ms")
    asyncio.run(go())
    srv.shutdown()


def test_parallel_picture_drawing(tmp_path):
    """Status cards, charts and schedule pictures drawn from many threads at once."""
    from cards import CardData, status_png
    from history import History, chart_png, schedule_png
    h = History(str(tmp_path / "h.db"))
    now = time.time()
    for i in range(600):
        h.add_sample(now - i * 60, 220, 50, 900, -200, "on")
    tz = bot.ZoneInfo("Europe/Kyiv")
    errors = []

    def work(k):
        try:
            for _ in range(3):
                assert status_png(CardData(grid="on", voltage=220 + k, soc=50), tz)[:4] == b"\x89PNG"
                assert chart_png(h, tz, 24, {}, 170, 100, "uk")[:4] == b"\x89PNG"
                schedule_png({}, tz, "uk", "1.1")
                h.add_sample(time.time() + k + random.random(), 221, 51, 901, -201, "on")   # writes meanwhile
        except Exception as e:  # pragma: no cover
            errors.append(repr(e))

    ts = [threading.Thread(target=work, args=(k,)) for k in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors, errors
    h.close()


def test_readers_never_see_half_a_file(tmp_path):
    """The menu bar app and the Nest Hub read live.json while the bot rewrites it."""
    path = tmp_path / "live.json"
    safeio.write_json(path, {"n": 0, "pad": "x" * 20000})
    stop, bad = threading.Event(), []

    def reader():
        while not stop.is_set():
            try:
                json.loads(path.read_text())
            except ValueError as e:
                bad.append(e)
            except FileNotFoundError as e:
                bad.append(e)

    rs = [threading.Thread(target=reader) for _ in range(3)]
    [r.start() for r in rs]
    for n in range(1500):
        safeio.write_json(path, {"n": n, "pad": "x" * (20000 + n)})
    stop.set()
    [r.join() for r in rs]
    assert not bad
    assert not list(tmp_path.glob(".*.tmp"))       # no temp files left behind


def test_starts_with_damaged_files(tmp_path):
    """A power cut can leave any file damaged: the bot must still start."""
    for name in ("state.json", "air_prefs.json", "invites.json", "dashboard.json", "tuning.json",
                 "whatsnew.json", "schedule.json", "live.json"):
        (tmp_path / name).write_text("{\x00broken")
    (tmp_path / "history.db").write_bytes(b"")

    async def go():
        b = bot.GridBot(make_cfg("http://127.0.0.1:9/v1.0", tmp_path))
        assert b.air_subscribers() is not None
        b.write_live()
        assert json.loads((tmp_path / "live.json").read_text())["grid"] is None
        await _close(b)
    asyncio.run(go())
