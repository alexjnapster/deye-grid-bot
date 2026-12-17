"""livelan.py (Live on home Wi-Fi): config, tickets, the one-reader energy feed, the HTTP service and its go2rtc
proxy. No network: the inverter read is a fake, go2rtc is a tiny local fake server on 127.0.0.1."""
import http.client
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import livelan  # noqa: E402

CAMS = ("Кухня=rtsp://me@mail.com:p@ss:w@192.168.86.197:554/stream2;"
        "Сходи=rtsp://u:p@192.168.86.198:554/stream2;"
        "Дзвінок=rtsp://u:p@192.168.86.244/door;"
        "Другий поверх=rtsp://127.0.0.1:8554/c22")
VALS = {"GridFrequency": 50.01, "BatteryMaxChargeA": 0, "GridVoltageL1L2": 229.4, "TotalGridPower": 300,
        "InverterOutputPowerL1L2": 10, "UPSLoadPower": 5, "Temperature- Battery": 18.0, "BatteryVoltage": 52.1,
        "SOC": 64, "DCPowerPV1": 120, "DCPowerPV2": 0, "BatteryPower": -900, "BatteryCurrent": -17.3}


def cloud_doc(at, soc=64.0, v=230.0, bp=-950.0):
    return {"collected_at": at, "soc": soc, "voltages": {"GridVoltageL1L2": v}, "battery_power": bp, "frequency": 50.0,
            "load": 2600.0, "poll_seconds": 60, "charge": {"amps": 35, "max_amps": 95},
            "values": {"TotalGridPower": ["3300", "W"], "DCPowerPV1": ["410", "W"], "DCPowerPV2": ["15", "W"],
                       "BatteryVoltage": ["52.0", "V"], "BatteryCurrent": ["-18", "A"],
                       "Temperature- Battery": ["18.0", "℃"]}}


def make_cfg(tmp_path, **env):
    (tmp_path / "cloud").mkdir(exist_ok=True)
    (tmp_path / "cloud" / "cloud.conf").write_text("LOGGER_HOST=192.168.86.65\nLOGGER_UNIT=1\n")
    (tmp_path / ".env").write_text(f"HUB_CAMERAS={CAMS}\nLIVELAN_SECRET=0123456789abcdef-test\n")
    base = {"HUB_CAMERAS": CAMS, "LIVELAN_SECRET": "0123456789abcdef-test"}
    base.update(env)
    return livelan.Config(tmp_path, base)


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    for k in list(os.environ):
        if k.startswith("LIVELAN_") or k == "HUB_CAMERAS":
            monkeypatch.delenv(k, raising=False)


# ------------------------------------------------------------------ config
def test_cameras_streams_and_no_doorbell(tmp_path):
    cfg = make_cfg(tmp_path)
    assert [(c.i, c.name, c.stream, c.sd) for c in cfg.cams] == [
        (0, "Кухня", "tapo_kitchen", "tapo_kitchen_sd"), (1, "Сходи", "tapo_floor2", "tapo_floor2_sd"),
        (3, "Другий поверх", "c22", None)]
    assert cfg.cam("0").stream == "tapo_kitchen" and cfg.cam("tapo_floor2_sd").i == 1 and cfg.cam("2") is None
    pub = json.dumps([c.public() for c in cfg.cams])
    assert "rtsp" not in pub and "p@ss" not in pub          # no camera URLs or passwords leave the module
    assert cfg.streams() == {"tapo_kitchen", "tapo_kitchen_sd", "tapo_floor2", "tapo_floor2_sd", "c22"}


def test_stream_override(tmp_path):
    cfg = make_cfg(tmp_path, LIVELAN_STREAMS="0=kitchen_hd;1=BAD NAME")
    assert cfg.cams[0].stream == "kitchen_hd" and cfg.cams[1].stream == "tapo_floor2"


def test_go2rtc_yaml(tmp_path):
    y = make_cfg(tmp_path).go2rtc_yaml()
    assert 'listen: "127.0.0.1:1986"' in y and 'listen: "127.0.0.1:8556"' in y and "ice_servers: []" in y
    assert '"rtsp://me%40mail.com:p%40ss%3Aw@192.168.86.197:554/stream1"' in y        # HD; "@" in the user encoded
    assert '"rtsp://me%40mail.com:p%40ss%3Aw@192.168.86.197:554/stream2"' in y        # the _sd stream
    assert "ffmpeg:tapo_kitchen#audio=aac" in y and "ffmpeg:c22#video=h264#hardware" in y
    assert "192.168.86.244" not in y                                                    # never the doorbell
    assert "\nhomekit:" not in y and 'srtp:\n  listen: ""' in y


def test_go2rtc_config_cli_masks_passwords(tmp_path, monkeypatch, capsys):
    make_cfg(tmp_path)
    monkeypatch.setenv("LIVELAN_DIR", str(tmp_path))
    monkeypatch.setenv("HUB_CAMERAS", CAMS)
    livelan.main(["go2rtc-config"])
    out = capsys.readouterr().out
    assert "p%40ss" not in out and "<user:password>@192.168.86.197" in out
    f = tmp_path / "g.yaml"
    livelan.main(["go2rtc-config", "--out", str(f)])
    assert f.stat().st_mode & 0o777 == 0o600 and "p%40ss" in f.read_text()


def test_is_lan():
    import ipaddress
    home = ipaddress.ip_network("192.168.86.0/24")
    assert livelan.is_lan("127.0.0.1", home) and livelan.is_lan("::1", home)
    assert livelan.is_lan("192.168.86.31", home) and not livelan.is_lan("192.168.1.5", home)
    assert livelan.is_lan("192.168.1.5") and livelan.is_lan("10.1.2.3") and livelan.is_lan("172.20.0.1")
    assert not livelan.is_lan("8.8.8.8") and not livelan.is_lan("100.64.0.1") and not livelan.is_lan("junk")
    assert livelan.is_lan("::ffff:192.168.86.9", home)


# ------------------------------------------------------------------ tickets
def test_tickets():
    t = livelan.mint("k" * 20, 42)
    assert livelan.check("k" * 20, t)["u"] == 42
    assert livelan.check("x" * 20, t) is None
    assert livelan.check("k" * 20, t, scope="sess") is None
    assert livelan.check("k" * 20, livelan.mint("k" * 20, 42, ttl=-1)) is None
    v, body, sig = t.split(".")
    forged = livelan._b64(json.dumps({"u": 1, "exp": 2e9, "n": "0", "s": "live"}).encode())
    assert livelan.check("k" * 20, ".".join((v, forged, sig))) is None
    assert livelan.check("", t) is None and livelan.check("k" * 20, "garbage") is None


def test_webapp_ticket_matches_livelan():
    import webapp
    t = webapp.live_ticket("shared-secret-0123456789", 777)
    p = livelan.check("shared-secret-0123456789", t)
    assert p and p["u"] == 777 and p["exp"] - time.time() <= webapp.LIVELAN_TTL + 1


def test_webapp_energy_source_and_client_ip():
    import webapp
    now = time.time()
    d = {"collected_at": now - 4}
    assert webapp.energy_source(d, {"ok": True, "verified": True, "at": now - 4})["source"] == "local"
    assert webapp.energy_source(d, {"ok": True, "verified": False, "at": now - 4})["source"] == "cloud"
    assert webapp.energy_source({"collected_at": now - 90}, None)["source"] == "cloud"

    class R:
        def __init__(self, remote, headers):
            self.remote, self.headers = remote, headers
    assert webapp.client_ip(R("127.0.0.1", {"X-Forwarded-For": "93.1.2.3, 10.0.0.1"})) == "93.1.2.3"
    assert webapp.client_ip(R("127.0.0.1", {"CF-Connecting-IP": "93.1.2.4"})) == "93.1.2.4"
    assert webapp.client_ip(R("5.6.7.8", {"X-Forwarded-For": "1.1.1.1"})) == "5.6.7.8"


def test_snapshot_notes_home_ip(tmp_path, monkeypatch):
    sys.path.insert(0, str(Path(__file__).parent / "cloud"))
    import snapshot
    monkeypatch.setattr(snapshot, "BOT", tmp_path)
    assert snapshot.note_home_ip({"SSH_CONNECTION": "93.170.1.2 50000 10.0.0.5 22"}) == "93.170.1.2"
    assert json.loads((tmp_path / "home_ip.json").read_text())["ip"] == "93.170.1.2"
    assert snapshot.note_home_ip({}) is None


# ------------------------------------------------------------------ energy
class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_energy_reads_only_while_watched_and_verifies(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    clk = Clock()
    monkeypatch.setattr(livelan.time, "time", clk)
    reads = []
    e = livelan.Energy(cfg, read=lambda: reads.append(1) or dict(VALS), clock=clk)
    assert not e.active()
    e.want()
    assert e.active()
    for k in range(3):                                   # Verifier: 3 agreeing cloud readings in a row
        (tmp_path / "live.json").write_text(json.dumps(cloud_doc(clk.t - 5)))
        assert e.tick()
        clk.t += 1
    doc = json.loads((tmp_path / "local.json").read_text())
    assert doc["by"] == "livelan" and doc["verified"] and doc["ok"] and doc["values"]["SOC"] == 64
    s = e.snapshot()
    assert s["source"] == "local" and s["live"] and s["verified"] and s["soc"] == 64 and s["battery_w"] == -900
    assert s["grid_v"] == 229.4 and s["grid_hz"] == 50.01 and s["batt_temp"] == 18.0
    # power totals and charge settings: never the local registers (bot.py LOCAL_KEYS)
    assert s["grid_w"] == 3300 and s["load_w"] == 2600 and s["pv_w"] == 425 and s["max_charge_a"] == 35
    assert set(s["from_cloud"]) == {"grid_w", "load_w", "pv_w", "max_charge_a"}
    for k in ("source", "at", "age_s", "soc", "battery_w", "grid_w", "grid_v", "grid_hz", "load_w", "pv_w", "batt_v",
              "batt_a", "batt_temp", "max_charge_a", "verified"):
        assert k in s
    clk.t += livelan.DEMAND_S + 1
    assert not e.active()                                # nobody watching: no more reads


def test_energy_unverified_or_stale_is_cloud(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    clk = Clock()
    monkeypatch.setattr(livelan.time, "time", clk)
    (tmp_path / "live.json").write_text(json.dumps(cloud_doc(clk.t - 5, soc=60)))
    e = livelan.Energy(cfg, read=lambda: dict(VALS), clock=clk)
    e.tick()                                              # one agreement only: not verified yet
    s = e.snapshot()
    assert s["source"] == "cloud" and s["soc"] == 60 and not s["verified"] and "verified" in s["reason"]
    # mirror's 5 s local.json (no "by"), verified and fresh: local, not live
    (tmp_path / "local.json").write_text(json.dumps({"at": clk.t - 3, "ok": True, "verified": True, "values": VALS}))
    e.last = None
    s = e.snapshot()
    assert s["source"] == "local" and not s["live"] and s["interval_s"] == 5 and s["age_s"] == 3.0
    clk.t += 60                                           # too old
    assert e.snapshot()["source"] == "cloud"


def test_energy_read_failure_backs_off_and_writes_not_ok(tmp_path):
    cfg = make_cfg(tmp_path)

    def boom():
        raise OSError("no route")
    e = livelan.Energy(cfg, read=boom)
    assert not e.tick() and e.fails == 1
    doc = json.loads((tmp_path / "local.json").read_text())
    assert doc["ok"] is False and doc["by"] == "livelan"


def test_mirror_skips_its_read_while_livelan_reads(tmp_path, monkeypatch):
    sys.path.insert(0, str(Path(__file__).parent / "cloud"))
    import mirror
    monkeypatch.setattr(mirror, "BOT", tmp_path)
    monkeypatch.setattr(mirror, "conf", lambda: {"LOGGER_HOST": "192.168.86.65"})
    lr = mirror.LocalReader()
    now = time.time()
    raw = json.dumps({"at": now - 1, "ok": True, "verified": True, "values": VALS, "by": "livelan"}).encode()
    (tmp_path / "local.json").write_bytes(raw)
    import deye_local
    monkeypatch.setattr(deye_local, "read_all", lambda *a, **k: pytest.fail("mirror read the logger too"))
    assert lr.tick(now) == raw
    # livelan stopped (file old): mirror reads again
    (tmp_path / "local.json").write_bytes(json.dumps({"at": now - 60, "ok": True, "by": "livelan"}).encode())
    monkeypatch.setattr(deye_local, "read_all", lambda *a, **k: (dict(VALS), {}))
    out = json.loads(lr.tick(now + 10))
    assert out["ok"] and "by" not in out


# ------------------------------------------------------------------ HTTP
class FakeGo2rtc(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        FakeGo2rtc.seen.append((self.path, dict(self.headers)))
        if self.path.startswith("/api/ws"):
            self.connection.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
            data = self.connection.recv(100)
            self.connection.sendall(b"echo:" + data)
            self.close_connection = True
            return
        body = b"fake-mp4" if "stream.mp4" in self.path else b'{"version":"1.10.0"}'
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4" if "mp4" in self.path else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", "x=1")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        FakeGo2rtc.seen.append((self.path, self.rfile.read(n)))
        self.send_response(201)
        self.send_header("Content-Type", "application/sdp")
        self.send_header("Content-Length", "6")
        self.end_headers()
        self.wfile.write(b"answer")


@pytest.fixture
def svc(tmp_path, monkeypatch):
    FakeGo2rtc.seen = []
    up = ThreadingHTTPServer(("127.0.0.1", 0), FakeGo2rtc)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    cfg = make_cfg(tmp_path, LIVELAN_GO2RTC=f"http://127.0.0.1:{up.server_address[1]}")
    (tmp_path / "live.json").write_text(json.dumps(cloud_doc(time.time() - 5)))
    app = livelan.App(cfg, livelan.Energy(cfg, read=lambda: dict(VALS)))
    srv = livelan.Server(("127.0.0.1", 0), livelan.make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, srv.server_address[1]
    srv.shutdown()
    up.shutdown()
    app.energy.stop.set()


def req(port, path, method="GET", headers=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    data = r.read()
    c.close()
    return r, data


def test_probe_open_everything_else_needs_auth(svc):
    app, port = svc
    r, d = req(port, "/live/probe")
    assert r.status == 200 and json.loads(d)["service"] == "livelan" and r.getheader("Access-Control-Allow-Origin") == "*"
    r, d = req(port, "/live/probe.gif")
    assert r.status == 200 and d.startswith(b"GIF89a")
    for p in ("/live/energy", "/live/cams", "/live/player?cam=0", "/live/go2rtc/api/stream.mp4?src=c22"):
        assert req(port, p)[0].status == 401
    assert req(port, "/live/energy", headers={"X-Live-Token": "wrong-token-123456"})[0].status == 401
    assert (app.cfg.dir / "livelan_token.txt").stat().st_mode & 0o777 == 0o600


def test_non_lan_client_refused(svc, monkeypatch):
    app, port = svc
    monkeypatch.setattr(livelan, "is_lan", lambda ip, net=None: False)
    r, _ = req(port, "/live/probe")
    assert r.status == 403
    assert req(port, f"/live/energy?k={app.token}")[0].status == 403


def test_energy_and_cams_with_token(svc):
    app, port = svc
    r, d = req(port, "/live/energy", headers={"Authorization": f"Bearer {app.token}"})
    s = json.loads(d)
    assert r.status == 200 and s["source"] in ("local", "cloud") and "soc" in s
    assert app.energy.active()                           # asking keeps 1 s reads going for a while
    r, d = req(port, f"/live/cams?k={app.token}")
    c = json.loads(d)
    assert c["go2rtc"] is True and [x["stream"] for x in c["cams"]] == ["tapo_kitchen", "tapo_floor2", "c22"]
    assert "rtsp" not in d.decode()


def test_sse_stream(svc):
    app, port = svc
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.sendall(f"GET /live/energy/stream HTTP/1.1\r\nHost: x\r\nX-Live-Token: {app.token}\r\n\r\n".encode())
    buf = b""
    t0 = time.time()
    while buf.count(b"data: ") < 2 and time.time() - t0 < 5:
        buf += s.recv(4096)
    assert b"text/event-stream" in buf and buf.count(b"data: ") >= 2
    assert app.energy.viewers == 1
    s.close()
    t0 = time.time()
    while app.energy.viewers and time.time() - t0 < 4:
        time.sleep(0.1)
    assert app.energy.viewers == 0


def test_player_ticket_to_cookie(svc):
    app, port = svc
    t = livelan.mint(app.cfg.secret, 4242)
    r, _ = req(port, f"/live/player?cam=0&t={t}")
    assert r.status == 302 and r.getheader("Location") == "/live/player?cam=0"     # the ticket leaves the URL
    cookie = r.getheader("Set-Cookie")
    assert "HttpOnly" in cookie and "Path=/live" in cookie
    jar = cookie.split(";")[0]
    r, d = req(port, "/live/player?cam=0", headers={"Cookie": jar})
    assert r.status == 200 and b"video-stream" in d and b'"tapo_kitchen"' in d and "Кухня".encode() in d
    r, d = req(port, "/live/player?cam=tapo_floor2&q=sd&embed=1&mode=mse", headers={"Cookie": jar})
    assert b'"tapo_floor2_sd"' in d and b'class="embed"' in d and b'el.mode = "mse"' in d
    assert req(port, "/live/player?cam=nope", headers={"Cookie": jar})[0].status == 404
    assert req(port, "/live/energy", headers={"Cookie": jar})[0].status == 200
    # a ticket from another secret, or a cookie forged with the ticket secret: no
    assert req(port, f"/live/player?cam=0&t={livelan.mint('other-secret-xxxxxxx', 1)}")[0].status == 401
    forged = livelan.mint(app.cfg.secret, 1, scope="sess")
    assert req(port, "/live/energy", headers={"Cookie": f"livelan={forged}"})[0].status == 401


def test_proxy_allow_list(svc):
    app, port = svc
    h = {"X-Live-Token": app.token, "Cookie": "livelan=abc", "Origin": "http://evil"}
    r, d = req(port, f"/live/go2rtc/api/stream.mp4?src=tapo_kitchen_sd&k={app.token}", headers=h)
    assert r.status == 200 and d == b"fake-mp4" and r.getheader("Set-Cookie") is None
    path, hdrs = FakeGo2rtc.seen[-1]
    assert path == "/api/stream.mp4?src=tapo_kitchen_sd"                 # our k= never goes upstream
    assert "Cookie" not in hdrs and "X-Live-Token" not in hdrs and "Origin" not in hdrs
    for bad in ("/live/go2rtc/api/streams", "/live/go2rtc/api/config", "/live/go2rtc/api/stream.mp4?src=rtsp://x/y",
                "/live/go2rtc/api/stream.mp4?src=c22&src=tapo_kitchen", "/live/go2rtc/api/stream.mp4?src=c22&dst=x",
                "/live/go2rtc/api/hls/playlist.m3u8?id=../x", "/live/go2rtc/../api/config", "/live/go2rtc/index.html"):
        assert req(port, bad, headers={"X-Live-Token": app.token})[0].status == 403, bad
    r, _ = req(port, "/live/go2rtc/api/hls/segment.m4s?id=abc123&n=4", headers={"X-Live-Token": app.token})
    assert r.status == 200
    r, _ = req(port, "/live/go2rtc/video-stream.js", headers={"X-Live-Token": app.token})
    assert r.status == 200
    r, d = req(port, "/live/go2rtc/api/webrtc?src=c22", "POST", {"X-Live-Token": app.token}, b"offer")
    assert r.status == 201 and d == b"answer" and FakeGo2rtc.seen[-1] == ("/api/webrtc?src=c22", b"offer")
    assert len([p for p, _ in FakeGo2rtc.seen if "config" in p or "streams" in p]) == 0


def test_websocket_proxy(svc):
    app, port = svc
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.sendall((f"GET /live/go2rtc/api/ws?src=c22 HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\nOrigin: http://192.168.86.9\r\n"
               f"Cookie: livelan=x\r\nX-Live-Token: {app.token}\r\n\r\n").encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        buf += s.recv(1024)
    assert buf.startswith(b"HTTP/1.1 101")
    s.sendall(b"ping")
    got = b""
    t0 = time.time()
    while b"echo:ping" not in got and time.time() - t0 < 3:
        got += s.recv(1024)
    assert b"echo:ping" in got
    s.close()
    path, hdrs = FakeGo2rtc.seen[-1]
    assert path == "/api/ws?src=c22" and "Origin" not in hdrs and "Cookie" not in hdrs and "X-Live-Token" not in hdrs
    assert hdrs.get("Sec-WebSocket-Key") == "dGhlIHNhbXBsZSBub25jZQ=="


def test_too_many_bad_tries(svc):
    app, port = svc
    for _ in range(20):
        req(port, "/live/energy", headers={"X-Live-Token": "nope-nope-nope-nope"})
    assert req(port, "/live/energy", headers={"X-Live-Token": app.token})[0].status == 429


# ---- cable or Wi-Fi: no fixed address (2026-12-17) --------------------------------------------------------------
def test_lan_status_lists_local_name_then_addresses(tmp_path):
    cfg = livelan.Config(tmp_path, env={"LIVELAN_HOME_NET": "192.168.86.0/24"})
    st = livelan.lan_status(cfg, host="Oleksandrs-MacBook-Pro", ips=["192.168.86.61", "192.168.86.250"])
    assert st["urls"] == ["http://Oleksandrs-MacBook-Pro.local:8792", "http://192.168.86.61:8792",
                          "http://192.168.86.250:8792"]
    assert all(livelan.is_lan(ip, cfg.home_net) for ip in livelan.lan_ips(cfg.home_net))   # only home addresses
    stop = __import__("threading").Event()
    livelan.publish_status(cfg, stop, once=True)
    d = json.loads((tmp_path / "livelan_status.json").read_text())
    assert d["by"] == "livelan" and d["port"] == 8792


def test_webapp_lan_urls_from_status_and_fallback(tmp_path, monkeypatch):
    import time as _t
    import webapp
    monkeypatch.setattr(webapp, "HERE", tmp_path)
    monkeypatch.setenv("LIVELAN_URL", "http://192.168.86.250:8792")
    assert webapp.lan_urls() == ["http://192.168.86.250:8792"]                    # no status yet: the fixed one
    (tmp_path / "livelan_status.json").write_text(json.dumps({"at": _t.time(), "urls": [
        "http://Mac.local:8792", "http://192.168.86.61:8792", "http://evil.example.com:8792", "https://8.8.8.8:1"]}))
    assert webapp.lan_urls() == ["http://Mac.local:8792", "http://192.168.86.61:8792", "http://192.168.86.250:8792"]
    (tmp_path / "livelan_status.json").write_text(json.dumps({"at": _t.time() - 7200, "urls": ["http://Mac.local:8792"]}))
    assert webapp.lan_urls() == ["http://192.168.86.250:8792"]                    # stale status: ignored
