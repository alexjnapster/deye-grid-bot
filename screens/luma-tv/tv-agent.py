#!/usr/bin/env python3
"""Luma TV agent (runs on the Mac under launchd).

1. Toasts: polls the local hub every 15 s. When the air-raid alert or the grid changes state, and the new
   state holds for 2 polls in a row, shows a small system toast on the TV via Luma's ToastReceiver.
   No toast at startup for a state that is already current. Quiet hours 23:00-07:00: only an alert start.
2. Watchdog: keeps adb connected (tv-connect.sh) and, if Luma's process is gone while the TV is awake and the
   Google home screen is in front, starts it again, with backoff. Never reboots the TV and never sends power/CEC commands.

Never logs the hub key, the hub URL or any playlist URL.
"""
import json, os, subprocess, time, urllib.request, datetime, logging, logging.handlers
from pathlib import Path

HOME = os.path.expanduser("~")
TOKEN = os.path.join(HOME, "Developer/deye-grid-bot/hub_token.txt")
HUB = "http://127.0.0.1:8790/api/hub?k="
ADB = "/opt/homebrew/bin/adb"
SERIAL = "192.168.86.81:5555"
PROJ = "192.168.86.218:5555"
CONNECT = os.path.join(HOME, "Developer/luma-tv/tv-connect.sh")
PKG = "dev.luma.tv.local"
POLL = 15
BRIDGE = "dev.luma.tv.local/dev.luma.tv.local.SafeHomeService"

log = logging.getLogger("tv-agent")
h = logging.handlers.RotatingFileHandler(os.path.join(HOME, "Library/Logs/luma-tv-agent.log"), maxBytes=512_000, backupCount=2)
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


def toast(kind, text, dim=False):
    safe = text.replace("'", "’")
    cmd = f"am broadcast -n {PKG}/.ToastReceiver --es kind {kind} --es text '{safe}'" + (" --ez dim true" if dim else "")
    code, _ = adb("shell", cmd)
    log.info("toast %s %s (%s)", kind, text, "ok" if code == 0 else "failed")
    # The projector too, when it is reachable (dev.luma.proj); never blocks the TV toast.
    try:
        subprocess.run([ADB, "connect", PROJ], capture_output=True, timeout=5)
        pcmd = f"am broadcast -n dev.luma.proj/.ToastReceiver --es kind {kind} --es text '{safe}'"
        r = subprocess.run([ADB, "-s", PROJ, "shell", pcmd], capture_output=True, timeout=8)
        log.info("projector toast %s (%s)", kind, "ok" if r.returncode == 0 else "failed")
    except Exception:
        pass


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
            if ch is not None and connected():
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
                    if not quiet() and connected():
                        toast("grid-off", "Світло зникло" + (f" · {p['unusable']}" if p.get("unusable") else ""))
                else:
                    was = grid_off_at; grid_off_at = None
                    if not quiet() and connected():
                        toast("grid-on", "Світло є" + (f" · не було {dur(now - was)}" if was else ""))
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
            door_seen, d = door_rang(door_seen)
            if d and connected():
                toast("door", "Дзвінок у двері" + (f" · {d['name']}" if d.get("name") and d["name"] != "Двері" else ""), dim=quiet())


if __name__ == "__main__":
    main()
