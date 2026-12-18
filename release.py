#!/usr/bin/env python3
"""One release for the whole home system: bot (server), server kit, Nest Hub page, Mac widget, TV apps.

    ./release.sh                 test, back up, then ship every part with one shared version number
    ./release.sh --full          also run the slow stress tests (~70 s)
    ./release.sh --tv            also update the TV apps, only on a TV that is idle (nothing playing, remote
                                 untouched for 2 min) and only apps already installed there
    ./release.sh --dry-run       tests and the plan only, nothing shipped
    ./release.sh --hold macapp   leave a folder that another thread is still editing out of this release
    ./release.sh --restart-hub   also restart hubcast (after a .env change: camera names, settings)
    ./release.sh --no-pi         leave the Orange Pi alone this time (no deploy, no status over ssh)
    ./release.sh status          which version every part runs right now
    ./release.sh rollback [VER]  ship the previous release (or VER) again, everywhere, in one step
    ./release.sh list            past releases

Rules it keeps: it never changes inverter settings (it ships code only); the Hub reloads once per release;
pending edits by other threads are committed into the release only when they have been still for 60 s;
known test failures (release-known-failures.txt) don't block, any new failure does.
"""
from __future__ import annotations
import datetime as dt, json, os, plistlib, re, shlex, shutil, subprocess, sys, tarfile, io, time, urllib.parse, urllib.request
from pathlib import Path

BOT = Path(__file__).resolve().parent
sys.path.insert(0, str(BOT / "cloud"))
import mirror  # noqa: E402  (the existing Mac->server link: ssh, code_files, push)
MAC_ONLY = set(getattr(mirror, "HOME_ONLY", ())) | {"hubcast.py", "livelan.py"}   # Mac-side services: never server bot code
mirror.HOME_ONLY = set(getattr(mirror, "HOME_ONLY", ())) | MAC_ONLY                  # so code_files()/push never ship them either
MAC_ONLY_TESTS = {"test_livelan.py", "test_tv_agent.py", "test_release_pi.py", "test_orangepi_home.py", "test_watchdog.py", "test_camrelay.py", "test_release_tv.py", "test_release_nightly.py", "test_release_guard.py"}                                                  # need a Mac-only module: not run on the server
import tempfile  # noqa: E402

PY = str(BOT / ".venv/bin/python") if (BOT / ".venv/bin/python").exists() else sys.executable
VERSION = BOT / "VERSION"
KNOWN = BOT / "release-known-failures.txt"
REL_DIR = BOT / ".release"            # what the Mac's Hub page server reads (hubcast.hub_file)
BACKUPS = BOT / "releases"            # Mac-side copies of the installed widget and Hub page, last 8
APP = Path.home() / "Applications/Deye Energy.app"
UID = os.getuid()
TESTS_FAST = ["test_bot.py", "test_features.py", "test_stations.py", "test_charge_now.py", "test_safeguards.py", "test_livelan.py", "test_tv_agent.py", "test_release_pi.py", "test_orangepi_home.py", "test_watchdog.py", "test_charge_presets.py", "test_charging_rule.py", "test_fast_climb.py", "test_night_watch.py", "test_camrelay.py", "test_climb_rules.py", "test_pause_visible.py", "test_charge_now_step.py", "test_restart_return.py", "test_tg_design.py", "test_fast_mode.py", "test_grid_sense.py", "test_rounds.py", "test_release_tv.py", "test_release_nightly.py", "test_release_guard.py", "test_replay_climb.py", "test_deye_upstream.py", "test_local_scale.py", "test_round_e.py"]   # each run only if it exists
TV_PKGS = {"com.deye.tvdash": "tvapp/dom-energia.apk",
           "dev.luma.tv.local": "screens/luma-tv/luma-tv-local/dist/luma-tv.apk",
           "dev.luma.proj": "screens/luma-tv/projector-app/dist/luma-proj.apk"}
SRC = BOT   # the tree being released: HEAD plus this release's edits, never files held back (--hold)
NEVER_ADB = ("192.168.86.85", "192.168.86.218")   # the owner's phone and another device: never touch
# The Orange Pi (orangepi/home/): cloud/orangepi.txt holds its ssh target (e.g. oleksandr@192.168.86.216). When it
# exists, every Hub release also goes to the Pi's /opt/deye-home; a Mac hubcast whose plist is parked is left alone.
PI_CONF = BOT / "cloud/orangepi.txt"
PI_DIR = "/opt/deye-home"
PI_FILES = ("hubcast.py", "hub.html", "anker_wanted.py", "VERSION", "screens/luma-tv/tv-agent.py",
            "screens/luma-tv/tv-connect.sh", "cloud/mirror.py", "orangepi/home/standby.py")
PI_PATH = {"screens/luma-tv/tv-agent.py": "luma-tv/tv-agent.py", "screens/luma-tv/tv-connect.sh": "luma-tv/tv-connect.sh",
           "orangepi/home/standby.py": "standby.py"}
PI_UNITS = (("hubcast.py", "deye-home-hubcast"), ("cloud/mirror.py", "deye-home-mirror"),
            ("screens/luma-tv/tv-agent.py", "deye-home-tv"), ("orangepi/home/standby.py", "deye-home-standby"),
            ("cloud/failover.py", "deye-home-standby"))
HUB_PLIST = Path.home() / "Library/LaunchAgents/com.deye-hubcast.plist"


def say(msg: str) -> None:
    print(msg, flush=True)


def ok(msg: str) -> None:
    say("✓ " + msg)


def die(msg: str) -> "None":
    say("✗ " + msg)
    sys.exit(1)


def run(cmd, check=True, cwd=BOT, timeout=900, env=None, quiet=False) -> subprocess.CompletedProcess:
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env,
                           shell=isinstance(cmd, str))
    except subprocess.TimeoutExpired as e:
        # A hung step (2026.12.18.5: the Pi took SSH but never answered) must fail like any other, not crash the
        # release between deploy steps with no rollback: check=False callers get exit code 124 and decide.
        r = subprocess.CompletedProcess(cmd, 124, e.stdout if isinstance(e.stdout, str) else "",
                                        f"timed out after {timeout} s")
    if check and r.returncode:
        out = (r.stdout + r.stderr).strip()
        die(f"{cmd if isinstance(cmd, str) else ' '.join(map(str, cmd))} failed:\n{out[-3000:]}")
    return r


def git(*a, check=True) -> str:
    return run(["git", *a], check=check).stdout.strip()


def tags() -> list[str]:
    return [t for t in git("tag", "--list", "v*", "--sort=-creatordate").splitlines() if t]


def current() -> str:
    return VERSION.read_text().strip() if VERSION.exists() else "0"


def next_version() -> str:
    today = dt.date.today().strftime("%Y.%m.%d")
    n = [int(t.rsplit(".", 1)[1]) for t in tags() if t[1:].startswith(today + ".")]
    return f"{today}.{max(n, default=0) + 1}"


# ---------------------------------------------------------------- sources ----
def make_export(pend: list[str]) -> Path:
    """A clean copy to test and ship from: the last commit plus the pending edits that go in. Edits held back,
    or made by another thread while the release runs, never reach the server or the Hub."""
    tmp = Path(tempfile.mkdtemp(prefix="deye-release-"))
    run(f"git archive HEAD | tar -x -C {shlex.quote(str(tmp))}")
    for f in pend:
        src, dst = BOT / f, tmp / f
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", ".build"))
        elif src.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        else:
            dst.unlink(missing_ok=True)
    return tmp


def use_src(path: Path) -> None:
    global SRC
    SRC = path
    mirror.BOT, mirror.HERE = path, path / "cloud"     # mirror.push / code_files read from here (its state stays put)


# ------------------------------------------------------------------ tests ----
def known() -> dict:
    out = {"mac": set(), "server": set()}
    if KNOWN.exists():
        for line in KNOWN.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if ":" in line and line.split(":", 1)[0] in out:
                host, test = line.split(":", 1)
                out[host].add(test.strip())
    return out


def failed_ids(text: str) -> set[str]:
    return {re.sub(r"^cloud/release-check/", "", m.split(" - ")[0].strip())
            for m in re.findall(r"^(?:FAILED|ERROR) (\S+)", text, re.M)}


def check_failures(where: str, text: str, rc: int) -> None:
    got = failed_ids(text)
    tail = [l for l in text.strip().splitlines() if re.search(r"\d+ (passed|failed)", l)][-1:] or [""]
    if rc not in (0, 1) and not got:
        die(f"tests on the {where} could not run:\n{text[-2000:]}")
    new = got - known()[where]
    if new:
        die(f"new test failures on the {where} (not in release-known-failures.txt):\n  " + "\n  ".join(sorted(new)))
    ok(f"tests on the {where}: {tail[0].strip('= ')}" + (f" ({len(got)} known failures)" if got else ""))


def test_mac(full: bool) -> None:
    files = [p for p in mirror.code_files() if p.suffix == ".py"] + list(SRC.glob("test_*.py"))
    files += list((SRC / "screens/luma-tv").glob("*.py"))
    for p in files:
        r = run([PY, "-c", "import sys; compile(open(sys.argv[1], 'rb').read(), sys.argv[1], 'exec')", str(p)], check=False)
        if r.returncode:
            die(f"{p.relative_to(SRC)} does not compile:\n{r.stderr[-1500:]}")
    env = dict(os.environ, MPLBACKEND="Agg")
    for t in [t for t in TESTS_FAST + ["test_drills.py"] + (["test_stress.py"] if full else []) if (SRC / t).exists()]:      # one file per run: they share an event loop
        r = run([PY, "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider", t], check=False, env=env, timeout=1200, cwd=SRC)
        check_failures("mac", r.stdout + r.stderr, r.returncode)


def test_server() -> None:
    """The new code and tests run on the server's own Python, in a scratch folder: the live bot is not touched."""
    files = mirror.code_files(tests=True)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for p in files:
            tar.add(p, arcname=p.relative_to(SRC).as_posix(), recursive=False)
    rd = mirror.rdir()
    tests = [t for t in TESTS_FAST if (SRC / t).exists() and t not in MAC_ONLY_TESTS]   # Mac-only services are tested on the Mac only
    remote = (f"cd {rd} && rm -rf cloud/release-check && mkdir -p cloud/release-check && cd cloud/release-check && "
              f"tar -xzm && rc=0; for t in {' '.join(tests)}; do "
              f"PYTHONPATH=. MPLBACKEND=Agg timeout 600 ../../.venv/bin/python -m pytest -q -rfE -p no:cacheprovider $t || rc=$?; "
              f"done; cd .. && rm -rf release-check; exit $rc")
    r = mirror.ssh(remote, buf.getvalue(), timeout=1500)
    check_failures("server", (r.stdout + r.stderr).decode(errors="replace"), 1 if r.returncode else 0)


def test_widget() -> None:
    r = run(["swift", "build", "-c", "release"], check=False, cwd=SRC / "macapp", timeout=2400)
    if r.returncode:
        die("the Mac widget does not build:\n" + (r.stdout + r.stderr)[-2500:])
    ok("Mac widget builds")


# ---------------------------------------------------------------- backups ----
def backup(prev: str) -> None:
    BACKUPS.mkdir(exist_ok=True)
    d = BACKUPS / prev
    d.mkdir(exist_ok=True)
    if APP.exists() and not (d / APP.name).exists():
        shutil.copytree(APP, d / APP.name, symlinks=True)
    for f in ("hub.html", "VERSION"):
        if (REL_DIR / f).exists():
            shutil.copy2(REL_DIR / f, d / f)
    for old in sorted((p for p in BACKUPS.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime)[:-8]:
        shutil.rmtree(old, ignore_errors=True)
    rd = mirror.rdir()
    # server: the code that runs now (to roll back by hand if the Mac is away) + a fresh state backup
    r = mirror.ssh(f"cd {rd} && mkdir -p ~/deye-releases && tar czf ~/deye-releases/code-{shlex.quote(prev)}.tgz "
                   f"--exclude=__pycache__ --exclude=cloud/incoming --exclude=cloud/release-check --exclude=cloud/selftest "
                   f"*.py *.html *.txt VERSION whatsnew.json cloud 2>/dev/null; "
                   f"ls -1t ~/deye-releases/code-*.tgz | tail -n +11 | xargs -r rm -f; "
                   f"bash cloud/backup.sh 2>&1 | tail -1", timeout=300)
    out = (r.stdout + r.stderr).decode(errors="replace").strip()
    if "backup:" not in out:
        die("server backup failed:\n" + out[-1500:])
    ok(f"backups: Mac releases/{prev}, server ~/deye-releases/code-{prev}.tgz and {out.split('backup:')[-1].split()[0].rsplit('/', 1)[-1]}")


# ----------------------------------------------------------------- deploy ----
def server_state() -> dict:
    rd = mirror.rdir()
    r = mirror.ssh(f"cd {rd} && echo version=$(cat VERSION 2>/dev/null); "
                   f"echo started=$(systemctl show deye-grid-bot -p ActiveEnterTimestamp --value); "
                   f"echo bot=$(systemctl is-active deye-grid-bot); echo hubweb=$(systemctl is-active deye-hubweb); "
                   f"echo live_mtime=$(stat -c %Y live.json 2>/dev/null || echo 0)", timeout=60)
    kv = dict(l.split("=", 1) for l in r.stdout.decode(errors="replace").splitlines() if "=" in l)
    kv = {k: v.strip() for k, v in kv.items()}
    kv["live_mtime"] = int(kv.get("live_mtime") or 0) if (kv.get("live_mtime") or "").isdigit() else 0
    for k in ("version", "started", "bot", "hubweb"):
        kv.setdefault(k, "")
    return kv


def deploy_server(ver: str, bot_code_changed: bool) -> None:
    before = server_state()
    t0 = time.time()
    out = mirror.push(force=True)
    ok("server: " + (out.splitlines()[-1] if out else "pushed"))
    deadline = time.time() + 240
    while time.time() < deadline:
        time.sleep(6)
        try:
            s = server_state()
        except Exception:
            continue
        restarted = (s["started"] != before["started"]) or not bot_code_changed
        fresh = s["live_mtime"] >= t0 - 5 if bot_code_changed else True
        if s["version"] == ver and s["bot"] == "active" and restarted and fresh:
            ok(f"server bot runs {ver}" + (" (restarted, writing fresh data)" if bot_code_changed else ""))
            return
    die(f"the server bot did not come back on {ver} within 4 min: {server_state()}  -> run ./release.sh rollback")


NO_PI = False   # --no-pi: this run leaves the Orange Pi alone (deploy and status), cloud/orangepi.txt stays as it is


def pi_host() -> str:
    if NO_PI:
        return ""
    try:
        return PI_CONF.read_text().strip()
    except OSError:
        return ""


def pi(cmd: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", pi_host(), cmd], check=False, timeout=timeout, quiet=True)


def pi_enabled(unit: str) -> bool:
    return bool(pi_host()) and pi(f"systemctl is-enabled {unit}").stdout.strip() == "enabled"


def mac_hub_parked() -> bool:
    """The Mac's hubcast plist was moved out of LaunchAgents (orangepi/home/README.md): the Pi casts instead."""
    return not HUB_PLIST.exists()


def hub_keys() -> list[str]:
    """The status lines that must show the new version: each Hub page server that is in use."""
    return ([] if mac_hub_parked() else ["Hub (Mac)"]) + (["Hub (Pi)"] if pi_enabled("deye-home-hubcast") else [])


def deploy_pi(changed: set[str]) -> None:
    """Hub files to the Pi: copied into .incoming, then each moved into place with a rename (VERSION before the
    page, as on the Mac), radio assets by rsync (also rename per file). Restarts only the units that are enabled
    there and whose code changed. A failure stops the release (and rolls it back) only while the Pi casts."""
    host = pi_host()
    if not host:
        return
    caster = pi_enabled("deye-home-hubcast")
    fail = (lambda m: die("Pi: " + m)) if caster else (lambda m: say("⚠ Pi (not casting, release goes on): " + m))
    files = [f for f in PI_FILES if (SRC / f).is_file()]
    # Relative paths, run from inside SRC: macOS's rsync (openrsync) ignores the "/./" anchor and copied the whole
    # temp path into .incoming (2026.12.18.4: nothing reached its place). --delete keeps .incoming to this release.
    r = run(["rsync", "-a", "--delete", "-R", *files, f"{host}:{PI_DIR}/.incoming/"],
            check=False, timeout=180, quiet=True, cwd=SRC)
    if r.returncode:
        return fail("copy failed: " + (r.stderr or r.stdout)[-400:])
    if (SRC / "radio").is_dir():
        r = run(["rsync", "-a", "radio", f"{host}:{PI_DIR}/"], check=False, timeout=180, quiet=True, cwd=SRC)
        if r.returncode:
            return fail("radio assets: " + (r.stderr or r.stdout)[-400:])
    moves = [("VERSION", ".release/VERSION"), ("hub.html", ".release/hub.html")] + \
            [(f, PI_PATH.get(f, f)) for f in files if f != "VERSION"] + [("VERSION", "VERSION")]
    script = f"set -e; cd {PI_DIR}; mkdir -p .release luma-tv cloud; " + " ".join(
        f"cp -p .incoming/{shlex.quote(a)} {shlex.quote(b)}.tmp && mv -f {shlex.quote(b)}.tmp {shlex.quote(b)};"
        for a, b in moves if a in files)
    r = pi(script, timeout=60)
    if r.returncode:
        return fail("install failed: " + (r.stderr or r.stdout)[-400:])
    standby = pi_enabled("deye-home-standby")
    if standby:
        # the standby bot's copy: the same files the server gets (no --delete: its .env and chats stay)
        bot_files = sorted(p.relative_to(SRC).as_posix() for p in mirror.code_files())
        r = run(["rsync", "-a", "-R", *bot_files, f"{host}:{PI_DIR}/bot/"], check=False, timeout=300, quiet=True, cwd=SRC)
        if r.returncode:
            return fail("standby bot code: " + (r.stderr or r.stdout)[-400:])
    leading = standby and '"leading": true' in pi(f"cat {PI_DIR}/bot/.cloud-mirror/pi-standby.json").stdout
    restarts = []
    for f, u in PI_UNITS:
        if f in changed and u not in restarts and pi_enabled(u):
            if u == "deye-home-standby" and leading:
                say("⚠ Pi standby bot is leading right now: deye-home-standby not restarted (new code at its next start)")
                continue
            restarts.append(u)
    if restarts:
        r = pi("sudo -n systemctl restart " + " ".join(restarts))
        if r.returncode:
            return fail("restart failed: " + (r.stderr or r.stdout)[-400:])
    ok(f"Pi: Hub files in {PI_DIR}" + (", standby bot code" if standby else "")
       + (f", restarted {', '.join(restarts)}" if restarts else ", no service restarted")
       + ("" if caster else " (Pi hubcast not enabled: staged only)"))


def deploy_nightly() -> None:
    """The server's nightly tests run from the release's own tarball (the server has no git): send it as
    ~/deye-nightly/src.tgz, and install/refresh deye-nightly.service + .timer when they differ. Never fails a release."""
    if not (SRC / "cloud/nightly.py").exists() or not (SRC / "cloud/deye-nightly.timer").exists():
        return
    try:
        tgz = subprocess.run(f"git -C {shlex.quote(str(BOT))} archive HEAD | gzip -9", shell=True, check=True,
                             capture_output=True, timeout=120).stdout
        r = mirror.ssh("mkdir -p ~/deye-nightly && cat > ~/deye-nightly/src.tgz.tmp && "
                       "mv -f ~/deye-nightly/src.tgz.tmp ~/deye-nightly/src.tgz", data=tgz, timeout=180)
        if r.returncode:
            say("⚠ nightly: tarball not sent: " + (r.stderr or b"").decode(errors="replace")[-300:])
            return
        # the units go from the release itself: the mirror's code push carries .service but not .timer files
        units = io.BytesIO()
        with tarfile.open(fileobj=units, mode="w") as t:
            for u in ("deye-nightly.service", "deye-nightly.timer"):
                t.add(SRC / "cloud" / u, arcname=u)
        r = mirror.ssh(f"d=$(mktemp -d) && cd $d && tar -x && ch=0; for u in deye-nightly.service deye-nightly.timer; do "
                       f"cmp -s $u /etc/systemd/system/$u || {{ sudo -n install -m 644 $u /etc/systemd/system/$u && ch=1; }}; done; "
                       f"cd / && rm -rf $d; "
                       f"[ $ch = 1 ] && sudo -n systemctl daemon-reload; sudo -n systemctl enable -q --now deye-nightly.timer; "
                       f"echo timer=$(systemctl is-active deye-nightly.timer) changed=$ch", data=units.getvalue(), timeout=60)
        out = (r.stdout or b"").decode(errors="replace").strip()
        if "timer=active" in out:
            ok(f"nightly: tarball sent ({len(tgz) // 1024} KB), server timer active" + (" (units updated)" if "changed=1" in out else ""))
        else:
            say("⚠ nightly: server timer not active: " + (out + (r.stderr or b"").decode(errors="replace"))[-300:])
    except (Exception, SystemExit) as e:   # the nightly is a check, not the product: a release never fails on it
        say(f"⚠ nightly: {type(e).__name__}: {e}")


def deploy_hub(changed: set[str]) -> None:
    REL_DIR.mkdir(exist_ok=True)
    # VERSION first, then the page: hubcast reloads the Hub once, on the page's new time
    shutil.copy2(VERSION, REL_DIR / "VERSION")
    tmp = REL_DIR / "hub.html.tmp"
    shutil.copy2(SRC / "hub.html", tmp)
    os.replace(tmp, REL_DIR / "hub.html")
    if "hubcast.py" in changed and mac_hub_parked():
        ok("Hub: Mac hubcast is parked (the Pi casts); Mac page files updated")
    elif "hubcast.py" in changed:
        run(["launchctl", "kickstart", "-k", f"gui/{UID}/com.deye-hubcast"])
        ok("Hub: hubcast restarted with the new code; page updated (one reload)")
    else:
        ok("Hub: page " + ("updated (one reload)" if "hub.html" in changed else "unchanged, version label updated"))
    if "cloud/mirror.py" in changed:
        run(["launchctl", "kickstart", "-k", f"gui/{UID}/com.deye-cloud-mirror"])
        ok("Mac mirror restarted with the new code")
    if "screens/luma-tv/tv-agent.py" in changed:
        run(["launchctl", "kickstart", "-k", f"gui/{UID}/com.luma-tv-agent"], check=False)
        ok("TV agent restarted")
    deploy_pi(changed)


def deploy_widget() -> None:
    if SRC == BOT:
        run(["bash", "macapp/build.sh"], timeout=1500)
    else:   # build the released sources (the clean copy), installed as usual, pointing at the real bot folder
        run(["bash", str(SRC / "macapp/build.sh")], timeout=2400, cwd=SRC / "macapp",
            env=dict(os.environ, DEYE_BOT_DIR_OVERRIDE=str(BOT)))
    ok(f"Mac widget installed: {widget_version()}")


def widget_version() -> str:
    try:
        return plistlib.loads((APP / "Contents/Info.plist").read_bytes()).get("CFBundleShortVersionString", "?")
    except OSError:
        return "not installed"


# --------------------------------------------------------------------- TV ----
def adb(*a, serial=None, timeout=60) -> subprocess.CompletedProcess:
    return subprocess.run(["adb", *(["-s", serial] if serial else []), *a], capture_output=True, text=True, timeout=timeout)


def tv_devices() -> list[str]:
    try:
        out = adb("devices").stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    devs = [l.split()[0] for l in out.splitlines()[1:] if l.strip().endswith("device")]
    devs = [d for d in devs if not d.startswith(NEVER_ADB)]
    # one TV can be listed twice (its IP:port and its mDNS name): keep the first serial per device
    seen, uniq = set(), []
    for d in devs:
        try:
            sn = adb("get-serialno", serial=d, timeout=10).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            sn = ""
        if sn and sn in seen:
            continue
        seen.add(sn or d)
        uniq.append(d)
    return uniq


def tv_idle(serial: str) -> tuple[bool, str]:
    ms = adb("shell", "dumpsys", "media_session", serial=serial).stdout
    if re.search(r"state=PlaybackState \{state=3\b", ms) or "state=3," in ms:
        return False, "something is playing"
    pw = adb("shell", "dumpsys", "power", serial=serial).stdout
    up = adb("shell", "cat", "/proc/uptime", serial=serial).stdout.split()
    m = re.search(r"mLastUserActivityTime=(\d+)", pw)
    if m and up:
        idle_s = float(up[0]) - int(m.group(1)) / 1000
        if idle_s < 120:
            return False, f"remote used {int(idle_s)} s ago"
    return True, "idle"


def release_tv() -> list[str]:
    notes = []
    for script in ("tvapp/build-tv.sh", "screens/luma-tv/luma-tv-local/build.sh", "screens/luma-tv/projector-app/build.sh"):
        r = run(["bash", script], check=False, timeout=1500)
        notes.append(("built " if r.returncode == 0 else "BUILD FAILED ") + script.split("/")[-2])
        if r.returncode:
            say((r.stdout + r.stderr)[-1500:])
    for d in tv_devices():
        idle, why = tv_idle(d)
        if not idle:
            notes.append(f"{d}: not updated ({why}); run ./release.sh --tv later")
            continue
        have = adb("shell", "pm", "list", "packages", serial=d).stdout
        for pkg, apk in TV_PKGS.items():
            if f"package:{pkg}\n" in have + "\n" and (BOT / apk).exists():
                r = adb("install", "-r", str(BOT / apk), serial=d, timeout=300)
                notes.append(f"{d}: {pkg} " + ("updated" if "Success" in r.stdout else "install failed: " + (r.stdout + r.stderr)[-200:]))
    if not tv_devices():
        notes.append("no TV on adb (wireless debugging off?): apps built, not installed")
    for n in notes:
        say("  " + n)
    return notes


def cleanup() -> None:
    if SRC != BOT:
        shutil.rmtree(SRC, ignore_errors=True)
        use_src(BOT)


# ------------------------------------------------------------------ smoke ----
def smoke(ver: str) -> None:
    """After a release: every part must answer on the new version within 2 min, or the release rolls back."""
    want = ("server", "server page", "widget", *hub_keys())
    deadline, s = time.time() + 120, {}
    while time.time() < deadline:
        s = status(quiet=True)
        alive = run(["pgrep", "-x", "DeyeEnergy"], check=False).returncode == 0
        if all(s.get(k) == ver for k in want) and s.get("server bot") == "active" and alive:
            ok("smoke test: bot, server page, Hub page and widget all answer on " + ver)
            return
        time.sleep(8)
    bad = {k: s.get(k) for k in want if s.get(k) != ver}
    die(f"smoke test failed: {bad or 'widget not running'}")


# ----------------------------------------------------------------- notify ----
def telegram(text: str) -> None:
    env = mirror.conf()  # noqa: F841  (keeps import order explicit)
    try:
        e = dict(l.split("=", 1) for l in (BOT / ".env").read_text().splitlines() if "=" in l and not l.startswith("#"))
        tok = e.get("TELEGRAM_BOT_TOKEN", "").strip().strip("'\"")
        chat = e.get("ALLOWED_CHAT_IDS", "").strip().strip("'\"").split(",")[0].strip()
        if tok and chat:
            data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_notification": "true"}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data, timeout=15).read()
    except Exception as ex:  # never fails a release
        say(f"  (Telegram note not sent: {type(ex).__name__})")


# ------------------------------------------------------------------ flows ----
def status_link() -> str:
    try:
        host, k = (BOT / "cloud/web_host.txt").read_text().strip(), (BOT / "server_web_token.txt").read_text().strip()
        return f"\nСтан системи: https://{host}/status?k={urllib.parse.quote(k)}"
    except OSError:
        return ""


def changed_since(tag: str) -> set[str]:
    return set(git("diff", "--name-only", f"{tag}..HEAD").splitlines()) if tag else {"*"}


def pending() -> list[str]:
    out = run(["git", "status", "--porcelain"]).stdout
    return [l[3:].split(" -> ")[-1].strip('"') for l in out.splitlines() if l.strip()]


def stale_copies(files: list[str]) -> list[str]:
    """Pending files whose content equals an OLDER committed version: a stale copy written over newer work
    (2026-12-17: an old bot.py copied over the live one dropped Charge now). Git merges never produce this."""
    out = []
    for f in files:
        if not (BOT / f).is_file():
            continue
        now = run(["git", "hash-object", f], check=False, quiet=True).stdout.strip()
        head = run(["git", "rev-parse", f"HEAD:{f}"], check=False, quiet=True).stdout.strip()
        if not now or not head or now == head:
            continue
        for c in git("log", "-n", "40", "--format=%h", "HEAD~1", "--", f, check=False).split():
            if run(["git", "rev-parse", f"{c}:{f}"], check=False, quiet=True).stdout.strip() == now:
                out.append(f"{f} (same as at {c}, newer commits would be lost)")
                break
    return out


SECRET_RX = re.compile(rb"\b\d{8,10}:AA[A-Za-z0-9_-]{33}\b"                  # Telegram bot token
                       rb"|-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----"  # private keys
                       rb"|\bsk-[A-Za-z0-9]{32,}\b"                               # DeepSeek / OpenAI style keys
                       rb"|\bAIza[0-9A-Za-z_-]{35}\b")                            # Google API keys


def env_secrets() -> list[bytes]:
    """The real secret values from the Mac's .env (tokens, passwords, keys), to make sure none is ever committed."""
    out = []
    for name in (".env", "cloud/server.env"):
        try:
            lines = (BOT / name).read_text(errors="replace").splitlines()
        except OSError:
            continue
        for ln in lines:
            if ln.lstrip().startswith("#"):          # a comment ("# ... keys. Empty = ...") is no secret
                continue
            k, _, v = ln.partition("=")
            v = v.strip().strip("'\"")
            if re.search(r"TOKEN|SECRET|PASS|KEY|HASH", k.upper()) and len(v) >= 12 and not v.startswith("$"):
                out.append(v.encode())
    return out


def check_public(files: list[str]) -> None:
    """Stops a release that would commit a secret (FossibotMonitor's check_public idea): the .env values themselves,
    and token/key shapes, in every file this release adds or changes. Files are read from SRC (what ships)."""
    known, hits = env_secrets(), []
    for f in files:
        p = SRC / f
        if not p.is_file() or p.stat().st_size > 30_000_000:
            continue
        b = p.read_bytes()
        if any(v in b for v in known):
            hits.append(f"{f}: a value from .env")
        elif p.suffix not in (".apk", ".png", ".jpg", ".jpeg", ".woff2", ".mp4", ".mp3", ".db") and SECRET_RX.search(b):
            hits.append(f"{f}: looks like a token or private key")
    if hits:
        die("secret check: not committing these (move the value to .env):\n  " + "\n  ".join(hits))
    ok(f"secret check: {len(files)} changed file(s) clean")


GITHUB_REPO = "alexjnapster/deye-grid-bot"   # private backup of main + release tags (owner's choice 2026-12-18)


def push_github(ver: str) -> str:
    """Best effort after a good release: push main and the tags, only to a PRIVATE repo. Never blocks a release."""
    if run(["git", "remote", "get-url", "origin"], check=False, quiet=True).returncode:
        return "GitHub: no origin remote, skipped"
    gh = shutil.which("gh") or next((p for p in ("/opt/homebrew/bin/gh", "/usr/local/bin/gh") if Path(p).exists()), None)
    if not gh:
        return "GitHub: gh not installed, skipped (brew install gh; gh auth login; gh auth setup-git)"
    priv = run([gh, "api", f"repos/{GITHUB_REPO}", "--jq", ".private"], check=False, quiet=True, timeout=30)
    if priv.stdout.strip() != "true":
        return "GitHub: NOT pushed, the repo is not private (or gh is not signed in)"
    r = run(["git", "push", "-q", "origin", "main", "--tags"], check=False, quiet=True, timeout=180)
    return f"GitHub: main and v{ver} pushed" if r.returncode == 0 else "GitHub: push failed: " + (r.stderr.strip().splitlines() or ["?"])[-1]


LOCK = BOT / ".git" / "release.lock"
GUARD = """#!/bin/sh
# installed by release.py: no commit or merge on main while ./release.sh runs (2026-12-18: two merges landed mid-run)
[ -n "$DEYE_RELEASE" ] && exit 0
lock="$(git rev-parse --git-common-dir)/release.lock"
[ -f "$lock" ] || exit 0
[ "$(git branch --show-current)" = main ] || exit 0
pid=$(head -1 "$lock" 2>/dev/null)
# alive? ps reads, it sends no signal: a sandboxed session may be refused a signal and must not read that as "dead"
if ps -p "$pid" >/dev/null 2>&1; then :
elif ps -p 1 >/dev/null 2>&1; then exit 0          # ps works here and the release's process is gone: a stale lock
elif [ -z "$(find "$lock" -mmin +45 2>/dev/null)" ]; then :   # can't tell: a lock under 45 min old still counts
else exit 0; fi
echo "release in progress ($(sed -n 2p "$lock")): wait for it to finish, then commit/merge on main" >&2
exit 1
"""


def guard_main() -> None:
    """Take the release lock and install the hooks that refuse other commits/merges on main meanwhile."""
    hooks = BOT / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    for h in ("pre-commit", "pre-merge-commit"):
        f = hooks / h
        if not f.exists() or "installed by release.py" in f.read_text(errors="replace"):
            f.write_text(GUARD)
            f.chmod(0o755)
    LOCK.write_text(f"{os.getpid()}\n{dt.datetime.now():%H:%M} by release.py\n")
    os.environ["DEYE_RELEASE"] = "1"      # our own commit/tag pass the hook


def unguard_main() -> None:
    LOCK.unlink(missing_ok=True)


def main_moved(head0: str) -> str:
    """Empty when HEAD is still the commit the release tested, else what landed meanwhile."""
    g = lambda *a: run(["git", *a], cwd=BOT).stdout.strip()
    now = g("rev-parse", "HEAD")
    return "" if now == head0 else g("log", "--oneline", f"{head0}..{now}") or now


def ship(args: list[str], rollback_to: str | None = None) -> None:
    full, tv, dry, force = "--full" in args, "--tv" in args, "--dry-run" in args, "--force" in args
    hold = [args[i + 1].rstrip("/") for i, a in enumerate(args[:-1]) if a == "--hold"]   # paths left out, still being edited
    held = lambda f: any(f == h or f.startswith(h + "/") for h in hold)
    if not (BOT / ".git").exists():
        die("not a git repo")
    known = {"--full", "--tv", "--dry-run", "--force", "--no-pi", "--restart-hub", "--hold"}
    bad = [a for i, a in enumerate(args) if a.startswith("-") and a not in known and not (i and args[i - 1] == "--hold")]
    if bad:
        die("unknown option " + ", ".join(bad) + " (./release.sh --help); nothing was done")
    if not dry:
        guard_main()
    head0 = run(["git", "rev-parse", "HEAD"], cwd=BOT).stdout.strip()
    prev_tag = tags()[0] if tags() else ""
    prev = current()
    pend = [f for f in pending() if not held(f)]
    branch = git("branch", "--show-current", check=False).strip()
    if branch != "main" and not rollback_to and not force:
        die(f"releases are made from main, this folder is on {branch!r} (merge worktree branches into main: tools/worktree.sh done NAME)")
    stale = stale_copies(pend)
    if stale and not force:
        die("an older copy was written over newer work: " + "; ".join(stale) + "  (redo the change on the current file)")
    if hold:
        say("Held back (stay as they are, not in this release): " + ", ".join(hold))
    if pend and not rollback_to:
        busy = [f for f in pend if (BOT / f).exists() and time.time() - (BOT / f).stat().st_mtime < 60]
        if busy and not force and not dry:
            die("someone is still editing (changed < 60 s ago): " + ", ".join(busy) + "  (wait, or --force)")
        say(f"Pending edits going into this release ({len(pend)}): " + ", ".join(pend[:20]) + (" …" if len(pend) > 20 else ""))
    # what changes, compared with the last release (pending edits included)
    diff = ({f for f in git("diff", "--name-only", prev_tag).splitlines() if not held(f)} | set(pend)) if prev_tag else {"*"}
    if rollback_to:
        diff = set(git("diff", "--name-only", rollback_to, "HEAD").splitlines())
    code = {p.relative_to(BOT).as_posix() for p in mirror.code_files()}
    bot_py = {f for f in diff if f in code and f.endswith(".py") and not f.startswith("cloud/") and Path(f).name not in MAC_ONLY} or ("*" in diff and {"*"})
    widget = any(f.startswith("macapp/") for f in diff) or "*" in diff
    say(f"Release {prev} -> next: bot code {'changed' if bot_py else 'same'}, Hub {'changed' if diff & {'hub.html', 'hubcast.py'} else 'same'}, "
        f"widget {'changed' if widget else 'same'}, TV apps {'with --tv' if tv else 'not this time'}")

    if not rollback_to:
        use_src(make_export(pend))
        check_public(sorted(f for f in (diff | set(pend)) - {"*"}))
        test_mac(full)
        test_server()
    else:   # ship the old release's own files from a scratch copy; edits in the folder stay untouched
        tmp = Path(tempfile.mkdtemp(prefix="deye-rollback-"))
        run(f"git archive {rollback_to} | tar -x -C {shlex.quote(str(tmp))}")
        use_src(tmp)
        ok(f"tests skipped: {rollback_to} already passed them when it shipped")
    if widget and not rollback_to:
        test_widget()
    if dry:
        ok("dry run: nothing shipped")
        cleanup()
        return

    moved = main_moved(head0) if not rollback_to else ""
    if moved:
        die("main moved while this release was tested (not shipped; run it again):\n" + moved)
    ver = next_version()
    backup(prev)
    VERSION.write_text(ver + "\n")
    if SRC != BOT:
        (SRC / "VERSION").write_text(ver + "\n")
    if rollback_to:
        # the commit holds the old tree (+ new VERSION), the folder keeps everyone's newer edits as pending changes;
        # Mac-run files (they run from this folder) go back too, with the newer copy kept in releases/
        idx = BOT / ".git" / "rollback-index"
        e = dict(os.environ, GIT_INDEX_FILE=str(idx))
        run(["git", f"--work-tree={SRC}", "add", "-A", "."], env=e)
        tree = run(["git", "write-tree"], env=e).stdout.strip()
        idx.unlink(missing_ok=True)
        msg0 = f"Release {ver} (rollback to {rollback_to})"
        commit = run(["git", "commit-tree", tree, "-p", "HEAD", "-m",
                      msg0 + "\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"]).stdout.strip()
        git("update-ref", "HEAD", commit)
        git("reset", "-q")
        saved = BACKUPS / prev / "rolled-back"
        for f in ("hubcast.py", "cloud/mirror.py", "cloud/watchdog.py", "screens/luma-tv/tv-agent.py"):
            if f in diff and (SRC / f).exists():
                saved.mkdir(parents=True, exist_ok=True)
                if (BOT / f).exists():
                    shutil.copy2(BOT / f, saved / f.replace("/", "__"))
                shutil.copy2(SRC / f, BOT / f)
        git("tag", f"v{ver}")
        ok(f"committed and tagged v{ver} (= {rollback_to[1:]}); newer edits stay in the folder, unreleased")
    else:   # exactly what was tested: this release's files only (held ones and late edits stay out)
        git("add", "-A", "--", "VERSION", *pend)
        for f in pend:
            if (BOT / f).is_file() and (SRC / f).is_file() and (BOT / f).read_bytes() != (SRC / f).read_bytes():
                run(["git", "update-index", "--cacheinfo",
                     f"100{oct((SRC / f).stat().st_mode)[-3:]},{run(['git', 'hash-object', '-w', str(SRC / f)]).stdout.strip()},{f}"])
    if not rollback_to:
        msg = f"Release {ver}\n\n" + ("\n".join("- " + f for f in sorted(diff - {'*'})[:60]) or "- first release")
        git("commit", "-q", "-m", msg + "\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>")
        git("tag", f"v{ver}")
        ok(f"committed and tagged v{ver}")

    try:
        deploy_server(ver, bool(bot_py))
        deploy_hub((diff if "*" not in diff else {"hub.html", "hubcast.py"}) | ({"hubcast.py"} if "--restart-hub" in args else set()))
        deploy_widget()                  # every release, so the widget's version always matches
        deploy_nightly()                 # the server's nightly tests get this release's tarball
        smoke(ver)
    except SystemExit:
        if rollback_to or not prev_tag:
            telegram(f"⚠️ Оновлення домашньої системи {ver} не вдалося, і відкат теж. Потрібна ваша увага: ./release.sh status")
            raise
        cleanup()
        say(f"⚠ {ver} failed its checks: rolling everything back to {prev_tag[1:]} automatically")
        ship([], rollback_to=prev_tag)
        telegram(f"⚠️ Оновлення {ver} не пройшло перевірку, система сама повернулася до {prev_tag[1:]}. Нічого робити не треба.")
        sys.exit(1)
    cleanup()
    try:
        say(push_github(ver))
    except Exception as e:   # best effort: the release is already live
        say(f"GitHub: skipped ({type(e).__name__})")
    notes = release_tv() if tv else []
    s = status(quiet=True)
    same = all(v == ver for k, v in s.items() if k in ("server", "server page", "widget", *hub_keys()))
    say(("✓ every part runs " + ver) if same else "⚠ versions differ: " + json.dumps(s, ensure_ascii=False))
    telegram(f"🔄 Домашня система оновлена: {ver}" + (f" (повернуто до {rollback_to[1:]})" if rollback_to else "") +
             f"\nБот, сервер, Hub і віджет: {'однакова версія ✓' if same else 'версії різні, перевіряю'}"
             + (("\nТВ: " + "; ".join(notes)) if notes else "") + status_link())


def climb_line(d: dict, now: float) -> str:
    """live.json -> one line to time a bot restart by: «70 A · climbing, next step in 0 s · grid 198 V · 12 s old».
    A restart mid-climb costs the climb (before RESTART_KEEP), so status says whether it is climbing."""
    if not d:
        return "no live.json"
    age = int(now - float(d.get("written") or 0))
    st = (d.get("safety") or {}).get("steps") or {}
    amps = st.get("amps")
    if d.get("grid") != "on":
        return f"grid {d.get('grid') or '?'} · no charging · {age} s old"
    cap = min([c for c in ((st.get("rules") or {}).get("cap"), (st.get("rules") or {}).get("ceiling"), 95) if c])
    vv = d.get("voltages") if isinstance(d.get("voltages"), dict) else {}
    v = next((x for k, x in vv.items() if k.startswith("GridVoltage") and isinstance(x, (int, float))), None)
    vs = f" · grid {v:.0f} V" if v else ""
    if amps is None or not st.get("connected"):
        return f"{amps or '?'} A · inverter not connected ({st.get('last_problem') or '?'}){vs} · {age} s old"
    nxt = st.get("next_step_in_s")
    state = (f"climbing, next step in {int(nxt)} s" if amps < cap and nxt is not None else
             f"at its ceiling {cap} A" if amps >= cap else "holding")
    return f"{amps} A · {state}{vs} · {age} s old"


def status(quiet=False) -> dict:
    s = {"repo": current()}
    try:
        s["charging"] = climb_line(json.loads((BOT / "live.json").read_text()), time.time())
    except Exception as e:
        s["charging"] = f"? ({type(e).__name__})"
    try:
        st = server_state()
        s["server"] = st["version"] or "?"
        s["server bot"] = st["bot"]
    except Exception as e:
        s["server"] = f"unreachable ({type(e).__name__})"
    hubs = [("Hub (Mac)", "127.0.0.1")] + ([("Hub (Pi)", pi_host().rsplit("@", 1)[-1])] if pi_host() else [])
    for name, ip in hubs:
        if name == "Hub (Mac)" and mac_hub_parked():
            s[name] = "parked (the Pi casts)"
            continue
        if name == "Hub (Pi)" and not pi_enabled("deye-home-hubcast"):
            s[name] = "off (the Mac casts; Pi caster disabled on purpose)"
            continue
        try:
            tok = (BOT / "hub_token.txt").read_text().strip()
            with urllib.request.urlopen(f"http://{ip}:8790/api/hub?k={urllib.parse.quote(tok)}", timeout=8) as r:
                s[name] = json.loads(r.read()).get("release") or "?"
        except Exception as e:
            s[name] = f"not answering ({type(e).__name__})"
    if pi_host():
        v = pi(f"cat {PI_DIR}/.release/VERSION 2>/dev/null || cat {PI_DIR}/VERSION", timeout=15).stdout.strip()
        s["Pi files"] = v or "unreachable"
    try:
        host = (BOT / "cloud/web_host.txt").read_text().strip()
        tok = (BOT / "server_web_token.txt").read_text().strip()
        with urllib.request.urlopen(f"https://{host}/api/hub?k={urllib.parse.quote(tok)}", timeout=10) as r:
            s["server page"] = json.loads(r.read()).get("release") or "?"
    except Exception as e:
        s["server page"] = f"? ({type(e).__name__})"
    s["widget"] = widget_version()
    for d in tv_devices():                       # TV apps, when a TV is on adb (read only)
        for pkg in TV_PKGS:
            out = adb("shell", "dumpsys", "package", pkg, serial=d).stdout
            m = re.search(r"versionName=(\S+)", out)
            if m:
                s[f"TV {d.split(':')[0]} {pkg}"] = m.group(1)
    if not tv_devices():
        s["TV apps"] = "no TV on adb (turn on wireless debugging to update or check them)"
    pend = pending()
    s["unreleased edits"] = str(len(pend))
    if not quiet:
        w = max(map(len, s))
        for k, v in s.items():
            say(f"{k:<{w}}  {v}")
    return s


def main(argv: list[str]) -> None:
    global NO_PI
    os.chdir(BOT)
    NO_PI = "--no-pi" in argv
    if any(a in ("-h", "--help", "help") for a in argv):     # 2026-12-18: "--help" used to start a real release
        say(__doc__)
        return
    cmd = argv[0] if argv and not argv[0].startswith("-") else "ship"
    if cmd == "status":
        status()
    elif cmd == "list":
        for t in tags()[:20]:
            say(t[1:] + "  " + git("log", "-1", "--format=%ci  %s", t))
    elif cmd == "rollback":
        ts = tags()
        target = ("v" + argv[1].lstrip("v")) if len(argv) > 1 and not argv[1].startswith("-") else None
        if target is None:
            # the release before the current one (skip the current tag)
            cur = "v" + current()
            older = [t for t in ts if t != cur]
            if not older:
                die("no earlier release to go back to")
            target = older[0]
        if target not in ts:
            die(f"no release {target[1:]} (see ./release.sh list)")
        say(f"Rolling everything back to {target[1:]}")
        try:
            ship(argv[1:], rollback_to=target)
        finally:
            unguard_main()
    elif cmd == "ship":
        try:
            ship(argv)
        finally:
            unguard_main()
    else:
        say(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
