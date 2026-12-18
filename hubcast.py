"""Nest Hub dashboard: a read-only LAN web page plus a cast supervisor.

Runs on the Mac next to the bot, as its own process (launchd com.deye-hubcast).
It never touches the inverter and never writes the bot's files, except stations_wanted.local.json
(a Hub client shows the stations: anker_wanted.py).

  * Serves hub.html and /api/hub on the LAN (default port 8790). Every request
    needs the random key in hub_token.txt, so other devices on the Wi-Fi can't
    read the cameras or the power data.
  * Builds /api/hub from the bot's live.json, schedule.json and history.db,
    plus Open-Meteo weather, the Church UA public events and service times of
    one congregation, and TP-Link (Tapo) camera snapshots over RTSP (ffmpeg).
  * Keeps the page cast on the Nest Hub with DashCast (the receiver CATT uses):
    re-casts when the cast drops, never over music, video or other apps, and
    backs off when someone closes it by hand.

Settings come from the bot's .env (all optional):
  HUB_MODE=always|alerts|off     always: whenever the Hub is idle; alerts: during
                                 outages, air alerts and emergency outages only
  HUB_NAME=Kitchen display       the Hub's name in Google Home (default: first Hub found)
  HUB_PORT=8790
  HUB_NIGHT=dim|off              during QUIET_HOURS: dim the page, or stop casting
  HUB_RECAST_SECONDS=45          wait after the cast timed out before re-casting
  HUB_BACKOFF_MINUTES=20         wait after someone closed the dashboard on the Hub
  HUB_LAT=48.4647 HUB_LON=35.0462 HUB_PLACE=Дніпро
  CHURCH_SLUG=dnipro             congregation slug on churches.tools
  CHURCH_APP_DIR=~/Developer/ChurchUA/app   where to read the public Supabase key
  HUB_CAMERAS=Вітальня=rtsp://user:pass@192.168.1.50:554/stream2;Кухня=rtsp://...
  HUB_CAMERA_SECONDS=15
"""
from __future__ import annotations

import gzip
import json
import math
import logging
import logging.handlers
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import threading
import urllib.request
import zlib
import time
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Kyiv")
except Exception:  # pragma: no cover - very old Pythons
    TZ = None

HERE = Path(__file__).resolve().parent
log = logging.getLogger("hubcast")

DASHCAST_APP = "84912283"
DMR_APP = "CC1AD845"   # Google's Default Media Receiver
RX_NS = "urn:x-cast:dev.deye.hub"   # our receiver's message channel: hubcast sends it the page key
KEEPALIVE_ID = "hub-keepalive"   # the receiver's own silent track (HUB_KEEPAWAKE): never "someone playing"
# That track, built in memory: one MPEG-2.5 Layer III frame of digital silence (8 kHz mono, 8 kbps, 576 samples, no
# bit reservoir) 1669 times = 120.2 s, 120 KB. In code, not a file, so it ships wherever hubcast.py goes (the cloud
# page server that serves the receiver page, the Orange Pi, the Mac) with no release or mirror change.
SILENCE_MP3 = bytes.fromhex("ffe318c4c40000034800000000" + "55" * 40 + "4c414d45342e31" + "55" * 12) * 1669


def real_media(ms: Any) -> bool:
    """A media status that is someone's real media, not our keep-awake silence."""
    return getattr(ms, "content_id", None) != KEEPALIVE_ID


IDLE_APPS = {None, "", "E8C28D3C"}  # nothing / Backdrop (the ambient home screen)
IDLE_NAMES = {"backdrop", "ambient", "photo frame", "home screen"}


# ---------------------------------------------------------------- settings ----
class Timers:
    """Kitchen timers for the Hub page, kept here so they outlive page reloads and a switch between this Mac's page and
    the server's (each keeps its own). States: run (ends at), pause (left), ring (ended; until tapped or 2 min)."""
    RING = 120
    MAX = 12

    def __init__(self, path: Path):
        self.path, self.lock = path, threading.Lock()
        try:
            self.items: List[Dict[str, Any]] = json.loads(path.read_text())
        except Exception:
            self.items = []

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.items, ensure_ascii=False))
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("timers not saved (%s)", e)

    def view(self, now: float) -> List[Dict[str, Any]]:
        with self.lock:
            out, keep = [], []
            for t in self.items:
                if t["state"] == "run" and t["ends"] <= now:
                    t["state"] = "ring"
                if t["state"] == "ring" and now - t["ends"] > self.RING:
                    continue   # rang for 2 min unanswered: gone
                keep.append(t)
                out.append(dict(t))
            if len(keep) != len(self.items):
                self.items = keep
                self._save()
            return out

    def act(self, a: Dict[str, Any], now: float) -> bool:
        op, tid = str(a.get("op") or ""), str(a.get("id") or "")[:16]
        with self.lock:
            t = next((x for x in self.items if x["id"] == tid), None)
            if op == "add":
                sec = int(float(a.get("sec") or 0))
                if not 5 <= sec <= 24 * 3600 or len(self.items) >= self.MAX:
                    return False
                name = re.sub(r"[\x00-\x1f<>]", "", str(a.get("name") or ""))[:24] or "Таймер"
                self.items.append({"id": secrets.token_hex(4), "name": name, "total": sec, "ends": now + sec,
                                   "left": sec, "state": "run"})
            elif t is None:
                return False
            elif op == "pause" and t["state"] == "run":
                t.update(state="pause", left=max(1, round(t["ends"] - now)))
            elif op == "resume" and t["state"] == "pause":
                t.update(state="run", ends=now + t["left"])
            elif op == "plus" and t["state"] in ("run", "pause"):
                d = max(-3600, min(3600, int(float(a.get("sec") or 60))))
                if t["state"] == "run":
                    t["ends"] = max(now + 5, t["ends"] + d)
                else:
                    t["left"] = max(5, t["left"] + d)
                t["total"] = max(t["total"], t["left"] if t["state"] == "pause" else round(t["ends"] - now))
            elif op == "restart" and t["state"] in ("run", "pause", "ring"):   # from its original time again
                t.update(state="run", ends=now + t["total"], left=t["total"])
            elif op in ("cancel", "ack"):
                self.items.remove(t)
            else:
                return False
            self._save()
            return True


class Music:
    """Radio on the house's Cast speakers, driven from the Hub's music page through our Cast app's message channel
    (the page lives on the server; only this Mac can reach the speakers). Stations: radio/stations.json (checked
    list). Nothing plays and no volume changes unless the page asks; volumes are capped at 80 %."""
    KINDS = ("audio", "group")
    VMAX = 0.8

    def __init__(self, hub: "Hub"):
        self.hub, self.lock = hub, threading.Lock()
        self.path = HERE / ".state" / "music.json"
        try:
            self.saved: Dict[str, Any] = json.loads(self.path.read_text())
        except Exception:
            self.saved = {}
        try:
            self.stations: List[Dict[str, Any]] = json.loads((HERE / "radio" / "stations.json").read_text())
        except Exception:
            self.stations = []
        self.devs: Dict[str, Any] = {}      # name -> Chromecast (speakers, groups and the Hub)
        self.members: Dict[str, List[str]] = {}
        self.found_at = 0.0
        self.browser: Any = None   # the one pychromecast discovery browser (see discover)
        self.mz: Dict[str, Any] = {}
        self.mz_dev: Dict[str, Any] = {}
        self.playing: Dict[str, Any] = {}   # station, target, since, mode (group | fallback | cast)
        self.sleep_until = 0.0
        self.to_page: Optional[Any] = None    # set by the Supervisor: sends a message to our page on the Hub
        self.on_msg: Optional[Any] = None     # set by the Supervisor: a message from our page in a group session
        self.group_ctl: Dict[str, Any] = {}   # group name -> (rx, media) controllers of our app on it
        self.dmr_at = 0.0                     # when hubcast last started the Default Media Receiver anywhere
        self.group_at = 0.0                   # when hubcast last ran our app on a group (the Hub leads it)
        self.group_end = 0.0                  # when hubcast itself closed that group session
        self.page_msg: Optional[Dict[str, Any]] = None
        # reliability: what the page shows (starting → playing | error), the stall watchdog, dead streams, live song
        self.phase: Dict[str, Any] = {}
        self.stall_since = 0.0
        self.heals: List[float] = []          # automatic reconnects (at most 3 in 10 min)
        self.fails: Dict[str, int] = {}       # url -> failed checks in a row
        self.dead: set = set()                # urls that failed twice in a row (skipped; a station with none left is hidden)
        self.checked_at = 0.0
        self.song = ""                        # StreamTitle of the playing station (ICY), when it sends one
        self.song_at = 0.0
        self.selftest: Dict[str, Any] = {}
        self.playing_url = ""
        self.loaded_at = 0.0
        self.final: Dict[str, Tuple[str, float]] = {}   # stream url -> (where it redirects, when checked)
        self.seen_buf: Optional[int] = None
        self.stages: Dict[str, Any] = {}
        threading.Thread(target=self._loop, name="music", daemon=True).start()

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.saved, ensure_ascii=False))
        except OSError:
            pass

    def _loop(self) -> None:
        while True:
            try:
                if time.time() - self.found_at > 600 or not self.devs:
                    self.discover()
                if self.sleep_until and time.time() >= self.sleep_until:
                    self.sleep_until = 0.0
                    log.info("music: sleep timer ended, stopping")
                    self.act({"op": "stop"})
                self.adopt()
                self.watch()
                if time.time() - self.checked_at > self.CHECK_EVERY:
                    self.checked_at = time.time()
                    threading.Thread(target=self.check_streams, name="music-check", daemon=True).start()
                if self.playing and time.time() - self.song_at > 30:
                    self.song_at = time.time()
                    threading.Thread(target=self._song, name="music-song", daemon=True).start()
            except Exception as e:
                log.info("music: %s", e)
            time.sleep(self.TICK)

    TICK = 3.0
    STALL = 15.0          # buffering/idle this long while we mean to play → reconnect
    CHECK_EVERY = 1800.0  # station health check
    UA = {"User-Agent": "Mozilla/5.0 hubcast", "Icy-MetaData": "1"}

    def _urls(self, st: Dict[str, Any]) -> List[str]:
        """The station's stream and its alternates (stations.json "alt"), dead ones last."""
        urls = [st["url"]] + [u for u in (st.get("alt") or []) if isinstance(u, str)]
        return [u for u in urls if u not in self.dead] + [u for u in urls if u in self.dead]

    def probe(self, url: str, timeout: float = 6.0) -> Tuple[bool, str]:
        """Is the stream alive (some audio bytes within the timeout)? Also its ICY song title, when it has one."""
        try:
            r = urllib.request.urlopen(urllib.request.Request(url, headers=self.UA), timeout=timeout)
            with r:
                fin = r.geturl()   # where the stream redirects to: the speaker can go straight there (one hop less)
                if fin and fin != url and fin.startswith(("http://", "https://")):
                    self.final[url] = (fin, time.time())
                else:
                    self.final.pop(url, None)
                mi = int(r.headers.get("icy-metaint") or 0)
                if not 0 < mi <= 65536:
                    return bool(r.read(2048)), ""
                data = r.read(mi + 1)
                if len(data) < mi + 1:
                    return bool(data), ""
                meta = r.read(data[mi] * 16).decode("utf-8", "replace") if data[mi] else ""
                m = re.search(r"StreamTitle='(.*?)';", meta)
                return True, (m.group(1).strip() if m else "")
        except Exception:
            return False, ""

    def check_streams(self) -> None:
        bad = []
        for st in list(self.stations):
            for u in [st["url"]] + list(st.get("alt") or []):
                ok, _ = self.probe(u)
                self.fails[u] = 0 if ok else self.fails.get(u, 0) + 1
                (self.dead.discard if ok else (self.dead.add if self.fails[u] >= 2 else (lambda _u: None)))(u)
                if not ok:
                    bad.append(st["id"])
        log.info("music: stream check, %d stations, %d not answering%s", len(self.stations), len(set(bad)),
                 (": " + ",".join(sorted(set(bad)))) if bad else "")

    def hidden(self) -> List[str]:
        """Stations with no live stream left (hidden on the page until a check finds them again)."""
        return [st["id"] for st in self.stations if all(u in self.dead for u in [st["url"]] + list(st.get("alt") or []))]

    def _song(self) -> None:
        st = self.station(self.playing.get("station") or "")
        if st is None:
            return
        url = self.playing.get("url") or st["url"]
        ok, title = self.probe(url, 5.0)
        if ok and title != self.song:
            self.song = title[:160]
            self._notify()

    def _notify(self) -> None:
        """Push the music state to our page (now playing, phase, volumes) without waiting for it to ask."""
        if self.to_page is None:
            return
        try:
            self.to_page({"music": self.state()})
        except Exception:
            pass

    def _wait(self, media: Any, secs: float, old: Any = None) -> Optional[str]:
        """Wait for PLAYING of the media session our load made (an older session still reporting PLAYING does not
        count); the last state seen otherwise."""
        t0 = time.time(); end, ps = t0 + secs, None
        self.seen_buf = None
        while time.time() < end:
            st = media.status
            ps = getattr(st, "player_state", None)
            if ps == "BUFFERING" and self.seen_buf is None:   # after our load, buffering is ours
                self.seen_buf = int((time.time() - t0) * 1000)
            if ps == "PLAYING" and getattr(st, "media_session_id", None) != old and real_media(st):
                return ps
            time.sleep(0.05)
        return ps

    def _play_on(self, dev: Any, media: Any, st: Dict[str, Any]) -> Optional[str]:
        """Load the station on one device, trying its alternate stream when the first is not PLAYING in time.
        The url that plays, or None."""
        logo, meta = self._meta(st)
        for url in self._urls(st)[:2]:
            old = getattr(media.status, "media_session_id", None)
            fin = self.final.get(url)
            src = fin[0] if fin and time.time() - fin[1] < 1800 else url   # a redirect checked in the last 30 min
            t0 = time.time()
            try:
                media.play_media(src, st.get("type") or "audio/mpeg", title=st["name"], thumb=logo or None,
                                 stream_type="LIVE", metadata=meta)
            except Exception as e:
                log.info("music: load failed on %s (%s)", dev.cast_info.friendly_name, e)
                continue
            if self._wait(media, self.GROUP_WAIT, old) == "PLAYING":
                self.loaded_at = time.time()
                self.stages = {"buffering_ms": self.seen_buf, "playing_ms": int((time.time() - t0) * 1000),
                               "redirect_skipped": src != url}
                self.fails[url] = 0
                self.dead.discard(url)
                return url
            if src != url:
                self.final.pop(url, None)   # the redirect target went stale: the next try uses the station's own url
            self.fails[url] = self.fails.get(url, 0) + 1
            log.info("music: %s not PLAYING in %.0f s (%s)", dev.cast_info.friendly_name, self.GROUP_WAIT,
                     getattr(media.status, "player_state", None))
        return None

    def busy_devices(self, names: List[str]) -> List[str]:
        """Which of these speakers/groups are playing, buffering or paused on anything right now (whoever started it)."""
        out = []
        for n in names:
            d = self.devs.get(n)
            try:
                ms = d.media_controller.status if d is not None else None
                if ms is not None and real_media(ms) and getattr(ms, "player_state", None) in ("PLAYING", "BUFFERING", "PAUSED"):
                    out.append(n)
            except Exception:
                pass
        return out

    def adopt(self) -> None:
        """After a hubcast restart: a station of ours still playing on a speaker or group is taken back as now
        playing (the page shows it, stop works, nothing plays over it)."""
        if self.playing:
            return
        urls = {}
        for st in self.stations:
            for u in [st["url"]] + list(st.get("alt") or []):
                urls[u] = st["id"]
        for name, d in list(self.devs.items()):
            try:
                ms = d.media_controller.status
                sid = urls.get(getattr(ms, "content_id", None) or "")
                if sid and getattr(ms, "player_state", None) in ("PLAYING", "BUFFERING", "PAUSED"):
                    self.playing = {"station": sid, "target": name, "since": time.time(), "mode": "cast", "url": ms.content_id}
                    self.phase = {"phase": "playing", "station": sid, "at": time.time()}
                    log.info("music: %s already playing on %s, taken back", sid, name)
                    return
            except Exception:
                continue

    def watch(self) -> None:
        """Stall watchdog: what we mean to play is buffering, idle on an error or gone for 15 s → load it again
        (3 times in 10 min at most). Stopped or replaced by someone else (the Google Home app, voice) → let go."""
        if not self.playing or self.playing.get("paused") or self.phase.get("phase") == "starting":
            self.stall_since = 0.0
            return
        name = self.playing.get("target", "")
        dev = self.devs.get(name) if self.playing.get("mode") != "fallback" else self._fallback_dev()
        if dev is None:
            return
        ms = self._media(name, dev).status
        ps, why = getattr(ms, "player_state", None), getattr(ms, "idle_reason", None)
        if not real_media(ms):   # the receiver's keep-awake silence came back: our radio is gone
            ps, why = "IDLE", "CANCELLED"
        if ps == "PLAYING":
            if self.phase.get("phase") != "playing":
                self.phase = dict(self.phase, phase="playing", err="")
                self._notify()
            self.stall_since = 0.0
            return
        if ps == "PAUSED":
            return
        if ps == "IDLE" and why == "INTERRUPTED" and time.time() - self.loaded_at < 10:
            return   # the session our own (re)load replaced
        if ps == "IDLE" and why in ("CANCELLED", "INTERRUPTED"):
            log.info("music: stopped elsewhere (%s), letting go", why)
            self.playing, self.phase, self.stall_since = {}, {}, 0.0
            self._notify()
            return
        now = time.time()
        if not self.stall_since:
            self.stall_since = now
            return
        if now - self.stall_since < self.STALL:
            return
        self.heals = [t for t in self.heals if now - t < 600]
        self.stall_since = 0.0
        if len(self.heals) >= 3:
            log.info("music: stream keeps stalling, giving up")
            self.phase = {"phase": "error", "err": "Станція не відповідає", "at": now}
            self._notify()
            return
        self.heals.append(now)
        log.info("music: stalled %.0f s (%s %s), reconnecting", self.STALL, ps, why or "")
        threading.Thread(target=self.act, args=({"op": "play", "target": name, "station": self.playing.get("station"),
                                                 "heal": 1},), daemon=True).start()

    def discover(self) -> None:
        import pychromecast
        from pychromecast.controllers.multizone import MultizoneController
        # ONE discovery browser for the life of hubcast. A new get_chromecasts() every 10 min started a new
        # zeroconf instance each time and never stopped it: threads and sockets piled up until «Too many open
        # files» (12-16). Later passes read the running browser's list; only new devices get a Chromecast object.
        if self.browser is None:
            casts, self.browser = pychromecast.get_chromecasts(timeout=10)
        else:
            casts = []
            for ci in list(self.browser.devices.values()):
                old = self.devs.get(ci.friendly_name)
                casts.append(old if old is not None else pychromecast.get_chromecast_from_cast_info(ci, self.browser.zc))
        names = {str(c.cast_info.uuid): c.cast_info.friendly_name for c in casts}
        devs, members = {}, {}
        for c in casts:
            ci = c.cast_info
            if ci.cast_type not in self.KINDS and "hub" not in (ci.model_name or "").lower():
                continue
            old = self.devs.get(ci.friendly_name)
            if old is not None:
                devs[ci.friendly_name] = old
            else:
                try:
                    c.wait(timeout=10)
                    devs[ci.friendly_name] = c
                except Exception:
                    continue
            if ci.cast_type == "group":
                try:
                    mz = self.mz.get(ci.friendly_name)
                    if mz is None or devs[ci.friendly_name] is not self.mz_dev.get(ci.friendly_name):   # one handler per device, not one per pass
                        mz = MultizoneController(ci.uuid)
                        devs[ci.friendly_name].register_handler(mz)
                        self.mz[ci.friendly_name], self.mz_dev[ci.friendly_name] = mz, devs[ci.friendly_name]
                    mz.update_members()
                    time.sleep(1.5)
                    members[ci.friendly_name] = [names.get(str(u), "?") for u in mz.members]
                except Exception:
                    members[ci.friendly_name] = self.members.get(ci.friendly_name, [])
        with self.lock:
            self.devs, self.members, self.found_at = devs, members, time.time()
        log.info("music: %d speakers and groups found", len(devs))

    GROUP_WAIT = 8.0   # a group LOAD that is not PLAYING by then falls back

    def _has_hub(self, name: str) -> bool:
        """A group that includes the Hub: our app runs on it (the Hub leads, the speakers follow in sync)."""
        dev = self.devs.get(name)
        if dev is None or dev.cast_info.cast_type != "group":
            return False
        hubs = {n for n, c in self.devs.items() if "hub" in (c.cast_info.model_name or "").lower()}
        return bool(set(self.members.get(name, [])) & hubs)

    def _controllers(self, name: str, dev: Any) -> Tuple[Any, Any]:
        """Our app's message channel and its media channel on a group (registered once per group)."""
        if name in self.group_ctl:
            return self.group_ctl[name]
        from pychromecast.controllers import BaseController
        from pychromecast.controllers.media import MediaController
        app, music = self.hub.cfg.cast_app, self

        class Rx(BaseController):
            def receive_message(self, _message, data: dict) -> bool:
                if music.on_msg is not None:
                    threading.Thread(target=music.on_msg, args=(data, self), daemon=True).start()
                return True

        class Media(MediaController):
            def __init__(self) -> None:
                super().__init__()
                self.supporting_app_id = app

        rx, media = Rx(RX_NS, app), Media()
        dev.register_handler(rx)
        dev.register_handler(media)
        self.group_ctl[name] = (rx, media)
        return rx, media

    def _meta(self, st: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        logo = ""
        if self.hub.cfg.cast_url.startswith("https://"):
            pu = urlparse(self.hub.cfg.cast_url)
            logo = f"{pu.scheme}://{pu.netloc}/radio/{st['id']}.png"
        return logo, {"metadataType": 3, "title": st["name"], "artist": st.get("group", ""),
                      "images": [{"url": logo}] if logo else []}

    def _play_group(self, name: str, dev: Any, st: Dict[str, Any]) -> bool:
        """Our app on the group (the Hub keeps our dashboard, key in a Cast message) and the station through its CAF
        player: one LIVE stream, played in sync by the Hub and the speakers. True once it is PLAYING (≤ 8 s)."""
        app = self.hub.cfg.cast_app
        rx, media = self._controllers(name, dev)
        self.group_at = time.time()
        if dev.app_id != app:
            done = threading.Event()
            dev.socket_client.receiver_controller.launch_app(app, callback_function=lambda *a: done.set())
            done.wait(15)
        try:
            k = (parse_qs(urlparse(self.hub.cfg.cast_url).query).get("k") or [""])[0]
            rx.send_message({"k": k, "group": name})
        except Exception as e:
            log.info("music: group key not sent (%s)", e)
        url = self._play_on(dev, media, st)
        if url:
            self.playing_url = url
            return True
        self._stop_group(name)
        return False

    def _stop_group(self, name: str) -> None:
        dev, ctl = self.devs.get(name), self.group_ctl.get(name)
        try:
            if ctl is not None:
                ctl[1].stop()
        except Exception:
            pass
        try:
            if dev is not None and dev.app_id == self.hub.cfg.cast_app:
                self.group_end = time.time()
                dev.quit_app()
        except Exception:
            pass

    def _fallback_dev(self) -> Any:
        """MUSIC_FALLBACK_GROUP (default «for new hub»), else the biggest group without the Hub in it."""
        want = self.hub.cfg.music_fallback
        dev = self.devs.get(want) or next((c for n, c in self.devs.items() if n.strip() == want), None)
        if dev is not None:
            return dev
        hubs = {n for n, c in self.devs.items() if "hub" in (c.cast_info.model_name or "").lower()}
        groups = [(len(self.members.get(n, [])), n) for n, c in self.devs.items()
                  if c.cast_info.cast_type == "group" and not set(self.members.get(n, [])) & hubs]
        return self.devs[max(groups)[1]] if groups else None

    def _page_audio(self, st: Optional[Dict[str, Any]]) -> None:
        """The Hub's own audio element on our page (fallback only): a station, or None to stop. Kept in page_msg and
        sent again whenever our page is (re)opened on the Hub (Supervisor.rx_key)."""
        self.page_msg = {"audio": {"url": st["url"], "type": st.get("type") or "audio/mpeg", "id": st["id"]} if st else None}
        if self.to_page is None:
            return
        try:
            self.to_page(self.page_msg)
        except Exception as e:
            log.info("music: page audio message not sent now (%s); sent when the page is back", e)

    def _media(self, name: str, dev: Any) -> Any:
        if self.playing.get("mode") == "group" and name in self.group_ctl:
            return self.group_ctl[name][1]
        return dev.media_controller

    def station(self, sid: str) -> Optional[Dict[str, Any]]:
        return next((x for x in self.stations if x.get("id") == sid), None)

    def state(self) -> Dict[str, Any]:
        targets = []
        for name, c in sorted(self.devs.items(), key=lambda kv: (kv[1].cast_info.cast_type != "group", kv[0])):
            st = c.status
            targets.append({"name": name, "kind": c.cast_info.cast_type, "hub": "hub" in (c.cast_info.model_name or "").lower(),
                            "vol": round(getattr(st, "volume_level", 0) or 0, 2) if st else None,
                            "muted": bool(getattr(st, "volume_muted", False)) if st else False,
                            "app": getattr(st, "display_name", None) if st else None,
                            "members": self.members.get(name, [])})
        now = {}
        t = self.devs.get(self.playing.get("target", ""))
        if t is not None:
            ms = self._media(self.playing.get("target", ""), t).status
            md = (getattr(ms, "media_metadata", None) or {}) if real_media(ms) else {}   # never «Дім · панель» as a song
            now = dict(self.playing, state=getattr(ms, "player_state", "UNKNOWN"), title=md.get("title") or "",
                       artist=md.get("artist") or md.get("subtitle") or "", song=self.song)
            now.pop("url", None)
        return {"targets": targets, "now": now, "sleep_until": self.sleep_until, "phase": self.phase,
                "hidden": self.hidden(), "last": {k: self.saved.get(k) for k in ("station", "target")},
                "ok": bool(self.stations)}

    def act(self, a: Dict[str, Any]) -> Dict[str, Any]:
        op = str(a.get("op") or "")
        name = str(a.get("target") or self.playing.get("target") or self.saved.get("target") or "")
        dev = self.devs.get(name)
        if op == "play":
            st = self.station(str(a.get("station") or self.saved.get("station") or ""))
            if st is None or dev is None:
                return {"error": "no station or speaker"}
            if self.playing.get("target") and (self.playing["target"] != name or self.playing.get("mode") == "fallback"):
                self.act({"op": "stop"})
            t0 = time.time()
            self.phase = {"phase": "starting", "station": st["id"], "at": t0}
            self.song, self.song_at, self.playing_url = "", 0.0, ""
            self._notify()
            mode, url = "cast", None
            if self.hub.cfg.cast_app and self._has_hub(name):
                mode = "group" if self._play_group(name, dev, st) else "fallback"
                url = self.playing_url if mode == "group" else None
            if mode == "fallback":
                fb = self._fallback_dev()
                if fb is None:
                    self.phase = {"phase": "error", "err": "Колонки недоступні", "at": time.time()}
                    return dict(self.state(), error="група не запустилась")
                url = self._play_on(fb, fb.media_controller, st)
                self.dmr_at = time.time()
                if url:
                    self._page_audio(dict(st, url=url))
                    log.info("music: fallback to %s and the Hub's own audio", fb.cast_info.friendly_name)
            elif mode == "cast":
                self.dmr_at = time.time()
                url = self._play_on(dev, dev.media_controller, st)
                if url is None and dev.cast_info.cast_type == "group":
                    # the group did not start: each of its speakers on its own (not in sync, but sound)
                    solo = [self.devs[m] for m in self.members.get(name, []) if m in self.devs
                            and self.devs[m].cast_info.cast_type == "audio"]
                    for d in solo:
                        u = self._play_on(d, d.media_controller, st)
                        url = url or u
                    if url:
                        mode = "solo"
                        log.info("music: group %s did not start, playing on its %d speakers one by one", name, len(solo))
            if url is None:
                self.phase = {"phase": "error", "err": "Станція не запустилась", "station": st["id"], "at": time.time()}
                log.info("music: %s did not start on %s", st["id"], name)
                self._notify()
                return dict(self.state(), error="станція не запустилась")
            ms_ = int((time.time() - t0) * 1000)
            self.playing = {"station": st["id"], "target": name, "since": self.playing.get("since") if a.get("heal") and
                            self.playing.get("station") == st["id"] else time.time(), "mode": mode, "url": url}
            self.phase = {"phase": "playing", "station": st["id"], "at": time.time(), "ms": ms_}
            self.stall_since = 0.0
            self.saved.update(station=st["id"], target=name)
            self._save()
            log.info("music: playing a station on %s (%s) in %d ms", name, mode, ms_)
            self.song_at = 0.0
            self._notify()
        elif op in ("next", "prev"):
            ids = [x["id"] for x in self.stations]
            cur = self.playing.get("station") or self.saved.get("station") or (ids[0] if ids else "")
            if cur in ids:
                return self.act({"op": "play", "target": name, "station": ids[(ids.index(cur) + (1 if op == "next" else -1)) % len(ids)]})
        elif op == "stop" and dev is not None:
            mode = self.playing.get("mode")
            if mode == "group":
                self._stop_group(name)
            elif mode == "fallback":
                fb = self._fallback_dev()
                try:
                    if fb is not None:
                        fb.media_controller.stop()
                except Exception:
                    pass
                self._page_audio(None)
            elif mode == "solo":
                for m in self.members.get(name, []):
                    try:
                        self.devs[m].media_controller.stop()
                    except Exception:
                        pass
            else:
                try:
                    dev.media_controller.stop()
                except Exception:
                    pass
            self.playing, self.sleep_until, self.phase, self.song = {}, 0.0, {}, ""
        elif op == "pause" and dev is not None:
            self._media(name, dev).pause()
            if self.playing:
                self.playing["paused"] = True
        elif op == "resume" and dev is not None:
            self._media(name, dev).play()
            self.playing.pop("paused", None)
        elif op == "vol" and dev is not None:
            v = max(0.0, min(self.VMAX, float(a.get("level") or 0)))
            for _ in range(2):   # set, then confirm with the level the speaker itself reports (one retry)
                dev.set_volume(v)
                end = time.time() + 1.5
                while time.time() < end and abs((getattr(dev.status, "volume_level", None) or -1) - v) > 0.015:
                    time.sleep(0.05)
                if abs((getattr(dev.status, "volume_level", None) or -1) - v) <= 0.015:
                    break
            else:
                log.info("music: %s did not confirm volume %.2f", name, v)
            self.saved.setdefault("vols", {})[name] = v
            self._save()
        elif op == "mute" and dev is not None:
            dev.set_volume_muted(bool(a.get("on")))
        elif op == "sleep":
            m = int(float(a.get("min") or 0))
            self.sleep_until = time.time() + m * 60 if 0 < m <= 240 else 0.0
        elif op == "rescan":
            self.found_at = 0.0
        elif op == "retry":
            return self.act({"op": "play", "target": name, "station": self.phase.get("station") or self.saved.get("station")})
        return self.state()

    def run_selftest(self, target: str = "", vol: float = 0.15, secs: float = 10.0) -> Dict[str, Any]:
        """A quiet end-to-end check on the real speakers: every speaker of the group to 15 %, the saved (or first
        live) station through the normal play path, the time to PLAYING, each speaker's volume nudged and confirmed
        from its own report, stop after ~10 s, every volume put back. Never while something is playing."""
        out: Dict[str, Any] = {"at": time.time(), "ok": False}
        end = time.time() + 25
        while not self.devs and time.time() < end:   # first use: speakers are still being found
            time.sleep(0.5)
        name = target or self.hub.cfg.music_fallback
        dev = self.devs.get(name) or next((c for n, c in self.devs.items() if n.strip() == name.strip()), None)
        if dev is None:
            return dict(out, err="no such group")
        name = dev.cast_info.friendly_name
        spk = {m: self.devs[m] for m in self.members.get(name, []) if m in self.devs} or {name: dev}
        busy = self.busy_devices([name] + list(spk))
        if self.playing or busy:
            self.selftest = dict(out, err="music is playing; not testing over it", busy=busy)
            return self.selftest
        orig = {m: (getattr(c.status, "volume_level", None), getattr(c.status, "volume_muted", False)) for m, c in spk.items()}
        out["orig"] = {m: round(v[0] or 0, 2) for m, v in orig.items()}
        try:
            for c in spk.values():
                c.set_volume_muted(False)
                c.set_volume(vol)
            sid = self.saved.get("station") if self.saved.get("station") not in self.hidden() else None
            sid = sid or next((s["id"] for s in self.stations if s["id"] not in self.hidden()), "")
            t0 = time.time()
            r = self.act({"op": "play", "target": name, "station": sid})
            out.update(station=sid, play_ms=int((time.time() - t0) * 1000), stages=dict(self.stages), mode=self.playing.get("mode"),
                       phase=self.phase.get("phase"), error=r.get("error"))
            vols = {}
            for m, c in spk.items():
                want = round(max(0.05, vol - 0.03), 2)
                ta = time.time()
                self.act({"op": "vol", "target": m, "level": want})
                vols[m] = {"want": want, "got": round(getattr(c.status, "volume_level", 0) or 0, 2),
                           "ms": int((time.time() - ta) * 1000)}
                c.set_volume(vol)
            out["vols"] = vols
            end = t0 + secs
            while time.time() < end:
                time.sleep(0.5)
            out["state_at_stop"] = self._media(name, dev).status.player_state if self.playing else None
            out["ok"] = out["phase"] == "playing" and all(abs(v["got"] - v["want"]) <= 0.02 for v in vols.values())
        except Exception as e:
            out["err"] = str(e)[:200]
        finally:
            try:
                self.act({"op": "stop", "target": name})
            except Exception:
                pass
            time.sleep(1)
            for m, c in spk.items():
                v, mu = orig[m]
                try:
                    if v is not None:
                        c.set_volume(v)
                    c.set_volume_muted(bool(mu))
                except Exception:
                    pass
            time.sleep(1.5)
            out["restored"] = {m: round(getattr(c.status, "volume_level", 0) or 0, 2) for m, c in spk.items()}
        self.selftest = out
        log.info("music selftest: %s", json.dumps(out, ensure_ascii=False))
        return out


def hub_file() -> Path:
    """The page the screens get: the released copy (./release.sh puts it in .release/) when there is one, so
    edits to hub.html reach the Hub only with a release (one reload per release), else hub.html itself."""
    r = HERE / ".release" / "hub.html"
    return r if r.exists() else HERE / "hub.html"


def release_version() -> str:
    """The shared release number (VERSION, written by ./release.sh); on the server the page runs from cloud/hub/."""
    for p in (HERE / ".release" / "VERSION", HERE / "VERSION", HERE.parent.parent / "VERSION"):
        try:
            return p.read_text().strip()[:40]
        except OSError:
            pass
    return ""


def status_page(hub: Any, key: str) -> bytes:
    """/status: the whole home system on one page (versions, server, watchdog, cameras, links). Read-only."""
    import html as _h
    d = hub.cfg.data
    def rj(n: str) -> Dict[str, Any]:
        try:
            return json.loads((d / n).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
    now = time.time()
    ago = lambda t: "—" if not t else (f"{int(now - t)} с тому" if now - t < 120 else f"{int((now - t) // 60)} хв тому")
    rel, health, wd, live = release_version(), rj("cloud-health.json"), rj("watchdog.json"), rj("live.json")
    rows = []
    def row(ok: Any, name: str, detail: str) -> None:
        mark = {True: "ok", False: "bad"}.get(ok, "na")
        rows.append(f'<tr class="{mark}"><td>{"●"}</td><td>{_h.escape(name)}</td><td>{_h.escape(str(detail))}</td></tr>')
    row(True, "Версія системи", rel or "?")
    if health:
        row(bool(health.get("ok")), "Сервер", f"бот {health.get('service')}, v{health.get('version') or '?'}, дані {health.get('live_age_s')} с, "
            f"пам'ять {health.get('mem_avail_mb')} МБ, диск {health.get('disk_free_mb')} МБ, перевірено {ago(health.get('checked'))}"
            + ("; " + "; ".join(health.get("problems") or []) if health.get("problems") else ""))
    grid = {"on": "є", "off": "немає"}.get(live.get("grid"), "?")
    soc = live.get("soc")
    row(bool(live), "Живі дані", f"світло {grid}, заряд {round(soc) if isinstance(soc, (int, float)) else '?'}%, записано {ago(live.get('written') if isinstance(live.get('written'), (int, float)) else None)}")
    names = {"server_bot": "Бот на сервері", "server_page": "Сторінка екранів (сервер)", "mirror": "Зв'язок Mac ↔ сервер",
             "hubcast": "Nest Hub (hubcast)", "cameras": "Камери", "widget": "Віджет на Mac", "tv_agent": "Агент ТВ", "disk": "Диск Mac"}
    for k, v in (wd.get("parts") or {}).items():
        row(v.get("ok"), names.get(k, k), (v.get("detail") or "") + (f" · полагоджено: {v['action']}" if v.get("action") and v.get("fails") == 0 and now - (v.get("fixed_at") or 0) < 86400 else ""))
    nt = rj("nightly.json")
    if nt:
        row(bool(nt.get("ok")), "Нічний стрес-тест", (f"v{nt.get('version')}, {ago(nt.get('at'))}, {nt.get('took_s')} с: "
            + ("усе пройшло" if nt.get("ok") else "не пройшли: " + ", ".join((nt.get("failed") or [])[:4]))))
    for c in hub.cams.info():
        row(not c.get("error"), f"Камера «{c.get('name')}»", c.get("error") or (f"кадр {ago(c.get('at'))}" if c.get("at") else "чекає, поки хтось дивиться"))
    k = urllib_quote(key)
    links = [("Сторінка Hub", f"/?k={k}"), ("Вигляд для ТВ", f"/?k={k}&tv=1"), ("Дані (JSON)", f"/api/hub?k={k}")]
    body = (
        '<!doctype html><html lang="uk"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="refresh" content="30"><title>Стан домашньої системи</title><style>'
        'body{font:15px/1.45 -apple-system,system-ui,sans-serif;margin:0;padding:20px;background:#101218;color:#e8eaf0}'
        'h1{font-size:20px;margin:0 0 4px}p.s{color:#8a90a0;margin:0 0 16px}table{border-collapse:collapse;width:100%;max-width:900px}'
        'td{padding:8px 10px;border-bottom:1px solid #22262f;vertical-align:top}td:first-child{width:14px}'
        'tr.ok td:first-child{color:#4fd18b}tr.bad td:first-child{color:#ff6b6b}tr.na td:first-child{color:#777}'
        'td:nth-child(2){white-space:nowrap;font-weight:600}a{color:#7fb4ff;margin-right:14px}</style></head><body>'
        f'<h1>Стан домашньої системи</h1><p class="s">v{_h.escape(rel or "?")} · сторож перевіряв {ago(wd.get("checked"))} · оновлюється кожні 30 с</p>'
        f'<table>{"".join(rows)}</table><p style="margin-top:18px">'
        + "".join(f'<a href="{_h.escape(u)}">{_h.escape(t)}</a>' for t, u in links) + "</p></body></html>")
    return body.encode()


def urllib_quote(v: str) -> str:
    from urllib.parse import quote
    return quote(v, safe="")


def read_env(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            else:
                v = re.sub(r"\s+#.*$", "", v)
            out[k.strip()] = v
    except OSError:
        pass
    return out


class Cfg:
    def __init__(self, folder: Path = HERE):
        self.folder = folder
        env = read_env(folder / ".env")
        env.update({k: v for k, v in os.environ.items() if k.startswith(("HUB_", "CHURCH_"))})
        g = lambda k, d="": (env.get(k) or d).strip()  # noqa: E731
        self.mode = g("HUB_MODE", "always").lower()
        self.name = g("HUB_NAME")
        self.port = int(g("HUB_PORT", "8790"))
        self.night = g("HUB_NIGHT", "dim").lower()
        self.recast = float(g("HUB_RECAST_SECONDS", "45"))
        self.backoff = float(g("HUB_BACKOFF_MINUTES", "20")) * 60
        self.lat = float(g("HUB_LAT", "48.4647"))
        self.lon = float(g("HUB_LON", "35.0462"))
        self.place = g("HUB_PLACE", "Дніпро")
        self.church_slug = g("CHURCH_SLUG", "dnipro")
        self.church_dir = Path(os.path.expanduser(g("CHURCH_APP_DIR", "~/Developer/ChurchUA/app")))
        self.church_url = g("CHURCH_SUPABASE_URL")
        self.church_key = g("CHURCH_SUPABASE_KEY")
        self.cam_seconds = max(5.0, float(g("HUB_CAMERA_SECONDS", "15")))
        # The Nest doorbell through the Starling Home Hub's local Developer Connect API (read + camera key, added by the
        # owner). Without a key the doorbell part stays off. It never streams: one snapshot on a ring, refreshed at most
        # every 10 s while a screen shows the card (30 s at most).
        self.starling_key = g("STARLING_KEY").strip()
        self.starling_host = g("STARLING_HOST", "192.168.86.244").strip()
        self.cameras: List[Tuple[str, str]] = []
        for i, part in enumerate(p for p in g("HUB_CAMERAS").split(";") if p.strip()):
            name, _, url = part.partition("=") if "=" in part.split("://")[0] else ("", "", part)
            self.cameras.append(((name or f"Камера {i + 1}").strip(), url.strip()))
        # The Hub's own night (dim clock): 00:00-06:00 by the owner's choice (2026-12-13), separate from the bot's
        # QUIET_HOURS, which still govern Telegram and the TV toasts. Override with HUB_NIGHT_HOURS in .env.
        self.quiet = g("HUB_NIGHT_HOURS", "00:00-06:00")
        # The page the Hub shows: the server's copy (keeps updating while this Mac sleeps; cameras come from here when
        # awake) when HUB_CAST_URL is set and answers, else this Mac's page on the LAN as before.
        self.cast_url = g("HUB_CAST_URL")
        # Our own Cast receiver (Cast Developer Console app id; the page is <HUB_CAST_URL host>/cast/receiver.html and lets
        # the Hub's touch screen through). Empty: DashCast as before. A launch that fails falls back to DashCast for 6 h.
        self.cast_app = g("HUB_CAST_APP_ID", "").strip().upper()
        # R&D 2026-12-18, off unless HUB_KEEPAWAKE=1: the receiver plays a muted, truly silent track (cast/silence.mp3)
        # so the Hub does not lay its photo frame over an idle app. Real radio replaces it; the Hub volume is untouched.
        self.keepawake = g("HUB_KEEPAWAKE", "0").strip() == "1"
        # The id the Hub reports while it leads a speaker group running our app (the group session's copy of it):
        # that is our dashboard too, never something to step aside for or relaunch over. More ids: comma-separated.
        self.cast_group_apps = {x.strip().upper() for x in g("HUB_CAST_GROUP_APP_IDS", "531A4F84").split(",") if x.strip()}
        # Radio on a group that includes the Hub ("Kitchen All") plays through our app in sync; when that does not reach
        # PLAYING in 8 s it falls back to this speakers-only group plus the Hub's own audio on the page.
        self.music_fallback = g("MUSIC_FALLBACK_GROUP", "for new hub").strip()
        self.queue = g("SCHEDULE_QUEUE", "1.1")
        self.city = g("SCHEDULE_CITY", "дніпро").lower()
        # Where the bot's files are (live.json, schedule.json, history.db; church.json is written there too).
        # Default: this folder, where cloud/mirror.py keeps them. Point it elsewhere with one line in .env.
        dd = g("HUB_DATA_DIR") or os.getenv("DEYE_BOT_DIR", "").strip() or env.get("DEYE_BOT_DIR", "").strip()
        self.data = Path(os.path.expanduser(dd)) if dd else folder


def now_local() -> datetime:
    return datetime.now(TZ) if TZ else datetime.now()


def in_quiet(spec: str, t: Optional[datetime] = None) -> bool:
    try:
        a, b = spec.split("-")
        ah, am = map(int, a.split(":"))
        bh, bm = map(int, b.split(":"))
    except ValueError:
        return False
    t = t or now_local()
    m, s, e = t.hour * 60 + t.minute, ah * 60 + am, bh * 60 + bm
    return s <= m < e if s < e else (m >= s or m < e)


def token(folder: Path) -> str:
    f = folder / "hub_token.txt"
    try:
        t = f.read_text().strip()
        if len(t) >= 16:
            return t
    except OSError:
        pass
    t = secrets.token_urlsafe(18)
    f.write_text(t + "\n")
    try:
        f.chmod(0o600)
    except OSError:
        pass
    return t


# ------------------------------------------------------------------ power ----
def _num(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def fmt_hm(m: int) -> str:
    m %= 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def schedule_view(sched: Dict[str, Any], t: datetime, city: str) -> Dict[str, Any]:
    """Today's and tomorrow's planned outages, and a sentence about the next change."""
    days = sched.get("days") or {}
    d0, d1 = t.date().isoformat(), (t.date() + timedelta(days=1)).isoformat()
    today, tomorrow = days.get(d0), days.get(d1)
    now_m = t.hour * 60 + t.minute
    nxt = ""
    if today is not None:
        # merge today + tomorrow into one timeline in minutes from today 00:00
        spans = sorted([(a, b) for a, b in today] + [(a + 1440, b + 1440) for a, b in (tomorrow or [])])
        merged: List[List[int]] = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        cur = next((s for s in merged if s[0] <= now_m < s[1]), None)
        if cur:
            end = cur[1]
            known = end < 1440 or tomorrow is not None
            nxt = f"За графіком без світла до {fmt_hm(end)}" + ("" if end < 1440 else " (завтра)") if known else \
                "За графіком без світла до кінця доби"
        else:
            up = next((s for s in merged if s[0] > now_m), None)
            if up:
                nxt = f"Наступне відключення о {fmt_hm(up[0])}" + (" завтра" if up[0] >= 1440 else "")
            else:
                nxt = "Сьогодні більше відключень немає" if tomorrow is None else "До кінця завтра відключень немає"
    emerg = []
    for name, e in (sched.get("emergency") or {}).items():
        if isinstance(e, dict) and e.get("active"):
            emerg.append(name.capitalize())
    return {"today": today, "tomorrow": tomorrow, "next": nxt, "emergency": emerg,
            "mine_emergency": any(n.lower() == city for n in emerg)}


_HIST: Dict[str, Any] = {"at": 0.0, "value": {}}
_HIST_LOCK = threading.Lock()


def _history_rows(db: Path, now: float):
    """Read-only, never writes. mode=ro works with WAL while the bot runs; if it cannot open
    (e.g. no -shm yet and no write access), immutable=1 reads the main file without the WAL."""
    last: Optional[Exception] = None
    for q in ("mode=ro", "mode=ro&immutable=1"):
        con = None
        try:
            con = sqlite3.connect(f"file:{db}?{q}", uri=True, timeout=1, check_same_thread=False)
            con.execute("PRAGMA query_only=1")
            rows = con.execute("SELECT ts, voltage, soc, load FROM samples WHERE ts >= ? ORDER BY ts",
                               (now - 86400,)).fetchall()
            ev = con.execute("SELECT ts, state FROM events WHERE ts >= ? ORDER BY ts", (now - 86400,)).fetchall()
            before = con.execute("SELECT ts, state FROM events WHERE ts < ? ORDER BY ts DESC LIMIT 1",
                                 (now - 86400,)).fetchone()
            return rows, ev, before
        except sqlite3.Error as e:
            last = e
        finally:
            if con is not None:
                con.close()
    raise last or sqlite3.Error("history unavailable")


def history_view(db: Path, now: float) -> Dict[str, Any]:
    """Voltage and battery for the last 24 h (about 1 point per 10 min) and today's outages.
    Cached for 60 s (points are 10 min apart); on a read error the last good value is kept."""
    if now - _HIST["at"] < 60 or not _HIST_LOCK.acquire(blocking=False):
        return _HIST["value"]
    try:
        if not db.exists():
            return _HIST["value"]
        try:
            v = _history_compute(*_history_rows(db, now), now)
        except sqlite3.Error as e:
            log.warning("history: %s (keeping last good)", e)
            _HIST["at"] = now - 45  # retry in ~15 s
            return _HIST["value"]
        _HIST.update(at=now, value=v)
        return v
    finally:
        _HIST_LOCK.release()


def _history_compute(rows, ev, before, now: float) -> Dict[str, Any]:
    pts: List[List[Any]] = []
    bucket = 600
    last = None
    for ts, v, soc, load in rows:
        b = int(ts // bucket)
        if b != last:
            pts.append([int(ts), v, soc, load])
            last = b
    spans, off = [], (now - 86400 if before and before[1] == "off" else None)
    for ts, st in ev:
        if st == "off" and off is None:
            off = ts
        elif st == "on" and off is not None:
            spans.append([int(off), int(ts)])
            off = None
    if off is not None:
        spans.append([int(off), None])
    off_s = sum(((b or now) - a) for a, b in spans)
    return {"points": pts, "off_spans": spans, "off_hours": round(off_s / 3600, 1)}


_DET: Dict[str, Any] = {"at": 0.0, "value": None}
_DET_LOCK = threading.Lock()


def _week(con, start: float, end: float) -> Dict[str, Any]:
    """Same rules as the bot's History.period(): outages that started in the window, time off for any overlap."""
    before = con.execute("SELECT ts, state FROM events WHERE ts <= ? ORDER BY ts DESC LIMIT 1", (start,)).fetchone()
    rows = con.execute("SELECT ts, state FROM events WHERE ts > ? AND ts < ? ORDER BY ts", (start, end)).fetchall()
    cur_ts, cur = (start, before[1]) if before else (None, None)
    off = 0.0
    for ts, st in rows:
        if cur == "off":
            off += ts - cur_ts
        cur_ts, cur = ts, st
    if cur == "off":
        off += end - cur_ts
    v = con.execute("SELECT MIN(voltage), AVG(voltage), MAX(voltage) FROM samples WHERE ts >= ? AND ts < ? "
                    "AND grid='on' AND voltage IS NOT NULL", (start, end)).fetchone()
    outs, o = [], None
    for ts, st in ([before] if before else []) + rows:
        if st == "off" and o is None:
            o = max(ts, start)
        elif st == "on" and o is not None:
            outs.append([int(o), int(ts)])
            o = None
    if o is not None:
        outs.append([int(o), None])
    return {"outages": sum(1 for _, st in rows if st == "off"), "off_hours": round(off / 3600, 1),
            "v_min": v[0], "v_avg": round(v[1], 1) if v[1] is not None else None, "v_max": v[2],
            "list": outs[-8:][::-1]}


def details_view(db: Path, live: Dict[str, Any], now: float) -> Dict[str, Any]:
    """Extra widgets for the TV (?tv=1): 24 h chart with load, 7-day stats, last outages, smart charging.
    Read-only, cached 60 s; on a read error the last good value is kept."""
    ch = live.get("charge") or {}
    charge = {k: ch.get(k) for k in ("mode", "amps", "max_amps", "level", "levels", "paused", "live", "grid_limit_kw")}
    if now - _DET["at"] >= 60 and db.exists() and _DET_LOCK.acquire(blocking=False):
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1, check_same_thread=False)
            try:
                con.execute("PRAGMA query_only=1")
                rows = con.execute("SELECT ts, voltage, soc, load FROM samples WHERE ts >= ? ORDER BY ts",
                                   (now - 86400,)).fetchall()
                step = max(1, len(rows) // 288)
                _DET.update(at=now, value={"chart": [[int(r[0]), r[1], r[2], r[3]] for r in rows[::step]],
                                           "week": _week(con, now - 7 * 86400, now)})
            finally:
                con.close()
        except sqlite3.Error as e:
            log.warning("details: %s (keeping last good)", e)
            _DET["at"] = now - 45
        finally:
            _DET_LOCK.release()
    return dict(_DET["value"] or {}, charge=charge)


_TL: Dict[str, Any] = {"at": 0.0, "value": None}


def time_left_view(db: Path, live: Dict[str, Any], now: float, empty_pct: float = 10.0) -> Optional[Dict[str, Any]]:
    """Battery time left during an outage, from the bot's history (read-only), so every screen agrees.
    Capacity is measured, not assumed: discharged energy ÷ SOC points it took over the last 24 h (fallback 16 kWh,
    the measured value on 2026-12-12). Load is the battery's discharge power averaged over the last 60 minutes, and
    the current draw if that is higher, so a quiet minute never promises a day. Cached 60 s."""
    if live.get("grid") != "off" or _num(live.get("soc")) is None:
        _TL.update(shown=None)
        return None
    if now - _TL["at"] < 60 and _TL["value"] is not None:
        return _TL["value"]
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
        try:
            rows = con.execute("SELECT ts, soc, battery FROM samples WHERE ts >= ? ORDER BY ts", (now - 86400,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        log.debug("time left: %s", e)
        return None
    # Measured capacity: energy out of the battery between SOC steps while discharging.
    wh, pts = 0.0, 0.0
    for (t0, s0, b0), (t1, s1, b1) in zip(rows, rows[1:]):
        if b0 and b0 > 50 and s0 is not None and s1 is not None and 0 < t1 - t0 < 900:
            wh += b0 * (t1 - t0) / 3600
            pts += max(0.0, s0 - s1)
    cap_kwh = round(wh / pts * 100 / 1000, 1) if pts >= 5 else 16.0
    cap_kwh = min(max(cap_kwh, 2.0), 60.0)
    # Load: an exponentially weighted average of the battery's discharge over the last hour (τ = 30 min), ignoring
    # 0 W / missing / charging readings; needs ≥ 30 min of samples.
    recent = [(t, b) for t, _, b in rows if t >= now - 3600 and b is not None and b > 30]
    avg_w = None
    if recent and recent[-1][0] - recent[0][0] >= 1800:
        wsum = sum(math.exp(-(now - t) / 1800) for t, _ in recent)
        avg_w = sum(b * math.exp(-(now - t) / 1800) for t, b in recent) / wsum
    soc = _num(live.get("soc"))
    cur_w = _num(live.get("battery_power"))
    usable = max(0.0, soc - empty_pct) / 100 * cap_kwh
    if cur_w is not None and cur_w < -30:  # charging: no estimate
        _TL.update(at=now, value=None, shown=None); return None
    raw = usable / (avg_w / 1000) if avg_w else None
    # The shown value moves at most 15 minutes per minute, so the screens never jump.
    prev, prev_at = _TL.get("shown"), _TL.get("shown_at", now)
    shown = raw
    if raw is not None and prev is not None:
        step = 0.25 * max(1.0, (now - prev_at) / 60)
        shown = min(max(raw, prev - step), prev + step)
    _TL.update(shown=shown, shown_at=now)
    rounded = None if shown is None else (round(shown * 2) / 2 if shown < 10 else float(round(shown)))
    v = {"hours": rounded, "raw_hours": round(raw, 2) if raw is not None else None,
         "avg_load_w": round(avg_w) if avg_w else None, "load_w": round(avg_w) if avg_w else None,
         "capacity_kwh": cap_kwh, "usable_kwh": round(usable, 2), "empty_pct": empty_pct, "soc": soc}
    # Logged when what a screen shows changes (charge, rounded hours), or every 30 min: was every minute (1.4k lines/day).
    key = (soc, rounded)
    if key != _TL.get("logged") or now - _TL.get("logged_at", 0) >= 1800:
        _TL.update(logged=key, logged_at=now)
        log.info("time left: soc=%s%% cap=%.1f kWh usable=%.2f kWh avg=%s W raw=%s h shown=%s h", soc, cap_kwh, usable,
                 v["avg_load_w"], v["raw_hours"], rounded)
    _TL.update(at=now, value=v)
    return v


_ETA: Dict[str, Any] = {"pts": []}  # [(ts, watts into the battery)] over the last 10 min


def _round_min(m: float) -> int:
    """5-minute steps under 2 hours, 15-minute steps above."""
    step = 5 if m < 120 else 15
    return max(step, int(round(m / step) * step))


def eta_full_view(live: Dict[str, Any], now: float) -> Optional[Dict[str, Any]]:
    """How long until the battery is full at the current charging speed. The bot's own value (charge.eta_full) wins,
    so every screen agrees with Telegram; until it has one: remaining kWh ÷ the charging power averaged over 10 min,
    with the last 10% (above 90%) at half speed, as batteries slow down there. None when not charging (< 0.2 kW)."""
    soc, bw = _num(live.get("soc")), _num(live.get("battery_power"))
    ch = live.get("charge") if isinstance(live.get("charge"), dict) else {}
    pts = _ETA["pts"]
    ts = _num(live.get("collected_at")) or _num(live.get("written")) or now
    if bw is not None and (not pts or pts[-1][0] != ts):
        pts.append((ts, -bw))
    _ETA["pts"] = pts = [x for x in pts if x[0] >= ts - 600]
    # The bot's figure (top-level eta_full, or charge.eta_full): set only while it sees the battery charging.
    b = live.get("eta_full") if isinstance(live.get("eta_full"), dict) else ch.get("eta_full")
    if isinstance(b, dict):
        sec = _num(b.get("seconds"))
        if sec is None and _num(b.get("minutes")) is not None:
            sec = _num(b.get("minutes")) * 60
        at = _num(b.get("at")) or (now + sec if sec else None)
        if sec is None and at:
            sec = at - now
        if sec and sec > 0:
            fs = _num(b.get("fast_seconds"))
            return {"minutes": _round_min(sec / 60), "at": int(at), "short": b.get("short") or None,
                    "text": b.get("text") or None, "source": "bot",
                    "fast_minutes": _round_min(fs / 60) if fs and fs > 0 and fs < sec - 60 else None,
                    "fast_amps": b.get("fast_amps") if fs else None}
    # Our own estimate, only while the battery is clearly charging from the grid.
    if soc is None or soc >= 99.5 or bw is None or -bw < 200 or grid_state(live) != "on":
        return None
    w = [x for x in pts if x[1] > 30]
    if not w:
        return None
    wsum = sum(math.exp(-(ts - t) / 300) for t, _ in w)
    rate_kw = sum(v * math.exp(-(ts - t) / 300) for t, v in w) / wsum / 1000
    if rate_kw < 0.2:
        return None
    hb = live.get("battery_health") if isinstance(live.get("battery_health"), dict) else {}
    cap = (_num(hb.get("capacity_kwh")) if hb.get("ready") else None) or (_TL.get("value") or {}).get("capacity_kwh") \
        or _num(hb.get("rated_kwh")) or 16.0
    if soc < 90:
        h = cap * (90 - soc) / 100 / rate_kw + cap * 0.10 / (rate_kw * 0.5)
    else:
        h = cap * (100 - soc) / 100 / rate_kw
    m = _round_min(h * 60)
    return {"minutes": m, "at": int(now + m * 60), "source": "hub", "rate_kw": round(rate_kw, 2), "text": None}


def grid_state(live: Dict[str, Any]) -> Any:
    """Voltage that can't be used (a 38 Hz grid, an open relay) counts as no grid, as the bot decides."""
    return "off" if live.get("grid") == "on" and live.get("grid_usable") is False else live.get("grid")


def unusable_text(live: Dict[str, Any]) -> str:
    if live.get("grid") != "on" or live.get("grid_usable") is not False:
        return ""
    if live.get("grid_unusable_reason") == "relay":
        return "реле відключене"
    f = _num(live.get("frequency"))
    return f"є напруга, але частота {round(f)} Гц" if f else "є напруга, але вона непридатна"


def power_view(live: Dict[str, Any], now: float) -> Dict[str, Any]:
    vals = live.get("values") or {}
    vs = [x for x in (_num(v) for v in (live.get("voltages") or {}).values()) if x is not None]
    val = lambda k: _num((vals.get(k) or [None])[0])  # noqa: E731
    written = _num(live.get("written")) or 0
    units = []
    for u in ((live.get("stations") or {}).get("units") or [])[:3]:
        units.append({"name": u.get("name"), "soc": u.get("soc"), "online": u.get("online"),
                      "in_w": u.get("in_w"), "out_w": u.get("out_w")})
    return {
        "grid": grid_state(live), "grid_raw": live.get("grid"), "unusable": unusable_text(live),
        "since": live.get("since"), "voltage": max(vs) if vs else None,
        "frequency": live.get("frequency"), "soc": live.get("soc"), "battery_w": live.get("battery_power"),
        "load_w": live.get("load"), "hours_left": live.get("hours_left"), "grid_w": val("TotalGridPower"),
        "pv_w": val("TotalDCInputPower"), "today_use": val("DailyConsumption"), "today_grid": val("DailyEnergyPurchased"),
        "today_charge": val("DailyChargingEnergy"), "today_discharge": val("DailyDischargingEnergy"),
        "battery_temp": val("BMSTemperature"), "volt_alert": live.get("volt_alert"),
        "online": live.get("online"), "error": live.get("error"),
        "collected_at": live.get("collected_at"), "written": written,
        # The server writes live.json and the mirror brings it here: allow for the trip before calling it stale.
        "age_s": round(now - written) if written else None,
        "stale": (now - written) > max(600, 4 * (_num(live.get("poll_seconds")) or 60)) if written else True,
        "charge_amps": (live.get("charge") or {}).get("amps") if (live.get("charge") or {}).get("live") else None,
        "on_voltage": live.get("on_voltage"), "stations": units,
        "eta_full": eta_full_view(live, now),
    }


def charge_view(live: Dict[str, Any]) -> Dict[str, Any]:
    """The bot's charge ramp, for the power card: where it is, what it waits for, the plan before the next outage,
    and the last hour as at most 30 points [ts, voltage, amps]."""
    ch = live.get("charge") if isinstance(live.get("charge"), dict) else {}
    ser = [r for r in (ch.get("series_1h") or []) if isinstance(r, list) and len(r) >= 3 and _num(r[0])]
    step = max(1, -(-len(ser) // 30))
    pts = [[int(r[0]), _num(r[1]), _num(r[2])] for r in ser[::step]]
    if ser and pts and pts[-1][0] != int(ser[-1][0]):
        pts.append([int(ser[-1][0]), _num(ser[-1][1]), _num(ser[-1][2])])
    plan = ch.get("plan") if isinstance(ch.get("plan"), dict) else None
    nxt = ch.get("next") if isinstance(ch.get("next"), dict) else None
    return {"live": bool(ch.get("live")), "paused": bool(ch.get("paused")), "mode": ch.get("mode"),
            "amps": ch.get("amps"), "max_amps": ch.get("max_amps"), "kw": _num(ch.get("charge_kw")),
            "voltage": _num(ch.get("voltage")), "data_at": _num(ch.get("data_at")),
            "next": {"amps": nxt.get("amps"), "voltage": _num(nxt.get("voltage"))} if nxt else None,
            "plan": {k: plan.get(k) for k in ("until", "source", "need_kwh", "need_amps", "urgent", "text")} if plan else None,
            "series": pts}


def merge_series(hist: Dict[str, Any], live: Dict[str, Any]) -> Dict[str, Any]:
    """history.db arrives every 30 s through the mirror; if it is missing or behind, the last hour from live.json
    (charge.series_1h) fills the end of the 24 h line, so the sparkline never stops while the bot is fine."""
    ser = [r for r in ((live.get("charge") or {}).get("series_1h") or []) if isinstance(r, list) and len(r) >= 2]
    pts = list((hist or {}).get("points") or [])
    last = pts[-1][0] if pts else 0
    extra = [[int(r[0]), _num(r[1]), _num(live.get("soc")), None] for r in ser if _num(r[0]) and r[0] > last + 300]
    if not extra:
        return hist
    out = dict(hist or {"off_spans": [], "off_hours": 0})
    b, merged = None, []
    for r in extra:  # same 10-minute buckets as history_view
        if int(r[0] // 600) != b:
            merged.append(r); b = int(r[0] // 600)
    out["points"] = pts + merged
    out["filled_from_live"] = len(merged)
    return out


def air_view(live: Dict[str, Any]) -> Dict[str, Any]:
    a = live.get("air_alert")
    if not isinstance(a, dict):
        return {"known": False, "active": False}
    return {"known": True, "active": bool(a.get("active")), "since": a.get("since"),
            # freshness: the page itself calls the data stale past 3 min (the bot may be down, not just slow)
            "checked": a.get("checked"),
            "kind": a.get("kind_text") or "Повітряна тривога", "threats": a.get("threat_text") or "",
            "place": a.get("place") or "", "error": a.get("error"),
            # NEPTUN (neptun.in.ua) fills the reason when the official source has none; its credit must be shown.
            "threat_source": a.get("threat_source") or "", "threat_credit": a.get("threat_credit") or "",
            "threat_codes": [str(x) for x in (a.get("threats") or []) if isinstance(x, str)],
            "nearby": [n for n in (a.get("nearby") or []) if isinstance(n, dict)][:3],
            "typical_text": a.get("typical_text") if isinstance(a.get("typical_text"), str) else None,
            "tracks": a.get("tracks") or 0, "inbound": a.get("inbound") if isinstance(a.get("inbound"), dict) else None,
            # alerts.in.ua level, when the bot gives it: red | yellow (a threat, no alert here) | off
            "level": a.get("level") if a.get("level") in ("red", "yellow", "off") else None,
            # yellow details and the history, when the bot gives them (absent → the page behaves as before)
            "warn": a.get("warn") if isinstance(a.get("warn"), dict) else None, "warn_text": a.get("warn_text") or "",
            "threat_items": [t for t in (a.get("threat_items") or []) if isinstance(t, dict)][:8],
            "last_end": ((a.get("history") or {}).get("last_end") if isinstance(a.get("history"), dict) else None),
            # the bot's alert history in numbers (batch 9: the morning card sums up the night): counts and hours only
            "hist": {k: v for k, v in (a.get("history") or {}).items() if k in ("count_24h", "hours_24h", "count_7d", "hours_7d")
                     and isinstance(v, (int, float))} if isinstance(a.get("history"), dict) else None}


# --------------------------------------------------------------- fetchers ----
class Cached:
    """Refreshes in a background thread so a slow API never delays a page request.
    On failure keeps the last good value, retries with exponential backoff (1 min .. 15 min),
    and marks the value stale once it is older than twice its TTL."""

    def __init__(self, ttl: float, fn, name: str = "fetch"):
        self.ttl, self.fn, self.name = ttl, fn, name
        self.value: Any = None
        self.at = 0.0
        self.retry_at = 0.0
        self.fails = 0
        self.lock = threading.Lock()

    def _refresh(self) -> None:
        try:
            v = self.fn()
            self.value, self.at, self.fails = v, time.time(), 0
        except Exception as e:
            self.fails += 1
            delay = min(60 * 2 ** (self.fails - 1), 900)
            self.retry_at = time.time() + delay
            log.warning("%s failed (%d, retry in %ds): %s", self.name, self.fails, delay, e)
        finally:
            self.lock.release()

    def get(self):
        now = time.time()
        due = now - self.at >= self.ttl and now >= self.retry_at
        if due and self.lock.acquire(blocking=False):
            if self.value is None:
                self._refresh()  # first load: wait for it
            else:
                threading.Thread(target=self._refresh, daemon=True, name=f"refresh-{self.name}").start()
        v = self.value
        if isinstance(v, dict) and now - self.at > 2 * self.ttl:
            return dict(v, stale=True)
        return v


_CLIENT = None
_CLIENT_LOCK = threading.Lock()


def _client():
    global _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None:
            import httpx  # in the bot's venv
            _CLIENT = httpx.Client(timeout=httpx.Timeout(12, connect=6),
                                   limits=httpx.Limits(max_connections=4, max_keepalive_connections=2,
                                                       keepalive_expiry=60),
                                   headers={"User-Agent": "deye-hubcast"})
        return _CLIENT


def http_get(url: str, headers: Optional[Dict[str, str]] = None, params: Optional[Dict[str, Any]] = None,
             method: str = "GET", body: Any = None) -> Any:
    r = _client().request(method, url, params=params, json=body, headers=headers)
    r.raise_for_status()
    return r.json()


WEATHER_MODELS = "icon_seamless,ecmwf_ifs025"   # DWD ICON (ICON-EU ~7 km over Ukraine) + ECMWF IFS 0.25°


def _pick(block: Dict[str, Any], name: str, i: int, order=("icon_seamless", "ecmwf_ifs025")) -> Any:
    """Value of `name` at index i from the first model that has one (multi-model fields are suffixed)."""
    for m in order:
        arr = block.get(f"{name}_{m}")
        if arr is not None and i < len(arr) and arr[i] is not None:
            return arr[i]
    arr = block.get(name)
    return arr[i] if arr is not None and i < len(arr) else None


def fetch_weather(cfg: Cfg) -> Dict[str, Any]:
    """The best forecast for Dnipro: DWD ICON (ICON-EU 7 km, sharpest for 0-2 days) for now, the next hours, the
    15-minute rain nowcast and today/tomorrow; ECMWF IFS (best global model) for days 3-6. Each value falls back to
    the other model when missing. Plus air quality (CAMS Europe, Open-Meteo air-quality API)."""
    j = http_get("https://api.open-meteo.com/v1/forecast", params={
        "latitude": cfg.lat, "longitude": cfg.lon, "timezone": "Europe/Kyiv", "wind_speed_unit": "ms",
        "models": WEATHER_MODELS,
        "current": "temperature_2m,apparent_temperature,weather_code,is_day,wind_speed_10m,wind_gusts_10m,"
                   "relative_humidity_2m,precipitation",
        "hourly": "temperature_2m,weather_code,precipitation_probability,precipitation,is_day,uv_index",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,precipitation_probability_max,"
                 "precipitation_sum,wind_gusts_10m_max,uv_index_max",
        "minutely_15": "precipitation", "forecast_minutely_15": 12,
        "forecast_days": 7})
    cur = j.get("current") or {}
    h = j.get("hourly") or {}
    now_iso = (cur.get("time") or "")[:13]
    times = h.get("time") or []
    start = next((i for i, t in enumerate(times) if t[:13] >= now_iso), 0)
    hours = []
    for i in range(start + 1, min(start + 25, len(times)), 3):
        hours.append({"t": times[i][11:16], "temp": _pick(h, "temperature_2m", i), "code": _pick(h, "weather_code", i),
                      "pop": _pick(h, "precipitation_probability", i, ("ecmwf_ifs025", "icon_seamless")),
                      "mm": _pick(h, "precipitation", i), "day": _pick(h, "is_day", i)})
    d = j.get("daily") or {}
    days = []
    for i, t in enumerate(d.get("time") or []):
        order = ("icon_seamless", "ecmwf_ifs025") if i < 2 else ("ecmwf_ifs025", "icon_seamless")
        def pk(name: str) -> Any:
            return _pick(d, name, i, order)
        days.append({"date": t, "code": pk("weather_code"), "max": pk("temperature_2m_max"), "min": pk("temperature_2m_min"),
                     "pop": _pick(d, "precipitation_probability_max", i, ("ecmwf_ifs025", "icon_seamless")),
                     "mm": pk("precipitation_sum"), "gusts": pk("wind_gusts_10m_max"), "uv": pk("uv_index_max"),
                     "sunrise": (pk("sunrise") or "")[11:16], "sunset": (pk("sunset") or "")[11:16],
                     "model": "ICON" if i < 2 else "ECMWF"})
    temp = cur.get("temperature_2m")
    # Nowcast: when rain or snow starts or stops within the next 3 hours (15-minute ICON steps).
    nowcast = None
    m = j.get("minutely_15") or {}
    mt = m.get("time") or []
    if mt:
        wet = [(_pick(m, "precipitation", i) or 0) >= 0.1 for i in range(len(mt))]
        what = "сніг" if temp is not None and temp <= 0.5 else "дощ"
        if wet[0]:
            stop = next((i for i, w in enumerate(wet) if not w), None)
            nowcast = f"{what.capitalize()} ущухне близько {mt[stop][11:16]}" if stop else f"{what.capitalize()} ще щонайменше 3 год"
        else:
            go = next((i for i, w in enumerate(wet) if w), None)
            if go is not None:
                nowcast = f"{what.capitalize()} почнеться близько {mt[go][11:16]}"
    air = None
    try:
        a = http_get("https://air-quality-api.open-meteo.com/v1/air-quality", params={
            "latitude": cfg.lat, "longitude": cfg.lon, "timezone": "Europe/Kyiv", "current": "european_aqi,pm2_5"})
        ac = a.get("current") or {}
        if ac.get("european_aqi") is not None:
            q = ac["european_aqi"]
            air = {"aqi": q, "pm25": ac.get("pm2_5"),
                   "label": "добре" if q <= 20 else "прийнятно" if q <= 40 else "помірно" if q <= 60 else
                            "погано" if q <= 80 else "дуже погано" if q <= 100 else "надзвичайно погано"}
    except Exception as e:  # air quality is a bonus: the forecast stands without it
        log.debug("air quality: %s", e)
    return {"place": cfg.place, "temp": temp, "feels": cur.get("apparent_temperature"),
            "code": cur.get("weather_code"), "day": cur.get("is_day", 1), "wind": cur.get("wind_speed_10m"),
            "gusts": cur.get("wind_gusts_10m"), "humidity": cur.get("relative_humidity_2m"), "mm": cur.get("precipitation"),
            "uv": (days[0].get("uv") if days else None), "nowcast": nowcast, "air": air,
            "models": "ICON (DWD) · ECMWF", "hours": hours[:8], "days": days[:7], "at": time.time()}


DAYS = [(r"понеділ|понедел|monday|^mon", 0), (r"вівтор|вторн|tuesday|^tue", 1), (r"серед|сред|wednesday|^wed", 2),
        (r"четвер|thursday|^thu", 3), (r"п['’ʼ]?ятниц|пятниц|friday|^fri", 4), (r"субот|суббот|saturday|^sat", 5),
        (r"неділ|воскрес|sunday|^sun", 6)]
WEEKDAY_ONLY = re.compile(r"^\s*(неділ\S*|понеділ\S*|вівтор\S*|серед\S*|четвер\S*|п['’ʼ]?ятниц\S*|субот\S*|"
                          r"понедел\S*|вторн\S*|сред\S*|пятниц\S*|суббот\S*|воскрес\S*|sunday|monday|tuesday|"
                          r"wednesday|thursday|friday|saturday)\s*[.,]?\s*$", re.I)
RR_DAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}


def _wd(s: str) -> Optional[int]:
    for pat, n in DAYS:
        if re.search(pat, (s or "").strip(), re.I):
            return n
    return None


def services_next(services: List[Dict[str, Any]], t: datetime, horizon_days: int = 8) -> List[Dict[str, Any]]:
    out = []
    for s in services or []:
        day = _wd(s.get("day") or "")
        if day is None:
            day = _wd(s.get("title") or "")
        m = re.search(r"(\d{1,2})[:.](\d{2})", s.get("time") or "")
        if day is None or not m:
            continue
        hh, mm = int(m.group(1)), int(m.group(2))
        raw = (s.get("day") or "").strip()
        lm = re.match(r"^([^/—–|:-]+)\s*[/—–|:-]\s*(.+)$", raw)
        legacy = lm.group(2).strip() if lm and _wd(lm.group(1)) is not None else ""
        parts = [p for p in (legacy, (s.get("title") or "").strip()) if p and not WEEKDAY_ONLY.match(p)]
        title = " — ".join(dict.fromkeys(parts)) or "Зібрання"
        for add in range(horizon_days):
            d = t.date() + timedelta(days=add)
            if d.weekday() != day:
                continue
            start = t.replace(year=d.year, month=d.month, day=d.day, hour=hh, minute=mm, second=0, microsecond=0)
            if start + timedelta(minutes=90) > t:
                out.append({"title": title, "start": start.timestamp(), "end": (start + timedelta(minutes=90)).timestamp(),
                            "kind": "service"})
                break
    return out


def _parse_ts(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(TZ) if TZ else dt


def expand_rrule(rrule: str, first: datetime, t: datetime, until: datetime, limit: int = 3) -> List[datetime]:
    """The next few occurrences of a simple DAILY/WEEKLY/MONTHLY rule, on the same wall-clock time."""
    p = dict(kv.split("=", 1) for kv in rrule.replace("RRULE:", "").split(";") if "=" in kv)
    freq, interval = p.get("FREQ", "WEEKLY"), max(1, int(p.get("INTERVAL", "1") or 1))
    stop = until
    if p.get("UNTIL"):
        try:
            u = datetime.strptime(p["UNTIL"][:8], "%Y%m%d")
            stop = min(stop, first.replace(year=u.year, month=u.month, day=u.day, hour=23, minute=59))
        except ValueError:
            pass
    bydays = [RR_DAYS[d[-2:]] for d in p.get("BYDAY", "").split(",") if d[-2:] in RR_DAYS] or [first.weekday()]
    out: List[datetime] = []
    d = max(first.date(), t.date() - timedelta(days=1))
    while d <= stop.date() and len(out) < limit:
        occ = first.replace(year=d.year, month=d.month, day=d.day)
        ok = False
        if freq == "DAILY":
            ok = (d - first.date()).days % interval == 0
        elif freq == "WEEKLY":
            weeks = ((d - timedelta(days=d.weekday())) - (first.date() - timedelta(days=first.weekday()))).days // 7
            ok = d.weekday() in bydays and weeks % interval == 0
        elif freq == "MONTHLY":
            months = (d.year - first.year) * 12 + d.month - first.month
            ok = d.day == first.day and months % interval == 0
        if ok and first <= occ <= stop:
            out.append(occ)
        d += timedelta(days=1)
    return out


def church_key(cfg: Cfg) -> Tuple[str, str]:
    if cfg.church_url and cfg.church_key:
        return cfg.church_url, cfg.church_key
    f = cfg.church_dir / "src/lib/env/supabase-public-fallback.ts"
    text = f.read_text(encoding="utf-8")
    url = re.search(r"https://[a-z0-9]+\.supabase\.co", text)
    key = re.search(r"eyJ[A-Za-z0-9._-]{40,}|sb_publishable_[A-Za-z0-9_-]{10,}", text)
    if not (url and key):
        raise RuntimeError(f"no public Supabase URL/key in {f}")
    return url.group(0), key.group(0)


class ChurchRpcError(Exception):
    """A Church UA RPC answered with an HTTP error: its name, status and PostgREST code (no token, no body)."""

    def __init__(self, name: str, status: int, code: str = ""):
        super().__init__(name, status, code)
        self.name, self.status, self.code = name, status, code

    def __str__(self) -> str:
        return f"{self.name} HTTP {self.status}" + (f" {self.code}" if self.code else "")


class ChurchScreen:
    """The Hub as a paired Church UA screen (the same flow as the church kiosk app): it makes its own random token,
    asks for a pairing code, shows it on the church page until a manager claims it in Church UA «Екрани», then
    reads the screen feed (approved prayers) and extras (birthdays, baptism days, anniversaries: day and month).
    The token lives in CHURCH_SCREEN_TOKEN or .state/church_screen.json (0600); it and names are never logged.
    Pairing runs only where HUB_CHURCH_PAIR=1 (one instance: the one the Hub shows)."""

    def __init__(self, cfg: Cfg):
        self.cfg, self.lock = cfg, threading.Lock()
        self.path = HERE / ".state" / "church_screen.json"
        try:
            self.st: Dict[str, Any] = json.loads(self.path.read_text())
        except Exception:
            self.st = {}
        env_tok = os.getenv("CHURCH_SCREEN_TOKEN", "").strip()
        if env_tok:
            self.st["token"] = env_tok
        self.pair_on = os.getenv("HUB_CHURCH_PAIR", "") == "1"
        self.view: Dict[str, Any] = {}
        self.at = 0.0
        self.backoff: Dict[str, float] = {}   # rpc -> skip until (after an HTTP error: 30 min)
        self.logged: Dict[str, str] = {}      # rpc -> the last error logged (each different one once)

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(self.st, f)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("church screen state not saved (%s)", type(e).__name__)

    BACKOFF_S = 1800

    def _rpc(self, name: str, body: Dict[str, Any]) -> Any:
        url, key = church_key(self.cfg)
        try:
            out = http_get(f"{url}/rest/v1/rpc/{name}", headers={"apikey": key, "Authorization": f"Bearer {key}"},
                           method="POST", body=body)
        except Exception as e:
            resp = getattr(e, "response", None)
            if resp is None:
                raise
            code = ""
            try:
                j = resp.json()
                code = str(j.get("code") or "") if isinstance(j, dict) else ""   # PostgREST code (PGRST202 = no such function)
            except Exception:
                pass
            raise ChurchRpcError(name, resp.status_code, code) from None
        if name in self.logged:   # it works again: say so once
            log.info("church screen: %s answers again", name)
            self.logged.pop(name, None)
        return out

    def _rpc_soft(self, name: str, body: Dict[str, Any]) -> Any:
        """An RPC the screen can live without (extras): after an HTTP error, skip it for 30 min, log each new error
        once (RPC name, status, PostgREST code), and let the caller keep its last good data."""
        if time.time() < self.backoff.get(name, 0):
            return None
        try:
            return self._rpc(name, body)
        except ChurchRpcError as e:
            self.backoff[name] = time.time() + self.BACKOFF_S
            self._log_once(e)
            return None

    def _log_once(self, e: "ChurchRpcError") -> None:
        if self.logged.get(e.name) != str(e):
            self.logged[e.name] = str(e)
            log.info("church screen: %s (retry in %d min; logged once)", e, self.BACKOFF_S // 60)

    def get(self) -> Dict[str, Any]:
        now = time.time()
        wait = 20 if self.view.get("pair") else 300
        if now - self.at >= wait and self.lock.acquire(blocking=False):   # refresh in the background: never slow the page
            self.at = now

            def run() -> None:
                try:
                    self.view = self._refresh()
                except ChurchRpcError as e:   # the feed itself failed: keep the last view, back off, log once
                    self.at = time.time() + self.BACKOFF_S - 300
                    self._log_once(e)
                except Exception as e:
                    log.info("church screen: %s", type(e).__name__)
                finally:
                    self.lock.release()
            threading.Thread(target=run, name="church-screen", daemon=True).start()
        return self.view

    def _refresh(self) -> Dict[str, Any]:
        tok = self.st.get("token")
        if tok:
            feed = self._rpc("get_screen_feed", {"_token": tok}) or {}
            status = feed.get("status")
            if status == "active":
                if not self.st.get("paired"):
                    self.st.update(paired=True, code=None)
                    self._save()
                    log.info("church screen: paired")
                f = feed.get("feed") or {}
                exr = self._rpc_soft("get_screen_extras", {"_token": tok})
                if isinstance(exr, dict):
                    ex = exr.get("extras") or {}
                    cel = [{k: c.get(k) for k in ("kind", "first_name", "last_initial", "with_name", "day", "month",
                                                     "days_until", "is_today")} for c in (ex.get("celebrations") or [])][:20]
                else:   # extras unavailable (backing off): the last good celebrations stay
                    cel = self.view.get("celebrations") or []
                pr = [{"key": x.get("key"), "title": x.get("title") or "", "body": x.get("body") or ""}
                      for x in (f.get("prayers") or [])][:8]
                return {"celebrations": cel, "prayers": pr, "at": time.time()}
            if status == "revoked" or (status == "unknown" and self.st.get("paired")):
                log.info("church screen: %s; pairing again", status)
                self.st = {}
                self._save()
                tok = None
            elif status != "unknown":
                return self.view
        if not self.pair_on:
            return {}
        if not tok:
            self.st = {"token": secrets.token_urlsafe(32)}
            self._save()
        code = self.st.get("code")
        if not code or time.time() > float(self.st.get("code_until") or 0) - 30:
            r = self._rpc("create_pair_code", {"_token": self.st["token"]}) or {}
            code = r.get("code")
            exp = r.get("expires_at")
            try:
                until = datetime.fromisoformat(str(exp).replace("Z", "+00:00")).timestamp()
            except Exception:
                until = time.time() + 600
            self.st.update(code=code, code_until=until)
            self._save()
        return {"pair": {"code": code, "until": self.st.get("code_until")}} if code else {}


def fetch_church(cfg: Cfg) -> Dict[str, Any]:
    url, key = church_key(cfg)
    hdr = {"apikey": key, "Authorization": f"Bearer {key}"}
    cong = http_get(f"{url}/rest/v1/rpc/get_public_congregation", headers=hdr, method="POST",
                    body={"_slug": cfg.church_slug})
    if not isinstance(cong, dict) or not cong.get("ok"):
        raise RuntimeError(f"congregation {cfg.church_slug!r} not found")
    t = now_local()
    horizon = t + timedelta(days=45)
    cols = "id,title,location,starts_at,ends_at,category,rrule,duration_minutes,is_global,congregation_id"
    base = {"select": cols, "deleted_at": "is.null", "is_published": "eq.true", "visibility": "eq.public",
            "or": f"(congregation_id.eq.{cong['id']},is_global.eq.true)", "order": "starts_at.asc", "limit": "40"}
    single = http_get(f"{url}/rest/v1/events", headers=hdr, params=[
        *base.items(), ("rrule", "is.null"), ("starts_at", f"gte.{(t - timedelta(hours=12)).isoformat()}"),
        ("starts_at", f"lte.{horizon.isoformat()}")])
    series = http_get(f"{url}/rest/v1/events", headers=hdr, params=[*base.items(), ("rrule", "not.is.null"),
                                                                    ("starts_at", f"lte.{horizon.isoformat()}")])
    events = []
    for r in (single or []) + (series or []):
        st = _parse_ts(r.get("starts_at"))
        if not st:
            continue
        en = _parse_ts(r.get("ends_at"))
        dur = (en - st) if en else timedelta(minutes=int(r.get("duration_minutes") or 90))
        starts = expand_rrule(r["rrule"], st, t, horizon) if r.get("rrule") else [st]
        for s in starts:
            if s + dur < t:
                continue
            events.append({"title": r.get("title") or "Подія", "start": s.timestamp(), "end": (s + dur).timestamp(),
                           "location": r.get("location") or "", "kind": "event",
                           "global": bool(r.get("is_global")), "category": r.get("category") or ""})
    services = services_next(cong.get("service_times") or [], t)
    items = sorted(events + services, key=lambda e: e["start"])
    seen, uniq = set(), []
    for e in items:
        k = (e["title"], int(e["start"]) // 60)
        if k not in seen:
            seen.add(k)
            uniq.append(e)
    write_church_json(cfg, uniq, t, cong.get("address") or "")
    return {"name": cong.get("name") or "", "address": cong.get("address") or "", "items": uniq[:6], "at": time.time()}


class ChurchSongs:
    """Church UA's songs API (GET /api/public/v1/songs) for the TV presenter. The key (CHURCHUA_SONGS_KEY in .env,
    songs:read scope only) stays on this Mac; the TV gets the index and, per song, the words. With no key, or while
    the API fails, the TV falls back to its demo songs (an empty index). Words are cached per song for 6 h."""
    WORDS_TTL = 6 * 3600

    def __init__(self, cfg: Cfg):
        env = read_env(cfg.folder / ".env")
        self.key = (os.getenv("CHURCHUA_SONGS_KEY") or env.get("CHURCHUA_SONGS_KEY") or "").strip()
        self.base = (os.getenv("CHURCHUA_BASE") or env.get("CHURCHUA_BASE") or "https://churches.tools").strip().rstrip("/")
        self.words: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self.wait_until = 0.0
        self.lock = threading.Lock()
        self.index = Cached(1800, self._index, "songs")
        self.cache_path = cfg.folder / "songs_cache.json"
        self.cache: Dict[str, Any] = {}
        self.cache_mtime = 0.0

    def _cache(self) -> Dict[str, Any]:
        """songs_cache.json: a read-only copy of the congregation's songbooks (no secrets), used until the songs API
        answers with the key, and whenever it fails. Reloaded when the file changes."""
        try:
            m = self.cache_path.stat().st_mtime
            if m != self.cache_mtime:
                self.cache = json.loads(self.cache_path.read_text(encoding="utf-8"))
                self.cache_mtime = m
        except FileNotFoundError:
            self.cache, self.cache_mtime = {}, 0.0
        except Exception as e:
            log.warning("songs cache unreadable: %s", e)
        return self.cache

    def _cached_index(self) -> Dict[str, Any]:
        c = self._cache()
        return {"books": [b for b in c.get("books") or [] if b.get("songs")], "sets": c.get("sets") or [],
                "source": "cache" if c.get("books") else "none", "at": time.time()}

    def _get(self, params: Optional[Dict[str, Any]] = None) -> Any:
        if time.time() < self.wait_until:
            raise RuntimeError("songs API: waiting out a rate limit")
        r = _client().get(f"{self.base}/api/public/v1/songs", params=params,
                          headers={"Authorization": f"Bearer {self.key}", "Accept": "application/json"})
        if r.status_code == 429:
            self.wait_until = time.time() + float(r.headers.get("Retry-After") or 60)
        if r.status_code in (401, 403, 422, 429):
            raise RuntimeError(f"songs API answered {r.status_code}")  # never the key or the body
        r.raise_for_status()
        return r.json()

    def _index(self) -> Dict[str, Any]:
        if not self.key:
            return self._cached_index()
        try:
            j = self._get()
        except Exception as e:
            log.warning("songs API failed, serving the songs cache: %s", e)
            return self._cached_index()
        order = {"global": 0, "own": 1, "subscribed": 2}
        books = sorted(j.get("songbooks") or [], key=lambda b: order.get(b.get("source"), 3))
        out = [{"id": b.get("id"), "title": b.get("title") or "Пісенник", "source": b.get("source") or "",
                "songs": [{"id": x.get("id"), "no": x.get("number"), "title": x.get("title") or ""}
                          for x in (b.get("songs") or []) if x.get("id")]} for b in books]
        sets = [{"id": t.get("id"), "title": t.get("title") or "Збірка", "date": t.get("scheduled_date"),
                 "items": [{"song": i.get("song_id"), "pos": i.get("position") or 0, "plan": i.get("verse_plan")}
                           for i in sorted(t.get("items") or [], key=lambda i: i.get("position") or 0) if i.get("song_id")]}
                for t in (j.get("sets") or [])]
        return {"books": [b for b in out if b["songs"]], "sets": [t for t in sets if t["items"]], "source": "churchua",
                "at": time.time()}

    def songs_words(self, ids: List[str]) -> List[Dict[str, Any]]:
        ids = [i for i in dict.fromkeys(ids) if re.fullmatch(r"[0-9a-fA-F-]{36}", i)][:50]
        now = time.time()
        with self.lock:
            missing = [i for i in ids if now - self.words.get(i, (0, None))[0] > self.WORDS_TTL]
        if missing and self.key:
            try:
                for k in range(0, len(missing), 50):
                    j = self._get({"ids": ",".join(missing[k:k + 50])})
                    with self.lock:
                        for x in j.get("songs") or []:
                            secs = [{"label": s_.get("label"), "chorus": bool(s_.get("is_chorus")), "lines": s_.get("lines") or []}
                                    for s_ in (x.get("sections") or [])]
                            order = [o.get("section") if isinstance(o, dict) else o for o in (x.get("sung_order") or [])]
                            self.words[x["id"]] = (time.time(), {
                                "id": x["id"], "title": x.get("title") or "", "credit": x.get("credit_line") or x.get("author") or "",
                                "allowed": x.get("lyrics_allowed", True) is not False, "sections": secs,
                                "order": [o for o in order if isinstance(o, int) and 0 <= o < len(secs)]})
            except Exception as e:  # keep what we have (the last good copy)
                log.warning("song words failed: %s", e)
        cw = self._cache().get("words") or {}
        with self.lock:
            return [self.words[i][1] if i in self.words else cw[i] for i in ids if i in self.words or i in cw]


def write_church_json(cfg: Cfg, items: List[Dict[str, Any]], t: datetime, address: str = "") -> None:
    """church.json next to live.json for the bot's morning brief: the next 7 days, sorted by start.
    Written atomically (temp file + os.replace) and only when the list changed; a failed fetch never reaches here,
    so the last good file stays."""
    end = (t + timedelta(days=7)).timestamp()
    out = [{"title": e.get("title") or "", "start": int(e["start"]), "end": int(e["end"]) if e.get("end") else None,
            "place": (e.get("location") or (address if e.get("kind") == "service" else "") or None), "kind": "service" if e.get("kind") == "service" else "event"}
           for e in items if e.get("start") and e["start"] <= end]
    out.sort(key=lambda e: e["start"])
    f = cfg.data / "church.json"
    try:
        old = json.loads(f.read_text(encoding="utf-8")).get("items")
    except Exception:
        old = None
    if old == out:
        return
    tmp = f.with_name(".church.json.tmp")
    tmp.write_text(json.dumps({"updated": int(time.time()), "items": out}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, f)
    log.info("church.json: %d items for the next 7 days", len(out))


# ---------------------------------------------------------------- cameras ----
class Doorbell:
    """The Nest doorbell, only when someone rings. Polls the Starling Home Hub on the home Wi-Fi once a second
    (Starling's own cache: no request to Nest, no battery used); on a press takes one snapshot (the ring's own image
    when Nest has it), and while a screen shows the card refreshes it every 10 s for 30 s at most. Never a stream.
    door.json / door.jpg land in the data folder for the server mirror and the bot."""
    SHOW, LIVE, EVERY = 90, 30, 10   # card on screens for 90 s; snapshots for 30 s after the ring, one per 10 s

    def __init__(self, cfg: Cfg):
        self.cfg, self.key, self.host = cfg, cfg.starling_key, cfg.starling_host
        self.id: Optional[str] = None
        self.name = "Двері"
        self.at = 0.0
        self.snap: Optional[Tuple[bytes, float]] = None
        self.error: Optional[str] = None
        self.wanted_until = 0.0
        self.on_ring = None   # set by Hub: pushes the new state to open screens

    def _get(self, path: str, raw: bool = False, timeout: float = 4.0):
        sep = "&" if "?" in path else "?"
        url = f"http://{self.host}:3080/api/connect/v1{path}{sep}key={self.key}"
        with urllib.request.urlopen(url, timeout=timeout) as r:
            b = r.read()
        return b if raw else json.loads(b)

    @staticmethod
    def _pushed(v: Any) -> Optional[bool]:
        """doorbellPushed wherever the answer puts it ({"properties": {...}} or flat)."""
        if isinstance(v, dict):
            if "doorbellPushed" in v:
                return bool(v["doorbellPushed"])
            for x in v.values():
                r = Doorbell._pushed(x)
                if r is not None:
                    return r
        return None

    def find(self) -> bool:
        st = self._get("/status")
        if not (st.get("apiReady") and st.get("connectedToNest")):
            self.error = "Starling не готовий"; return False
        perms = st.get("permissions") or {}
        if not perms.get("read"):
            self.error = "ключ Starling без права read"; return False
        for d in self._get("/devices").get("devices") or []:
            if d.get("type") != "cam":
                continue
            props = self._get(f"/devices/{d.get('id')}").get("properties") or {}
            if "doorbellPushed" in props:
                self.id, self.name = str(d["id"]), str(d.get("name") or d.get("where") or "Двері")[:40]
                self.error = None if perms.get("camera") else "ключ без права camera: без знімка"
                log.info("doorbell: %s via Starling (snapshots %s)", self.name, "on" if perms.get("camera") else "off")
                return True
        self.error = "дзвінок не знайдено в Starling"; return False

    def snapshot(self, now: float) -> None:
        if self.snap and now - self.snap[1] < self.EVERY:
            return
        try:
            jpg = self._get(f"/devices/{self.id}/snapshot", raw=True, timeout=12)
        except Exception as e:
            log.info("doorbell snapshot: %s", e); return
        if jpg[:2] == b"\xff\xd8":
            self.snap = (jpg, time.time())
            self._files()

    def _files(self) -> None:
        d = self.cfg.data
        try:
            if self.snap:
                tmp = d / ".door.jpg.tmp"; tmp.write_bytes(self.snap[0]); os.replace(tmp, d / "door.jpg")
            tmp = d / ".door.json.tmp"
            tmp.write_text(json.dumps({"at": self.at, "name": self.name, "snap": self.snap[1] if self.snap else None},
                                      ensure_ascii=False))
            os.replace(tmp, d / "door.json")
        except OSError as e:
            log.warning("doorbell files: %s", e)

    def ring(self, now: float) -> None:
        self.at, self.snap = now, None
        log.info("doorbell: ring at %s", self.name)
        self._files()
        if self.on_ring:
            self.on_ring()
        self.snapshot(now)
        if self.on_ring:
            self.on_ring()

    def info(self) -> Optional[Dict[str, Any]]:
        now = time.time()
        if not self.at or now - self.at > self.SHOW:
            return None
        return {"at": self.at, "name": self.name, "snap": self.snap[1] if self.snap else None}

    def run(self) -> None:
        if not self.key:
            return
        was, fails = False, 0
        while True:
            try:
                if not self.id and not self.find():
                    time.sleep(60); continue
                v = self._pushed(self._get(f"/devices/{self.id}/doorbellPushed", timeout=3))
                now = time.time()
                if v and not was and now - self.at > 20:   # one press is true for 5 s; a second ring within 20 s is the same
                    self.ring(now)
                was = bool(v)
                if now - self.at < self.LIVE and now < self.wanted_until:
                    self.snapshot(now)
                fails = 0
                time.sleep(1)
            except Exception as e:
                fails += 1
                if fails in (1, 30) or fails % 600 == 0:
                    log.info("doorbell: Starling not answering (%s)", e)
                if fails > 30:
                    self.id = None
                time.sleep(2 if fails < 30 else 10)


class _TimedErrors(dict):
    """errors[i] = text, remembering when; an old error stops hiding a camera, so screens ask again and it retries."""

    def __init__(self):
        super().__init__()
        self.at: Dict[Any, float] = {}

    def __setitem__(self, k, v):
        self.at[k] = time.time()
        super().__setitem__(k, v)

    def recent(self, k, within: float = 300.0) -> Optional[str]:
        v = self.get(k)
        return v if v and time.time() - self.at.get(k, 0.0) < within else None


def health_line() -> str:
    """Threads, open files, now/peak RSS of this process and the camera ffmpegs (ru_maxrss is bytes on macOS,
    KiB on Linux: the Orange Pi logged "peak RSS 0.1 MB" before 2026-12-18)."""
    import resource, sys
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1048576 if sys.platform == "darwin" else 1024)
    now, fds = None, None
    try:
        now = int(next(l.split()[1] for l in open("/proc/self/status") if l.startswith("VmRSS:"))) / 1024
        fds = len(os.listdir("/proc/self/fd"))
    except (OSError, StopIteration, ValueError):
        pass
    kids = sh_count_children()
    return "threads %d, fds %s, RSS %s MB (peak %.0f), ffmpeg %s" % (
        threading.active_count(), fds if fds is not None else "?", "%.0f" % now if now else "?", peak, kids)


def sh_count_children() -> str:
    try:
        me = str(os.getpid())
        n = sum(1 for d in os.listdir("/proc") if d.isdigit() and open(f"/proc/{d}/stat").read().split(") ")[-1].split()[1] == me)
        return str(n)
    except OSError:
        return "?"


class Cameras:
    """Camera pictures on request, per camera (2026-12-18, owner: "frames, not streams, until you click the camera").

    - A snapshot camera: whoever shows it asks /cam/N.jpg; while it is asked (last 90 s) hubcast takes one snapshot
      about every HUB_CAM_SNAP_SECONDS (30 s): connect, first keyframe, close. Measured on the Orange Pi with Tapo
      stream2: one snapshot = 1.35 CPU-s; a keyframe-only stream = 0.12 CPU-s per second. So above ~11 s between
      pictures a snapshot is cheaper than keeping a stream open.
    - A live camera: the one on the Hub's camera stage asks /cam/N.jpg?live=1; that keeps an ffmpeg session open
      (keyframes only, 1 fps) for 20 s after the last ask, with the motion score.
    - Nothing else wakes a camera: /api/hub polls (TV agent, watchdogs, the Mac widget) no longer do.
    Real live video (full frame rate, sound) stays go2rtc via livelan, on a tap, on the home network.
    """

    LIVE_HOLD = 20.0      # a live camera keeps streaming this long after its last ?live=1 ask
    ASKED_HOLD = 90.0     # a snapshot camera keeps getting fresh pictures this long after its last ask

    def __init__(self, cfg: Cfg):
        self.cfg = cfg
        self.frames: Dict[int, Tuple[bytes, float]] = {}
        self.errors: Dict[int, str] = _TimedErrors()
        self.wanted_until = 0.0          # HUB_CAM_ONESHOT mode only
        self.live_until: Dict[int, float] = {}
        self.asked: Dict[int, float] = {}
        self.snap_fail_until: Dict[int, float] = {}
        self.snap_every = float(os.environ.get("HUB_CAM_SNAP_SECONDS", "30") or 30)
        self.ffmpeg = shutil.which("ffmpeg") or next(
            (p for p in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg") if Path(p).exists()), None)

    def ask(self, i: int, live: bool = False) -> None:
        """Someone shows camera i (the /cam/N.jpg handler)."""
        now = time.time()
        self.asked[i] = now
        if live:
            self.live_until[i] = now + self.LIVE_HOLD

    def is_live(self, i: int) -> bool:
        return time.time() < self.live_until.get(i, 0.0)

    def info(self) -> List[Dict[str, Any]]:
        out = []
        for i, (name, _) in enumerate(self.cfg.cameras):
            f = self.frames.get(i)
            out.append({"i": i, "name": name, "at": f[1] if f else None,
                        "motion": time.time() - self.motion.get(i, 0) < 12,
                        "error": None if f and time.time() - f[1] < 120 else
                        (self.errors.recent(i) or ("немає ffmpeg" if not self.ffmpeg else None))})
        return out

    @staticmethod
    def _relay(url: str, why: Optional[Dict[str, str]] = None) -> Tuple[str, Optional[socket.socket]]:
        """macOS Local Network privacy blocks ffmpeg when launchd starts it, but this Python
        process may reach the LAN. So ffmpeg talks to a one-shot relay on 127.0.0.1 and the
        relay (in this process) talks to the camera. RTSP over TCP uses a single connection."""
        m = re.match(r"(rtsps?://)(.*@)?([^/@:]+)(?::(\d+))?(/.*)?$", url)
        if not m:
            return url, None
        host, port = m.group(3), int(m.group(4) or 554)
        lst = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        lst.bind(("127.0.0.1", 0))
        lst.listen(1)
        lst.settimeout(20)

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
                for x in (a, b):
                    try:
                        x.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        def serve() -> None:
            try:
                local, _ = lst.accept()
            except OSError:
                return
            finally:
                lst.close()
            try:
                remote = socket.create_connection((host, port), timeout=10)
            except OSError as e:
                if why is not None:
                    why["error"] = f"camera {host}:{port}: {e.strerror or e}"
                local.close()
                return
            remote.settimeout(25)
            local.settimeout(25)
            t = threading.Thread(target=pump, args=(remote, local), daemon=True)
            t.start()
            pump(local, remote)
            t.join(5)
            local.close()
            remote.close()

        threading.Thread(target=serve, daemon=True).start()
        lport = lst.getsockname()[1]
        return f"{m.group(1)}{m.group(2) or ''}127.0.0.1:{lport}{m.group(5) or ''}", lst

    def snap_round(self) -> None:
        now = time.time()
        if not (self.cfg.cameras and self.ffmpeg):
            return
        last_ask = max(self.asked.values(), default=0.0)
        if self.frames and now - last_ask > 600:
            self.frames.clear()  # nobody looking for 10 min: drop the pictures
            return
        for i, (_, url) in enumerate(self.cfg.cameras):
            if now - self.asked.get(i, 0.0) > self.ASKED_HOLD or self.is_live(i) or now < self.snap_fail_until.get(i, 0.0):
                continue
            f = self.frames.get(i)
            if f and now - f[1] < self.snap_every:
                continue
            self.grab(i, url)
            if self.frames.get(i) is f:   # no new picture: back off so a dead camera is not dialled every second
                self.snap_fail_until[i] = time.time() + min(300.0, self.snap_every * 2)
            return   # one snapshot per round: the next camera waits a second, CPU stays flat

    def grab(self, i: int, url: str) -> None:
        why: Dict[str, str] = {}
        url, lst = self._relay(url, why)
        cmd = [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp",
               "-timeout", "10000000", "-skip_frame", "nokey", "-i", url,
               "-frames:v", "1", "-an", "-vf", "scale='min(720,iw)':-2", "-q:v", "4", "-f", "image2", "pipe:1"]
        p = None
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 start_new_session=True)
            out, errb = p.communicate(timeout=20)
            if p.returncode == 0 and out[:2] == b"\xff\xd8" and len(out) < 4_000_000:
                self.frames[i] = (out, time.time())
                self.errors.pop(i, None)
            else:
                err = errb.decode(errors="ignore").strip().splitlines()[-1:] or ["no frame"]
                self.errors[i] = why.get("error") or re.sub(r"rtsp://[^@\s]*@", "rtsp://***@", err[0])[:120]
        except subprocess.TimeoutExpired:
            self.errors[i] = why.get("error") or "timeout"
        except OSError as e:
            self.errors[i] = str(e)[:120]
        finally:
            if p is not None and p.poll() is None:
                try:
                    os.killpg(p.pid, 9)
                except OSError:
                    p.kill()
                p.communicate()  # reap: no zombies
            if lst is not None:
                try:
                    lst.close()  # if ffmpeg never connected, free the relay at once
                except OSError:
                    pass

    # CPU (2026-12-18): decode keyframes only (-skip_frame nokey; Tapo stream2 has one every 2 s, so the 1 fps
    # output repeats each for 2 s and motion is judged every 2 s) and never upscale (stream2 is 640×360). About half
    # the ffmpeg CPU per camera, measured with the same command on the kitchen stream.
    # One steady RTSP session per camera while a screen looks (2026-12-14): ffmpeg keeps stream2 open through the
    # in-process relay, writes a JPEG each second to stdout and a 32×18 grey thumbnail to fd 3. The thumbnails give a
    # cheap motion score; the page refreshes faster while something moves. A dropped camera keeps its last frame and
    # reconnects quietly with backoff. Nobody looking for 75 s → the sessions close.
    motion: Dict[int, float] = {}

    def stream(self, i: int, url: str) -> None:
        backoff = 5.0
        while True:
            if not (self.cfg.cameras and self.ffmpeg and self.is_live(i)):
                time.sleep(2)
                continue
            why: Dict[str, str] = {}
            rurl, lst = self._relay(url, why)
            rfd, wfd = os.pipe()
            cmd = [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-filter_threads", "1", "-rtsp_transport", "tcp",
                   "-timeout", "10000000", "-threads", "1", "-skip_frame", "nokey", "-i", rurl, "-an",
                   "-map", "0:v", "-vf", "fps=1,scale='min(720,iw)':-2", "-c:v", "mjpeg", "-q:v", "5", "-f", "image2pipe", "pipe:1",
                   "-map", "0:v", "-vf", "fps=1,scale=32:18,format=gray", "-f", "rawvideo", f"pipe:{wfd}"]
            p = None
            started = time.time()
            try:
                p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     pass_fds=(wfd,), start_new_session=True)
                os.close(wfd); wfd = -1
                prev: List[bytes] = [b""]

                def thumbs() -> None:
                    with os.fdopen(rfd, "rb", buffering=0) as f:
                        buf = b""
                        while True:
                            d = f.read(576 - len(buf))
                            if not d:
                                return
                            buf += d
                            if len(buf) == 576:
                                if len(prev[0]) == 576:
                                    diff = sum(abs(a - b) for a, b in zip(buf, prev[0])) / 576
                                    if diff > 9:
                                        self.motion[i] = time.time()
                                prev[0] = buf
                                buf = b""
                threading.Thread(target=thumbs, daemon=True).start()
                buf = b""
                while p.poll() is None and self.is_live(i):
                    d = p.stdout.read1(65536) if hasattr(p.stdout, "read1") else p.stdout.read(65536)
                    if not d:
                        break
                    buf += d
                    while True:
                        s0 = buf.find(b"\xff\xd8")
                        e0 = buf.find(b"\xff\xd9", s0 + 2) if s0 >= 0 else -1
                        if s0 < 0 or e0 < 0:
                            break
                        jpg = buf[s0:e0 + 2]
                        buf = buf[e0 + 2:]
                        if len(jpg) < 4_000_000:
                            self.frames[i] = (jpg, time.time())
                            self.errors.pop(i, None)
                            backoff = 5.0
                    if len(buf) > 8_000_000:
                        buf = b""
                if i in self.frames and time.time() - self.frames[i][1] > 30:
                    self.errors[i] = why.get("error") or "немає кадрів"
            except Exception as e:
                self.errors[i] = why.get("error") or str(e)[:120]
            finally:
                if wfd >= 0:
                    os.close(wfd)
                if p is not None:
                    if p.poll() is None:
                        try:
                            os.killpg(p.pid, 15)
                            p.wait(3)
                        except Exception:
                            try:
                                os.killpg(p.pid, 9)
                            except OSError:
                                pass
                    try:
                        p.communicate(timeout=3)
                    except Exception:
                        pass
                if lst is not None:
                    try:
                        lst.close()
                    except OSError:
                        pass
            if self.is_live(i):   # dropped while wanted: wait, then reconnect
                if time.time() - started > 120:
                    backoff = 5.0
                time.sleep(backoff)
                backoff = min(60.0, backoff * 2)

    def run(self) -> None:
        if os.environ.get("HUB_CAM_ONESHOT") != "1":
            for i, (_, url) in enumerate(self.cfg.cameras):
                threading.Thread(target=self.stream, args=(i, url), daemon=True, name=f"cam{i}").start()
            while True:   # snapshots: one at a time, only for cameras someone shows and that are not streaming
                try:
                    self.snap_round()
                except Exception as e:  # never let the camera thread die
                    log.warning("cameras: %s", e)
                time.sleep(1)
        while True:  # one thread, one grab at a time: grabs never overlap
            try:
                if self.cfg.cameras and self.ffmpeg and time.time() - max(self.asked.values(), default=0.0) < self.ASKED_HOLD:
                    for i, (_, url) in enumerate(self.cfg.cameras):
                        self.grab(i, url)
                elif self.frames and time.time() - max(self.asked.values(), default=0.0) > 600:
                    self.frames.clear()  # nobody looking for 10 min: drop the pictures
            except Exception as e:  # never let the camera thread die
                log.warning("cameras: %s", e)
            time.sleep(self.cfg.cam_seconds)


class ServerShare:
    """One source for the outside data (weather + air, church events): the server's page fetches them, and the
    Mac's hubcast takes them from there in one small request every 4 min instead of calling the same APIs again.
    Only on the Mac (it knows the server's address); if the server can't be reached or its value is stale, the
    Mac fetches by itself as before, so the Hub keeps working when the server is away."""

    def __init__(self) -> None:
        self.lock, self.at, self.value = threading.Lock(), 0.0, None
        try:
            host = (HERE / "cloud" / "web_host.txt").read_text().strip()
            key = (HERE / "server_web_token.txt").read_text().strip()
            self.url = f"https://{host}/api/hub?k={urllib_quote(key)}" if host and key else ""
        except OSError:
            self.url = ""

    def get(self, field: str) -> Any:
        if not self.url:
            raise LookupError("no server")
        with self.lock:
            if self.value is None or time.time() - self.at > 240:
                import urllib.request
                with urllib.request.urlopen(self.url, timeout=10) as r:
                    self.value, self.at = json.loads(r.read()), time.time()
        v = (self.value or {}).get(field)
        if not v or (isinstance(v, dict) and (v.get("stale") or v.get("error"))):
            raise LookupError(f"server has no fresh {field}")
        return v


SHARE = ServerShare()


def shared(field: str, direct):
    """The server's copy when it is fresh, else our own fetch."""
    def fn():
        try:
            return SHARE.get(field)
        except Exception as e:
            log.debug("%s from the server: %s; fetching here", field, e)
            return direct()
    return fn


# ------------------------------------------------------------------ state ----
class Hub:
    def __init__(self, cfg: Cfg):
        self.cfg = cfg
        self.weather = Cached(600, shared("weather", lambda: fetch_weather(cfg)), "weather")
        self.songs = ChurchSongs(cfg)
        self.church = Cached(300, shared("church", lambda: fetch_church(cfg)), "church")  # Church UA every 5 min (was 15)
        self.cams = Cameras(cfg)
        self.door = Doorbell(cfg)
        self.door.on_ring = lambda: self.bump("door")
        self.timers = Timers(HERE / ".state" / "timers.json")
        self.church_screen = ChurchScreen(cfg)
        self.cast_state: Dict[str, Any] = {}
        self._good: Dict[str, Tuple[float, Dict[str, Any]]] = {}  # name -> (mtime, last good value)
        self._payload: Dict[bool, Tuple[float, bytes, bytes]] = {}
        self._payload_lock = threading.Lock()
        self._page: Tuple[float, bytes, bytes] = (0.0, b"", b"")
        # Pushed updates: the version goes up whenever live.json or schedule.json lands; streams wait on it.
        self.version = 0
        self.changed = threading.Condition()
        self.streams = 0
        self.stream_gen: Dict[str, int] = {}   # screen id → newest live stream; older ones close

    def bump(self, why: str = "") -> None:
        """New data on disk: drop the cached payload and wake every open stream."""
        with self._payload_lock:
            self._payload.clear()
        with self.changed:
            self.version += 1
            self.changed.notify_all()

    def watch(self) -> None:
        """Wakes within ~0.1 s of the mirror replacing live.json or schedule.json. kqueue on the folder (the mirror
        swaps files in with os.replace, so a watch on the old file would go deaf); a 1 s stat loop if kqueue fails."""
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
        kq = fd = None
        try:
            import select
            kq = select.kqueue()
            fd = os.open(str(self.cfg.data), os.O_RDONLY)
            ev = select.kevent(fd, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                               fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_ATTRIB)
            kq.control([ev], 0, 0)
            log.info("watching %s for new data (kqueue)", self.cfg.data)
        except Exception as e:  # not macOS/BSD, or no access: poll
            log.info("file watch unavailable (%s); checking every second", e)
            kq = None
        while True:
            try:
                if kq is not None:
                    kq.control(None, 4, 5.0)   # returns on any change in the folder, or after 5 s
                    time.sleep(0.05)           # let a burst of renames settle
                else:
                    time.sleep(1.0)
                cur = stamp()
                if cur != last:
                    last = cur
                    self.bump()
            except Exception as e:
                log.warning("watch: %s", e)
                time.sleep(2)

    def _json(self, name: str) -> Dict[str, Any]:
        """Re-reads only when the file changed; a missing or half-written file keeps the last good value."""
        f = self.cfg.data / name
        old = self._good.get(name)
        try:
            mt = f.stat().st_mtime_ns
            if old and old[0] == mt:
                return old[1]
            v = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(v, dict):
                raise ValueError("not an object")
            # A mirror that resends an older copy (reconnect, restore) never moves the screens back in time.
            ow, nw = (_num(old[1].get("written")) if old else None), _num(v.get("written"))
            if ow and nw and nw < ow - 1:
                log.info("%s is older than the copy on screen (%.0f s); keeping the newer one", name, ow - nw)
                self._good[name] = (mt, old[1])
                return old[1]
            self._good[name] = (mt, v)
            return v
        except (OSError, ValueError) as e:
            if old:
                log.debug("%s unreadable (%s); keeping last good", name, e)
                return old[1]
            return {}

    def mark_stations(self, now: Optional[float] = None) -> bool:
        """A Hub client is reading the page data and the page shows the station chips: tell anker_reader.py to
        stream live values (stations_wanted.local.json, by "hub"; anker_wanted.py keeps it to one write per 10 s)."""
        try:
            units = (self.live().get("stations") or {}).get("units") or []
        except Exception:
            return False
        if not units:
            return False
        try:
            import anker_wanted
            return anker_wanted.mark(self.cfg.data, "hub", local=True, now=now)
        except Exception as e:
            log.debug("stations mark: %s", e)
            return False

    def payload_bytes(self, tv: bool = False) -> Tuple[bytes, bytes]:
        """JSON and its gzip, built at most once every 3 s however many clients poll."""
        now = time.time()
        self.cams.wanted_until = now + 75   # read only by the server's RemoteCams and HUB_CAM_ONESHOT: home cameras wait for /cam asks
        self.mark_stations(now)
        at, raw, gz = self._payload.get(tv, (0.0, b"", b""))
        if now - at < 3 and raw:
            return raw, gz
        with self._payload_lock:
            at, raw, gz = self._payload.get(tv, (0.0, b"", b""))
            if time.time() - at < 3 and raw:
                return raw, gz
            d = self.payload()
            if tv:
                d["details"] = details_view(self.cfg.data / "history.db", self.live(), d["now"])
            raw = json.dumps(d, ensure_ascii=False, default=str, separators=(",", ":")).encode()
            gz = gzip.compress(raw, 5)
            self._payload[tv] = (time.time(), raw, gz)
            return raw, gz

    def page(self) -> Tuple[bytes, bytes]:
        f = hub_file()
        mt = f.stat().st_mtime
        if mt != self._page[0]:
            raw = f.read_bytes()
            self._page = (mt, raw, gzip.compress(raw, 6))
        return self._page[1], self._page[2]

    def live(self) -> Dict[str, Any]:
        return self._json("live.json")

    def want_cast(self, live: Optional[Dict[str, Any]] = None) -> bool:
        mode = self.cfg.mode
        if mode == "off":
            return False
        live = live if live is not None else self.live()
        alert = self.alerting(live)
        if mode == "alerts":
            return alert
        if self.cfg.night == "off" and in_quiet(self.cfg.quiet) and not alert:
            return False
        return True

    def alerting(self, live: Dict[str, Any]) -> bool:
        if grid_state(live) == "off" or air_view(live)["active"]:
            return True
        return schedule_view(self._json("schedule.json"), now_local(), self.cfg.city)["mine_emergency"]

    def payload(self) -> Dict[str, Any]:
        now, t = time.time(), now_local()
        live = self.live()
        self.cams.wanted_until = now + 75   # see payload_bytes
        self.door.wanted_until = now + 15
        return {
            "now": now, "tz": "Europe/Kyiv", "night": in_quiet(self.cfg.quiet, t),
            "power": dict(power_view(live, now), time_left_smoothed=time_left_view(
                self.cfg.data / "history.db", live, now, float(os.getenv("BATTERY_EMPTY_PERCENT", "10") or 10))),
            "air": air_view(live),
            "schedule": dict(schedule_view(self._json("schedule.json"), t, self.cfg.city), queue=self.cfg.queue),
            "history": merge_series(history_view(self.cfg.data / "history.db", now), live),
            "charge": charge_view(live),
            "weather": self.weather.get(), "church": self.church.get(),
            "cams": self.cams.info(), "cam_seconds": self.cfg.cam_seconds,
            "door": self.door.info(),
            # The bot's smart extras, passed through as they are (each absent or null until the bot writes it).
            "smart": {k: live.get(k) for k in ("morning_brief", "readiness", "battery_health", "appliance_hint",
                                                "schedule_accuracy", "status_text", "runtime_learned", "soc_forecast",
                                                "outage_forecast", "runner", "house_off")}
                     | {"charging_check": (live.get("charge") or {}).get("charging_check")},
            "charge_text": {k: (live.get("charge") or {}).get(k) for k in ("status_text", "reason_text")},
            # «Зарядити зараз» (the bot's time-limited request, charge_now.py) and the grid-cap preset: as the bot wrote them.
            "charge_now": live.get("charge_now") if isinstance(live.get("charge_now"), dict) else None,
            "grid_preset": live.get("grid_preset") if isinstance(live.get("grid_preset"), dict) else None,
            "hold": live.get("hold") if isinstance(live.get("hold"), dict) else None,
            "peaks": peaks_view(self._json("peaks.json")),   # grid-current peaks per minute (bot's 5 s reads), compact   # F56 hold: the bot holds charge orders
            # safeguards 2026-12-17: standby / near shutdown / outside change alerts and the +5 A step status
            "safety": live.get("safety") if isinstance(live.get("safety"), dict) else None,
            # The page's own version: an open screen reloads itself when hub.html changes (new design in ~30 s).
            "page_v": int(hub_file().stat().st_mtime),
            "release": release_version(),
            "played": self.cast_state.get("played"),
            "timers": self.timers.view(now),
            "church_screen": self.church_screen.get(),
        }


# ------------------------------------------------------------------- http ----
_SEEN: Dict[Tuple[str, str], float] = {}
# The receiver page's heartbeat (/api/alive, once a minute): when it last came and what it said. Read by the Mac's
# supervisor (Supervisor.alive_check) to tell a page that is really on screen and working from a stale Cast status.
_ALIVE: Dict[str, Any] = {}


def peaks_view(pk: Dict[str, Any], now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """peaks.json (rows [minute_ts, peak_amps, second_of_peak, peak_kva, avg_amps, peak_kw_est], 24 h, + now) for the
    Hub, small: 24 h as one peak-amps list per minute from t0 (null where no minute), the last 2 h in full (6 values;
    peak_kw_est null when the power factor is unknown or the row is older), "now" (with pf) when fresh, and the
    24 h top peak with its kW estimate."""
    rows = pk.get("rows") if isinstance(pk, dict) else None
    if not isinstance(rows, list) or not rows:
        return None
    now = now or time.time()
    good = sorted((r for r in rows if isinstance(r, list) and len(r) >= 5 and isinstance(r[0], (int, float))
                   and now - 86400 - 60 <= r[0] <= now + 120), key=lambda r: r[0])
    if not good:
        return None
    t0 = int(good[0][0]) // 60 * 60
    a: List[Optional[float]] = [None] * ((int(good[-1][0]) // 60 * 60 - t0) // 60 + 1)
    for r in good:
        i = (int(r[0]) // 60 * 60 - t0) // 60
        if 0 <= i < len(a) and isinstance(r[1], (int, float)):
            a[i] = round(max(a[i] or 0.0, float(r[1])), 1)
    kw = lambda r: r[5] if len(r) > 5 and isinstance(r[5], (int, float)) else None   # noqa: E731
    rec = [[int(r[0]), r[1], r[2], r[3], r[4], kw(r)] for r in good if r[0] >= now - 7200 - 60]
    top = max((r for r in good if isinstance(r[1], (int, float))), key=lambda r: r[1], default=None)
    n = pk.get("now") if isinstance(pk.get("now"), dict) else None
    fresh = n if n and isinstance(n.get("at"), (int, float)) and now - n["at"] < 180 else None
    return {"t0": t0, "a": a, "rec": rec,
            "now": {k: fresh.get(k) for k in ("amps", "kva", "volts", "at", "pf")} if fresh else None,
            "max24": max((x for x in a if x is not None), default=None),
            "max24kw": kw(top) if top else None}


def stream_event(raw: bytes, last: Optional[Dict[str, Any]], n: int) -> bytes:
    """One SSE event for the Hub stream. With the previous payload (a page that merges deltas), only the top-level keys
    that changed go out as «hubd» {"set": {...}, "sub": {key: {field: ...}}, "del": [...]}; an object present before
    and now sends only its changed fields (one level down). A fraction of the full 20 KB on a usual push. A
    full «hub» goes out first, every 20th event (a safety net), and when most of it changed anyway."""
    if last is not None and n % 20:
        try:
            cur = json.loads(raw)
        except ValueError:
            cur = None
        if isinstance(cur, dict):
            ch: Dict[str, Any] = {}
            sub: Dict[str, Dict[str, Any]] = {}   # objects in both: only their changed fields (peaks.now ticks, 'a' stays)
            for k, v in cur.items():
                old = last.get(k, _MISSING)
                if old == v:
                    continue
                if isinstance(v, dict) and isinstance(old, dict) and not [x for x in old if x not in v]:
                    sub[k] = {x: y for x, y in v.items() if old.get(x, _MISSING) != y}
                else:
                    ch[k] = v
            gone = [k for k in last if k not in cur]
            body = json.dumps({"set": ch, "sub": sub, "del": gone}, ensure_ascii=False, separators=(",", ":")).encode()
            if len(body) < len(raw) * 0.6:
                return b"event: hubd\ndata: " + body + b"\n\n"
    return b"event: hub\ndata: " + raw + b"\n\n"


_MISSING = object()


def write_request(folder: Path, name: str, body: Dict[str, Any]) -> None:
    """A request file for the bot's inbox, written like the widget writes it: a temp file, then one rename."""
    tmp = folder / f".{name}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(body, ensure_ascii=False))
    os.replace(tmp, folder / name)


def charge_request(folder: Path, a: Dict[str, Any]) -> Dict[str, Any]:
    """The Hub's «Зарядити зараз»: only the bot's time-limited request (or its cancel) — never an inverter write.
    The bot's controller decides; its answer comes back in live.json charge_now."""
    import uuid
    op = str(a.get("op") or "")
    if op == "start":
        try:
            minutes = int(a.get("minutes") or 30)
        except (TypeError, ValueError):
            return {"ok": False, "error": "bad minutes"}
        if not 5 <= minutes <= 120:
            return {"ok": False, "error": "bad minutes"}
        rid = uuid.uuid4().hex
        write_request(folder, "charge_now.request", {"id": rid, "minutes": minutes, "source": "hub"})
        log.info("charge now: requested %d min from the Hub (%s)", minutes, rid[:8])
        return {"ok": True, "op": op, "id": rid, "minutes": minutes, "at": time.time()}
    if op == "cancel":
        rid = uuid.uuid4().hex
        body = {"id": rid, "source": "hub"}
        if a.get("request_id"):
            body["request_id"] = str(a["request_id"])[:64]
        write_request(folder, "charge_now_cancel.request", body)
        log.info("charge now: cancel from the Hub (%s)", rid[:8])
        return {"ok": True, "op": op, "id": rid, "at": time.time()}
    return {"ok": False, "error": "bad op"}


def livelan(folder: Path, method: str, path: str, body: Optional[bytes] = None, ctype: str = "", timeout: float = 3) -> Any:
    """One call to livelan on this Mac (LIVELAN_PORT, default 8792) with its token, which never leaves the Mac."""
    try:
        tok = (folder / "livelan_token.txt").read_text().strip()
    except OSError:
        tok = ""
    h = {"X-Live-Token": tok}
    if ctype:
        h["Content-Type"] = ctype
    return _client().request(method, livelan_base(folder) + path, headers=h, content=body, timeout=timeout)


def livelan_base(folder: Path) -> str:
    """livelan from this Mac: the port of .env LIVELAN_URL (or LIVELAN_PORT), on loopback, since livelan binds every
    interface and runs on this same Mac: no mDNS lookup per second, and it keeps working when the Mac moves between
    cable and Wi-Fi. LIVELAN_LOCAL overrides the whole base when livelan ever runs elsewhere."""
    env = dict(read_env(folder / ".env"), **{k: v for k, v in os.environ.items() if k.startswith("LIVELAN_")})
    if env.get("LIVELAN_LOCAL"):
        return env["LIVELAN_LOCAL"].rstrip("/")
    port = env.get("LIVELAN_PORT") or ""
    if not port and env.get("LIVELAN_URL"):
        try:
            port = str(urlparse(env["LIVELAN_URL"]).port or "")
        except ValueError:
            port = ""
    return "http://127.0.0.1:%d" % int(port or 8792)


def lan_candidates(sdp: str) -> str:
    """Only home-network ICE candidates in go2rtc's answer (the Mac has cable .61 and Wi-Fi .250, plus link-local,
    VPN and IPv6 ones the Hub cannot reach): the Hub tries the reachable ones first. Unchanged if none would remain."""
    import ipaddress
    lines = sdp.split("\r\n") if "\r\n" in sdp else sdp.split("\n")
    def home(l: str) -> bool:
        p = l.split()
        try:
            ip = ipaddress.ip_address(p[4])
        except (IndexError, ValueError):
            return False
        return ip.version == 4 and ip.is_private and not ip.is_link_local and not ip.is_loopback and not str(ip).startswith("100.")
    cands = [l for l in lines if l.startswith("a=candidate:")]
    if not cands or not any(home(l) for l in cands):
        return sdp
    sep = "\r\n" if "\r\n" in sdp else "\n"
    return sep.join(l for l in lines if not l.startswith("a=candidate:") or home(l))


LIVE_KEYS = ("source", "at", "age_s", "soc", "battery_w", "grid_w", "grid_v", "grid_hz", "load_w", "pv_w",
             "batt_v", "batt_a", "verified", "live", "reason")


def live_snapshot(folder: Path) -> Optional[Dict[str, Any]]:
    r = livelan(folder, "GET", "/live/energy")
    j = r.json() if r.status_code == 200 else None
    return {k: j.get(k) for k in LIVE_KEYS} if isinstance(j, dict) else None


_CAMS: Dict[str, Any] = {"at": 0.0, "list": []}


def live_cams(folder: Path) -> list:
    """The cameras the Hub may stream live: Tapo only (never the doorbell, which livelan never lists anyway),
    the SD stream when there is one (the Hub's screen is 1024x600). Cached a minute."""
    if time.time() - _CAMS["at"] < 60:
        return _CAMS["list"]
    out = []
    try:
        r = livelan(folder, "GET", "/live/cams")
        j = r.json() if r.status_code == 200 else {}
        if j.get("go2rtc"):
            for c in j.get("cams") or []:
                st = str(c.get("stream") or "")
                if st.startswith("tapo_") and "door" not in st:
                    out.append({"i": c.get("i"), "name": c.get("name"), "stream": c.get("sd") or st})
    except Exception:
        out = []
    _CAMS.update(at=time.time(), list=out)
    return out


def cam_request(folder: Path, a: Dict[str, Any]) -> Dict[str, Any]:
    """Live camera for the Hub: the WebRTC offer goes through this Mac to go2rtc (via livelan); the video and sound
    then flow straight over the home Wi-Fi (no http:// fetch from the https page, so no mixed content)."""
    op = str(a.get("op") or "")
    if op == "list":
        return {"op": "list", "cams": live_cams(folder)}
    if op == "offer":
        cams = live_cams(folder)
        c = next((x for x in cams if str(x["i"]) == str(a.get("i"))), None)
        sdp = str(a.get("sdp") or "")
        if c is None:
            return {"op": "offer", "id": a.get("id"), "error": "no live stream"}
        if not sdp.startswith("v=0") or len(sdp) > 20000:
            return {"op": "offer", "id": a.get("id"), "error": "bad offer"}
        from urllib.parse import quote as _q
        r = livelan(folder, "POST", "/live/go2rtc/api/webrtc?src=" + _q(c["stream"]),
                    json.dumps({"type": "offer", "sdp": sdp}).encode(), "application/json", timeout=10)
        try:
            j = r.json()
        except Exception:
            j = {}
        if r.status_code not in (200, 201) or not str(j.get("sdp") or "").startswith("v=0"):
            log.info("live camera %s: no answer (%s)", c["stream"], r.status_code)
            return {"op": "offer", "id": a.get("id"), "error": "camera did not answer"}
        log.info("live camera %s: on (Hub)", c["stream"])
        return {"op": "offer", "id": a.get("id"), "sdp": lan_candidates(j["sdp"])}
    return {"op": op, "error": "bad op"}


class LiveEnergy:
    """Second-by-second inverter numbers for the Hub's energy page, from livelan (the one logger reader; its token
    stays on this Mac). Runs only while the page asks (it renews every 10 s), then stops by itself."""

    def __init__(self, folder: Path, send: Any):
        self.folder, self.send, self.until, self.thread = folder, send, 0.0, None
        self.sent, self.fails = 0, 0

    def want(self, on: bool) -> None:
        self.until = time.time() + 20 if on else 0.0
        if on and (self.thread is None or not self.thread.is_alive()):
            self.thread = threading.Thread(target=self._run, name="live-energy", daemon=True)
            self.thread.start()

    def _run(self) -> None:
        log.info("live energy: on")
        while time.time() < self.until:
            t0 = time.time()
            try:
                j = live_snapshot(self.folder)
                if j is not None:
                    self.send({"live": j})
                    self.sent, self.fails = self.sent + 1, 0
                else:
                    self.fails += 1
            except Exception:
                self.fails += 1
            if self.fails >= 5:   # livelan not running: tell the page once, then retry slowly
                try:
                    self.send({"live": {"source": "none"}})
                except Exception:
                    pass
                time.sleep(10)
                self.fails = 0
                continue
            time.sleep(max(0.2, 1.0 - (time.time() - t0)))
        log.info("live energy: off (%d updates)", self.sent)
_STARTED = time.time()


def make_handler(hub: Hub, key: str):
    class H(BaseHTTPRequestHandler):
        server_version = "hubcast"
        timeout = 10  # per-socket: a stuck client cannot hold a thread

        def log_message(self, *a):  # quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str, extra: Optional[Dict[str, str]] = None,
                  gz: Optional[bytes] = None):
            if gz is not None and "gzip" in (self.headers.get("Accept-Encoding") or ""):
                body, extra = gz, dict(extra or {}, **{"Content-Encoding": "gzip"})
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, socket.timeout):
                pass

        def _stream(self, tv: bool) -> None:
            """Server-Sent Events: the full payload as soon as new data lands, and at least every 30 s (clock-driven
            parts: weather, church, cameras). A comment every 15 s keeps the connection alive. At most 6 at once."""
            qs = parse_qs(urlparse(self.path).query)
            cid = ((qs.get("c") or [""])[0])[:24]
            deltas = (qs.get("d") or [""])[0] == "1"   # the page merges «hubd» events: only the keys that changed
            with hub.changed:
                gen = hub.stream_gen.get(cid, 0) + 1 if cid else 0
                if cid:
                    hub.stream_gen[cid] = gen      # an older stream of this screen ends at its next wake-up
                    hub.changed.notify_all()
            if hub.streams >= 6:
                return self._send(503, b"busy", "text/plain")
            hub.streams += 1
            log.info("live stream opened by %s%s (%d open)", self.client_address[0], f" screen {cid}" if cid else "", hub.streams)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                self.connection.settimeout(60)
                self.wfile.write(b"retry: 3000\n\n")
                seen, sent_at, last, n_sent = -1, 0.0, None, 0
                while True:
                    with hub.changed:
                        if hub.version == seen and time.time() - sent_at < 30:
                            hub.changed.wait(15)
                        if cid and hub.stream_gen.get(cid) != gen:
                            break
                    if hub.version != seen or time.time() - sent_at >= 30:
                        seen = hub.version
                        raw, _ = hub.payload_bytes(tv=tv)
                        self.wfile.write(stream_event(raw, last if deltas else None, n_sent))
                        if deltas:
                            try:
                                last = json.loads(raw)
                            except ValueError:
                                last = None
                        n_sent += 1
                        sent_at = time.time()
                    else:
                        self.wfile.write(b": ka\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
                pass
            finally:
                hub.streams -= 1
                self.close_connection = True

        def _refuse(self):
            self._send(405, b"method not allowed", "text/plain")

        do_PUT = do_DELETE = do_PATCH = _refuse

        def do_POST(self):
            """Only the Hub page's own actions (timers for now): key in the address, a small JSON body."""
            u = urlparse(self.path)
            if len(self.path) > 2048 or not secrets.compare_digest((parse_qs(u.query).get("k") or [""])[0], key):
                return self._send(403, b"forbidden", "text/plain")
            if u.path == "/api/cam":
                if getattr(hub, "sup", None) is None:
                    return self._send(503, b'{"error": "only at home"}', "application/json")
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if not 0 < n <= 24000:
                        return self._send(413, b"too big", "text/plain")
                    a = json.loads(self.rfile.read(n))
                    assert isinstance(a, dict)
                except Exception:
                    return self._send(400, b"bad request", "text/plain")
                try:
                    out = cam_request(hub.cfg.folder, a)
                except Exception:
                    out = {"error": "livelan unavailable"}
                return self._send(200, json.dumps(out).encode(), "application/json", {"Cache-Control": "no-store"})
            if u.path == "/api/charge":
                if getattr(hub, "sup", None) is None:   # only the Mac (where the bot reads its inbox) takes requests
                    return self._send(503, b'{"ok": false, "error": "only at home"}', "application/json")
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if not 0 < n <= 512:
                        return self._send(413, b"too big", "text/plain")
                    a = json.loads(self.rfile.read(n))
                    assert isinstance(a, dict)
                except Exception:
                    return self._send(400, b"bad request", "text/plain")
                out = charge_request(hub.cfg.folder, a)
                return self._send(200 if out.get("ok") else 400, json.dumps(out).encode(), "application/json")
            if u.path != "/api/timers":
                return self._refuse()
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 < n <= 2048:
                    return self._send(413, b"too big", "text/plain")
                a = json.loads(self.rfile.read(n))
                assert isinstance(a, dict)
            except Exception:
                return self._send(400, b"bad request", "text/plain")
            ok = hub.timers.act(a, time.time())
            hub.bump("timers")
            raw = json.dumps({"ok": ok, "timers": hub.timers.view(time.time())}, ensure_ascii=False).encode()
            return self._send(200 if ok else 409, raw, "application/json; charset=utf-8")

        def do_GET(self):
            if len(self.path) > 2048:
                return self._send(414, b"too long", "text/plain")
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path.startswith("/radio/") and re.fullmatch(r"/radio/[a-z0-9_]{1,32}\.png", u.path):   # station logos (public)
                f = HERE / "radio" / "logos" / u.path.rsplit("/", 1)[1]
                if f.is_file():
                    return self._send(200, f.read_bytes(), "image/png", {"Cache-Control": "public, max-age=604800"})
                return self._send(404, b"", "image/png")
            if u.path == "/radio/stations.json":
                f = HERE / "radio" / "stations.json"
                return self._send(200, f.read_bytes() if f.is_file() else b"[]", "application/json; charset=utf-8")
            if u.path == "/cast/silence.mp3":   # the keep-awake track (public: 120 s of digital silence, 8 kbps)
                return self._send(200, SILENCE_MP3, "audio/mpeg", {"Cache-Control": "public, max-age=86400"})
            if u.path == "/cast/receiver.html":   # our Cast receiver: the page only, its key comes in a Cast message
                raw, gz = hub.page()
                return self._send(200, raw, "text/html; charset=utf-8", {"Cache-Control": "no-cache"}, gz=gz)
            if not secrets.compare_digest((q.get("k") or [""])[0], key):
                return self._send(403, b"forbidden", "text/plain")
            ip = self.client_address[0]
            if ip != "127.0.0.1" and time.time() - _SEEN.get((ip, u.path), 0) > 300:  # who is reading, once per 5 min
                _SEEN[(ip, u.path)] = time.time()
                log.info("client %s: %s", ip, u.path)
            if u.path in ("/", "/index.html"):
                raw, gz = hub.page()
                return self._send(200, raw, "text/html; charset=utf-8", gz=gz)
            if u.path == "/api/hub":
                raw, gz = hub.payload_bytes(tv=(q.get("tv") or [""])[0] == "1")
                tag = '"%x"' % (zlib.crc32(raw) & 0xFFFFFFFF)
                if self.headers.get("If-None-Match") == tag:
                    return self._send(304, b"", "application/json", {"ETag": tag})
                return self._send(200, raw, "application/json; charset=utf-8", {"ETag": tag}, gz=gz)
            if u.path == "/status":
                return self._send(200, status_page(hub, key), "text/html; charset=utf-8")
            if u.path == "/api/live":   # one live-energy snapshot for a page this Mac serves itself (keyed; Mac only)
                if not secrets.compare_digest((q.get("k") or [""])[0], key):
                    return self._send(403, b"forbidden", "text/plain")
                j = None
                if getattr(hub, "sup", None) is not None:
                    try:
                        j = live_snapshot(hub.cfg.folder)
                    except Exception:
                        j = None
                return self._send(200, json.dumps(j or {"source": "none"}).encode(), "application/json",
                                  {"Cache-Control": "no-store"})
            if u.path == "/api/alive":   # heartbeat in (from the page), or the last one out (?q=1, for the Mac)
                if (q.get("q") or [""])[0] == "1":
                    at = _ALIVE.get("at")
                    raw = json.dumps({"age": round(time.time() - at) if at else None, "ok": _ALIVE.get("ok"),
                                      "w": _ALIVE.get("w"), "h": _ALIVE.get("h"), "cv": _ALIVE.get("cv"),
                                      "up": round(time.time() - _STARTED)}).encode()
                    return self._send(200, raw, "application/json", {"Cache-Control": "no-store"})
                def _int(name: str) -> Optional[int]:
                    try:
                        return int((q.get(name) or [""])[0])
                    except ValueError:
                        return None
                cv = (q.get("cv") or ["-"])[0][:1]   # receiver visibility: v(isible) / n(otvisible) / u(nknown) / -
                _ALIVE.update(at=time.time(), ok=_int("ok"), h=_int("h"), w=_int("w"), cv=cv if cv in "vnu-" else "?")
                return self._send(204, b"", "text/plain")
            if u.path == "/api/tap":  # touch probe: does a tap on the cast page reach it? (one line per 2 s at most)
                if time.time() - _SEEN.get(("tap", ip), 0) > 2:
                    _SEEN[("tap", ip)] = time.time()
                    log.info("hub tap from %s on %s", ip, re.sub(r"[^\w.\-]", "", (q.get("on") or ["?"])[0])[:40])
                return self._send(204, b"", "text/plain")
            if u.path == "/api/music/selftest" and ip == "127.0.0.1":   # quiet speaker check, from this Mac only
                sup = getattr(hub, "sup", None)
                if sup is None:
                    return self._send(503, b"no music", "text/plain")
                mu = sup._music()
                if (q.get("go") or [""])[0] == "1":
                    if mu.selftest.get("running"):
                        return self._send(409, b"running", "text/plain")
                    mu.selftest = {"running": True, "at": time.time()}
                    tgt = (q.get("target") or [""])[0][:64]
                    threading.Thread(target=mu.run_selftest, args=(tgt,), daemon=True, name="music-selftest").start()
                return self._send(200, json.dumps(mu.selftest, ensure_ascii=False).encode(), "application/json; charset=utf-8")
            if u.path == "/api/songs":
                v = hub.songs.index.get() or {"books": [], "sets": []}
                return self._send(200, json.dumps(v, ensure_ascii=False).encode(), "application/json; charset=utf-8")
            if u.path == "/api/songs/words":
                ids = ((q.get("ids") or [""])[0]).split(",")
                v = {"songs": hub.songs.songs_words(ids)}
                return self._send(200, json.dumps(v, ensure_ascii=False).encode(), "application/json; charset=utf-8")
            if u.path == "/api/hub/stream":
                return self._stream((q.get("tv") or [""])[0] == "1")
            if u.path == "/door.jpg":   # the doorbell's latest ring snapshot (only around a ring)
                f = hub.door.snap if hub.door.info() else None
                return self._send(200, f[0], "image/jpeg", {"Cache-Control": "no-store"}) if f else self._send(404, b"", "image/jpeg")
            m = re.fullmatch(r"/cam/(\d+)\.jpg", u.path)
            if m:
                ask = getattr(hub.cams, "ask", None)
                if ask:
                    ask(int(m.group(1)), live=(q.get("live") or [""])[0] == "1")
                f = hub.cams.frames.get(int(m.group(1)))
                if f:
                    return self._send(200, f[0], "image/jpeg")
                return self._send(404, b"no frame", "text/plain")
            return self._send(404, b"not found", "text/plain")

    return H


# ------------------------------------------------------------------- cast ----
def lan_ip(towards: Optional[str]) -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((towards or "8.8.8.8", 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


class Supervisor:
    """Keeps DashCast showing our page while the Hub is idle."""

    SHORT_RUN = 240  # a cast closed sooner than this was probably closed by a person

    def __init__(self, hub: Hub, key: str):
        self.hub, self.key = hub, key
        hub.sup = self   # the web handler reaches the music through this (the speaker self-test)
        self.cast = None
        self.dash = None
        self.rx = None
        self.rx_at = 0.0
        self.key_at = 0.0   # last hello to our receiver (it answers on the newest sender only)
        self.music: Optional[Music] = None
        self.browser = None
        self.ours_since: Optional[float] = None
        self.hold_until = 0.0
        self.fails = 0
        self.page_mt: Optional[float] = None  # hub.html's mtime when we last loaded it on the Hub
        # Sharing the screen: the Hub shows one app at a time, so we step aside for anything else and come back
        # as soon as it is over. Status pushes from the Hub wake the loop at once instead of the 15 s poll.
        self.wake = threading.Event()
        self.seen: Tuple[Any, str] = (None, "")
        self.yielded_to: Optional[str] = None   # the app that took the screen from us
        self.other_ended: Optional[float] = None  # when it gave the screen back (to time our return)
        self.paused_since: Optional[float] = None
        self.last_cast = 0.0
        self.left_at: Optional[float] = None   # when our page left the screen, verdict pending
        self.left_ran = 0.0

    # status listeners (called from pychromecast's thread): just wake the loop
    def new_cast_status(self, status) -> None:
        self.wake.set()

    def new_media_status(self, status) -> None:
        self.wake.set()
        try:  # what was just played, for a quiet «Щойно грало» line on the page
            md = getattr(status, "media_metadata", None) or {}
            title = md.get("title") or md.get("songName")
            if title and real_media(status) and self.cast and not self.ours_app(getattr(self.cast.status, "app_id", None)):
                self.hub.cast_state["played"] = {"title": str(title)[:80],
                                                 "artist": str(md.get("artist") or md.get("albumArtist") or "")[:60],
                                                 "at": time.time()}
        except Exception:
            pass

    def _cast_now(self, now: float, why: str) -> None:
        if self.last_cast and now - self.last_cast < 120:   # never flash: one cast per 2 minutes at most
            self.hold_until = self.last_cast + 120
            log.info("Would cast (%s) but cast %.0f s ago; next try in %.0f s", why, now - self.last_cast,
                     self.hold_until - now)
            return
        self.hub.payload_bytes()  # warm: the page's first request is served from cache
        url = self.url()
        log.info("Casting %s (%s)", url.split("?")[0], why)
        if self.rx_on(now) and getattr(self, "cast_to", "") == "server":
            log.info("Casting our receiver app %s (%s)", self.hub.cfg.cast_app, why)
            self.rx_at = now
            self.rx.launch(callback_function=lambda *a: self.rx_key(), force_launch=True)
        else:
            self.dash.load_url(url, force=False)
        self.last_cast = now
        self.hold_until = now + 20
        self.ours_since = None

    def rx_on(self, now: float) -> bool:
        return bool(self.hub.cfg.cast_app and self.rx is not None and now >= getattr(self, "rx_off_until", 0))

    def _music(self) -> "Music":
        if self.music is None:
            self.music = Music(self.hub)
            self.music.to_page = self.to_page
            self.music.on_msg = self.on_rx
        return self.music

    def to_page(self, msg: Dict[str, Any]) -> None:
        """A message to our page on the Hub: its own session, or the group session it leads while one runs."""
        m = self.music
        if m is not None and m.playing.get("mode") == "group" and m.playing.get("target") in m.group_ctl:
            m.group_ctl[m.playing["target"]][0].send_message(msg)
        elif self.rx is not None:
            self.rx.send_message(msg)

    def on_rx(self, data: Dict[str, Any], reply: Any = None) -> None:
        """A message from our app on the Hub: music commands (only this Mac reaches the speakers). From a group
        session the answer goes back on that session's channel."""
        if isinstance(data, dict) and isinstance(data.get("charge"), dict):   # «Зарядити зараз» / its cancel
            try:
                out = charge_request(self.hub.cfg.folder, data["charge"])
            except Exception as e:
                log.info("charge now request failed (%s)", e)
                out = {"ok": False, "error": "не вдалося записати запит"}
            try:
                (reply or self.rx).send_message({"charge": out})
            except Exception:
                pass
            return
        if isinstance(data, dict) and isinstance(data.get("cam"), dict):   # live camera: list / WebRTC offer
            try:
                out = cam_request(self.hub.cfg.folder, data["cam"])
            except Exception as e:
                log.info("live camera request failed (%s)", e)
                out = {"op": str(data["cam"].get("op") or ""), "id": data["cam"].get("id"), "error": "Mac не відповів"}
            try:
                (reply or self.rx).send_message({"cam": out})
            except Exception:
                pass
            return
        if isinstance(data, dict) and isinstance(data.get("live"), dict):   # the energy page is open: live numbers
            if getattr(self, "live", None) is None:
                self.live = LiveEnergy(self.hub.cfg.folder, self.to_page)
            self.live.want(bool(data["live"].get("on")))
            return
        m = data.get("music") if isinstance(data, dict) else None
        if not isinstance(m, dict):
            return
        self._music()
        if m.get("op") not in (None, "", "state"):   # an instant ack: the page knows the Mac heard it (a play can take ~25 s)
            try:
                (reply or self.rx).send_message({"music": dict(self.music.state(), busy=str(m.get("op")))})
            except Exception:
                pass
        try:
            out = self.music.act(m)
        except Exception as e:
            log.info("music command failed (%s)", e)
            out = dict(self.music.state(), error="команда не вдалася")
        try:
            (reply or self.rx).send_message({"music": out})
        except Exception:
            pass

    def rx_key(self) -> None:
        """Hand our receiver the page key (in a Cast message: never in the address the console stores)."""
        try:
            k = (parse_qs(urlparse(self.hub.cfg.cast_url).query).get("k") or [""])[0]   # the server page's own key
            self.rx.send_message({"k": k, "keepawake": 1 if self.hub.cfg.keepawake else 0})
            if self.music is not None and self.music.page_msg and self.music.page_msg.get("audio"):
                self.rx.send_message(self.music.page_msg)   # the fallback radio, on the Hub's own speaker again
        except Exception as e:
            log.info("receiver key not sent (%s)", e)

    def ours_app(self, app: Any) -> bool:
        return app == DASHCAST_APP or bool(self.hub.cfg.cast_app and (app == self.hub.cfg.cast_app
                                                                       or app in self.hub.cfg.cast_group_apps))

    def close_own_dmr(self, now: float, app: Any) -> bool:
        """A Default Media Receiver left on the Hub by hubcast itself (a group session of ours just ended, or our own
        cast within 30 min) and not playing: close it so the dashboard comes back. Anyone else's is left alone."""
        m = self.music
        if app != DMR_APP or m is None or now - max(m.group_at, m.dmr_at) > 1800:
            self._dmr_seen = None
            return False
        try:
            state = getattr(self.cast.media_controller.status, "player_state", "UNKNOWN") or "UNKNOWN"
        except Exception:
            state = "UNKNOWN"
        if state in ("PLAYING", "BUFFERING", "PAUSED"):
            self._dmr_seen = None
            return False
        self._dmr_seen = getattr(self, "_dmr_seen", None) or now
        if now - self._dmr_seen < 10:   # give it 10 s: it may be about to play
            return False
        self._dmr_seen = None
        log.info("Closing a leftover Default Media Receiver (ours, not playing)")
        self.cast.quit_app()
        self.hold_until = now + 4
        self.last_cast = 0.0
        return True

    def _host(self) -> Optional[str]:
        ci = getattr(self.cast, "cast_info", None)
        return getattr(ci, "host", None) or getattr(self.cast, "host", None)

    def lan_url(self) -> str:
        return f"http://{lan_ip(self._host())}:{self.hub.cfg.port}/?k={self.key}"

    def server_ok(self) -> bool:
        u = self.hub.cfg.cast_url
        if not u.startswith("https://"):
            return False
        try:
            p = urlparse(u)
            return _client().get(f"{p.scheme}://{p.netloc}/healthz", timeout=4).status_code == 200
        except Exception:
            return False

    def url(self) -> str:
        """The server page when it answers (HUB_CAST_URL), else this Mac's page; remembers which one it cast."""
        if self.server_ok():
            self.cast_to = "server"
            return self.hub.cfg.cast_url
        self.cast_to = "lan"
        return self.lan_url()

    def recheck_target(self, now: float, ours: bool) -> bool:
        """While our page is on screen, every minute: server page gone (2 failed checks) -> reopen on this Mac's page;
        on the Mac's page and the server answers again -> back to the server page (at most every 10 minutes)."""
        if not ours or not self.hub.cfg.cast_url or now - getattr(self, "_target_at", 0) < 60:
            return False
        self._target_at = now
        ok = self.server_ok()
        to = getattr(self, "cast_to", None) or "lan"   # on screen since before a restart: treat as this Mac's page
        self._srv_fail = 0 if ok else getattr(self, "_srv_fail", 0) + 1
        if to == "server" and self._srv_fail >= 2:
            why = "server page not answering: back to this Mac's page"
        elif to == "lan" and ok and now - getattr(self, "_back_at", 0) > 600:
            self._back_at = now
            why = "server page answers again: switching to it"
        else:
            return False
        self.cast.quit_app()
        self.ours_since = None
        self.hold_until = now + 4
        self.last_cast = 0.0
        log.info("%s", why)
        return True

    ALIVE_STALE = 180      # no heartbeat from our page for 3 min while the Hub says it shows it: relaunch
    ALIVE_EVERY = 60
    ALIVE_GAP = 900        # at most one such relaunch per 15 min

    def alive_age(self) -> Tuple[Optional[float], float]:
        """(seconds since our page's last heartbeat or None, seconds the answering server has run) from where the
        page lives: the server for the server page, this process for this Mac's page. (None, 0) when unknown."""
        if getattr(self, "cast_to", None) == "server":
            try:
                p = urlparse(self.hub.cfg.cast_url)
                k = (parse_qs(p.query).get("k") or [""])[0]
                r = _client().get(f"{p.scheme}://{p.netloc}/api/alive", params={"q": "1", "k": k}, timeout=4)
                if r.status_code != 200:
                    return None, 0.0
                j = r.json()
                self._alive_h = j.get("h")
                return (float(j["age"]) if j.get("age") is not None else None), float(j.get("up") or 0)
            except Exception:
                return None, 0.0
        at = _ALIVE.get("at")
        self._alive_h = _ALIVE.get("h")
        return (time.time() - at if at else None), time.time() - _STARTED

    def alive_check(self, now: float, app: Any) -> bool:
        """Our receiver on screen (per Cast status) for 5 min but its page sends no heartbeat: the page is dead
        or not really showing (12-16: hours of a stale screen while the status said ours). Relaunch it, once per
        15 min, never during our radio group session. An unknown answer (server down, page from before the
        heartbeat) does nothing."""
        if app != self.hub.cfg.cast_app or self.rx is None or self.ours_since is None:
            return False
        if not self.connected():   # a status from before the socket dropped is not the Hub's state now
            return False
        if now - self.ours_since < 300 or now - getattr(self, "_alive_at", 0) < self.ALIVE_EVERY:
            return False
        if self.music is not None and self.music.playing.get("mode") == "group":
            return False
        self._alive_at = now
        self._alive_h = None
        age, up = self.alive_age()
        if self.hidden_check(now, age):
            return True
        stale = age > self.ALIVE_STALE if age is not None else (up > 900 and now - self.ours_since > 900)
        if up <= 0 or not stale or now - getattr(self, "_alive_fix", 0) < self.ALIVE_GAP:
            return False
        self._alive_fix = now
        log.warning("Our page sends no heartbeat (%s) although the Hub shows our app: relaunching it",
                    f"last {age:.0f} s ago" if age is not None else f"none in {up / 60:.0f} min")
        self.cast.quit_app()
        self.ours_since = None
        self.hold_until = now + 4
        self.last_cast = 0.0   # our own reopen: not limited by the 2-minute rule
        return True

    HIDDEN_AFTER = 2       # heartbeats in a row (a minute apart) that say "hidden" while the Hub runs our app
    HIDDEN_GAP = 180       # at most one such relaunch per 3 min
    HIDDEN_DOUBT = 3       # hidden again within 2 min of each of 3 relaunches in a row: the flag is not to be trusted

    def hidden_check(self, now: float, age: Optional[float]) -> bool:
        """The Hub's photo frame (ambient) drawn over our running app (2026-12-18, on the Orange Pi): Cast status
        still says our app, the page beats on time, but its document is hidden (h=1). Closing our app makes the Hub
        fall back to its home screen and the normal re-cast brings the dashboard back on top. Only while we want
        the cast, never during our radio group; if every relaunch is hidden again at once, stop trusting the flag
        (30 min)."""
        if age is None or age > 150 or getattr(self, "_alive_h", None) != 1:
            self._hidden_n = 0
            if getattr(self, "_alive_h", None) == 0 and getattr(self, "_hidden_fix", 0):
                self._hidden_doubt = 0
            return False
        self._hidden_n = getattr(self, "_hidden_n", 0) + 1
        if self._hidden_n < self.HIDDEN_AFTER or now - getattr(self, "_hidden_fix", 0) < self.HIDDEN_GAP:
            return False
        if now < getattr(self, "_hidden_pause", 0) or not self.hub.want_cast():
            return False
        if now - getattr(self, "_hidden_fix", 0) < self.HIDDEN_GAP + 180:
            self._hidden_doubt = getattr(self, "_hidden_doubt", 0) + 1
            if self._hidden_doubt >= self.HIDDEN_DOUBT:
                self._hidden_pause, self._hidden_doubt = now + 1800, 0
                log.warning("Our page says hidden right after every relaunch: not acting on it for 30 min")
                return False
        self._hidden_fix, self._hidden_n = now, 0
        log.warning("The Hub's photo frame covers our running page (heartbeat says hidden): relaunching it")
        self.cast.quit_app()
        self.ours_since = None
        self.hold_until = now + 4
        self.last_cast = 0.0
        return True

    def _stop_browser(self) -> None:
        b, self.browser = self.browser, None
        if b is not None:
            try:
                b.stop_discovery()
            except Exception:
                pass

    def connect(self) -> bool:
        import pychromecast
        from pychromecast.controllers.dashcast import DashCastController
        name = self.hub.cfg.name
        last, self._rebuild_from = getattr(self, "_rebuild_from", None), None
        if last:   # stuck reconnecting through mDNS: straight to the Hub's last known address (no discovery)
            self._stop_browser()
            casts, browser = [pychromecast.get_chromecast_from_host(last)], None
            log.warning("Cast socket stuck: rebuilt from the last known address %s:%s", last[0], last[1])
        elif name:
            casts, browser = pychromecast.get_listed_chromecasts(friendly_names=[name], timeout=15)
        else:
            casts, browser = pychromecast.get_chromecasts(timeout=15)
        # Keep discovery running while connected: the cast socket resolves the Hub
        # through the same zeroconf instance, so stopping it here breaks the connection.
        if browser is not None:
            self._stop_browser()
            self.browser = browser

        def model(c):
            return (getattr(getattr(c, "cast_info", None), "model_name", None) or getattr(c, "model_name", "") or "")

        def fname(c):
            return (getattr(getattr(c, "cast_info", None), "friendly_name", None) or getattr(c, "name", "") or "")

        if not name:
            casts = [c for c in casts if "hub" in model(c).lower()] or []
        if not casts:
            self._stop_browser()
            log.warning("No Nest Hub found%s; retrying later", f" named {name!r}" if name else "")
            return False
        self.cast = casts[0]
        self.cast.wait(timeout=15)
        self.dash = DashCastController()
        self.cast.register_handler(self.dash)
        self.rx = None
        if self.hub.cfg.cast_app:
            from pychromecast.controllers import BaseController
            sup = self

            class Rx(BaseController):
                def receive_message(self, _message, data: dict) -> bool:
                    threading.Thread(target=sup.on_rx, args=(data,), daemon=True).start()
                    return True

            self.rx = Rx(RX_NS, self.hub.cfg.cast_app)
            self.cast.register_handler(self.rx)
        self.key_at = 0.0
        try:   # a socket reset makes a new sender: say hello again at the next step
            sup2 = self

            class _Conn:
                def new_connection_status(self, status: Any) -> None:
                    if getattr(status, "status", "") == "CONNECTED":
                        sup2.key_at = 0.0
            self.cast.socket_client.register_connection_listener(_Conn())
        except Exception:
            pass
        try:
            self.cast.register_status_listener(self)
            self.cast.media_controller.register_status_listener(self)
        except Exception as e:
            log.info("status push unavailable (%s); checking every 5 s", e)
        try:   # for a rebuild without discovery (see stuck_check)
            ci = self.cast.cast_info
            self._last_info = (ci.host, ci.port, ci.uuid, ci.model_name, ci.friendly_name) if ci.host else None
        except Exception:
            self._last_info = None
        self._disc_since = 0.0
        log.info("Connected to %s (%s) at %s", fname(self.cast), model(self.cast), self._host())
        self.hub.cast_state.update(device=fname(self.cast), model=model(self.cast))
        return True

    STUCK_AFTER = 120.0    # the cast socket "connecting…" this long → rebuild from the last known address

    def connected(self) -> bool:
        try:
            return bool(self.cast is not None and self.cast.socket_client.is_connected)
        except Exception:
            return False

    def stuck_check(self, now: float) -> bool:
        """18 Dec 11:35: after a heartbeat timeout pychromecast stayed "connecting…" for 20 min, waiting for mDNS
        to find the Hub again, while step() kept acting on its last status. After STUCK_AFTER s disconnected: drop
        the cast and reconnect straight to the last known host:port (CastInfo kept from the last connect)."""
        if self.connected():
            self._disc_since = 0.0
            return False
        self._disc_since = getattr(self, "_disc_since", 0.0) or now
        if now - self._disc_since < self.STUCK_AFTER or not getattr(self, "_last_info", None):
            return False
        old, self.cast = self.cast, None
        threading.Thread(target=lambda: old.disconnect(timeout=5), daemon=True).start()   # never block on it
        self._rebuild_from = self._last_info
        self._disc_since = 0.0
        return True

    def step(self) -> None:
        now = time.time()
        if self.stuck_check(now):
            return
        st = self.cast.status
        app = getattr(st, "app_id", None)
        disp = (getattr(st, "display_name", None) or "").lower()
        ours = self.ours_app(app)
        if ours and getattr(self, "cast_to", None) is None and app == self.hub.cfg.cast_app and self.hub.cfg.cast_url:
            # Our receiver already on screen from before a restart: it only ever shows the server page. Re-attach
            # (the key hello follows below) instead of treating it as this Mac's page and re-casting: a release or
            # restart used to drop the Hub to its home screen within seconds (18 Dec).
            self.cast_to = "server"
            self.ours_since = self.ours_since or now
            log.info("Our page is already on the Hub: re-attached, no re-cast")
        if self.rx_at:   # our receiver was asked for: on screen within 30 s, else DashCast for the next 6 h
            if app == self.hub.cfg.cast_app:
                self.rx_at = 0.0
                self.rx_key()
            elif now - self.rx_at > 30:
                self.rx_at = 0.0
                self.rx_off_until = now + 6 * 3600
                self.last_cast = 0.0
                log.warning("Our receiver app %s did not open (Hub shows %s): DashCast for 6 h", self.hub.cfg.cast_app,
                            app)
        # Our receiver answers music commands to the sender that last wrote to it. After a Cast socket reset
        # (pychromecast reconnects as a new sender) the page kept writing to the dead one and every radio tap was
        # lost. A key hello every 20 s while our app is on screen re-binds it within 20 s, and at once after a
        # reconnect (key_at is cleared then).
        if app == self.hub.cfg.cast_app and self.rx is not None and now - self.key_at > 20:
            self.key_at = now
            try:
                k = (parse_qs(urlparse(self.hub.cfg.cast_url).query).get("k") or [""])[0]
                self.rx.send_message({"k": k, "keepawake": 1 if self.hub.cfg.keepawake else 0})
            except Exception as e:
                log.info("receiver hello not sent (%s)", e)
        idle = app in IDLE_APPS or disp in IDLE_NAMES
        # A new hub.html: reload it on the Hub right away, but only while the Hub is showing our page.
        try:
            mt = hub_file().stat().st_mtime
        except OSError:
            mt = None
        if self.page_mt is None:
            self.page_mt = mt
        elif ours and mt and mt != self.page_mt and self.dash is not None:
            self.page_mt = mt
            if app != DASHCAST_APP:   # our receiver reloads itself softly on the new version: no relaunch, no blink
                log.info("hub.html changed: our receiver reloads it in place")
                return
            # DashCast ignores a new address while it runs, so close it and open it again at once (no backoff:
            # this close is ours, not a person's). The Hub shows its home screen for a few seconds in between.
            self.cast.quit_app()
            self.ours_since = None
            self.hold_until = now + 4
            self.last_cast = 0.0  # our own reopen: not limited by the 2-minute rule
            log.info("hub.html changed: reopening the page on the Hub")
            return
        if self.close_own_dmr(now, app):
            return
        if self.recheck_target(now, ours and app not in self.hub.cfg.cast_group_apps):
            return
        if self.alive_check(now, app):
            return
        want = self.hub.want_cast()
        self.hub.cast_state.update(app=app, app_name=disp, ours=ours, want=want, mode=self.hub.cfg.mode,
                                   hold_until=self.hold_until, checked=now)
        name = disp or str(app)
        if (app, disp) != self.seen:  # log every change of what the Hub shows, with the decision
            prev_ours, self.seen = self.ours_app(self.seen[0]), (app, disp)
            log.info("Hub shows: %s%s", name, " (idle)" if idle else "")
            if ours and self.other_ended:
                log.info("Dashboard back on screen %.0f s after %s ended", now - self.other_ended,
                         self.yielded_to or "the other app")
                self.other_ended = None
                self.yielded_to = None
            elif ours:
                self.yielded_to = None
            elif (prev_ours or self.left_at) and not idle:
                self.yielded_to = name
                self.left_at = None
                log.info("Stepping aside for %s (no backoff: it took the screen, nobody closed us)", name)
            elif idle and self.yielded_to and self.other_ended is None:
                self.other_ended = now
                log.info("%s ended: coming back in 20 s", self.yielded_to)
        if ours:
            self.paused_since = None
            if self.ours_since is None:
                self.ours_since = now
            if not want and self.music is not None and self.music.playing.get("mode") == "group":
                return   # the radio runs in this session: the dashboard goes when the music stops
            if not want:
                log.info("Stopping the dashboard (mode %s)", self.hub.cfg.mode)
                self.cast.quit_app()
                self.ours_since = None
                self.hold_until = now + 30
            return
        if idle and self.music is not None and now - self.music.group_end < 60:
            # Our own group session just closed (radio stopped or fell back): the dashboard comes straight back,
            # no "closed by hand" backoff.
            self.music.group_end = 0.0
            self.ours_since, self.left_at, self.yielded_to, self.other_ended = None, None, None, None
            self.hold_until, self.last_cast = 0.0, 0.0
            self._cast_now(now, "our group session ended")
            return
        if self.ours_since is not None and idle and self.left_at is None:
            # We just left the screen. Another app often appears only a few seconds later (the Hub passes
            # through its home screen, up to ~15 s for a slow app), so the verdict waits 20 s: taken by an app, or closed by a person.
            self.left_at, self.left_ran = now, now - self.ours_since
            return
        if self.left_at is not None and idle and now - self.left_at < 20:
            return
        if self.ours_since is not None:
            ran = self.left_ran if self.left_at else now - self.ours_since
            self.ours_since = None
            self.left_at = None
            if idle and self.yielded_to is None and ran < self.SHORT_RUN:
                self.hold_until = now + self.hub.cfg.backoff
                log.info("Dashboard closed after %.0fs, probably by hand; waiting %.0f min", ran,
                         self.hub.cfg.backoff / 60)
            elif idle and self.yielded_to is None:
                self.hold_until = now + self.hub.cfg.recast
                log.info("Dashboard ended after %.0f min; back in %.0f s", ran / 60, self.hub.cfg.recast)
        if not want:
            return
        if not idle:
            # Someone else's app. Music: never while it plays; take the screen back 30 s after it finished,
            # or after 5 min paused. Anything without a media status (a timer, a call, the doorbell): wait for idle.
            ms = None
            try:
                if now - getattr(self, "_asked", 0) > 10:  # ask the other app for its player state (cheap)
                    self._asked = now
                    self.cast.media_controller.update_status()
                ms = self.cast.media_controller.status
            except Exception:
                pass
            state = getattr(ms, "player_state", "UNKNOWN") or "UNKNOWN"
            reason = getattr(ms, "idle_reason", None)
            if state in ("PLAYING", "BUFFERING"):
                self.paused_since = None
            elif state == "PAUSED":
                self.paused_since = self.paused_since or now
                if now - self.paused_since >= 300 and now >= self.hold_until:
                    self._cast_now(now, f"{name} paused for 5 min")
            elif state == "IDLE" and reason in ("FINISHED", "CANCELLED", "ERROR"):
                self.paused_since = self.paused_since or now
                if now - self.paused_since >= 30 and now >= self.hold_until:
                    self.yielded_to = self.yielded_to or name
                    self.other_ended = self.other_ended or self.paused_since
                    self._cast_now(now, f"{name} finished playing")
            return
        self.paused_since = None
        if self.yielded_to and self.other_ended and now - self.other_ended < 20:
            return
        if now < self.hold_until:
            return
        self._cast_now(now, f"after {self.yielded_to}" if self.yielded_to else "Hub idle")

    def run(self) -> None:
        delay = 30
        while True:
            try:
                if self.cast is None and not self.connect():
                    time.sleep(delay)
                    delay = min(delay * 2, 600)
                    continue
                delay = 30
                self.wake.clear()
                self.step()
                self.fails = 0
            except Exception as e:
                self.fails += 1
                log.warning("Cast check failed (%s): %s", self.fails, e)
                if self.fails >= 3:
                    try:
                        if self.cast:
                            self.cast.disconnect(timeout=5)
                    except Exception:
                        pass
                    self.cast = None
                    self._stop_browser()
                    self.fails = 0
            # Wake when the Hub reports a change, or after 5 s so a pending return (the 20 s grace, a paused
            # player) is checked on time; never busier than once a second.
            self.wake.wait(5)
            time.sleep(1)


# ------------------------------------------------------------------- main ----
def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--no-cast", action="store_true", help="only serve the page")
    ap.add_argument("--url", action="store_true", help="print the page address and exit")
    ap.add_argument("--list", action="store_true", help="list cast devices and exit")
    ap.add_argument("--log-file", help="log here, rotated at 1 MB (used by the service)")
    args = ap.parse_args()
    fmt = "%(asctime)s %(levelname)s %(message)s"
    if args.log_file:  # the service: rotate at 1 MB, keep 2 old files
        h = logging.handlers.RotatingFileHandler(args.log_file, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
        h.setFormatter(logging.Formatter(fmt))
        logging.basicConfig(level=logging.INFO, handlers=[h])
    else:
        logging.basicConfig(level=logging.INFO, format=fmt)
    for noisy in ("httpx", "httpcore", "zeroconf", "pychromecast"):
        logging.getLogger(noisy).setLevel(logging.WARNING if noisy != "zeroconf" else logging.ERROR)
    import warnings
    warnings.filterwarnings("ignore", message=".*OpenSSL.*")
    cfg = Cfg()
    key = token(cfg.folder)
    if args.list:
        import pychromecast
        casts, browser = pychromecast.get_chromecasts(timeout=10)
        browser.stop_discovery()
        for c in casts:
            ci = getattr(c, "cast_info", c)
            print(f"{getattr(ci, 'friendly_name', '?')!r:34} {getattr(ci, 'model_name', '?'):24} {getattr(ci, 'host', '?')}")
        return
    if args.url:
        print(f"http://{lan_ip(None)}:{cfg.port}/?k={key}")
        return
    hub = Hub(cfg)
    class Server(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 128  # the default 5 drops connections under bursts
        block_on_close = False

    srv = Server(("0.0.0.0", cfg.port), make_handler(hub, key))
    threading.Thread(target=srv.serve_forever, daemon=True, name="http").start()
    threading.Thread(target=hub.cams.run, daemon=True, name="cams").start()
    threading.Thread(target=hub.door.run, daemon=True, name="door").start()
    threading.Thread(target=hub.watch, daemon=True, name="watch").start()

    def heartbeat() -> None:  # one line every 30 min: memory, threads, open files, to spot leaks
        while True:
            time.sleep(1800)
            log.info("alive: %s", health_line())
    threading.Thread(target=heartbeat, daemon=True, name="heartbeat").start()
    log.info("Hub page on http://%s:%s/?k=… (mode %s, %d camera(s))", lan_ip(None), cfg.port, cfg.mode,
             len(cfg.cameras))
    if args.no_cast or cfg.mode == "off":
        threading.Event().wait()
    Supervisor(hub, key).run()


if __name__ == "__main__":
    main()
