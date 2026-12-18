#!/usr/bin/env python3
"""One watchdog for the whole home system (Mac side, stdlib only). launchd runs it every 2 minutes.

    python3 cloud/watchdog.py            one round (what launchd runs)
    python3 cloud/watchdog.py status     what it saw last, per part
    python3 cloud/watchdog.py install    run every 2 min from now on (launchd com.deye-watchdog)
    python3 cloud/watchdog.py uninstall

Each round checks the bot on the server, the server's screen page, the Hub page server (hubcast), the cameras,
the Mac<->server mirror, the menu bar widget, the TV agent and the Mac's disk. Something down is fixed the gentle
way (restart that one part, at most once per 10 min). Telegram hears about it only when a fix did not help:
one message per problem, nothing on recovery, nothing for things that fixed themselves. The server's own
health check (cloud/health.py) keeps restarting a stuck bot; this one never touches the bot or the inverter.
Its last view is in watchdog.json (the status page shows it).

Two places (2026-12-18, the Mac is being freed): WATCHDOG_ROLE=pi runs it on the Orange Pi (deye-home-watchdog.timer,
every 2 min): the home parts there (hubcast, cameras, the Pi's mirror stream, the bot standby, the TV agent when it
runs there, the Pi's memory and disk) plus the server bot and server page; fixes are `sudo systemctl restart` of
that one deye-home unit. Telegram uses the standby bot's .env (WATCHDOG_ENV). On the Mac (the default role) it then
keeps only what is still the Mac's (widget, the C22 go2rtc, the Mac mirror, disk) and watches the Pi's watchdog
heartbeat instead of the parts the Pi covers, so nothing is reported twice.
"""
from __future__ import annotations
import json, os, plistlib, shutil, socket, subprocess, sys, time, urllib.parse, urllib.request
from pathlib import Path

BOT = Path(__file__).resolve().parent.parent
STATE = BOT / "watchdog.json"
LABEL = "com.deye-watchdog"
PLIST = Path.home() / f"Library/LaunchAgents/{LABEL}.plist"
UID = os.getuid()
ROLE = "pi" if os.environ.get("WATCHDOG_ROLE") == "pi" else "mac"
FIX_GAP = 600          # one fix per part per 10 min
NO_FIX_ALERT = 8       # a part we can't fix ourselves: tell the owner after 8 failed rounds (~16 min)


def sh(*cmd, timeout=60) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def kickstart(label: str) -> str:
    r = sh("launchctl", "kickstart", "-k", f"gui/{UID}/{label}")
    return "restarted " + label if r.returncode == 0 else f"restart {label} failed: {r.stderr.strip()[:120]}"


def online() -> bool:
    for host in ("1.1.1.1", "8.8.8.8"):
        try:
            socket.create_connection((host, 443), timeout=4).close()
            return True
        except OSError:
            pass
    return False


def read_json(p: Path) -> dict:
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return {}


def get_json(url: str, timeout=10) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read())


def token(name: str) -> str:
    try:
        return (BOT / name).read_text().strip()
    except OSError:
        return ""


DEFAULT_HUBCAST = "http://127.0.0.1:8790"


def hubcast_url() -> str:
    """Where hubcast answers: HUBCAST_URL, else the first line of hubcast_url.txt, else this Mac (127.0.0.1:8790).
    Only http(s)://host[:port]; anything else falls back to the default."""
    u = (os.environ.get("HUBCAST_URL") or (token("hubcast_url.txt").splitlines() or [""])[0]).strip().rstrip("/")
    p = urllib.parse.urlparse(u)
    return u if p.scheme in ("http", "https") and p.hostname and not p.path and not p.query else DEFAULT_HUBCAST


def hubcast_local() -> bool:
    return urllib.parse.urlparse(hubcast_url()).hostname in ("127.0.0.1", "localhost", "::1")


def tv_agent_where() -> str:
    """'mac' (launchd com.luma-tv-agent, the default) or user@host whose systemd runs deye-home-tv (TV_AGENT or tv_agent.txt)."""
    w = (os.environ.get("TV_AGENT") or (token("tv_agent.txt").splitlines() or [""])[0]).strip()
    return w if w and w != "mac" and all(ch.isalnum() or ch in "@.-_" for ch in w) and "@" in w else "mac"


def server_conf() -> dict:
    c = {"SSH_USER": "ubuntu", "KEY": "~/.ssh/oracle_bot", "REMOTE_DIR": "deye-grid-bot", "HOST": ""}
    p = BOT / "cloud/cloud.conf"
    if p.exists():
        for line in p.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                c[k.strip()] = v.strip()
    return c


def ssh(cmd: str) -> str:
    c = server_conf()
    r = sh("ssh", "-i", os.path.expanduser(c["KEY"]), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
           f"{c['SSH_USER']}@{c['HOST']}", cmd, timeout=60)
    return "done" if r.returncode == 0 else f"failed: {(r.stderr or r.stdout).strip()[:120]}"


# ------------------------------------------------------------------ checks ----
# each returns (ok, detail); a check may raise, which counts as not ok
def c_hubcast():
    d = get_json(f"{hubcast_url()}/api/hub?k={urllib.parse.quote(token('hub_token.txt'))}", timeout=8)
    return bool(d), f"Hub page server answers (v{d.get('release', '?')})"


def c_cameras():
    d = get_json(f"{hubcast_url()}/api/hub?k={urllib.parse.quote(token('hub_token.txt'))}", timeout=8)
    errs = [f"{c.get('name')}: {c.get('error')}" for c in d.get("cams") or [] if c.get("error")]
    return not errs, ("; ".join(errs) if errs else f"{len(d.get('cams') or [])} cameras without errors")


def c_mirror():
    st = read_json(BOT / ".cloud-mirror/status.json")
    age = time.time() - (st.get("ok") or 0)
    return age < 600, f"last good pull {int(age // 60)} min ago" + (f", error: {st.get('error')}" if st.get("error") else "")


def c_server_bot():
    h = read_json(BOT / "cloud-health.json")
    age = time.time() - (h.get("checked") or 0)
    if age > 900:
        return False, f"no server health report for {int(age // 60)} min"
    probs = h.get("problems") or []
    return not probs, ("; ".join(probs) if probs else f"bot {h.get('service')}, v{h.get('version') or '?'}, live data {h.get('live_age_s')} s old")


def c_server_page():
    host = token("cloud/web_host.txt")
    d = get_json(f"https://{host}/api/hub?k={urllib.parse.quote(token('server_web_token.txt'))}", timeout=12)
    return bool(d), f"https://{host} answers (v{d.get('release', '?')})"


def c_miniapp():
    host = token("cloud/web_host.txt")
    url = f"https://app.{host}/healthz"
    try:
        with urllib.request.urlopen(url, timeout=12) as r:
            return r.status == 200, f"{url} answers"
    except Exception as e:
        return False, f"{url}: {str(e)[:120]}"


def c_widget():
    return sh("pgrep", "-x", "DeyeEnergy").returncode == 0, "Deye Energy is running"


def c_tv_agent():
    w = tv_agent_where()
    if w != "mac":
        r = sh("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", w, "systemctl is-active deye-home-tv", timeout=30)
        good = r.stdout.strip() == "active"
        return good, f"TV agent on {w.split('@')[-1]} " + ("running" if good else (r.stdout.strip() or "not reachable"))
    r = sh("launchctl", "print", f"gui/{UID}/com.luma-tv-agent")
    return "state = running" in r.stdout, "TV agent " + ("running" if "state = running" in r.stdout else "not running")


def c_disk():
    free = shutil.disk_usage(str(BOT)).free / 2**30
    return free > 3, f"{free:.1f} GB free on the Mac"


def restart_unit(unit: str) -> str:
    """The Pi: restart one deye-home unit (oleksandr has passwordless sudo there)."""
    r = sh("sudo", "-n", "systemctl", "restart", unit)
    return "restarted " + unit if r.returncode == 0 else f"restart {unit} failed: {(r.stderr or r.stdout).strip()[:120]}"


def unit_active(unit: str) -> bool:
    return sh("systemctl", "is-active", unit).stdout.strip() == "active"


def file_age(p: Path) -> float:
    try:
        return time.time() - p.stat().st_mtime
    except OSError:
        return 1e9


def c_pi_standby():
    """The Telegram bot standby on the Pi writes its heartbeat every ~30 s (orangepi/home/standby.py)."""
    hb = read_json(BOT / "bot/.cloud-mirror/pi-standby.json")
    age = time.time() - float(hb.get("at") or 0)
    return age < 300, f"bot standby {hb.get('state', '?')}, heartbeat {int(age)} s old"


def c_pi_memory():
    try:
        avail = int(next(l.split()[1] for l in open("/proc/meminfo") if l.startswith("MemAvailable:"))) / 1024
    except (OSError, StopIteration, ValueError):
        return False, "cannot read /proc/meminfo"
    free = shutil.disk_usage(str(BOT)).free / 2**30
    return avail > 60 and free > 1, f"{avail:.0f} MB memory available, {free:.1f} GB disk free on the Pi"


def pi_target() -> str:
    """user@host of the Orange Pi (cloud/orangepi.txt), or ''."""
    w = (token("cloud/orangepi.txt").splitlines() or [""])[0].strip()
    return w if "@" in w and all(ch.isalnum() or ch in "@.-_" for ch in w) else ""


def c_pi_watchdog():
    """The Mac's view of the Pi: its watchdog ran in the last 10 min and saw no part failing for long."""
    pi = pi_target()
    r = sh("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=4", "-o",
           "ServerAliveCountMax=2", pi, "cat /opt/deye-home/watchdog.json", timeout=20)
    st = json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else {}
    age = time.time() - float(st.get("checked") or 0)
    if age > 600:
        return False, f"the Pi's watchdog silent for {int(age // 60)} min" + ("" if st else " (Pi not reachable)")
    bad = [n for n, p in (st.get("parts") or {}).items() if p.get("ok") is False and p.get("fails", 0) >= 3]
    return True, "Pi watchdog ran %d s ago%s" % (age, f"; failing there: {', '.join(bad)}" if bad else "")


def c_go2rtc_c22():
    """The Mac's go2rtc that holds the Xiaomi C22 login (the Pi can't relay that camera to Apple Home)."""
    d = get_json("http://127.0.0.1:1984/api/streams", timeout=6)
    # go2rtc answering is the check; the C22 itself may be switched off or taken out of the config on purpose
    # (2026-12-18), which is not something a restart fixes, so it is only reported.
    return True, "go2rtc answers" + (" with the C22 stream" if "c22" in d else " (no C22 stream configured)")


CHECKS_PI = [
    ("server_bot", "бот на сервері", c_server_bot, None, True),
    ("server_page", "сторінка екранів на сервері", c_server_page, None, True),
    ("mirror", "зв'язок Orange Pi із сервером", c_mirror, lambda: restart_unit("deye-home-mirror"), True),
    ("hubcast", "показ на Nest Hub (hubcast)", c_hubcast, lambda: restart_unit("deye-home-hubcast"), False),
    ("cameras", "камери", c_cameras, lambda: restart_unit("deye-home-hubcast"), False),
    ("standby", "запасний бот на Orange Pi", c_pi_standby, lambda: restart_unit("deye-home-standby"), False),
    ("pi", "пам'ять і диск Orange Pi", c_pi_memory, None, False),
]


def checks() -> list:
    """What this machine watches. The Pi: CHECKS_PI (+ the TV agent when its unit is enabled there). The Mac: all of
    CHECKS while nothing runs on the Pi; once hubcast runs on the Pi, the Pi's watchdog covers the server and the
    home parts there, and the Mac keeps its own parts and watches the Pi's watchdog instead."""
    if ROLE == "pi":
        tv = [("tv_agent", "агент телевізора", lambda: (unit_active("deye-home-tv"), "TV agent unit"),
               lambda: restart_unit("deye-home-tv"), False)] if sh("systemctl", "is-enabled", "deye-home-tv").stdout.strip() == "enabled" else []
        # A caster stopped on purpose (the Hub cast from the Mac again, 18 Dec) is not watched, so never restarted.
        cast = sh("systemctl", "is-enabled", "deye-home-hubcast").stdout.strip() == "enabled"
        return [c for c in CHECKS_PI if cast or c[0] not in ("hubcast", "cameras")] + tv
    if hubcast_local() or not pi_target():
        return CHECKS
    mine = [c for c in CHECKS if c[0] in ("mirror", "widget", "disk") or (c[0] == "tv_agent" and tv_agent_where() == "mac")]
    extra = [("pi_watchdog", "сторожовий таймер на Orange Pi", c_pi_watchdog, None, False)]
    if (Path.home() / "Library/LaunchAgents/com.deye-go2rtc.plist").exists():
        extra.append(("go2rtc", "камера C22 (go2rtc на Mac)", c_go2rtc_c22, lambda: kickstart("com.deye-go2rtc"), False))
    return mine + extra


CHECKS = [  # name, label (Ukrainian, for the owner), check, fix (None: report only), needs internet
    ("server_bot", "бот на сервері", c_server_bot, None, True),
    ("server_page", "сторінка екранів на сервері", c_server_page, lambda: ssh("sudo systemctl restart deye-hubweb"), True),
    # the Mini App is the bot's own web server (behind Caddy): report only, never restart the bot from here
    ("miniapp", "Mini App у Telegram", c_miniapp, None, True),
    ("mirror", "зв'язок Mac із сервером", c_mirror, lambda: kickstart("com.deye-cloud-mirror"), True),
    # hubcast / the TV agent elsewhere (the Orange Pi): checked and reported, restarted only when they run on this Mac
    ("hubcast", "показ на Nest Hub (hubcast)", c_hubcast, lambda: kickstart("com.deye-hubcast") if hubcast_local() else "runs elsewhere: not restarted", False),
    ("cameras", "камери", c_cameras, lambda: kickstart("com.deye-hubcast") if hubcast_local() else "runs elsewhere: not restarted", False),
    ("widget", "віджет Deye Energy", c_widget, lambda: kickstart("com.deye-energy"), False),
    ("tv_agent", "агент телевізора", c_tv_agent, lambda: kickstart("com.luma-tv-agent") if tv_agent_where() == "mac" else "runs elsewhere: not restarted", False),
    ("disk", "місце на диску Mac", c_disk, None, False),
]


def telegram(text: str) -> bool:
    try:
        env = Path(os.environ.get("WATCHDOG_ENV") or BOT / ".env")     # the Pi: the standby bot's .env
        e = dict(l.split("=", 1) for l in env.read_text().splitlines() if "=" in l and not l.startswith("#"))
        tok = e.get("TELEGRAM_BOT_TOKEN", "").strip().strip("'\"")
        chat = e.get("ALLOWED_CHAT_IDS", "").strip().strip("'\"").split(",")[0].strip()
        if not (tok and chat):
            return False
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data, timeout=15).read()
        return True
    except Exception:
        return False


def round_() -> dict:
    now = time.time()
    st = read_json(STATE)
    parts = st.get("parts", {})
    net = online()
    active = checks()
    parts = {n: p for n, p in parts.items() if n in {c[0] for c in active}}   # a part another machine took over
    for name, label, check, fix, needs_net in active:
        p = parts.setdefault(name, {"fails": 0, "fixed_at": 0, "alerted": False})
        if needs_net and not net:
            p.update(ok=None, detail=f"no internet on the {'Pi' if ROLE == 'pi' else 'Mac'}: not checked", at=now)
            continue
        try:
            good, detail = check()
        except Exception as ex:
            good, detail = False, f"{type(ex).__name__}: {str(ex)[:160]}"
        p.update(ok=good, detail=detail, at=now)
        if good:
            p.update(fails=0, alerted=False)
            continue
        p["fails"] += 1
        # 2 bad rounds in a row (not a blip): fix it once; still bad 3 rounds after that (~6 min): tell the owner.
        if fix and p["fails"] == 2 and now - p["fixed_at"] > FIX_GAP:
            p["action"], p["fixed_at"] = fix(), now
            continue
        if not p["alerted"] and p["fails"] >= (5 if fix else NO_FIX_ALERT):
            p["alerted"] = telegram(f"⚠️ Не вдалося полагодити: {label}" + (" (Orange Pi)" if ROLE == "pi" else "") + f".\n{detail}"
                                    + (f"\nСпробував: {p.get('action')}" if fix and p.get("action") else "")
                                    + "\nПеревірка: ./release.sh status")
    st = {"checked": now, "online": net, "role": ROLE, "parts": parts}
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1))
    os.replace(tmp, STATE)
    return st


def install() -> None:
    if ROLE == "pi":
        raise SystemExit("on the Pi: orangepi/home/setup.sh installs deye-home-watchdog.timer")
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps({
        "Label": LABEL, "ProgramArguments": ["/usr/bin/python3", "-I", str(Path(__file__).resolve())],
        "WorkingDirectory": str(BOT), "StartInterval": 120, "RunAtLoad": True,
        "StandardOutPath": str(BOT / "watchdog.log"), "StandardErrorPath": str(BOT / "watchdog.log"),
    }))
    sh("launchctl", "bootout", f"gui/{UID}/{LABEL}")
    r = sh("launchctl", "bootstrap", f"gui/{UID}", str(PLIST))
    print("watchdog runs every 2 min" if r.returncode == 0 else "launchctl: " + r.stderr)


def main(argv: list[str]) -> None:
    cmd = argv[0] if argv else "round"
    if cmd == "install":
        install()
    elif cmd == "uninstall":
        sh("launchctl", "bootout", f"gui/{UID}/{LABEL}")
        PLIST.unlink(missing_ok=True)
        print("watchdog removed")
    elif cmd == "status":
        st = read_json(STATE) or round_()
        for name, p in st.get("parts", {}).items():
            mark = "✓" if p.get("ok") else ("·" if p.get("ok") is None else "✗")
            print(f"{mark} {name:<12} {p.get('detail', '')}" + (f"  [last fix: {p['action']}]" if p.get("action") and not p.get("ok") else ""))
    else:
        round_()


if __name__ == "__main__":
    main(sys.argv[1:])
