#!/usr/bin/env python3
"""Live on home Wi-Fi: cameras with sound and second-by-second inverter numbers, for viewers on the home LAN only.

    python3 livelan.py serve                      the LAN service (launchd: tools/com.deye-livelan.plist.template)
    python3 livelan.py go2rtc-config [--out F]    the go2rtc "live" instance config from .env HUB_CAMERAS (0600 file;
                                                  without --out: printed with the passwords masked)
    python3 livelan.py cams                       the camera list as the service shows it (no URLs, no secrets)
    python3 livelan.py ticket <telegram_id>       a test ticket (needs LIVELAN_SECRET), as webapp.py would issue

Stdlib only, Python 3.9 (the Mac's services run Xcode's python3.9). Nothing here writes to the inverter: the energy
numbers come from deye_local.read_registers (Modbus function 0x03 only).

HTTP on LIVELAN_PORT (default 8792; 8791 is the server's data API, so not that one), every answer only to loopback or
RFC 1918 clients in the home subnet (LIVELAN_HOME_NET, default the logger's /24; anything else: 403), every endpoint
except /live/probe needs auth:

    GET /live/probe                 {"ok":true,"service":"livelan","v":1}, CORS *; /live/probe.gif: a 1x1 gif
    GET /live/energy                one snapshot (JSON, shape below)
    GET /live/energy/stream         Server-Sent Events, one snapshot a second
    GET /live/cams                  {"cams":[{i,stream,name,sd,player,mse,hls,mp4,webrtc}], "go2rtc": bool}
    GET /live/player?cam=<stream|i>[&q=sd][&embed=1][&sound=1][&mode=mse,webrtc,...]
                                    the player page (go2rtc's video-stream.js; sound after a tap, or at once with
                                    sound=1 where autoplay with sound is allowed, e.g. the widget's WKWebView)
    *   /live/go2rtc/<path>         reverse proxy to go2rtc (127.0.0.1 only), an allow-list of the playback paths,
                                    src= limited to the configured streams (never /api/streams or /api/config:
                                    those would show the cameras' passwords)

Auth, any of: header "Authorization: Bearer <token>" or "X-Live-Token: <token>" or query k=<token>
(token = livelan_token.txt, 0600, created on first start; the Mac widget and the Hub read it from the bot folder),
or query t=<ticket> (a short-lived signed link from the server, see below), or the session cookie "livelan" that
the player sets after a good token or ticket (then it redirects to the same URL without the secret).

Tickets (Mini App users = Telegram users the bot allows to see cameras, webapp.MiniApp._cam_user):
    "v1." + b64url(json {"u": telegram_id, "exp": epoch, "n": nonce, "s": "live"}) + "." +
    b64url(HMAC-SHA256(LIVELAN_SECRET, "livelan.v1." + <payload part>))
LIVELAN_SECRET is the same in the Mac's .env and the server bot's environment. A ticket lives 10 minutes; the
cookie it buys lives 2 hours (SESSION_S) and is signed with a key derived from livelan_token.txt, so rotating the
token ends every session.

Energy snapshot (stable; extra keys may be added, none removed):
    {"source": "local"|"cloud", "at": epoch, "age_s": s, "soc": %, "battery_w": W (Deye sign: + discharging, - charging),
     "grid_w": W, "grid_v": V, "grid_hz": Hz, "load_w": W, "pv_w": W, "batt_v": V, "batt_a": A,
     "batt_temp": C, "max_charge_a": A, "verified": bool,
     "live": bool (1 s reads running now), "interval_s": 1|5|60, "from_cloud": [...keys taken from the cloud...],
     "cloud_at": epoch|null, "reason": text|null}
The home Wi-Fi registers are trusted only for SOC, battery power/voltage/current/temperature, grid voltage and
frequency, and only once deye_local.Verifier has seen them agree with Deye Cloud (bot.py LOCAL_KEYS; its grid/load
power registers see only the inverter's own side and register 108 is not "Max A charge" here). So grid_w, load_w,
pv_w and max_charge_a always come from the cloud copy (live.json) and are listed in from_cloud. Unverified or old
local values: the whole snapshot is the cloud one ("source": "cloud").

One reader for the Link2 logger: cloud/mirror.py LocalReader reads every 5 s and writes local.json. While somebody
watches (an SSE stream open, or /live/energy asked in the last 10 s) this service reads every second over one kept
TCP connection and writes local.json itself (same shape + "by": "livelan"); mirror.py then skips its own read and
sends that file up. Nobody watching: no reads here at all, the snapshot is built from mirror's local.json.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlencode, urlsplit

HERE = Path(__file__).resolve().parent
VERSION = 1
PORT = 8792
GO2RTC = "http://127.0.0.1:1986"         # the "live" go2rtc instance (tools/go2rtc-live.yaml.proposed)
TICKET_TTL = 600
SESSION_S = 2 * 3600
DEMAND_S = 10.0                          # an /live/energy ask keeps 1 s reads going this long
LOCAL_FRESH = 30.0                       # as bot.py LOCAL_FRESH
SSE_MAX_S = 3600.0                       # one SSE connection at most this long (EventSource reconnects)
MAX_SSE = 8
COOKIE = "livelan"
MODES = {"webrtc", "mse", "hls", "mjpeg", "mp4", "webrtc/tcp"}
LAN_NETS = [ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "::1/128", "fc00::/7", "fe80::/10")]
# Default go2rtc stream names for the cameras in HUB_CAMERAS, by camera IP (override: LIVELAN_STREAMS="0=a;1=b").
STREAM_BY_IP = {"192.168.86.197": "tapo_kitchen", "192.168.86.198": "tapo_floor2"}
NOT_CAMERAS = ("дзвін", "doorbell", "door bell", "дверний", "звонок", "starling", "nest")   # never the doorbell
GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")


def log(*a: Any) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# ------------------------------------------------------------------ config ----
def read_env(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            out[k.strip()] = v
    except OSError:
        pass
    return out


def parse_cameras(spec: str) -> List[Tuple[int, str, str]]:
    """HUB_CAMERAS exactly as hubcast.py reads it: "Name=rtsp://...;Name2=rtsp://..." -> [(i, name, url)]."""
    out = []
    for i, part in enumerate(p for p in spec.split(";") if p.strip()):
        name, _, url = part.partition("=") if "=" in part.split("://")[0] else ("", "", part)
        out.append((i, (name or f"Камера {i + 1}").strip(), url.strip()))
    return out


def safe_userinfo(url: str) -> str:
    """rtsp://user@mail:pa@ss@host/... -> user and password percent-encoded (the last "@" ends them)."""
    scheme, sep, rest = url.partition("://")
    auth, at, tail = rest.partition("/")[0].rpartition("@")
    if not sep or not at:
        return url
    user, colon, pw = auth.partition(":")
    enc = quote(user, safe="") + (colon + quote(pw, safe="") if colon else "")
    return f"{scheme}://{enc}@{tail}" + rest[len(rest.partition("/")[0]):]


def url_host(url: str) -> str:
    rest = url.split("://", 1)[-1]
    hostport = rest.split("/", 1)[0].rpartition("@")[2]     # the user part may itself hold an "@"
    return hostport.rsplit(":", 1)[0] if hostport.count(":") == 1 else hostport


class Cam:
    def __init__(self, i: int, name: str, stream: str, url: str):
        self.i, self.name, self.stream, self._url = i, name, stream, url

    @property
    def sd(self) -> Optional[str]:
        return self.stream + "_sd" if "/stream1" in self._url or "/stream2" in self._url else None

    def public(self) -> Dict[str, Any]:
        q = quote(self.stream)
        return {"i": self.i, "name": self.name, "stream": self.stream, "sd": self.sd,
                "player": f"/live/player?cam={q}",
                "mse": f"/live/go2rtc/api/ws?src={q}",                 # WebSocket: MSE and WebRTC signalling
                "webrtc": f"/live/go2rtc/api/webrtc?src={q}",          # POST an SDP offer (WHEP-like)
                "hls": f"/live/go2rtc/api/stream.m3u8?src={q}&mp4",    # fMP4 HLS (iOS Safari), AAC audio
                "mp4": f"/live/go2rtc/api/stream.mp4?src={q}"}


class Config:
    def __init__(self, folder: Optional[Path] = None, env: Optional[Dict[str, str]] = None):
        self.dir = Path(folder or os.getenv("LIVELAN_DIR") or HERE)
        e = read_env(self.dir / ".env")
        e.update({k: v for k, v in os.environ.items() if k.startswith(("LIVELAN_", "HUB_CAMERAS"))})
        if env:
            e.update(env)
        g = lambda k, d="": (e.get(k) or d).strip()  # noqa: E731
        self.port = int(g("LIVELAN_PORT", str(PORT)))
        self.bind = g("LIVELAN_BIND", "0.0.0.0")
        self.go2rtc = g("LIVELAN_GO2RTC", GO2RTC).rstrip("/")
        self.secret = g("LIVELAN_SECRET")
        self.every = max(1.0, float(g("LIVELAN_EVERY", "1")))
        cc = read_env(self.dir / "cloud" / "cloud.conf")
        self.logger_host = g("LIVELAN_LOGGER_HOST", cc.get("LOGGER_HOST", ""))
        self.logger_unit = int(g("LIVELAN_LOGGER_UNIT", cc.get("LOGGER_UNIT", "1") or "1"))
        self.lan_url = g("LIVELAN_URL")           # what the server tells phones, e.g. http://192.168.86.250:8792
        # LAN clients must also be in the home subnet (default: the logger's /24), so on another Wi-Fi (a laptop in a
        # cafe) only this Mac itself (loopback) gets in. LIVELAN_HOME_NET=any turns that off.
        net = g("LIVELAN_HOME_NET") or (self.logger_host + "/24" if re.fullmatch(r"[0-9.]+", self.logger_host) else "")
        try:
            self.home_net = None if net in ("", "any") else ipaddress.ip_network(net, strict=False)
        except ValueError:
            self.home_net = None
        over = {}
        for part in g("LIVELAN_STREAMS").split(";"):
            k, _, v = part.partition("=")
            if k.strip().isdigit() and re.fullmatch(r"[a-z0-9_]{1,40}", v.strip()):
                over[int(k)] = v.strip()
        self.cams: List[Cam] = []
        for i, name, url in parse_cameras(g("HUB_CAMERAS")):
            if any(w in name.lower() for w in NOT_CAMERAS):
                continue
            host = url_host(url)
            m = re.match(r"rtsp://127\.0\.0\.1:8554/([A-Za-z0-9_]+)", url)
            stream = over.get(i) or STREAM_BY_IP.get(host) or (m.group(1) if m else f"cam{i}")
            self.cams.append(Cam(i, name[:40], stream, url))

    def cam(self, key: str) -> Optional[Cam]:
        for c in self.cams:
            if key in (c.stream, str(c.i), c.sd or "\0"):
                return c
        return None

    def streams(self) -> set:
        s = set()
        for c in self.cams:
            s.add(c.stream)
            if c.sd:
                s.add(c.sd)
        return s

    def go2rtc_yaml(self) -> str:
        """The live go2rtc instance (proposed, not installed): 127.0.0.1 only for the API and RTSP; livelan is the
        only way in from the LAN. Credentials come from .env HUB_CAMERAS and stay in this 0600 file."""
        q = lambda s: json.dumps(s, ensure_ascii=False)  # noqa: E731  (YAML accepts JSON strings)
        lines = [
            "# go2rtc \"live\" instance for livelan.py (Live on home Wi-Fi). Generated by: python3 livelan.py go2rtc-config",
            "# API and RTSP on 127.0.0.1 only: phones and the Hub reach the streams through livelan (token, LAN-only).",
            "# Separate from go2rtc.yaml (c22 Xiaomi login) and homekit/go2rtc-hk.yaml; it reads c22 from the main one.",
            "api:", f"  listen: {q('127.0.0.1:' + str(urlsplit(self.go2rtc).port or 1986))}", "  origin: \"\"",
            "rtsp:", "  listen: \"127.0.0.1:8556\"     # needed by the ffmpeg: audio sources below (go2rtc reads itself)",
            "webrtc:", "  listen: \":8557\"               # media only (ICE/DTLS); sessions start only through livelan",
            "  ice_servers: []                # LAN only: no STUN (no public address), host candidates only",
            "srtp:", "  listen: \"\"", "rtmp:", "  listen: \"\"",
            "ffmpeg:", "  bin: /opt/homebrew/bin/ffmpeg",
            "log:", "  level: info",
            "streams:",
        ]
        for c in self.cams:
            url = safe_userinfo(c._url)
            if url.startswith("rtsp://127.0.0.1:8554/"):
                lines += [f"  {c.stream}:", f"    - {q(url)}",
                          f"    - {q('ffmpeg:' + c.stream + '#video=h264#hardware')}   # browsers without HEVC",
                          f"    - {q('ffmpeg:' + c.stream + '#audio=aac')}"]
                continue
            hd = url.replace("/stream2", "/stream1")
            lines += [f"  {c.stream}:", f"    - {q(hd)}",
                      f"    - {q('ffmpeg:' + c.stream + '#audio=aac')}      # Tapo sends G.711 (PCMA): AAC for MSE/HLS",
                      f"    - {q('ffmpeg:' + c.stream + '#audio=opus')}"]
            if c.sd:
                sd = url.replace("/stream1", "/stream2")
                lines += [f"  {c.sd}:", f"    - {q(sd)}", f"    - {q('ffmpeg:' + c.sd + '#audio=aac')}",
                          f"    - {q('ffmpeg:' + c.sd + '#audio=opus')}"]
        return "\n".join(lines) + "\n"


def token(folder: Path) -> str:
    f = folder / "livelan_token.txt"
    try:
        t = f.read_text().strip()
        if len(t) >= 16:
            return t
    except OSError:
        pass
    t = secrets.token_urlsafe(24)
    fd = os.open(str(f), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(t + "\n")
    return t


# ------------------------------------------------------------------ tickets ---
def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def mint(key: str, uid: int, ttl: int = TICKET_TTL, scope: str = "live", now: Optional[float] = None) -> str:
    """The same code is in webapp.py (_live_ticket); test_livelan.py checks they agree."""
    p = {"u": int(uid), "exp": int((now or time.time()) + ttl), "n": secrets.token_hex(4), "s": scope}
    body = _b64(json.dumps(p, separators=(",", ":")).encode())
    sig = _b64(hmac.new(key.encode(), b"livelan.v1." + body.encode(), hashlib.sha256).digest())
    return "v1." + body + "." + sig


def check(key: str, tok: str, scope: str = "live", now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    if not key or not tok or len(tok) > 400:
        return None
    parts = tok.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return None
    want = _b64(hmac.new(key.encode(), b"livelan.v1." + parts[1].encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(want, parts[2]):
        return None
    try:
        p = json.loads(_unb64(parts[1]))
    except ValueError:
        return None
    if not isinstance(p, dict) or p.get("s") != scope or float(p.get("exp", 0)) < (now or time.time()):
        return None
    return p


def is_lan(ip: str, home_net: Any = None) -> bool:
    """Loopback always; otherwise RFC 1918 / link-local / ULA, and inside home_net when one is set."""
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if getattr(a, "ipv4_mapped", None):
        a = a.ipv4_mapped
    if a.is_loopback:
        return True
    if not any(a in n for n in LAN_NETS if n.version == a.version):
        return False
    return home_net is None or (a.version == home_net.version and a in home_net)


# ------------------------------------------------------------------ energy ----
def _f(v: Any) -> Optional[float]:
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _read_json(p: Path) -> Optional[Dict[str, Any]]:
    try:
        d = json.loads(p.read_text())
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


class Energy:
    """Second-by-second reads while someone watches; otherwise only what mirror.py's local.json and live.json say."""

    def __init__(self, cfg: Config, read: Optional[Callable[[], Dict[str, float]]] = None,
                 clock: Callable[[], float] = time.time):
        self.cfg = cfg
        self.clock = clock
        self._read = read or self._modbus
        self._sock: Optional[socket.socket] = None
        self.demand_until = 0.0
        self.viewers = 0
        self.fails = 0
        self.ver = None
        self.last: Optional[Tuple[float, Dict[str, float]]] = None   # (at, values) of our own last good read
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.reads = 0

    # demand
    def want(self, seconds: float = DEMAND_S) -> None:
        self.demand_until = max(self.demand_until, self.clock() + seconds)

    def active(self) -> bool:
        return bool(self.cfg.logger_host) and (self.viewers > 0 or self.clock() < self.demand_until)

    # one read: the same blocks as deye_local.read_all, over one kept connection (function 0x03 only)
    def _modbus(self) -> Dict[str, float]:
        sys.path.insert(0, str(HERE))
        import deye_local
        try:
            if self._sock is None:
                self._sock = socket.create_connection((self.cfg.logger_host, deye_local.PORT), timeout=3)
            regs: Dict[int, int] = {}
            for i, (start, count) in enumerate(deye_local.BLOCKS):
                vals = deye_local.read_registers(self.cfg.logger_host, start, count, self.cfg.logger_unit, 3,
                                                 tid=(self.reads * 8 + i + 1) & 0xFFFF, sock=self._sock)
                regs.update({start + k: v for k, v in enumerate(vals)})
            return deye_local.decode(regs)
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def verifier(self):
        if self.ver is None:
            sys.path.insert(0, str(HERE))
            import deye_local
            st = (_read_json(self.cfg.dir / "local.json") or {}).get("check")
            self.ver = deye_local.Verifier(st if isinstance(st, dict) else None)
        return self.ver

    def tick(self) -> bool:
        """One read + verify + local.json; True on a good read."""
        now = self.clock()
        self.reads += 1
        try:
            vals = self._read()
            ok = bool(vals)
            self.fails = 0 if ok else self.fails + 1
        except Exception as e:
            vals, ok = {}, False
            self.fails += 1
            if self.fails in (1, 10) or self.fails % 600 == 0:
                log("inverter read:", e)
        ver = self.verifier()
        if ok:
            cloud = _read_json(self.cfg.dir / "live.json")
            if cloud:
                ver.check(vals, cloud)
            with self.lock:
                self.last = (now, vals)
        doc = {"at": now if ok else None, "ok": ok, "fails": self.fails, "values": vals,
               "verified": ok and bool(ver.state.get("verified")), "check": ver.state,
               "host": self.cfg.logger_host, "by": "livelan"}
        p = self.cfg.dir / "local.json"
        tmp = p.with_name("local.json.livelan-tmp")
        try:
            tmp.write_text(json.dumps(doc))
            os.replace(tmp, p)
        except OSError as e:
            log("local.json:", e)
        return ok

    def run(self) -> None:
        nxt = 0.0
        while not self.stop.is_set():
            if not self.active():
                self.close()
                self.stop.wait(0.25)
                continue
            now = self.clock()
            if now < nxt:
                self.stop.wait(min(0.25, nxt - now))
                continue
            ok = self.tick()
            back = self.cfg.every if ok else min(10.0, self.cfg.every * (2 ** min(self.fails, 4)))
            nxt = now + back

    # what everyone gets
    def snapshot(self) -> Dict[str, Any]:
        now = self.clock()
        cloud = _read_json(self.cfg.dir / "live.json") or {}
        loc = _read_json(self.cfg.dir / "local.json") or {}
        vals, at, live, interval, reason = None, None, False, None, None
        with self.lock:
            mine = self.last
        if mine and now - mine[0] < 3 * self.cfg.every + 1 and self.ver is not None and self.ver.state.get("verified"):
            at, vals, live, interval = mine[0], mine[1], True, self.cfg.every
        elif loc.get("ok") and loc.get("at") and now - float(loc["at"]) <= LOCAL_FRESH:
            if loc.get("verified"):
                at, vals = float(loc["at"]), loc.get("values") or {}
                live = loc.get("by") == "livelan"
                interval = self.cfg.every if live else 5
            else:
                reason = "local values not verified against Deye Cloud yet"
        elif not self.cfg.logger_host:
            reason = "no LOGGER_HOST"
        else:
            reason = "no fresh home Wi-Fi reading"
        cv = cloud.get("values") or {}

        def cval(k: str) -> Optional[float]:
            v = cv.get(k)
            return _f(v[0] if isinstance(v, (list, tuple)) and v else v)

        volts = [x for x in ((cloud.get("voltages") or {}).values()) if _f(x) is not None]
        charge = cloud.get("charge") or {}
        pv = [cval(k) for k in ("DCPowerPV1", "DCPowerPV2", "DCPowerPV3")]
        out: Dict[str, Any] = {
            "source": "cloud", "at": cloud.get("collected_at"), "age_s": None,
            "soc": _f(cloud.get("soc")), "battery_w": _f(cloud.get("battery_power")),
            "grid_w": cval("TotalGridPower"), "grid_v": max(map(float, volts)) if volts else None,
            "grid_hz": _f(cloud.get("frequency")), "load_w": _f(cloud.get("load")),
            "pv_w": sum(x for x in pv if x is not None) if any(x is not None for x in pv) else None,
            "batt_v": cval("BatteryVoltage"), "batt_a": cval("BatteryCurrent"),
            "batt_temp": cval("Temperature- Battery"), "max_charge_a": _f(charge.get("amps")),
            "verified": False, "live": False, "interval_s": _f(cloud.get("poll_seconds")) or 60,
            "from_cloud": ["soc", "battery_w", "grid_w", "grid_v", "grid_hz", "load_w", "pv_w", "batt_v", "batt_a",
                           "batt_temp", "max_charge_a"],
            "cloud_at": cloud.get("collected_at"), "reason": reason, "v": VERSION,
        }
        if vals is not None:
            lv = lambda k: _f(vals.get(k))  # noqa: E731
            out.update({"source": "local", "at": at, "verified": True, "live": live, "interval_s": interval,
                        "soc": lv("SOC"), "battery_w": lv("BatteryPower"), "grid_v": lv("GridVoltageL1L2"),
                        "grid_hz": lv("GridFrequency"), "batt_v": lv("BatteryVoltage"), "batt_a": lv("BatteryCurrent"),
                        "batt_temp": lv("Temperature- Battery"),
                        "from_cloud": ["grid_w", "load_w", "pv_w", "max_charge_a"]})
        if out["at"]:
            out["age_s"] = round(max(0.0, now - float(out["at"])), 1)
        return out


# ------------------------------------------------------------------ HTTP ------
SRC_PATHS = {"api/ws", "api/webrtc", "api/stream.mp4", "api/stream.m3u8", "api/frame.jpeg", "api/stream.mjpeg"}
ID_PATHS = re.compile(r"^api/hls/(playlist\.m3u8|segment\.ts|segment\.m4s|init\.mp4)$")
ID_PARAMS = {"id", "n"}
STATIC = {"video-rtc.js", "video-stream.js"}
SRC_PARAMS = {"src", "mp4", "duration", "filename", "width", "height", "rotate", "hardware"}
HOP = {"connection", "keep-alive", "transfer-encoding", "upgrade", "proxy-connection", "te", "trailer"}


class App:
    def __init__(self, cfg: Config, energy: Optional[Energy] = None):
        self.cfg = cfg
        self.token = token(cfg.dir)
        self.session_key = hmac.new(self.token.encode(), b"livelan-session", hashlib.sha256).hexdigest()
        self.energy = energy or Energy(cfg)
        self.sse = 0
        self.fails: Dict[str, List[float]] = {}
        self.lock = threading.Lock()

    def go2rtc_up(self) -> bool:
        u = urlsplit(self.cfg.go2rtc)
        try:
            c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=1.5)
            c.request("GET", "/api")
            ok = c.getresponse().status == 200
            c.close()
            return ok
        except OSError:
            return False

    def too_many_fails(self, ip: str, add: bool = False) -> bool:
        now = time.monotonic()
        with self.lock:
            q = [t for t in self.fails.get(ip, []) if now - t < 60]
            if add:
                q.append(now)
            self.fails[ip] = q
            if len(self.fails) > 200:
                self.fails = {k: v for k, v in self.fails.items() if v and now - v[-1] < 60}
        return len(q) >= 20


def _clean_query(q: Dict[str, List[str]]) -> Dict[str, List[str]]:
    return {k: v for k, v in q.items() if k not in ("k", "t")}


PLAYER = r"""<!doctype html>
<html lang="uk"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="referrer" content="no-referrer"><title>__TITLE__ · наживо</title>
<style>
 :root{color-scheme:dark;font:15px -apple-system,system-ui,sans-serif}
 html,body{margin:0;background:#000;color:#fff;height:100%}
 body{display:flex;flex-direction:column}
 header{display:flex;gap:8px;align-items:center;padding:8px 12px;flex-wrap:wrap}
 header b{font-size:17px;margin-right:auto}
 .pill{font-size:12px;padding:3px 8px;border-radius:99px;background:#222;color:#ccc;white-space:nowrap}
 .pill.live{background:#1f6f3a;color:#fff}
 nav{display:flex;gap:6px;flex-wrap:wrap}
 nav a{color:#ddd;text-decoration:none;font-size:13px;padding:4px 10px;border-radius:99px;background:#1c1c1e}
 nav a.on{background:#0a84ff;color:#fff}
 #wrap{position:relative;flex:1;min-height:200px;display:flex;align-items:center;justify-content:center}
 video-stream{display:block;width:100%;height:100%}
 video-stream video{width:100%!important;height:100%!important;object-fit:contain;background:#000}
 #snd{position:absolute;right:14px;bottom:14px;border:0;border-radius:99px;padding:10px 16px;font:600 15px system-ui;
      background:rgba(255,255,255,.92);color:#000;cursor:pointer}
 #snd.on{background:rgba(40,40,40,.8);color:#fff}
 #msg{position:absolute;inset:auto 0 50% 0;text-align:center;color:#aaa;pointer-events:none}
 #en{display:grid;grid-template-columns:repeat(auto-fit,minmax(92px,1fr));gap:6px;padding:8px 12px 12px}
 #en div{background:#1c1c1e;border-radius:10px;padding:6px 8px}
 #en small{display:block;color:#999;font-size:11px}
 #en b{font-size:16px;font-variant-numeric:tabular-nums}
 body.embed header,body.embed #en{display:none}
 body.embed #snd,body.embed video-stream .info{display:none}
</style></head>
<body class="__BODYCLASS__">
<header><b id="name">__TITLE__</b><span id="src" class="pill">…</span><nav id="nav">__NAV__</nav></header>
<div id="wrap"><video-stream id="v"></video-stream><div id="msg">Підключаю камеру…</div>
<button id="snd" type="button">🔊 Увімкнути звук</button></div>
<div id="en"></div>
<script type="module">
import "/live/go2rtc/video-stream.js";
const cam = __CAM__;
const el = document.getElementById('v');
const msg = document.getElementById('msg');
el.mode = __MODE__;
el.background = false;
el.src = new URL('/live/go2rtc/api/ws?src=' + encodeURIComponent(cam), location.href).href.replace(/^http/, 'ws');
const snd = document.getElementById('snd');
function vid() { return el.video || el.querySelector('video'); }
window.setMuted = m => { const v = vid(); if (!v) return false; v.muted = m; if (!m) v.play().catch(() => {});
  snd.classList.toggle('on', !m); snd.textContent = m ? '🔊 Увімкнути звук' : '🔇 Вимкнути звук'; return true; };
window.isMuted = () => { const v = vid(); return v ? v.muted : true; };
snd.onclick = () => setMuted(!isMuted());
// browsers start video muted (autoplay rules): sound needs a tap
const iv = setInterval(() => { const v = vid(); if (!v) return; v.muted = v.muted || !__EMBEDSOUND__;
  v.playsInline = true; v.addEventListener('playing', () => { msg.style.display = 'none'; }, { once: true }); clearInterval(iv); }, 100);
setTimeout(() => { const v = vid(); if (!v || v.readyState < 2) msg.textContent = 'Камера не відповідає. Ви в домашній Wi-Fi?'; }, 12000);
if (!document.body.classList.contains('embed')) {
  const f = (x, d = 0, u = '') => x == null ? '—' : (+x).toFixed(d) + u;
  const box = document.getElementById('en'), src = document.getElementById('src');
  const es = new EventSource('/live/energy/stream');
  es.onmessage = e => { const d = JSON.parse(e.data);
    src.textContent = (d.source === 'local' ? (d.live ? 'Локально наживо' : 'Локально') : 'Хмара') + ' · ' + (d.age_s == null ? '—' : Math.round(d.age_s) + ' с');
    src.className = 'pill' + (d.source === 'local' && d.live ? ' live' : '');
    const c = k => (d.from_cloud || []).includes(k) && d.source === 'local' ? ' ☁︎' : '';
    box.innerHTML = [['Батарея', f(d.soc, 0, ' %')], ['Батарея, Вт', f(d.battery_w, 0)], ['Мережа', f(d.grid_v, 0, ' В')],
      ['Частота', f(d.grid_hz, 2, ' Гц')], ['Будинок' + c('load_w'), f(d.load_w, 0, ' Вт')], ['Сонце' + c('pv_w'), f(d.pv_w, 0, ' Вт')],
      ['Батарея, В', f(d.batt_v, 1)], ['Струм, А', f(d.batt_a, 1)], ['Темп.', f(d.batt_temp, 0, ' °C')]]
      .map(([k, v]) => `<div><small>${k}</small><b>${v}</b></div>`).join(''); };
  es.onerror = () => { src.textContent = 'Наживо лише в домашній Wi-Fi'; src.className = 'pill'; };
}
</script></body></html>
"""


def player_html(cfg: Config, cam: Cam, stream: str, embed: bool, sound: bool, mode: str = "") -> str:
    mode = ",".join(m for m in mode.split(",") if m in MODES) or "webrtc,mse,hls,mjpeg"
    nav = "".join(
        f'<a href="/live/player?cam={quote(c.stream)}" class="{"on" if c.stream == cam.stream else ""}">'
        f'{html.escape(c.name)}</a>' for c in cfg.cams) if len(cfg.cams) > 1 else ""
    return (PLAYER.replace("__TITLE__", html.escape(cam.name)).replace("__NAV__", nav)
            .replace("__CAM__", json.dumps(stream)).replace("__BODYCLASS__", "embed" if embed else "")
            .replace("__EMBEDSOUND__", "true" if sound else "false").replace("__MODE__", json.dumps(mode)))


def make_handler(app: App):
    cfg = app.cfg

    class H(BaseHTTPRequestHandler):
        server_version = "livelan/1"
        sys_version = ""

        def log_message(self, fmt: str, *a: Any) -> None:       # quiet; errors go through log()
            pass

        # -------- helpers
        def _send(self, code: int, body: bytes, ctype: str, extra: Optional[Dict[str, str]] = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code: int, obj: Any, extra: Optional[Dict[str, str]] = None) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8", extra)

        def _cookie(self) -> str:
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == COOKIE:
                    return v
            return ""

        def _auth(self, q: Dict[str, List[str]]) -> Tuple[Optional[str], Optional[str]]:
            """(who, new_cookie): who is "token", "tg:<id>" or None."""
            cand = [self.headers.get("X-Live-Token", "")]
            a = self.headers.get("Authorization", "")
            if a.lower().startswith("bearer "):
                cand.append(a[7:].strip())
            cand += q.get("k", [])[:1]
            for c in cand:
                if c and hmac.compare_digest(c.encode(), app.token.encode()):
                    return "token", mint(app.session_key, 0, SESSION_S, "sess")
            t = (q.get("t") or [""])[0]
            p = check(cfg.secret, t, "live") if t else None
            if p:
                return f"tg:{p['u']}", mint(app.session_key, int(p["u"]), SESSION_S, "sess")
            s = check(app.session_key, self._cookie(), "sess")
            if s:
                return ("token" if not s["u"] else f"tg:{s['u']}"), None
            return None, None

        def _denied(self) -> None:
            app.too_many_fails(self.client_address[0], add=True)
            self._json(401, {"error": "auth"}, {"WWW-Authenticate": "Bearer"})

        # -------- dispatch
        def do_HEAD(self) -> None:
            self.do_GET()

        def do_POST(self) -> None:
            self._route("POST")

        def do_GET(self) -> None:
            self._route("GET")

        def do_OPTIONS(self) -> None:
            if not is_lan(self.client_address[0], cfg.home_net):
                return self._json(403, {"error": "lan only"})
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET")
            self.send_header("Access-Control-Max-Age", "600")
            self.end_headers()

        def _route(self, method: str) -> None:
            ip = self.client_address[0]
            if not is_lan(ip, cfg.home_net):
                return self._json(403, {"error": "lan only"})
            u = urlsplit(self.path)
            path, q = u.path, parse_qs(u.query, keep_blank_values=True)
            if path in ("/live/probe", "/live/probe.gif"):
                cors = {"Access-Control-Allow-Origin": "*", "Timing-Allow-Origin": "*"}
                if path.endswith(".gif"):
                    return self._send(200, GIF, "image/gif", cors)
                return self._json(200, {"ok": True, "service": "livelan", "v": VERSION}, cors)
            if not path.startswith("/live/"):
                return self._json(404, {"error": "not found"})
            if app.too_many_fails(ip):
                return self._json(429, {"error": "slow down"}, {"Retry-After": "60"})
            who, new_cookie = self._auth(q)
            if not who:
                return self._denied()
            if path == "/live/player":
                return self.player(q, new_cookie)
            if path == "/live/energy" and method == "GET":
                app.energy.want()
                return self._json(200, app.energy.snapshot())
            if path == "/live/energy/stream" and method == "GET":
                return self.sse()
            if path == "/live/cams" and method == "GET":
                return self._json(200, {"cams": [c.public() for c in cfg.cams], "go2rtc": app.go2rtc_up(),
                                        "v": VERSION})
            if path.startswith("/live/go2rtc/"):
                return self.proxy(method, path[len("/live/go2rtc/"):], q)
            return self._json(404, {"error": "not found"})

        # -------- pages
        def player(self, q: Dict[str, List[str]], new_cookie: Optional[str]) -> None:
            key = (q.get("cam") or [""])[0]
            cam = cfg.cam(key) or (cfg.cams[0] if cfg.cams and not key else None)
            if not cam:
                return self._json(404, {"error": "no such camera"})
            if new_cookie and ("k" in q or "t" in q):
                clean = urlencode(_clean_query(q), doseq=True)
                self.send_response(302)
                self.send_header("Location", "/live/player" + ("?" + clean if clean else ""))
                self.send_header("Set-Cookie", f"{COOKIE}={new_cookie}; Path=/live; Max-Age={SESSION_S}; "
                                               "HttpOnly; SameSite=Lax")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            stream = cam.sd if (q.get("q") or [""])[0] == "sd" and cam.sd else cam.stream
            if key and key == cam.sd:
                stream = cam.sd
            body = player_html(cfg, cam, stream, (q.get("embed") or [""])[0] == "1",
                               (q.get("sound") or [""])[0] == "1", (q.get("mode") or [""])[0]).encode()
            self._send(200, body, "text/html; charset=utf-8",
                       {"Referrer-Policy": "no-referrer", "X-Frame-Options": "SAMEORIGIN"})

        def sse(self) -> None:
            with app.lock:
                if app.sse >= MAX_SSE:
                    return self._json(503, {"error": "too many live viewers"})
                app.sse += 1
                app.energy.viewers += 1
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                self.wfile.write(b"retry: 2000\n\n")
                t0 = time.monotonic()
                while time.monotonic() - t0 < SSE_MAX_S and not app.energy.stop.is_set():
                    d = app.energy.snapshot()
                    self.wfile.write(b"data: " + json.dumps(d, ensure_ascii=False).encode() + b"\n\n")
                    self.wfile.flush()
                    app.energy.stop.wait(cfg.every)
            except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
                pass
            finally:
                with app.lock:
                    app.sse -= 1
                    app.energy.viewers = max(0, app.energy.viewers - 1)
                self.close_connection = True

        # -------- go2rtc
        def proxy(self, method: str, sub: str, q: Dict[str, List[str]]) -> None:
            q = _clean_query(q)
            if sub in STATIC and method == "GET" and not q:
                pass
            elif sub in SRC_PATHS:
                srcs = q.get("src") or []
                if len(srcs) != 1 or srcs[0] not in cfg.streams() or set(q) - SRC_PARAMS:
                    return self._json(403, {"error": "stream not allowed"})
                if sub != "api/webrtc" and method != "GET":
                    return self._json(405, {"error": "method"})
            elif ID_PATHS.match(sub):
                if "id" not in q or set(q) - ID_PARAMS or method != "GET" \
                        or not all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", v) for vs in q.values() for v in vs):
                    return self._json(403, {"error": "not allowed"})
            else:
                return self._json(403, {"error": "not allowed"})
            qs = urlencode(q, doseq=True).replace("mp4=&", "mp4&")
            if qs.endswith("mp4="):
                qs = qs[:-1]
            target = "/" + sub + ("?" + qs if qs else "")
            if sub == "api/ws":
                return self.proxy_ws(target)
            u = urlsplit(cfg.go2rtc)
            body = None
            if method == "POST":
                n = int(self.headers.get("Content-Length") or 0)
                if n > 65536:
                    return self._json(413, {"error": "too big"})
                body = self.rfile.read(n)
            try:
                conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=15)
                hdr = {"Host": f"{u.hostname}:{u.port}"}
                ct = self.headers.get("Content-Type")
                if ct:
                    hdr["Content-Type"] = ct
                conn.request(method, target, body=body, headers=hdr)
                r = conn.getresponse()
            except OSError:
                return self._json(502, {"error": "go2rtc is not running"})
            try:
                self.send_response(r.status)
                for k, v in r.getheaders():
                    if k.lower() in ("content-type", "content-length", "cache-control", "content-disposition"):
                        self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                if self.command == "HEAD":
                    return
                while True:
                    chunk = r.read1(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
                pass
            finally:
                conn.close()
                self.close_connection = True

        def proxy_ws(self, target: str) -> None:
            if (self.headers.get("Upgrade") or "").lower() != "websocket":
                return self._json(400, {"error": "websocket only"})
            u = urlsplit(cfg.go2rtc)
            try:
                up = socket.create_connection((u.hostname, u.port or 80), timeout=5)
            except OSError:
                return self._json(502, {"error": "go2rtc is not running"})
            lines = [f"GET {target} HTTP/1.1", f"Host: {u.hostname}:{u.port}"]
            for k, v in self.headers.items():
                if k.lower() in ("host", "origin", "cookie", "authorization", "x-live-token", "referer"):
                    continue          # go2rtc checks Origin against Host; our secrets never go upstream
                lines.append(f"{k}: {v}")
            up.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            client = self.connection
            up.settimeout(None)
            client.settimeout(None)

            def pump(a: socket.socket, b: socket.socket) -> None:
                try:
                    while True:
                        d = a.recv(65536)
                        if not d:
                            break
                        b.sendall(d)
                except OSError:
                    pass
                finally:
                    for s in (a, b):
                        try:
                            s.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass

            t = threading.Thread(target=pump, args=(up, client), daemon=True)
            t.start()
            pump(client, up)
            t.join(5)
            up.close()
            self.close_connection = True

    return H


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler):
        if ":" in addr[0]:
            self.address_family = socket.AF_INET6
        super().__init__(addr, handler)


# ---- where phones find this Mac (2026-12-17): Wi-Fi or a cable, whatever address DHCP gave ---------------------
STATUS_FILE = "livelan_status.json"       # goes up to the server (cloud/mirror.py COPY_UP); webapp /api/live reads it
STATUS_EVERY = 60                         # look at the addresses every minute
STATUS_REFRESH = 600                      # rewrite at least every 10 min, so the server can tell a stale file


def local_host_name() -> Optional[str]:
    """The Mac's Bonjour name (scutil LocalHostName), e.g. "Oleksandrs-MacBook-Pro"; None if unknown."""
    try:
        import subprocess
        out = subprocess.run(["/usr/sbin/scutil", "--get", "LocalHostName"], capture_output=True, text=True,
                             timeout=3).stdout.strip()
        return out if re.fullmatch(r"[A-Za-z0-9-]{1,63}", out) else None
    except (OSError, ValueError):
        return None


def lan_ips(home_net: Any = None) -> List[str]:
    """This Mac's IPv4 addresses in the home subnet, the default route's first (cable and Wi-Fi may both be up)."""
    ips: List[str] = []
    try:                                    # the address the default route uses (no packet is sent by a UDP connect)
        s_ = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s_.connect(("192.168.86.1" if home_net is None else str(next(iter(home_net.hosts()))), 9))
            ips.append(s_.getsockname()[0])
        finally:
            s_.close()
    except (OSError, StopIteration, ValueError):
        pass
    try:
        import subprocess
        out = subprocess.run(["/sbin/ifconfig"], capture_output=True, text=True, timeout=3).stdout
        ips += re.findall(r"\binet (\d+\.\d+\.\d+\.\d+) ", out)
    except (OSError, ValueError):
        pass
    seen, keep = set(), []
    for ip in ips:
        if ip in seen or ip.startswith("127.") or ip.startswith("169.254."):
            continue
        seen.add(ip)
        if is_lan(ip, home_net):
            keep.append(ip)
    return keep


def lan_status(cfg: "Config", host: Optional[str] = None, ips: Optional[List[str]] = None) -> Dict[str, Any]:
    """{"at", "port", "host": "<name>.local", "ips": [...], "urls": [...]}: the .local name first (iPhone and Mac
    resolve it), then each LAN address (Android, or when mDNS is blocked). Cable or Wi-Fi: the same Mac, the
    same port; whichever address DHCP gives is published here, so no address has to be fixed."""
    host = local_host_name() if host is None else host
    ips = lan_ips(cfg.home_net) if ips is None else ips
    names = ([f"{host}.local"] if host else []) + list(ips)
    return {"at": time.time(), "port": cfg.port, "host": f"{host}.local" if host else None, "ips": ips,
            "urls": [f"http://{n}:{cfg.port}" for n in names], "by": "livelan"}


def publish_status(cfg: "Config", stop: threading.Event, once: bool = False) -> None:
    last, wrote = None, 0.0
    while not stop.is_set():
        try:
            st = lan_status(cfg)
            key = (st["host"], tuple(st["ips"]))
            if key != last or time.time() - wrote > STATUS_REFRESH:
                p = cfg.dir / STATUS_FILE
                tmp = p.with_name("." + STATUS_FILE + ".tmp")
                tmp.write_text(json.dumps(st))
                os.replace(tmp, p)
                last, wrote = key, time.time()
        except Exception as e:  # never let this stop the service
            log(f"status: {e}")
        if once:
            return
        stop.wait(STATUS_EVERY)


def serve(cfg: Config) -> None:
    app = App(cfg)
    th = threading.Thread(target=app.energy.run, daemon=True, name="energy")
    th.start()
    threading.Thread(target=publish_status, args=(cfg, app.energy.stop), daemon=True, name="status").start()
    srv = Server((cfg.bind, cfg.port), make_handler(app))
    log(f"livelan on {cfg.bind}:{cfg.port}; cameras: {', '.join(c.stream for c in cfg.cams) or 'none'}; "
        f"logger: {cfg.logger_host or 'none'}; go2rtc: {cfg.go2rtc}; tickets: {'on' if cfg.secret else 'off'}")
    try:
        srv.serve_forever(poll_interval=0.5)
    finally:
        app.energy.stop.set()
        app.energy.close()


def main(argv: List[str]) -> int:
    cmd = argv[0] if argv else "serve"
    cfg = Config()
    if cmd == "serve":
        serve(cfg)
    elif cmd == "go2rtc-config":
        text = cfg.go2rtc_yaml()
        if "--out" not in argv:                 # stdout: passwords masked (logs, terminals)
            text = re.sub(r"(rtsp://)[^\s\"]*@", r"\1<user:password>@", text)
        if "--out" in argv:
            out = Path(argv[argv.index("--out") + 1])
            fd = os.open(str(out), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.chmod(out, 0o600)
            print(f"wrote {out} ({len(cfg.cams)} cameras)")
        else:
            sys.stdout.write(text)
    elif cmd == "cams":
        print(json.dumps([c.public() for c in cfg.cams], ensure_ascii=False, indent=1))
    elif cmd == "ticket" and len(argv) > 1:
        if not cfg.secret:
            raise SystemExit("LIVELAN_SECRET is not set")
        print(mint(cfg.secret, int(argv[1])))
    else:
        raise SystemExit(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
