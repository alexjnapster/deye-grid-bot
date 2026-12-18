"""Deye Cloud outages ("Service Currently Unavailable", HTTP 5xx) are upstream, not our errors (release audit 2026-12-18)."""
from __future__ import annotations

import asyncio
import time

import pytest

from test_bot import Ctx, server  # noqa: F401  (pytest fixture)
from test_features import _bot
def test_deye_cloud_outage_is_upstream_not_our_error(server, tmp_path):
    """Release audit 2026-12-18: «Service Currently Unavailable» is Deye's outage, not a wrong login or a bad inverter id."""
    import httpx
    import deye_client as dc

    def handler(req):
        if req.url.path.endswith("/account/token"):
            return httpx.Response(200, json={"success": False, "msg": "Service Currently Unavailable"})
        return httpx.Response(503, text="<html>503 Service Temporarily Unavailable</html>")

    async def go():
        c = dc.DeyeClient("a", "b", "c", "d", "http://deye.test/v1.0")
        c._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with pytest.raises(dc.DeyeUpstreamError):
            await c.authenticate(force=True)
        c._token, c._token_expires = "t", time.monotonic() + 3600
        with pytest.raises(dc.DeyeUpstreamError):
            await c._post("/device/latest", {"deviceList": ["X"]})
        await c._http.aclose()
    asyncio.run(go())
    assert dc.upstream("Service Currently Unavailable") and dc.upstream(None, 502) and not dc.upstream("auth failed", 200)

    async def go2():
        b = _bot(server, tmp_path)
        b.quiet_now = lambda: False
        b._sn_cached = True
        b.cfg.device_sn = ""
        (tmp_path / "inverter_sn.json").write_text('{"sn": "INV1"}')
        b.cfg.state_file = tmp_path / "state.json"

        async def down(*a, **k):
            raise dc.DeyeUpstreamError("Deye /device/latest error: Service Currently Unavailable")
        b.fetch = down
        ctx = Ctx()
        for _ in range(6):
            b._skip_until = 0
            await b._poll(ctx)
        assert b._fails == 6 and b._upstream_fails == 6
        assert b._skip_until - time.time() <= 61                      # flat 1 min, not 15 min
        assert (tmp_path / "inverter_sn.json").exists() and b._sn_cached # the inverter id is kept
        assert b._poll_error.startswith("Deye Cloud unavailable")
        b.home_link = lambda: True
        b.state.last_ok, b._awake_since, b.state.stale_alerted = time.time() - 7200, 0, False
        await b.check_stale(ctx, time.time())
        assert any("Deye Cloud недоступний" in t for _, t in ctx.bot.sent), ctx.bot.sent

        async def bad(*a, **k):
            raise dc.DeyeError("Deye /device/latest error: device not found")
        b.fetch, b._fails, b._skip_until = bad, 0, 0
        for _ in range(4):
            b._skip_until = 0
            await b._poll(ctx)
        assert b._upstream_fails == 0 and b._skip_until - time.time() > 100   # real errors still back off
        await b.deye.close()
    asyncio.run(go2())
