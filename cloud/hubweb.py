#!/usr/bin/env python3
"""Server: the screens' page (deye-hubweb). Runs the same hubcast.py as the Mac (copy in cloud/hub/, pushed by
the mirror) with --no-cast, but its cameras come from the Mac: hubcast on the Mac grabs the frames on the home
Wi-Fi and cloud/mirror.py sends the latest one per camera up over SSH into cloud/hub/cams/ while a screen is
looking. So the Nest Hub shows the server page (keeps updating while the Mac sleeps) and the camera tiles appear
only while the Mac is reachable; with no fresh frame they are left out, never an empty box.

    cams/cams.json   [{"i": 0, "name": "Кухня", "at": 1797127131.3}, ...]   written by the Mac mirror
    cams/<i>.jpg     the latest frame of camera i (only the latest; removed after 10 minutes)
    cams/wanted.json {"at": ...}   written here while a screen asks for the page; the mirror brings it home,
                                   which tells the Mac to keep sending frames (and to stop when nobody looks)
Frames are served only through hubcast's own /cam/<i>.jpg (key required), never cached publicly.
"""
from __future__ import annotations
import json, os, sys, threading, time
from pathlib import Path

HUB = Path(__file__).resolve().parent / "hub"
sys.path.insert(0, str(HUB))
import hubcast  # noqa: E402

CAMS = Path(os.getenv("HUB_CAMS_DIR", str(HUB / "cams")))
FRESH, KEEP = 60, 600   # a frame older than FRESH s is not shown; files older than KEEP s are deleted


def _read_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


class _Frames:
    """dict-like: get(i) -> (jpeg bytes, at) for a fresh frame, else None (hubcast serves f[0])."""

    def __init__(self):
        self._cache: dict[int, tuple[int, bytes]] = {}

    def get(self, i: int, default=None):
        p = CAMS / f"{int(i)}.jpg"
        try:
            st = p.stat()
        except OSError:
            return default
        if time.time() - st.st_mtime > FRESH:
            return default
        c = self._cache.get(i)
        if not c or c[0] != st.st_mtime_ns:
            try:
                c = (st.st_mtime_ns, p.read_bytes())
            except OSError:
                return default
            self._cache[i] = c
        return c[1], st.st_mtime

    def __bool__(self):
        return True

    def __len__(self):
        return len(list(CAMS.glob("*.jpg")))


class RemoteCams:
    """Stands in for hubcast.Cameras on the server (same attributes hubcast uses)."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.frames = _Frames()
        self.errors: dict = {}
        self.wanted_until = 0.0
        self.ffmpeg = None
        self.live_until: dict = {}

    def ask(self, i: int, live: bool = False) -> None:
        """A screen shows camera i (hubcast's /cam handler). The stage camera (?live=1) goes home in wanted.json,
        so the Mac/Pi keeps a stream open for it; the others stay snapshots."""
        if live:
            self.live_until[i] = time.time() + 20

    def info(self) -> list:
        now = time.time()
        out = []
        for c in _read_json(CAMS / "cams.json", []):
            try:
                i = int(c["i"])
            except (KeyError, TypeError, ValueError):
                continue
            f = self.frames.get(i)
            if f and now - f[1] < FRESH:
                out.append({"i": i, "name": str(c.get("name") or f"Камера {i + 1}")[:40], "at": f[1], "error": None,
                            "motion": bool(c.get("motion"))})
        return out

    def run(self) -> None:
        CAMS.mkdir(parents=True, exist_ok=True)
        told = 0.0
        while True:
            now = time.time()
            live_new = any(t > now for t in self.live_until.values()) and now - told >= 3
            if now < self.wanted_until and (now - told >= 10 or live_new):
                tmp = CAMS / ".wanted.tmp"
                tmp.write_text(json.dumps({"at": now, "live": sorted(i for i, t in self.live_until.items() if t > now)}))
                os.replace(tmp, CAMS / "wanted.json")
                told = now
            for p in CAMS.glob("*.jpg"):
                try:
                    if now - p.stat().st_mtime > KEEP:
                        p.unlink()
                except OSError:
                    pass
            time.sleep(5)


class RemoteDoor:
    """Stands in for hubcast.Doorbell on the server. The Orange Pi (orangepi/doorbell/pi_door.py) uploads
    cams/door.json (+ door.jpg) the moment someone rings; only a ring shows the card (person / motion are for the
    bot's log), for SHOW s, unless «Ігнорувати» in Telegram closed it (cams/door_dismiss.json from door_card.py).
    quiet: 00:00-06:00 Kyiv, the page shows the card without the chime."""
    SHOW = 60

    def __init__(self, cfg):
        self.cfg, self.wanted_until, self.on_ring = cfg, 0.0, None
        self._seen = 0.0
        self._jpg: tuple[float, bytes] | None = None

    @property
    def snap(self):
        p = CAMS / "door.jpg"
        try:
            st = p.stat()
            if not self._jpg or self._jpg[0] != st.st_mtime:
                self._jpg = (st.st_mtime, p.read_bytes())
            return self._jpg[1], st.st_mtime
        except OSError:
            return None

    @staticmethod
    def _ring() -> dict | None:
        d = _read_json(CAMS / "door.json", {})
        if not isinstance(d, dict) or d.get("kind", "ring") != "ring":
            return None
        return d

    def info(self):
        d = self._ring()
        at = (d or {}).get("at") or 0
        if not at or time.time() - at > self.SHOW:
            return None
        gone = _read_json(CAMS / "door_dismiss.json", {})
        if d.get("id") and isinstance(gone, dict) and gone.get("id") == d.get("id"):
            return None
        try:
            from zoneinfo import ZoneInfo
            from datetime import datetime
            quiet = datetime.fromtimestamp(at, ZoneInfo("Europe/Kyiv")).hour < 6
        except Exception:
            quiet = False
        return {"at": at, "name": str(d.get("name") or "Двері")[:40], "snap": d.get("snap"), "quiet": quiet}

    def run(self) -> None:   # a new ring: wake the open screens at once
        while True:
            try:
                at = ((self._ring() or {}).get("at") or 0)
                if at != self._seen:
                    self._seen = at
                    if self.on_ring:
                        self.on_ring()
            except Exception:
                pass
            time.sleep(0.3)


def _watch_fast(self) -> None:
    """Linux has no kqueue, so hubcast would look only once a second: look every 0.2 s instead (two stat() calls,
    ~free), so the page's stream follows a new live.json within ~0.2 s."""
    names = ("live.json", "schedule.json")

    def stamp():
        out = []
        for n in names:
            try:
                out.append((self.cfg.data / n).stat().st_mtime_ns)
            except OSError:
                out.append(0)
        return out
    last = stamp()
    hubcast.log.info("watching %s for new data (every 0.2 s)", self.cfg.data)
    while True:
        time.sleep(0.2)
        try:
            cur = stamp()
            if cur != last:
                last = cur
                self.bump()
        except Exception as e:
            hubcast.log.warning("watch: %s", e)
            time.sleep(2)


hubcast.Cameras = RemoteCams
hubcast.Doorbell = RemoteDoor
hubcast.Hub.watch = _watch_fast

# On the server only Caddy (same machine) talks to this page: listen on HUB_BIND (127.0.0.1 from deye-hubweb.service)
# instead of every address. hubcast.main() binds "0.0.0.0"; swap it here without touching hubcast.py.
_BIND = os.getenv("HUB_BIND", "").strip()
if _BIND:
    _orig_init = hubcast.ThreadingHTTPServer.__init__

    def _bound_init(self, addr, *a, **kw):
        if isinstance(addr, tuple) and addr[0] == "0.0.0.0":
            addr = (_BIND,) + tuple(addr[1:])
        _orig_init(self, addr, *a, **kw)
    hubcast.ThreadingHTTPServer.__init__ = _bound_init

if __name__ == "__main__":
    hubcast.main()
