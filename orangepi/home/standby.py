#!/usr/bin/env python3
"""Orange Pi standby for the server bot: the FIRST standby, ahead of the Mac's (stdlib only).

The rules are cloud/failover.py's, unchanged (the copy in /opt/deye-home/bot/cloud): take over only after the
server has been silent for 3 min AND its web page, an SSH probe and the stream all fail AND the Pi reaches
api.telegram.org; run bot.py with DEYE_FAILOVER=1 (alerts only, never an inverter write); step aside the moment
the server bot is back (probe) or Telegram answers 409 twice. Only one bot ever polls the token.

What this adds for the Pi:
  * "silent" comes from the Pi's own data stream (deye-home-mirror: /opt/deye-home/.cloud-mirror/status.json)
  * SSH goes with the Pi's own key, which the server's gate (stream-gate.py) lets run only the stream,
    failover's probe and the daily state copy
  * a heartbeat (bot/.cloud-mirror/pi-standby.json) the Mac reads: while it is fresh the Mac never takes over
  * while the Mac's standby leads (fresh bot/.mac-leading, written by the Mac) the Pi only watches
  * daily: the server's chats and preferences (snapshot.py --state), so the standby talks to the same people

    python3 standby.py            the watcher (deye-home-standby.service)
    python3 standby.py --drill    takeover and handback with a fake server and a fake bot: nothing real is touched
Off switch: touch /opt/deye-home/bot/.no-failover
"""
from __future__ import annotations
import io, json, os, subprocess, sys, tarfile, tempfile, time
from pathlib import Path

HOME = Path(os.getenv("DEYE_HOME_DIR", "/opt/deye-home"))
BOT = HOME / "bot"
sys.path.insert(0, str(BOT / "cloud"))
import failover  # noqa: E402

TICK = 5
STALL = 330                 # mirror.py's: no stream frame for this long = the server is silent
MAC_FRESH = 90              # the Mac rewrites .mac-leading every 30 s while it leads
STATE_EVERY = 86400
STANDBY_STATE = ("state.json", "settings_override.json", "notify_prefs.json", "air_prefs.json", "family.json",
                 "invites.json", "dashboard.json", "charge_backup.json", "changes.json")   # = mirror.STANDBY_STATE


def log(*a) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), "standby:", *a, flush=True)


def conf() -> dict:
    c = {"SSH_USER": "ubuntu", "REMOTE_DIR": "deye-grid-bot", "HOST": ""}
    try:
        for line in (HOME / "cloud/cloud.conf").read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                c[k.strip()] = v.strip()
    except OSError:
        pass
    return c


def ssh_run(cmd: str, timeout: int) -> subprocess.CompletedProcess:
    c = conf()
    key = os.getenv("DEYE_CLOUD_KEY", str(Path.home() / ".ssh/deye_orangepi"))
    return subprocess.run(["ssh", "-i", key, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                           "-o", "StrictHostKeyChecking=accept-new", f"{c['SSH_USER']}@{c['HOST']}", cmd],
                          capture_output=True, timeout=timeout)


def web_host() -> str | None:
    try:
        return (BOT / "cloud/web_host.txt").read_text().strip() or None
    except OSError:
        return None


def stream_online(now: float, status: Path | None = None) -> bool:
    try:
        st = json.loads((status or HOME / ".cloud-mirror/status.json").read_text())
    except (OSError, ValueError):
        return False
    return now - float(st.get("ok") or 0) < STALL


def mac_leading(now: float, flag: Path | None = None) -> bool:
    try:
        return now - int((flag or BOT / ".mac-leading").read_text().strip()) < MAC_FRESH
    except (OSError, ValueError):
        return False


def put(name: str, data: bytes) -> None:
    json.loads(data)                                      # only whole, valid JSON replaces a file
    tmp = BOT / (name + ".standby-tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, 0o600)
    os.replace(tmp, BOT / name)


def pull_state(run=ssh_run) -> list[str]:
    r = run(f"cd {conf()['REMOTE_DIR']} && /usr/bin/python3 cloud/snapshot.py --state", 180)
    if r.returncode:
        raise RuntimeError(r.stderr.decode(errors="replace")[-300:])
    done = []
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tar:
        for m in tar.getmembers():
            if m.isfile() and m.name in STANDBY_STATE:
                put(m.name, tar.extractfile(m).read())
                done.append(m.name)
    return done


def heartbeat(state: str, fo, now: float, extra: dict | None = None) -> None:
    failover.STATE.mkdir(exist_ok=True)
    hb = {"at": now, "state": state, "leading": bool(fo.st.get("leading")), **(extra or {})}
    tmp = failover.STATE / "pi-standby.tmp"
    tmp.write_text(json.dumps(hb))
    os.replace(tmp, failover.STATE / "pi-standby.json")


def step(fo, now: float, online: bool, mac: bool) -> str:
    """One tick: the Mac's standby leading -> only watch; otherwise failover's own rules."""
    if mac and not (fo.st.get("leading") or fo._running()):
        fo.silent_since = None
        return "mac leading"
    return fo.tick(online)


def main() -> None:
    fo = failover.Failover(ssh_run=ssh_run, web_host=web_host())
    log("watching (first standby; Mac goes second)")
    last, state_at = None, 0.0
    try:
        state_at = float(json.loads((failover.STATE / "pi-standby.json").read_text()).get("state_at") or 0)
    except (OSError, ValueError):
        pass
    while True:
        now = time.time()
        try:
            state = step(fo, now, stream_online(now), mac_leading(now))
        except Exception as e:
            state = "error"
            log("tick:", e)
        if state != last:
            log(state)
            last = state
        if state == "standby" and now - state_at > STATE_EVERY:
            try:
                log("state copied:", ", ".join(pull_state()))
                state_at = now
            except Exception as e:
                log("state copy:", e)
                state_at = now - STATE_EVERY + 3600
        heartbeat(state, fo, now, {"state_at": state_at})
        time.sleep(TICK)


# ------------------------------------------------------------------------------------------- drill ----
def _env_has(pid: int, item: bytes) -> bool:
    """The child's environment (Linux /proc; elsewhere trust failover.start_bot). Waits for its exec."""
    env = Path(f"/proc/{pid}/environ")
    if not Path("/proc/self/environ").exists():
        return True
    for _ in range(40):
        try:
            if item in env.read_bytes().split(b"\0") and b"sleep" in Path(f"/proc/{pid}/cmdline").read_bytes():
                return True
        except OSError:
            pass
        time.sleep(0.05)
    return False


def drill() -> int:
    """Takeover and handback on a fake clock with a fake server and a stand-in bot (sleep): no Telegram, no SSH,
    no real state is touched (failover's files go to a temp folder)."""
    tmp = Path(tempfile.mkdtemp(prefix="standby-drill-"))
    failover.BOT, failover.STATE = tmp, tmp / ".cloud-mirror"
    failover.FILE, failover.OFF = failover.STATE / "failover.json", tmp / ".no-failover"
    fake_bot = tmp / "fake-bot.sh"
    fake_bot.write_text("#!/bin/sh\nexec sleep 3600\n")
    fake_bot.chmod(0o755)
    clock = [1_000_000.0]
    server = {"reachable": True, "bot": True}

    class R:
        def __init__(self, rc, out): self.returncode, self.stdout, self.stderr = rc, out, b""

    def fake_ssh(cmd, timeout):
        if not server["reachable"]:
            return R(255, b"")
        return R(0 if server["bot"] else 3, b"active\n12\n" if server["bot"] else b"inactive\n999999\n")

    fo = failover.Failover(ssh_run=fake_ssh, web_host="server.invalid", python=str(fake_bot),
                           now=lambda: clock[0], tcp=lambda h, p=443: h == "api.telegram.org")
    fo.st = {"leading": False, "events": []}
    seen = []

    def run_for(seconds: int, online: bool, mac: bool = False) -> str:
        end = clock[0] + seconds
        s = ""
        while clock[0] < end:
            s = step(fo, clock[0], online, mac)
            if not seen or seen[-1] != s:
                seen.append(s)
            clock[0] += TICK
        return s

    checks = []
    def check(name, ok):
        checks.append((name, ok))
        print(("  ✓ " if ok else "  ✗ ") + name)

    print("drill: fake server, fake clock, stand-in bot (sleep); nothing real is touched")
    check("server fine -> standby", run_for(60, online=True) == "standby" and not fo._running())
    server.update(reachable=False)
    check("server silent 2 min -> still only watching", run_for(120, online=False) in ("watching",) and not fo._running())
    check("silent > 3 min, Telegram reachable -> takes over", run_for(90, online=False) == "leading" and fo._running())
    pid = fo.proc.pid if fo.proc else None
    check("stand-in bot runs with DEYE_FAILOVER=1", bool(pid) and _env_has(pid, b"DEYE_FAILOVER=1"))
    server.update(reachable=True, bot=True)
    check("server bot back -> steps aside within 30 s", run_for(35, online=True) == "standby" and not fo._running())
    check("right after stepping aside -> paused, no new takeover", run_for(240, online=False) == "paused")
    clock[0] += failover.PAUSE_AFTER_YIELD
    server.update(reachable=False)
    check("Mac standby leading -> Pi only watches", run_for(400, online=False, mac=True) == "mac leading" and not fo._running())
    fo.stop_bot("drill over") if fo._running() else None
    print("states seen:", " -> ".join(seen))
    print("events:", "; ".join(f"{e['what']} ({e['why']})" for e in fo.st.get("events", [])))
    __import__("shutil").rmtree(tmp, ignore_errors=True)
    bad = [n for n, ok in checks if not ok]
    print("drill " + ("PASSED" if not bad else "FAILED: " + ", ".join(bad)))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(drill() if "--drill" in sys.argv else main())
