#!/usr/bin/env python3
"""Luma TV agent (runs on the Mac under launchd).

1. Toasts: polls the local hub every 15 s. When the air-raid alert or the grid changes state, and the new
   state holds for 2 polls in a row, shows a small system toast on the TV via Luma's ToastReceiver.
   No toast at startup for a state that is already current. Quiet hours 23:00-07:00: only an alert start.
   Delivery (Outbox, one per screen): one slot, the newest toast replaces a queued older one; a toast older than
   15 s is dropped instead of shown (the event time also rides along as "at", so the TV drops it too); a send that
   may have reached the screen is never repeated. Sent/dropped counts go to the log.
   Outage toast: battery %, how long it lasts, the scheduled return; restore: «Світло є» and the next planned outage.
2. Watchdog: keeps adb connected (tv-connect.sh) and, if Luma's process is gone while the TV is awake and the
   Google home screen is in front, starts it again, with backoff. Never reboots the TV and never sends power/CEC commands.

Never logs the hub key, the hub URL or any playlist URL.
"""
import json, os, subprocess, time, urllib.request, datetime, logging, logging.handlers
from pathlib import Path

HOME = os.path.expanduser("~")
# Defaults are the Mac's; the Orange Pi's systemd unit overrides them with TV_AGENT_* (orangepi/home/).
TOKEN = os.getenv("TV_AGENT_TOKEN") or os.path.join(HOME, "Developer/deye-grid-bot/hub_token.txt")
HUB = os.getenv("TV_AGENT_HUB") or "http://127.0.0.1:8790/api/hub?k="
ADB = os.getenv("TV_AGENT_ADB") or "/opt/homebrew/bin/adb"
SERIAL = "192.168.86.81:5555"
PROJ = "192.168.86.218:5555"
CONNECT = os.getenv("TV_AGENT_CONNECT") or os.path.join(HOME, "Developer/luma-tv/tv-connect.sh")
LOGFILE = os.getenv("TV_AGENT_LOG") or os.path.join(HOME, "Library/Logs/luma-tv-agent.log")
PKG = "dev.luma.tv.local"
POLL = 15
BRIDGE = "dev.luma.tv.local/dev.luma.tv.local.SafeHomeService"

log = logging.getLogger("tv-agent")
MAX_AGE = 15            # seconds: an older toast is stale news, dropped instead of shown


def setup_log():
    h = logging.handlers.RotatingFileHandler(LOGFILE, maxBytes=512_000, backupCount=2)
    h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    log.addHandler(h); log.setLevel(logging.INFO)


def adb(*args, timeout=15):
    try:
        r = subprocess.run([ADB, "-s", SERIAL, *args], capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout
    except Exception as e:
        return 1, str(e)


def connected():
    code, out = adb("get-state", timeout=5)
    return code == 0 and "device" in out


def reconnect():
    try:
        subprocess.run(["/bin/bash", CONNECT], capture_output=True, timeout=40)
    except Exception:
        pass
    return connected()


def hub():
    key = open(TOKEN).read().strip()
    with urllib.request.urlopen(HUB + key, timeout=10) as r:
        return json.load(r)


def dur(sec):
    m = int(sec // 60)
    return f"{m // 60} год {m % 60} хв" if m >= 60 else f"{m} хв"


def quiet(now=None):
    h_ = (now or datetime.datetime.now()).hour
    return h_ >= 23 or h_ < 7


SHORT = {"guided_aerial_bombs": "КАБ", "drones": "ударні БпЛА", "ballistic_missiles": "балістика",
         "cruise_missiles": "крилаті ракети", "unspecified_missiles": "ракети", "mig31k_departure": "МіГ-31К",
         "strategic_aircraft_activity": "стратегічна авіація", "tactic_aircraft_activity": "тактична авіація",
         "air_defense": "робота ППО", "recon_drones": "розвідувальні БпЛА"}


def short_threats(a):
    """A toast is one short line: the first two threats, then «+N» for the rest."""
    names = [SHORT[c] for c in (a.get("threat_codes") or []) if c in SHORT]
    if not names:
        return (a.get("threats") or "").strip()
    return ", ".join(names[:2]) + (f" +{len(names) - 2}" if len(names) > 2 else "")


def broadcast(component, t):
    """The am broadcast line for one toast (dict: kind, text, sub, at, dim). Quotes are made safe for the shell."""
    q = lambda x: "'" + str(x).replace("'", "’").replace("\n", " ") + "'"  # noqa: E731
    cmd = f"am broadcast -n {component} --es kind {t['kind']} --es text {q(t['text'])}"
    if t.get("sub"):
        cmd += f" --es sub {q(t['sub'])}"
    if t.get("at"):
        cmd += f" --el at {int(t['at'] * 1000)}"
    return cmd + (" --ez dim true" if t.get("dim") else "")


def tv_send(t):
    code, _ = adb("shell", broadcast(f"{PKG}/.ToastReceiver", t))
    return code == 0


def proj_ready():
    try:
        subprocess.run([ADB, "connect", PROJ], capture_output=True, timeout=5)
        r = subprocess.run([ADB, "-s", PROJ, "get-state"], capture_output=True, text=True, timeout=5)
        return r.returncode == 0 and "device" in r.stdout
    except Exception:
        return False


def proj_send(t):
    try:
        r = subprocess.run([ADB, "-s", PROJ, "shell", broadcast("dev.luma.proj/.ToastReceiver", t)], capture_output=True, timeout=8)
        return r.returncode == 0
    except Exception:
        return False


class Outbox:
    """One screen's toast slot. put() replaces whatever waits there (the newest state wins); flush() shows it when the
    screen is reachable, drops it once it is older than MAX_AGE, and never sends the same toast twice: a send that
    failed may still have reached the screen, so it is not retried."""
    def __init__(self, name, ready, send, clock=time.time):
        self.name, self.ready, self.send, self.clock = name, ready, send, clock
        self.slot = None
        self.sent = self.dropped = self.failed = 0

    def put(self, kind, text, sub="", dim=False, at=None):
        if self.slot is not None:
            self.dropped += 1
            log.info("%s toast replaced by a newer one: %s -> %s", self.name, self.slot["kind"], kind)
        self.slot = {"kind": kind, "text": text, "sub": sub, "dim": dim, "at": self.clock() if at is None else at}

    def flush(self):
        t = self.slot
        if t is None:
            return None
        if self.clock() - t["at"] > MAX_AGE:
            self.slot = None; self.dropped += 1
            log.info("%s toast dropped (older than %ss): %s; %s", self.name, MAX_AGE, t["kind"], self.status())
            return "dropped"
        if not self.ready():
            return None                       # keep it: maybe the screen is back within MAX_AGE
        self.slot = None                      # from here on it may reach the screen: never sent again
        ok = self.send(t)
        if ok:
            self.sent += 1
        else:
            self.failed += 1
        log.info("%s toast %s %s%s (%s); %s", self.name, t["kind"], t["text"], " / " + t["sub"] if t.get("sub") else "",
                 "ok" if ok else "failed", self.status())
        return "sent" if ok else "failed"

    def status(self):
        return f"{self.name}: sent {self.sent}, dropped {self.dropped}, failed {self.failed}"


def _hm(m):
    return f"{m // 60 % 24:02d}:{m % 60:02d}"


def sched_spans(d):
    """Today's + tomorrow's planned outages from the hub's schedule as merged [start, end] minutes from today 00:00."""
    s = (d or {}).get("schedule") or {}
    today, tomorrow = s.get("today"), s.get("tomorrow")
    if not isinstance(today, list):
        return None, False
    spans = sorted([(a, b) for a, b in today] + [(a + 1440, b + 1440) for a, b in (tomorrow or [])])
    out = []
    for a, b in spans:
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out, isinstance(tomorrow, list)


def outage_text(d, now=None):
    """(line 1, line 2) for «Світло зникло»: battery %, how long it lasts, when the schedule brings power back."""
    p = (d or {}).get("power") or {}; sm = (d or {}).get("smart") or {}
    l1 = "Світло зникло" + (f" · {p['unusable']}" if p.get("unusable") else "")
    if isinstance(p.get("soc"), (int, float)):
        l1 += f" · батарея {round(p['soc'])}%"
    parts = []
    rl = sm.get("runtime_learned") if isinstance(sm.get("runtime_learned"), dict) else {}
    rd = sm.get("readiness") if isinstance(sm.get("readiness"), dict) else {}
    if rl.get("text"):
        parts.append(f"вистачить ≈ {rl['text']}")
    elif isinstance(rd.get("hours"), (int, float)) and rd["hours"] > 0:
        parts.append(f"вистачить ≈ {dur(rd['hours'] * 3600)}")
    spans, has_tomorrow = sched_spans(d)
    if spans is not None:
        t = now or datetime.datetime.now()
        nm = t.hour * 60 + t.minute
        cur = next((x for x in spans if x[0] <= nm < x[1]), None)
        if cur and (cur[1] < 1440 or has_tomorrow):
            parts.append(f"за графіком до {_hm(cur[1])}" + (" завтра" if cur[1] >= 1440 else ""))
    return l1, " · ".join(parts)


def restore_text(d, was_off_s=None, now=None):
    """(line 1, line 2) for «Світло є»: how long it was off, then the next planned outage when the schedule knows it."""
    l1 = "Світло є" + (f" · не було {dur(was_off_s)}" if was_off_s else "")
    spans, _ = sched_spans(d)
    l2 = ""
    if spans is not None:
        t = now or datetime.datetime.now()
        nm = t.hour * 60 + t.minute
        up = next((x for x in spans if x[0] > nm), None)
        if up:
            l2 = f"наступне відключення о {_hm(up[0])}" + (" завтра" if up[0] >= 1440 else "")
    return l1, l2


class Debounce:
    """A state counts as changed only when the new value is seen on 2 polls in a row."""
    def __init__(self):
        self.shown = None; self.cand = None; self.count = 0

    def feed(self, value):
        if value is None:
            return None
        if self.shown is None:          # first reading: current state, no toast
            self.shown = value; return None
        if value == self.shown:
            self.cand = None; self.count = 0; return None
        if value == self.cand:
            self.count += 1
        else:
            self.cand = value; self.count = 1
        if self.count >= 2:
            self.shown = value; self.cand = None; self.count = 0
            return value
        return None


DOOR = Path(os.getenv("DEYE_BOT_DIR") or Path(__file__).resolve().parents[2]) / "door.json"


def door_rang(seen):
    """The Nest doorbell rang (hubcast writes door.json only then): (new seen, ring or None). A ring older than 60 s
    (agent restarted, TV was off) is not toasted."""
    try:
        m = DOOR.stat().st_mtime
    except OSError:
        return seen, None
    if m == seen[0]:
        return seen, None
    try:
        d = json.loads(DOOR.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return (m, seen[1]), None
    at = d.get("at") or 0
    if at == seen[1] or time.time() - at > 60:
        return (m, at), None
    return (m, at), d


def main():
    setup_log()
    screens = [Outbox("tv", connected, tv_send), Outbox("projector", proj_ready, proj_send)]

    def toast(kind, text, sub="", dim=False, at=None):
        for o in screens:
            o.put(kind, text, sub, dim, at)
            o.flush()

    last_status = time.time()
    alert, grid = Debounce(), Debounce()
    door_seen = (0, 0)
    grid_off_at = None
    fails, next_luma_check, luma_backoff = 0, 0, 30
    log.info("started")
    while True:
        now = time.time()
        # Toasts
        try:
            d = hub(); fails = 0
            a = d.get("air") or {}; p = d.get("power") or {}
            a_state = bool(a.get("active")) if a.get("known") else None
            g_state = p.get("grid") if p.get("grid") in ("on", "off") and not p.get("stale") else None
            if grid.shown == "off" and grid_off_at is None:
                grid_off_at = None if p.get("unusable") else p.get("since")
            ch = alert.feed(a_state)
            if ch is not None:
                if ch:
                    why = short_threats(a)
                    # No source credit in the short toast: the Home hero and the Hub carry NEPTUN's credit visibly.
                    toast("alert", "Тривога" + (" · " + why if why else ""), dim=quiet())
                elif not quiet():
                    toast("clear", "Відбій тривоги")
            ch = grid.feed(g_state)
            if ch is not None:
                if ch == "off":
                    # Unusable voltage (bad frequency, open relay): the raw "since" is when voltage came, not when it went.
                    grid_off_at = now if p.get("unusable") else (p.get("since") or now)
                    if not quiet():
                        toast("grid-off", *outage_text(d))
                else:
                    was = grid_off_at; grid_off_at = None
                    if not quiet():
                        toast("grid-on", *restore_text(d, now - was if was else None))
        except Exception as e:
            fails += 1
            if fails in (1, 20):
                log.info("hub read failed: %s", type(e).__name__)
        # Watchdog
        if now >= next_luma_check:
            next_luma_check = now + 30
            if not connected() and not reconnect():
                log.info("adb: TV not reachable")
            else:
                _, power = adb("shell", "dumpsys power | grep -m1 mWakefulness=")
                # The Home bridge (accessibility service) can be switched off by the system after an app update.
                _, svc = adb("shell", "settings get secure enabled_accessibility_services")
                if BRIDGE not in svc:
                    keep = [x for x in svc.strip().split(":") if x and x != "null"]
                    adb("shell", "settings put secure enabled_accessibility_services " + ":".join(keep + [BRIDGE]))
                    adb("shell", "settings put secure accessibility_enabled 1")
                    log.info("watchdog: Home bridge was off, switched it back on")
                _, pid = adb("shell", f"pidof {PKG}")
                _, top = adb("shell", "dumpsys activity activities | grep -m1 topResumedActivity")
                # Only when the Google home screen is in front: never pull the owner out of an app they are using.
                if "Awake" in power and not pid.strip() and "launcherx" in top:
                    log.info("watchdog: Luma not running, starting it (next check in %ss)", luma_backoff)
                    adb("shell", f"am start -n {PKG}/.MainActivity -a android.intent.action.MAIN -c android.intent.category.LAUNCHER")
                    next_luma_check = now + luma_backoff
                    luma_backoff = min(luma_backoff * 2, 1800)
                elif pid.strip():
                    luma_backoff = 30
        # Between hub reads: the doorbell, once a second (a file stat; nothing on the TV is polled)
        for _ in range(POLL):
            time.sleep(1)
            door_seen, ring = door_rang(door_seen)
            if ring:
                toast("door", "Дзвінок у двері" + (f" · {ring['name']}" if ring.get("name") and ring["name"] != "Двері" else ""),
                      dim=quiet(), at=ring.get("at") or None)
            for o in screens:                  # a toast that waits for its screen: shown within 15 s or dropped
                if o.slot is not None:
                    o.flush()
        if time.time() - last_status >= 3600:
            last_status = time.time()
            log.info("toasts: %s", "; ".join(o.status() for o in screens))


if __name__ == "__main__":
    main()
