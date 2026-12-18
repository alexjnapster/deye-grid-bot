#!/usr/bin/env python3
"""The Orange Pi as the doorbell's brain (deye-home-door).  STDLIB ONLY (armv7: no grpc wheels).

    Google SDM --Pub/Sub pull (REST, JWT signed by openssl)--> this --+--> MQTT home/door/{ring,person,motion,state}
                                                                       +--> /run/deye-home/door.json (+ door.jpg, door.mp4)
                                                                       +--> server (snapshot.py --up-pi): cams/door.*
The server bot (door_card.py) is the ONE Telegram sender: it reads cams/door.json and sends the card.

Reliability rules
  * One long-poll at a time (POST :pull, Google holds it open until a message or ~90 s): ~0 CPU while idle.
  * Ack only after the event is written locally; a crash before that means Google redelivers, and the dedupe
    (eventSessionId, kept in /run so a service restart does not replay) drops the second copy.
  * Every network step retries with capped exponential backoff + jitter; an upload that fails is retried with the
    newest files (never a stale card over a newer one); events older than DOOR_MAX_AGE are logged but not sent.
  * Works with the Mac asleep: nothing here talks to the Mac.

Never logged: the service-account key, access tokens, preview URLs, event ids (only a 12-char hash of the session).

    python3 pi_door.py            run (systemd)
    python3 pi_door.py --once     one pull (no ack) and print the counts (setup check)
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ring_adapter as ra  # noqa: E402  (classification only: summarize_event)

# ---- config (env; the unit sets them) ----------------------------------------------------------------------
SA_FILE = Path(os.environ.get("DOOR_SA", "/opt/deye-home/door-sa.json"))
SUB = os.environ.get("DOOR_SUB", "projects/mapsforapp-385012/subscriptions/nest-sdm-pi")
RUN = Path(os.environ.get("DOOR_RUN", "/run/deye-home"))
LOGDIR = Path(os.environ.get("DOOR_LOGDIR", "/opt/deye-home/logs/door"))
NAME = os.environ.get("DOORBELL_NAME", "Вхідні двері")
MAX_AGE = int(os.environ.get("DOOR_MAX_AGE", "180"))         # older events: logged, never sent
QUIET_GAP = int(os.environ.get("DOOR_QUIET_GAP", "600"))     # one person / motion entry per kind per 10 min
RING_HOLD = int(os.environ.get("DOOR_RING_HOLD", "90"))      # no person/motion upload over a fresh ring card
DOOR_HOST = os.environ.get("DOOR_HOST", "nest-doorbell-battery.lan")
DOOR_MAC = os.environ.get("DOOR_MAC", "").lower()
LAN_EVERY = int(os.environ.get("DOOR_LAN_EVERY", "60"))
OFFLINE_AFTER = int(os.environ.get("DOOR_OFFLINE_AFTER", "600"))
UPLOAD = os.environ.get("DOOR_UPLOAD", "1") == "1"
FFMPEG = os.environ.get("FFMPEG", "/usr/bin/ffmpeg")
MP4_MAX = 1_500_000
PUBSUB = "https://pubsub.googleapis.com/v1/"
SCOPE = "https://www.googleapis.com/auth/pubsub"
CLIP = ra.CLIP


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def backoff(n: int, cap: float = 60.0) -> float:
    """1, 2, 4 … cap seconds, ±20 % jitter (n = consecutive failures, from 1)."""
    return min(cap, 2 ** max(0, n - 1)) * random.uniform(0.8, 1.2)


def short(session: str | None) -> str:
    return hashlib.sha1((session or "").encode()).hexdigest()[:12]


def kyiv_hour(ts: float) -> int:
    try:
        from zoneinfo import ZoneInfo
        from datetime import datetime
        return datetime.fromtimestamp(ts, ZoneInfo("Europe/Kyiv")).hour
    except Exception:
        return time.localtime(ts).tm_hour


# ---- auth: a service-account JWT signed by openssl (no crypto wheel needed) --------------------------------
def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class Token:
    def __init__(self, sa_file: Path = SA_FILE, run: Path = RUN, opener=urllib.request.urlopen):
        self.sa_file, self.run, self.opener = sa_file, run, opener
        self.value, self.exp = "", 0.0

    def _pem(self, sa: dict) -> Path:
        p = self.run / ".door-sa.pem"           # tmpfs, 0600, rewritten each start (never on the SD card)
        if not p.exists():
            old = os.umask(0o077)
            try:
                p.write_text(sa["private_key"])
            finally:
                os.umask(old)
        return p

    def jwt(self, now: float) -> str:
        sa = json.loads(self.sa_file.read_text())
        head = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        claims = _b64(json.dumps({"iss": sa["client_email"], "scope": SCOPE, "aud": sa["token_uri"],
                                  "iat": int(now), "exp": int(now) + 3600}).encode())
        signing = f"{head}.{claims}".encode()
        r = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(self._pem(sa))], input=signing,
                           capture_output=True, timeout=20)
        if r.returncode or not r.stdout:
            raise RuntimeError("openssl sign failed")
        return f"{head}.{claims}.{_b64(r.stdout)}", sa["token_uri"]

    def get(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        if self.value and now < self.exp - 300:
            return self.value
        assertion, uri = self.jwt(now)
        body = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                       "assertion": assertion}).encode()
        with self.opener(urllib.request.Request(uri, data=body), timeout=30) as r:
            d = json.load(r)
        self.value, self.exp = d["access_token"], now + float(d.get("expires_in", 3600))
        return self.value

    def drop(self) -> None:
        self.value, self.exp = "", 0.0


class PubSub:
    def __init__(self, token: Token, sub: str = SUB, opener=urllib.request.urlopen):
        self.token, self.sub, self.opener = token, sub, opener

    def _post(self, verb: str, body: dict, timeout: float) -> dict:
        req = urllib.request.Request(f"{PUBSUB}{self.sub}:{verb}", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json",
                                              "Authorization": f"Bearer {self.token.get()}"})
        try:
            with self.opener(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            if e.code == 401:
                self.token.drop()
            raise RuntimeError(f"pubsub {verb} HTTP {e.code}") from None
        return json.loads(raw or b"{}")

    def pull(self, n: int = 10) -> list:
        """Long poll: returns when there are messages or Google gives up (an empty list)."""
        try:
            return self._post("pull", {"maxMessages": n}, timeout=100).get("receivedMessages") or []
        except TimeoutError:
            return []

    def ack(self, ids: list) -> None:
        if ids:
            self._post("acknowledge", {"ackIds": ids}, timeout=30)


# ---- the brain: pure decisions (tests feed it SDM dicts) ----------------------------------------------------
class Brain:
    """feed(event, now) -> list of actions:
        ("ring"|"person"|"motion", card)       a new card to write + upload now
        ("clip", card, preview_url)            this session's preview clip: make door.jpg, re-upload the card
        ("log", card)                          kept in the day's log only (rate-limited / old / under a ring)
    card = {"id", "kind", "at", "name", "snap": 0}. Dedupe by eventSessionId per kind class, so a person event
    that lands before the chime of the same press never swallows the ring."""

    def __init__(self, state_file: Path | None = None):
        self.state_file = state_file
        self.seen: dict[str, float] = {}       # "ring:<sid>" / "pm:<sid>" -> expiry
        self.cards: dict[str, dict] = {}       # sid -> its card (for the clip that follows)
        self.last_kind: dict[str, float] = {}  # person/motion -> last sent
        self.last_ring = 0.0
        self.load()

    def load(self) -> None:
        if not self.state_file:
            return
        try:
            d = json.loads(self.state_file.read_text())
            self.seen = {k: float(v) for k, v in d.get("seen", {}).items()}
            self.last_kind = {k: float(v) for k, v in d.get("last_kind", {}).items()}
            self.last_ring = float(d.get("last_ring", 0))
        except (OSError, ValueError, AttributeError):
            pass

    def save(self) -> None:
        if not self.state_file:
            return
        tmp = self.state_file.with_name(self.state_file.name + ".tmp")
        try:
            tmp.write_text(json.dumps({"seen": self.seen, "last_kind": self.last_kind, "last_ring": self.last_ring}))
            os.replace(tmp, self.state_file)
        except OSError:
            pass

    def _prune(self, now: float) -> None:
        for k in [k for k, exp in self.seen.items() if exp <= now]:
            del self.seen[k]
        for k in [k for k, c in self.cards.items() if now - c["at"] > 600]:
            del self.cards[k]

    def feed(self, event: dict, now: float) -> list:
        self._prune(now)
        r = ra.summarize_event(event, now=now, seen={})          # classification + timestamp only
        kind = r["action"]
        if kind in ("bad", "ignore"):
            return []
        events = event["resourceUpdate"]["events"]
        sid = None
        for ev in events.values():
            if isinstance(ev, dict) and ev.get("eventSessionId"):
                sid = ev["eventSessionId"]
                break
        sid = sid or event.get("eventId") or f"{kind}:{r['at']}"
        at = r["at"] or now
        out = []
        if kind in ("ring", "person", "motion"):
            key = ("ring:" if kind == "ring" else "pm:") + sid
            if key not in self.seen and not (kind != "ring" and "ring:" + sid in self.seen):
                self.seen[key] = now + 900
                card = {"id": short(sid), "kind": kind, "at": round(at, 2), "name": NAME, "snap": 0}
                old = now - at > MAX_AGE
                if kind == "ring":
                    self.cards[sid] = card
                    if old:
                        out.append(("log", card))
                    else:
                        self.last_ring = now
                        out.append(("ring", card))
                else:
                    busy = now - self.last_ring < RING_HOLD
                    gap = now - self.last_kind.get(kind, 0) < QUIET_GAP
                    if old or busy or gap:
                        out.append(("log", card))
                    else:
                        self.last_kind[kind] = now
                        self.cards[sid] = card
                        out.append((kind, card))
        clip = events.get(CLIP)
        if isinstance(clip, dict) and clip.get("previewUrl") and sid in self.cards:
            key = "clip:" + sid
            if key not in self.seen:
                self.seen[key] = now + 900
                out.append(("clip", self.cards[sid], clip["previewUrl"]))
        self.save()
        return out


# ---- local outputs ----------------------------------------------------------------------------------------
def write_atomic(p: Path, data: bytes) -> None:
    tmp = p.with_name("." + p.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, p)


def frame_from_clip(url: str, run: Path = RUN, opener=urllib.request.urlopen) -> tuple[bytes | None, bytes | None]:
    """(door.jpg, door.mp4) from the event's preview clip: a frame ~0.8 s in, 960 px wide, q≈80 (~50-90 KB)."""
    mp4p, jpgp = run / ".door-clip.mp4", run / ".door-frame.jpg"
    try:
        for i in range(3):                       # the clip URL can 404 for a second right after the event
            try:
                with opener(url, timeout=20) as r:
                    clip = r.read(8_000_000)
                break
            except Exception:
                if i == 2:
                    raise
                time.sleep(1.5 * (i + 1))
        mp4p.write_bytes(clip)
        # one thread (measured on the Pi, 1.2 MP clip: 2.4 s CPU, ~47 MB peak); the fallback decodes the first
        # keyframe only (1.4 s, ~23 MB) if the first try fails or is killed under the unit's memory cap
        for pre in (["-threads", "1", "-ss", "0.8"], ["-threads", "1", "-skip_frame", "nokey"]):
            cmd = [FFMPEG, "-nostdin", "-loglevel", "error", *pre, "-i", str(mp4p), "-frames:v", "1",
                   "-threads", "1", "-filter_threads", "1",
                   "-vf", "scale=min(960\\,iw):-2", "-q:v", "5", "-y", str(jpgp)]
            if subprocess.run(cmd, timeout=30).returncode == 0 and jpgp.exists() and jpgp.stat().st_size:
                break
        jpg = jpgp.read_bytes() if jpgp.exists() else None
        return (jpg if jpg and jpg.startswith(b"\xff\xd8") else None), (clip if len(clip) <= MP4_MAX else None)
    except Exception as e:
        log(f"clip frame failed: {type(e).__name__}")       # no detail: it may hold the URL
        return None, None
    finally:
        for p in (mp4p, jpgp):
            try:
                p.unlink()
            except OSError:
                pass


class Mqtt:
    def __init__(self):
        try:
            sys.path.insert(0, "/opt/deye-home")
            import mqttpub                        # the Pi's tiny stdlib publisher (one short connection)
            self.pub = mqttpub.publish
        except Exception:
            self.pub = None

    def send(self, msgs: dict) -> None:
        if self.pub:
            try:
                self.pub(msgs, client="deye-door")
            except Exception:
                pass


class Uploader(threading.Thread):
    """Sends cams/* to the server off the pull thread. Newest wins per name; failures retry with backoff."""

    def __init__(self, send=None):
        super().__init__(daemon=True)
        self.pending: dict[str, bytes] = {}
        self.cv = threading.Condition()
        self.fails = 0
        self.sent_ok = 0
        self.send = send or self._mirror_send

    @staticmethod
    def _mirror_send(up: dict) -> None:
        sys.path.insert(0, "/opt/deye-home/cloud")
        import mirror                              # its ssh (Pi key, ControlMaster shared with the stream)
        mirror.send_up(up, pi=True)

    def put(self, files: dict) -> None:
        with self.cv:
            for k in [k for k in files if k in self.pending]:
                del self.pending[k]                # re-insert: images before the json that names them
            for k, v in files.items():
                self.pending[k] = v
            self.cv.notify()

    def step(self) -> bool:
        with self.cv:
            if not self.pending:
                return True
            up = dict(sorted(self.pending.items(), key=lambda kv: kv[0].endswith(".json")))
            self.pending = {}
        try:
            self.send(up)
            self.fails = 0
            self.sent_ok += 1
            return True
        except Exception as e:
            self.fails += 1
            with self.cv:
                for k, v in up.items():
                    self.pending.setdefault(k, v)  # a newer copy that arrived meanwhile wins
            if self.fails in (1, 5) or self.fails % 50 == 0:
                log(f"upload failed ({self.fails}x): {str(e)[:120]}")
            return False

    def run(self) -> None:
        while True:
            with self.cv:
                while not self.pending:
                    self.cv.wait()
            if not self.step():
                time.sleep(backoff(self.fails, 60))


class LanWatch:
    """Is the doorbell on the home Wi-Fi? ping by name (router DNS) then by the last IP; the MAC in the neighbour
    table also counts (a sleeping battery doorbell may skip ICMP but still answer ARP)."""

    def __init__(self, host: str = DOOR_HOST, mac: str = DOOR_MAC, runner=subprocess.run):
        self.host, self.mac, self.run = host, mac, runner
        self.ip: str | None = None

    def _ping(self, target: str) -> bool:
        try:
            return self.run(["ping", "-c", "1", "-W", "2", target], capture_output=True, timeout=5).returncode == 0
        except Exception:
            return False

    def _neigh(self) -> str | None:
        try:
            out = self.run(["ip", "neigh"], capture_output=True, timeout=5).stdout.decode()
        except Exception:
            return None
        for line in out.splitlines():
            parts = line.split()
            if self.mac and self.mac in line.lower() and parts and parts[-1] in ("REACHABLE", "STALE", "DELAY", "PROBE"):
                return parts[0]
        return None

    def present(self) -> bool:
        if self._ping(self.host):
            return True
        if self.ip and self._ping(self.ip):
            return True
        ip = self._neigh()
        if ip:
            self.ip = ip
            return self._ping(ip) or True
        return False


class Health:
    """door_state.json: Wi-Fi presence and the SDM link. offline_since is set only after OFFLINE_AFTER s, so a short
    sleep / a router blip never warns; the bot sends one line per outage from it."""

    def __init__(self):
        self.lan = True
        self.lan_lost: float | None = None
        self.sdm_ok = time.time()
        self.sdm_lost: float | None = None
        self.last_event = 0.0

    def state(self, now: float) -> dict:
        off_lan = self.lan_lost if self.lan_lost and now - self.lan_lost >= OFFLINE_AFTER else None
        off_sdm = self.sdm_lost if self.sdm_lost and now - self.sdm_lost >= OFFLINE_AFTER else None
        return {"at": round(now), "name": NAME, "lan": self.lan, "lan_off_since": off_lan,
                "sdm_ok": round(self.sdm_ok), "sdm_off_since": off_sdm, "last_event": round(self.last_event),
                "battery": None}   # SDM has no battery trait for this doorbell (and the Starling hub is off)

    def key(self, now: float) -> tuple:
        s = self.state(now)
        return (s["lan"], bool(s["lan_off_since"]), bool(s["sdm_off_since"]))


# ---- the service ------------------------------------------------------------------------------------------
class Door:
    def __init__(self, pubsub: PubSub, uploader: Uploader, mqtt: Mqtt, lan: LanWatch, run: Path = RUN,
                 logdir: Path = LOGDIR, clip_fetch=frame_from_clip):
        self.ps, self.up, self.mq, self.lanw = pubsub, uploader, mqtt, lan
        self.run, self.logdir, self.clip_fetch = run, logdir, clip_fetch
        self.brain = Brain(run / "door-brain.json")
        self.health = Health()
        self.msgs = 0
        self.fails = 0
        self._state_key = None
        self._state_sent = 0.0
        self._lan_next = 0.0
        self._shown: dict | None = None

    # outputs
    def _daylog(self, card: dict, sent: bool) -> None:
        try:
            self.logdir.mkdir(parents=True, exist_ok=True)
            day = time.strftime("%Y-%m-%d", time.localtime(card["at"]))
            with open(self.logdir / f"{day}.jsonl", "a") as f:
                f.write(json.dumps({"at": card["at"], "kind": card["kind"], "id": card["id"], "sent": sent}) + "\n")
            for p in self.logdir.glob("*.jsonl"):           # keep 7 days
                if time.time() - p.stat().st_mtime > 7 * 86400:
                    p.unlink()
        except OSError:
            pass

    def publish_card(self, card: dict, jpg: bytes | None = None, mp4: bytes | None = None) -> None:
        files = {}
        if jpg:
            write_atomic(self.run / "door.jpg", jpg)
            files["cams/door.jpg"] = jpg
        if mp4:
            files["cams/door.mp4"] = mp4
        data = json.dumps(card, ensure_ascii=False).encode()
        write_atomic(self.run / "door.json", data)
        files["cams/door.json"] = data
        if UPLOAD:
            self.up.put(files)

    def handle(self, event: dict, now: float) -> None:
        for act in self.brain.feed(event, now):
            kind, card = act[0], act[1]
            self.health.last_event = now
            if kind == "log":
                self._daylog(card, False)
                log(f"event {card['kind']} {card['id']} logged only")
            elif kind == "clip":
                jpg, mp4 = self.clip_fetch(act[2])
                if jpg:
                    card["snap"] = round(time.time(), 2)
                    if card is self._shown:      # never put an older event's picture over a newer card
                        self.publish_card(card, jpg, mp4 if card["kind"] == "ring" else None)
                    log(f"clip {card['kind']} {card['id']} frame {len(jpg) // 1024} KB")
            else:
                self._shown = card
                self.publish_card(card)
                self._daylog(card, True)
                self.mq.send({f"home/door/{kind}": {"at": card["at"], "id": card["id"]}})
                log(f"{kind.upper()} {card['id']} -> card")

    def tick_health(self, now: float) -> None:
        if now >= self._lan_next:
            self._lan_next = now + LAN_EVERY
            up = self.lanw.present()
            if up != self.health.lan:
                log(f"doorbell Wi-Fi {'back' if up else 'not answering'}")
            self.health.lan = up
            self.health.lan_lost = None if up else (self.health.lan_lost or now)
        key = self.health.key(now)
        if key != self._state_key or now - self._state_sent > 900:
            self._state_key, self._state_sent = key, now
            st = self.health.state(now)
            data = json.dumps(st, ensure_ascii=False).encode()
            write_atomic(self.run / "door_state.json", data)
            self.mq.send({"home/door/state": st})
            if UPLOAD:
                self.up.put({"cams/door_state.json": data})

    def loop_once(self) -> None:
        now = time.time()
        self.tick_health(now)
        try:
            msgs = self.ps.pull()
        except Exception as e:
            self.fails += 1
            self.health.sdm_lost = self.health.sdm_lost or now
            if self.fails in (1, 5) or self.fails % 30 == 0:
                log(f"pull failed ({self.fails}x): {str(e)[:120]}")
            time.sleep(backoff(self.fails, 60))
            return
        if self.fails:
            log(f"pull works again after {self.fails} failures")
        self.fails = 0
        self.health.sdm_ok, self.health.sdm_lost = time.time(), None
        ids = []
        for m in msgs:
            self.msgs += 1
            ids.append(m.get("ackId"))
            try:
                ev = json.loads(base64.b64decode(m.get("message", {}).get("data", "")))
                kinds = ",".join(k.rsplit(".", 1)[-1] for k in ((ev.get("resourceUpdate") or {}).get("events") or {}))
                log(f"msg #{self.msgs} {kinds or 'no-events'}")
                self.handle(ev, time.time())
            except Exception as e:
                log(f"bad message #{self.msgs}: {type(e).__name__}")
        try:
            self.ps.ack([i for i in ids if i])
        except Exception as e:
            log(f"ack failed: {str(e)[:80]} (redelivery is deduped)")

    def forever(self) -> None:
        log(f"pi_door start sub={self.ps.sub.rsplit('/', 1)[-1]} host={DOOR_HOST} upload={'on' if UPLOAD else 'off'}")
        while True:
            try:
                self.loop_once()
            except Exception as e:                   # never die on one bad turn; systemd restarts on a crash too
                log(f"loop error: {type(e).__name__}")
                time.sleep(5)


def main(argv: list[str]) -> int:
    RUN.mkdir(parents=True, exist_ok=True)
    tok = Token()
    ps = PubSub(tok)
    if "--once" in argv:                               # setup check: does the sub answer? (no ack)
        print(json.dumps({"ok": True, "messages": len(ps._post("pull", {"maxMessages": 5, "returnImmediately": True},
                                                                  timeout=30).get("receivedMessages") or [])}))
        return 0
    up = Uploader()
    up.start()
    Door(ps, up, Mqtt(), LanWatch()).forever()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
