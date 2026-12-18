#!/usr/bin/env python3
"""Server health check, run every 2 minutes by deye-health.timer (stdlib only).

Checks: the bot service is running, live.json is fresh (the bot rewrites it every poll), no
Telegram "Conflict" in the log (that means a SECOND copy of the bot is polling the same token,
e.g. the Mac copy came back), disk and memory. Writes cloud-health.json (the Mac mirror shows it).

Orange Pi watch (2026-12-18): the Pi keeps one down stream open through its own key, whose forced command
(stream-gate.py) sets SSH_ORIGINAL_COMMAND; the Mac's stream has none. No such stream for PI_SILENT_MIN (10 min)
means the Pi is off, hung or offline: the owner gets ONE Telegram message, and one more when it is back.
Watched only once the Pi has been seen. Server sshd drops dead clients in ~2 min (ClientAliveInterval), so a
Pi that lost power stops counting as connected quickly.
Self-healing: if the service is up but live.json is older than STALE_MIN, the bot is restarted,
at most once per 30 minutes. A second bot copy is never "fixed" here: the owner gets one Telegram
message (at most every 6 hours), because only a human should decide which copy keeps running.

    python3 cloud/health.py            check (+heal), print a one-line summary
    python3 cloud/health.py --json     print the full report
    python3 cloud/health.py --no-heal  check only
"""
from __future__ import annotations
import json, os, shutil, subprocess, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

BOT = Path(__file__).resolve().parent.parent
SERVICE = "deye-grid-bot"
STALE_MIN = float(os.getenv("HEALTH_STALE_MINUTES", "8"))
PI_SILENT_MIN = float(os.getenv("HEALTH_PI_SILENT_MINUTES", "10"))
PROC = Path("/proc")
MEM_FILE = BOT / "cloud" / ".health-state.json"


def env() -> dict:
    out = {}
    try:
        for line in (BOT / ".env").read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def sh(*cmd: str) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def log_tail(n_bytes: int = 200_000) -> str:
    p = BOT / "bot.log"
    try:
        with p.open("rb") as f:
            f.seek(max(0, p.stat().st_size - n_bytes))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def recent_conflict(tail: str, window_s: int = 900) -> bool:
    """A 409 Conflict line from the last 15 minutes (log lines start with 'YYYY-MM-DD HH:MM:SS')."""
    now = time.time()
    for line in tail.splitlines()[::-1]:
        if "Conflict" in line and ("terminated by other getUpdates" in line or "409" in line):
            try:
                ts = time.mktime(time.strptime(line[:19], "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                return True
            return now - ts < window_s
    return False


def mem_avail_mb() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def meminfo() -> dict:
    out = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            out[k] = int(v.split()[0]) // 1024
    except (OSError, ValueError):
        pass
    return out


def bot_rss_mb() -> int | None:
    """Resident memory of the bot process (systemd MainPID), MB."""
    pid = sh("systemctl", "show", "-p", "MainPID", "--value", SERVICE)
    try:
        for line in Path(f"/proc/{int(pid)}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return None


def tunnel_alive() -> bool:
    return bool(sh("pgrep", "-x", "cloudflared"))


def http_status(url: str, timeout: float = 6) -> int:
    """HTTP status of a GET (403 still means "answering"), 0 when nothing answers."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (OSError, ValueError):
        return 0


def web_check(rep: dict, mem: dict, now: float) -> None:
    """The screens' page (deye-hubweb), the data feed (deye-dataapi) and Caddy, if server-web.sh set them up."""
    hf = BOT / "cloud" / "web_host.txt"
    if not hf.exists():
        return
    host = hf.read_text().strip()
    w = {"hubweb": http_status("http://127.0.0.1:8790/") in (200, 403),
         "dataapi": http_status("http://127.0.0.1:8791/healthz") == 200,
         "caddy": sh("systemctl", "is-active", "caddy") == "active",
         "https": http_status(f"https://{host}/healthz", 8) == 200 if host else False}
    rep["web"] = w
    for k in ("hubweb", "dataapi", "caddy"):
        if not w[k]:
            rep["problems"].append(f"screens' web: {k} is not answering")
    if w["https"]:
        mem["https_ok_at"] = now
    elif mem.get("https_ok_at"):   # only once it has worked: before that the Oracle port rule may be missing
        rep["problems"].append(f"screens' web: https://{host} not reachable")


def tell_owner(e: dict, text: str) -> bool:
    token = e.get("TELEGRAM_BOT_TOKEN", "")
    try:
        owners = json.loads((BOT / "state.json").read_text()).get("owners", [])
    except (OSError, ValueError):
        owners = []
    if not token or not owners:
        return False
    ok = False
    for chat in owners:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=15)
            ok = True
        except OSError:
            pass
    return ok


def pi_stream_open(proc: Path | None = None) -> bool:
    """Is the Orange Pi's down stream connected? (a snapshot.py --stream started by the Pi key's forced command)"""
    for d in (proc or PROC).glob("[0-9]*"):
        try:
            cmd = (d / "cmdline").read_bytes()
            if b"snapshot.py\0--stream" not in cmd:
                continue
            if b"\0SSH_ORIGINAL_COMMAND=" in b"\0" + (d / "environ").read_bytes():
                return True
        except OSError:
            continue
    return False


def pi_check(rep: dict, mem: dict, now: float, heal: bool, seen: bool | None = None) -> None:
    seen = pi_stream_open() if seen is None else seen
    if seen:
        mem["pi_seen"] = now
    last = mem.get("pi_seen")
    rep["pi_silent_s"] = None if last is None else round(now - last)
    if last is None:
        return                                   # no Orange Pi on this setup (yet): nothing to watch
    down = now - last > PI_SILENT_MIN * 60
    if down:
        rep["problems"].append(f"Orange Pi silent for {round((now - last) / 60)} min")
        if heal and not mem.get("pi_down_told"):
            if tell_owner(env(), f"⚠️ Orange Pi не на зв'язку вже {round((now - last) / 60)} хв. Бот і зарядка працюють "
                                 "на сервері як завжди; без Pi немає AirPlay на колонки Google, локального читання "
                                 "інвертора, запасного Telegram і нічного бекапу Pi. Перевір живлення і мережу Pi."):
                mem["pi_down_told"] = now
                rep["actions"].append("told the owner the Orange Pi is silent")
    elif mem.get("pi_down_told") and heal:
        if tell_owner(env(), "✅ Orange Pi знову на зв'язку."):
            mem.pop("pi_down_told", None)
            rep["actions"].append("told the owner the Orange Pi is back")


def check(heal: bool = True) -> dict:
    now = time.time()
    try:
        mem = json.loads(MEM_FILE.read_text())
    except (OSError, ValueError):
        mem = {}
    cut_over = (BOT / ".cutover-done").exists()
    active = sh("systemctl", "is-active", SERVICE) == "active"
    if not active and sh("systemctl", "is-active", SERVICE) in ("activating", "deactivating", "reloading"):
        time.sleep(20)   # caught mid-restart (a release, a code update): look again before calling it down
        active = sh("systemctl", "is-active", SERVICE) == "active"
    live_age = None
    try:
        live_age = now - float(json.loads((BOT / "live.json").read_text()).get("written") or 0)
    except (OSError, ValueError, TypeError):
        pass
    du = shutil.disk_usage(BOT)
    mi = meminfo()
    swap_used = (mi["SwapTotal"] - mi["SwapFree"]) if "SwapTotal" in mi and "SwapFree" in mi else None
    rep = {
        "checked": now, "role": "active" if cut_over else "standby", "service": "active" if active else "stopped",
        "live_age_s": None if live_age is None else round(live_age),
        "conflict": recent_conflict(log_tail()), "disk_free_mb": du.free // 2**20, "mem_avail_mb": mem_avail_mb(),
        "disk_used_pct": round(100 * du.used / du.total), "swap_used_mb": swap_used, "bot_rss_mb": bot_rss_mb(),
        "tunnel": tunnel_alive(),
        "last_restart": mem.get("last_restart"), "problems": [], "actions": [],
        "version": (BOT / "VERSION").read_text().strip() if (BOT / "VERSION").exists() else None,
    }
    if cut_over:
        if not active:
            rep["problems"].append("bot service is not running")
        if live_age is None or live_age > STALE_MIN * 60:
            rep["problems"].append(f"live.json not updated for {None if live_age is None else round(live_age / 60)} min")
        if heal and active and (live_age is None or live_age > STALE_MIN * 60) \
                and now - (mem.get("last_restart") or 0) > 1800:
            sh("systemctl", "restart", SERVICE)
            mem["last_restart"] = rep["last_restart"] = now
            rep["actions"].append("restarted the bot (live.json was stale)")
    elif active:
        rep["problems"].append("bot runs on the server before cutover (.cutover-done missing)")
    if rep["conflict"]:
        mem.setdefault("conflict_seen_since", now)
    else:
        mem.pop("conflict_seen_since", None)
    if rep["conflict"]:
        rep["problems"].append("Telegram 409 Conflict: another copy of the bot is running (the Mac?)")
        if heal and now - (mem.get("conflict_told") or 0) > 6 * 3600 and now - mem.get("conflict_seen_since", now) > 300 and recent_conflict(log_tail(), 180):
            if tell_owner(env(), "⚠️ Two copies of the power bot are running (Oracle server + another one, "
                                 "probably the Mac). The Mac standby steps aside by itself within a minute; if this message "
                                 "comes again, stop the Mac copy: bash ~/Developer/deye-grid-bot/mac-setup.sh stop"):
                mem["conflict_told"] = now
                rep["actions"].append("told the owner about the second copy")
    if rep["disk_free_mb"] < 500:
        rep["problems"].append(f"low disk: {rep['disk_free_mb']} MB free")
    if rep["disk_used_pct"] > 85:
        rep["problems"].append(f"disk {rep['disk_used_pct']}% full")
    if rep["bot_rss_mb"] is not None and rep["bot_rss_mb"] > 500:
        rep["problems"].append(f"bot uses {rep['bot_rss_mb']} MB RAM")
    if swap_used is not None and swap_used > 1024:
        rep["problems"].append(f"heavy swapping: {swap_used} MB swap in use")
    # cloudflared is the bot's child (webapp.py restarts dead tunnels itself): report only
    fixed = env().get("MINIAPP_URL", "").strip()
    if fixed:   # Mini App on a fixed HTTPS address (Caddy), no tunnel: check it from outside instead
        rep["miniapp"] = http_status(fixed.rstrip("/") + "/healthz", 8) == 200
        if cut_over and active and not rep["miniapp"]:
            rep["problems"].append("Mini App address not answering")
    elif cut_over and active and not rep["tunnel"] and live_age is not None and live_age < STALE_MIN * 60:
        rep["problems"].append("Mini App tunnel (cloudflared) is not running")
    if rep["mem_avail_mb"] is not None and rep["mem_avail_mb"] < 100:
        rep["problems"].append(f"low memory: {rep['mem_avail_mb']} MB available")
    web_check(rep, mem, now)
    pi_check(rep, mem, now, heal)
    rep["ok"] = not rep["problems"]
    for path, data in ((MEM_FILE, mem), (BOT / "cloud-health.json", rep)):
        try:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(data))
            os.replace(tmp, path)
            st = (BOT / "state.json").stat() if (BOT / "state.json").exists() else BOT.stat()
            os.chown(path, st.st_uid, st.st_gid)   # the timer runs as root; keep files the bot user's
        except (OSError, PermissionError):
            pass
    return rep


if __name__ == "__main__":
    r = check(heal="--no-heal" not in sys.argv)
    if "--json" in sys.argv:
        print(json.dumps(r, indent=1))
    else:
        print(("OK" if r["ok"] else "PROBLEM: " + "; ".join(r["problems"]))
              + (" | " + "; ".join(r["actions"]) if r["actions"] else ""))
    sys.exit(0 if r["ok"] else 1)
