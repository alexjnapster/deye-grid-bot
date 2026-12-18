#!/usr/bin/env python3
"""Mac side of the cloud link (stdlib only). Keeps the Mac's home features fed while the bot runs
on the server (Google Cloud e2-micro now, Oracle later: any Ubuntu box reachable over SSH).

    python3 cloud/mirror.py              the loop (launchd com.deye-cloud-mirror runs it)
    python3 cloud/mirror.py stream       data only: the down stream, nothing up (the Orange Pi)
    python3 cloud/mirror.py once         one pull, verbose
    python3 cloud/mirror.py push         send changed bot code to the server (compiled there first)
    python3 cloud/mirror.py push --direct --tests   first install: unpack straight into the bot folder
    python3 cloud/mirror.py pull-state   copy ALL bot state back to the Mac (used by rollback)
    python3 cloud/mirror.py backup       fetch the server's newest daily backup now

One long SSH session streams changes from the server (snapshot.py --stream): live.json,
schedule.json, stations.json, tuning_suggestion.json, cloud-health.json when they change, and new
history rows every 30 s, written into the local history.db (a full copy weekly). Only changes travel,
so it stays far inside a 1 GB/month traffic allowance. So hubcast.py (Nest Hub),
the TV, the menu bar app and deye_ctl.py keep reading the same files they always did.
Upward: the menu bar's request files (any name.request / name.dismiss: charge_restore, charge_ramp_reset,
charge_bands ...) are handed
to the server bot (and removed here once delivered); church.json (written by hubcast) and anker.json are
copied up when they change; bot code edited here (by you or another Claude thread) is pushed after it
has been still for 60 s.
Transport is plain SSH with your key (no open ports, no extra accounts). Offline or asleep: it just
retries; the files keep their last good content and their "written" time shows they are old.
"""
from __future__ import annotations
import hashlib, io, json, os, re, shlex, sqlite3, struct, subprocess, sys, tarfile, threading, time, urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
BOT = HERE.parent
STATE = BOT / ".cloud-mirror"
CONF = HERE / "cloud.conf"
MARK = BOT / ".bot-in-cloud"
TICK, PUSH_EVERY, BACKUP_EVERY, STALL = 5, 60, 7 * 86400, 330   # STALL: health writes every 2 min; TICK: menu bar requests reach the server within ~5 s
HOME_ONLY = {"hubcast.py", "menubar.py", "menubar_ui.py", "release.py", "conftest.py", "livelan.py"}      # never run on the server as bot code
# The screens' page also runs on the server (deye-hubweb: hubcast.py --no-cast, behind Caddy HTTPS), so the TV,
# projector and Hub can read it while the Mac sleeps. Its copy lives in cloud/hub/, apart from the bot's *.py, so a
# Hub edit never restarts the bot.
HUB_WEB = ("hubcast.py", "hub.html")


def log(*a) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def conf() -> dict:
    c = {"SSH_USER": "ubuntu", "KEY": "~/.ssh/oracle_bot", "REMOTE_DIR": "deye-grid-bot", "HOST": ""}
    if CONF.exists():
        for line in CONF.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                c[k.strip()] = v.strip()
    if os.getenv("DEYE_CLOUD_KEY"):          # the Orange Pi uses its own key (orangepi/home/)
        c["KEY"] = os.environ["DEYE_CLOUD_KEY"]
    if os.getenv("DEYE_CLOUD_SSH"):          # tests: a command that stands in for ssh
        c["SSH"] = os.environ["DEYE_CLOUD_SSH"]
    return c


def ssh(remote: str, data: bytes | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    if not conf()["HOST"] and not conf().get("SSH"):
        raise SystemExit("No server yet: run  bash cloud/mac-cloud.sh init <server-ip>")
    return subprocess.run(ssh_cmd(remote), input=data, capture_output=True, timeout=timeout)


def ssh_cmd(remote: str) -> list[str]:
    c = conf()
    if c.get("SSH"):
        return shlex.split(c["SSH"]) + [remote]
    return ["ssh", "-i", os.path.expanduser(c["KEY"]), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "ControlMaster=auto",
            "-o", f"ControlPath={os.path.expanduser('~/.ssh')}/cm-deye-%C", "-o", "ControlPersist=10m",
            f"{c['SSH_USER']}@{c['HOST']}", remote]


def ssh_popen(remote: str) -> subprocess.Popen:
    return subprocess.Popen(ssh_cmd(remote), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)


def rdir() -> str:
    return shlex.quote(conf()["REMOTE_DIR"])


# ---------- down: server -> Mac ----------

# The Orange Pi (2026-12-18): the files that change every few seconds live in RAM (DEYE_VOLATILE_DIR, a systemd
# RuntimeDirectory), the data folder holds a symlink to each. Measured there: the stream rewrote the 0.5 MB
# history.db about once a minute and live.json every ~10 s, 19 MB/h (~450 MB a day) on the SD card. After a reboot
# the server sends them again within seconds; nothing in them exists only here.
VOLATILE = ("history.db", "live.json", "cloud-health.json")


def _dest(name: str) -> Path:
    vdir = os.environ.get("DEYE_VOLATILE_DIR")
    if not vdir or name not in VOLATILE:
        return BOT / name
    v = Path(vdir) / name
    link = BOT / name
    if not (link.is_symlink() and os.readlink(link) == str(v)):
        tmp = link.with_name(link.name + ".link-tmp")
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(v)
        os.replace(tmp, link)       # the old SD copy goes; readers follow the link from now on
    return v


def put_file(name: str, data: bytes, mtime: float | None) -> bool:
    if name.endswith(".json"):
        try:
            json.loads(data)
        except ValueError:
            return False
    elif name == "history.db":
        if not data.startswith(b"SQLite format 3\x00"):
            return False
    dst = _dest(name)
    tmp = dst.with_name(dst.name + ".cloud-tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, 0o600)
    if mtime and name != "history.db":
        os.utime(tmp, (mtime, mtime))
    if name == "history.db":
        for side in ("history.db-wal", "history.db-shm", "history.db-journal"):
            (BOT / side).unlink(missing_ok=True)
            (dst.parent / side).unlink(missing_ok=True)
    os.replace(tmp, dst)
    return True


def apply_delta(delta: dict) -> None:
    """New history rows from the server, written into the Mac's history.db (rollback-journal mode,
    so the menu bar app and hubcast read it like before). Raises if the schema no longer fits."""
    c = sqlite3.connect(BOT / "history.db", timeout=20)
    try:
        if c.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
            c.execute("PRAGMA journal_mode=DELETE")
        for name, t in delta.items():
            if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone():
                c.execute(t["sql"])
            cols = ",".join(f'"{x}"' for x in ["rowid"] + t["cols"])
            marks = ",".join("?" * (len(t["cols"]) + 1))
            c.executemany(f'INSERT OR REPLACE INTO "{name}" ({cols}) VALUES ({marks})', t["rows"])
        c.commit()
    finally:
        c.close()


def local_rowids() -> dict:
    p = BOT / "history.db"
    if not p.exists():
        return {}
    try:
        c = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=10)
        try:
            names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                             "AND name NOT LIKE 'sqlite_%'")]
            return {n: c.execute(f'SELECT max(rowid) FROM "{n}"').fetchone()[0] or 0 for n in names}
        finally:
            c.close()
    except sqlite3.Error:
        return {}


def apply_tar(raw: bytes, gz: bool = False) -> list[str]:
    """Put each file from the server in place atomically."""
    done = []
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz" if gz else "r") as tar:
        for m in tar.getmembers():
            name = m.name
            if not m.isfile() or "/" in name or name.startswith("."):
                continue
            data = tar.extractfile(m).read()
            if name == "history.delta.json":
                apply_delta(json.loads(data))
                done.append(name)
            elif put_file(name, data, m.mtime):
                done.append(name)
    return done


def pull(with_db: bool, state: bool = False) -> list[str]:
    """One-shot copy (setup checks, rollback)."""
    flags = " --db" * with_db + " --state" * state
    r = ssh(f"cd {rdir()} && /usr/bin/python3 cloud/snapshot.py{flags}", timeout=120)
    if r.returncode:
        raise RuntimeError(f"snapshot failed ({r.returncode}): {r.stderr.decode(errors='replace')[-300:]}")
    return apply_tar(r.stdout)


class Stream:
    """One long SSH session; the server writes a frame only when something changed."""

    def __init__(self):
        self.proc = None
        self.last_frame = 0.0
        self.started = 0.0
        self.want_full = False
        self.error = None

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        since = {} if self.want_full else local_rowids()
        st = read_status()
        full = self.want_full or not since or time.time() - (st.get("last_full") or 0) > 7 * 86400
        args = f"cd {rdir()} && exec /usr/bin/python3 cloud/snapshot.py --stream" + (" --full" if full else "") \
            + (f" --since {shlex.quote(json.dumps(since))}" if since and not full else "")
        self.proc = ssh_popen(args)
        self.started = self.last_frame = time.time()
        self.want_full = False
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()

    def stop(self) -> None:
        if self.alive():
            self.proc.kill()

    def _read(self, proc) -> None:
        f = proc.stdout
        try:
            while True:
                head = f.read(8)
                if len(head) < 8 or head[:4] != b"DEYE":
                    break
                n = struct.unpack(">I", head[4:])[0]
                body = f.read(n)
                if len(body) < n:
                    break
                try:
                    got = apply_tar(body, gz=True)
                except (sqlite3.Error, ValueError, KeyError) as e:
                    log("history update did not fit, asking for a full copy:", e)
                    self.want_full = True
                    proc.kill()
                    break
                self.last_frame = time.time()
                kw = {"ok": self.last_frame, "error": None}
                if "history.db" in got:
                    kw["last_full"] = self.last_frame
                write_status(**kw)
        except Exception as e:
            log("stream reader:", e)
        finally:
            try:
                proc.kill()
            except Exception:
                pass
            err = proc.stderr.read().decode(errors="replace")[-300:] if proc.stderr else ""
            if err.strip():
                self.error = err.strip()


# ---------- up: Mac -> server ----------

REQUEST = re.compile(r"^[a-z0-9_]+\.(request|dismiss)$")                              # delivered once
COPY_UP = ("church.json", "anker.json", "watchdog.json", "nightly.json", "livelan_status.json")                                               # sent on change


def move_up_names() -> list[str]:
    """Menu bar request files waiting here (top level of the bot folder)."""
    return sorted(p.name for p in BOT.iterdir() if p.is_file() and REQUEST.match(p.name))


def up_files(sent: dict, mtimes: dict, moving: list[str] | None = None) -> dict:
    """What to send this cycle: {name: bytes}; mtimes gets the COPY_UP mtimes being sent."""
    out = {}
    for n in (move_up_names() if moving is None else moving):
        try:
            out[n] = (BOT / n).read_bytes()
        except OSError:
            pass
    for n in COPY_UP:
        p = BOT / n
        try:
            m = p.stat().st_mtime
        except OSError:
            continue
        if sent.get(n) != m:
            out[n] = p.read_bytes()
            mtimes[n] = m
    return out


def up_tar(up: dict) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for n, b in up.items():
            ti = tarfile.TarInfo(n); ti.size = len(b); ti.mtime = int(time.time())
            tar.addfile(ti, io.BytesIO(b))
    return buf.getvalue()


def send_up(up: dict, pi: bool = False) -> None:
    """pi: the Orange Pi's key, whose server gate allows only this exact --up-pi command (orangepi/home/stream-gate.py)."""
    r = ssh(f"cd {rdir()} && /usr/bin/python3 cloud/snapshot.py {'--up-pi' if pi else '--up'}", up_tar(up),
            timeout=30 if pi else 60)
    if r.returncode:
        raise RuntimeError(r.stderr.decode(errors="replace")[-300:])


def code_files(tests: bool = False) -> list[Path]:
    files = [p for p in BOT.glob("*.py") if p.name not in HOME_ONLY and not p.name.startswith(("test_", "_"))]   # _name.py: scratch files
    files += [BOT / n for n in ("miniapp.html", "whatsnew.json", "requirements.txt", "VERSION") if (BOT / n).exists()]
    files += [p for p in HERE.iterdir() if p.suffix in (".py", ".sh", ".md", ".service", ".path", ".caddy")]
    files += [BOT / n for n in HUB_WEB if (BOT / n).exists()]
    files += [f for f in (BOT / "radio").rglob("*") if f.is_file() and f.suffix in (".json", ".png")]   # the page's stations
    if tests:
        files += list(BOT.glob("test_*.py")) + list((BOT / "tests_data").glob("*")) + list((BOT / "testdata").glob("*.json"))   # testdata/: the climb replay
    return sorted(set(files))


def arcname(p: Path, tests: bool) -> str:
    rel = p.relative_to(BOT).as_posix()
    if rel in HUB_WEB or rel.startswith("radio/"):
        return "cloud/hub/" + rel             # the server's screen page (deye-hubweb), never the bot's code
    if tests and (p.name.startswith("test_") and p.parent == BOT or rel.startswith(("tests_data/", "testdata/"))):
        return "cloud/selftest/" + rel        # tests live apart so they never trigger a bot restart
    return rel


def digest(files: list[Path]) -> str:
    h = hashlib.sha256()
    for p in files:
        h.update(p.relative_to(BOT).as_posix().encode() + b"\0" + p.read_bytes())
    return h.hexdigest()


def push(direct: bool = False, tests: bool = False, force: bool = False) -> str:
    files = code_files(tests)
    newest = max(p.stat().st_mtime for p in files)
    if not force and time.time() - newest < 60:
        return "waiting: code changed less than 60 s ago"
    d = digest(files)
    STATE.mkdir(exist_ok=True)
    seen = STATE / "pushed.sha256"
    if not force and seen.exists() and seen.read_text() == d:
        return "up to date"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for p in files:
            tar.add(p, arcname=arcname(p, tests), recursive=False)
    if direct:
        remote = f"mkdir -p {rdir()} && tar -xzm -C {rdir()} && echo unpacked"
    else:
        remote = (f"cd {rdir()} && rm -rf cloud/incoming && mkdir -p cloud/incoming && "
                  f"tar -xzm -C cloud/incoming && /usr/bin/python3 cloud/deploy.py")
    r = ssh(remote, buf.getvalue(), timeout=600)
    out = (r.stdout + r.stderr).decode(errors="replace").strip()
    if r.returncode:
        raise RuntimeError(f"push refused: {out[-1500:]}")
    seen.write_text(d)
    return out


def fetch_backup(keep: int = 7) -> str:
    r = ssh(f"ls -1t {rdir()}/../deye-backups/deye-backup-*.tgz 2>/dev/null | head -1")
    path = r.stdout.decode().strip()
    if not path:
        return "no server backup yet"
    out = BOT / "cloud-backups"
    out.mkdir(exist_ok=True)
    dst = out / Path(path).name
    if dst.exists():
        return f"have {dst.name}"
    r = ssh(f"cat {shlex.quote(path)}", timeout=300)
    if r.returncode or not r.stdout:
        raise RuntimeError("backup download failed")
    tmp = dst.with_suffix(".part")
    tmp.write_bytes(r.stdout); os.chmod(tmp, 0o600); os.replace(tmp, dst)
    for old in sorted(out.glob("deye-backup-*.tgz"))[:-keep]:
        old.unlink()
    return f"saved {dst.name}"


# ---------- cameras for the server page ----------

def hubcast_base() -> str:
    """Where hubcast answers: the first line of hubcast_url.txt (http(s)://host[:port], e.g. the Orange Pi after the
    cutover; the same file cloud/watchdog.py and the menu bar's cameras read), else this Mac on .env HUB_PORT."""
    try:
        u = (BOT / "hubcast_url.txt").read_text().strip().splitlines()[0].strip().rstrip("/")
        p = urllib.parse.urlparse(u)
        if p.scheme in ("http", "https") and p.hostname and not p.path and not p.query:
            return u
    except (OSError, IndexError, ValueError):
        pass
    port = "8790"
    try:
        for line in (BOT / ".env").read_text().splitlines():
            if line.startswith("HUB_PORT="):
                port = line.split("=", 1)[1].strip() or port
    except OSError:
        pass
    return f"http://127.0.0.1:{port}"


class CamRelay:
    """While a screen looks at the server page (cams_wanted.json from the server is < 45 s old), take the latest
    frame per camera from hubcast on this Mac (home Wi-Fi) and send it up. Each /cam ask makes hubcast take a
    snapshot (about every 30 s); a camera on a screen's live stage is asked with ?live=1 and streams. Only new frames travel; nothing is kept on the server beyond the latest one."""

    def __init__(self):
        self.last = 0.0
        self.sent: dict[int, float] = {}
        self.sent_t: dict[int, float] = {}
        self.sent_door: dict[str, float] = {}
        self.moving = False   # a camera saw motion recently: send every ~2.5 s, otherwise every ~7 s
        self.live: set[int] = set()   # cameras a screen shows on its live stage (from cams_wanted.json)

    def due(self, now: float) -> bool:
        try:
            w = json.loads((BOT / "cams_wanted.json").read_text())
            at = w.get("at") or 0
            self.live = {int(i) for i in (w.get("live") or []) if isinstance(i, int)}
        except (OSError, ValueError, TypeError):
            return False
        return now - at < 45 and now - self.last >= (2.5 if self.moving else 7)

    def door(self) -> dict:
        """The doorbell rang (hubcast on this Mac wrote door.json / door.jpg): send both up at once, whoever looks."""
        up = {}
        for name in ("door.json", "door.jpg"):
            p = BOT / name
            try:
                m = p.stat().st_mtime
            except OSError:
                continue
            if self.sent_door.get(name) != m and time.time() - m < 120:
                try:
                    up[f"cams/{name}"] = p.read_bytes()
                    self.sent_door[name] = m
                except OSError:
                    pass
        return up

    def collect(self, now: float) -> dict:
        import urllib.request
        self.last = now
        try:
            key = (BOT / "hub_token.txt").read_text().strip()
        except OSError:
            return {}
        base = hubcast_base()
        try:
            with urllib.request.urlopen(f"{base}/api/hub?k={key}", timeout=5) as r:
                cams = json.loads(r.read()).get("cams") or []
        except Exception:
            return {}
        up, listed = {}, []
        self.moving = any(c.get("motion") for c in cams)
        for c in cams:
            i, at = c.get("i"), c.get("at")
            live = "&live=1" if i in self.live else ""
            if isinstance(i, int) and (not at or now - at > 60) and not c.get("error"):
                try:   # no recent picture yet: this ask makes hubcast take one (cameras are snapshot-on-request)
                    urllib.request.urlopen(f"{base}/cam/{i}.jpg?k={key}{live}", timeout=5).close()
                except Exception:
                    pass
            if not isinstance(i, int) or not at or c.get("error") or now - at > 60:
                continue
            listed.append({"i": i, "name": c.get("name"), "at": at, "motion": bool(c.get("motion"))})
            if self.sent.get(i) == at or (not c.get("motion") and now - self.sent_t.get(i, 0) < 7):
                continue   # a still room goes up every ~7 s; only a moving one every ~2.5 s
            try:
                with urllib.request.urlopen(f"{base}/cam/{i}.jpg?k={key}{live}", timeout=5) as r:
                    jpg = r.read()
            except Exception:
                continue
            if jpg.startswith(b"\xff\xd8"):
                up[f"cams/{i}.jpg"] = jpg
                self.sent[i] = at
                self.sent_t[i] = now
        if listed:
            up["cams/cams.json"] = json.dumps(listed, ensure_ascii=False).encode()
        return up


class PiUp:
    """The Orange Pi (stream-only mode, hubcast on the Pi): what its hubcast makes goes to the server through the
    one upload its key may run (snapshot.py --up-pi): church.json when it changes (the bot's morning brief), the
    doorbell at once, and camera frames while a screen looks (cams_wanted.json comes down the stream)."""

    def __init__(self):
        self.cams = CamRelay()
        self.church_sent: float | None = None
        self.fails = 0
        self.next_try = 0.0

    def collect(self, now: float) -> tuple[dict, float | None]:
        up, church_m = {}, None
        p = BOT / "church.json"
        try:
            m = p.stat().st_mtime
            if m != self.church_sent:
                up["church.json"], church_m = p.read_bytes(), m
        except OSError:
            pass
        up.update(self.cams.door())
        if self.cams.due(now):
            up.update(self.cams.collect(now))
        return up, church_m

    def tick(self, now: float) -> None:
        if now < self.next_try:
            return
        up, church_m = self.collect(now)
        if not up:
            return
        try:
            send_up(up, pi=True)
        except Exception as e:
            self.fails += 1
            self.next_try = now + min(300, 10 * self.fails)
            if self.fails in (1, 5) or self.fails % 50 == 0:
                log(f"up-pi failed ({self.fails}x): {str(e)[:200]}")
            return
        if church_m is not None:
            self.church_sent = church_m
        if self.fails:
            log(f"up-pi works again after {self.fails} failures")
        self.fails = 0


# ---------- loop ----------

_status_lock = threading.Lock()


def read_status() -> dict:
    try:
        return json.loads((STATE / "status.json").read_text())
    except (OSError, ValueError):
        return {}


def write_status(**kw) -> None:
    with _status_lock:
        STATE.mkdir(exist_ok=True)
        s = read_status()
        s.update(kw)
        tmp = STATE / "status.tmp"; tmp.write_text(json.dumps(s)); os.replace(tmp, STATE / "status.json")


STANDBY_STATE = ("state.json", "settings_override.json", "notify_prefs.json", "air_prefs.json", "family.json",
                 "invites.json", "dashboard.json", "charge_backup.json", "changes.json")


def pull_standby_state() -> list[str]:
    """Daily: the server's chats, owners and preferences, so a Mac standby bot talks to the same people."""
    r = ssh(f"cd {rdir()} && /usr/bin/python3 cloud/snapshot.py --state", timeout=180)
    if r.returncode:
        raise RuntimeError(r.stderr.decode(errors="replace")[-300:])
    done = []
    with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tar:
        for m in tar.getmembers():
            if m.isfile() and m.name in STANDBY_STATE:
                if put_file(m.name, tar.extractfile(m).read(), m.mtime):
                    done.append(m.name)
    return done


class LocalReader:
    """Home Wi-Fi reads of the inverter (deye_local.py, Modbus TCP, read only), every 5 s, when
    cloud.conf has LOGGER_HOST. Checked against the cloud copy of live.json; local.json goes up to
    the server bot, which uses it only once verified."""
    EVERY = 5

    def __init__(self):
        self.host = conf().get("LOGGER_HOST", "").strip()
        self.unit = int(conf().get("LOGGER_UNIT", "1") or 1)
        self.at = 0.0
        self.fails = 0
        self.ver = None
        self.peaks = None
        self.peaks_sent = 0          # minute of the last peaks.json sent up

    def tick(self, now: float) -> bytes | None:
        if not self.host or now - self.at < self.EVERY:
            return None
        self.at = now
        data = self._tick(now)
        if data:
            self.feed_peaks(data, now)
        return data

    def feed_peaks(self, data: bytes, now: float) -> None:
        """Per-minute peak grid load (cloud/peaks.py) from this local.json; only fresh, verified reads count."""
        try:
            from peaks import Peaks, usable
            if self.peaks is None:
                self.peaks = Peaks(BOT / "peaks.json")
            r = usable(json.loads(data), now)
            if r:
                try:
                    self.peaks.update_pf(json.loads((BOT / "live.json").read_text()), now)   # cloud's power factor
                except (OSError, ValueError):
                    self.peaks.update_pf({}, now)
            if r and self.peaks.add(*r):
                self.peaks.save(now)
        except Exception as e:
            log("peaks:", e)

    def peaks_up(self, now: float) -> bytes | None:
        """peaks.json for the server, once a minute (when a new minute has started)."""
        m = int(now // 60) * 60
        if self.peaks is None or not self.peaks.rows or m == self.peaks_sent:
            return None
        self.peaks_sent = m
        try:
            return (BOT / "peaks.json").read_bytes()
        except OSError:
            return None

    def _tick(self, now: float) -> bytes | None:
        # livelan.py (Live on home Wi-Fi) reads every second while someone watches and writes local.json itself:
        # then this is not read again (one reader for the Link2 logger); its file goes up as it is.
        try:
            raw = (BOT / "local.json").read_bytes()
            mine = json.loads(raw)
            if mine.get("by") == "livelan" and mine.get("ok") and now - float(mine.get("at") or 0) < 2 * self.EVERY:
                self.ver = None                  # its checks moved on: start from its state when it stops
                return raw
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        sys.path.insert(0, str(BOT))
        import deye_local
        if self.ver is None:
            try:
                st = json.loads((BOT / "local.json").read_text()).get("check")
            except (OSError, ValueError):
                st = None
            self.ver = deye_local.Verifier(st)
        try:
            vals, _ = deye_local.read_all(self.host, self.unit)
            self.fails = 0
        except Exception as e:
            self.fails += 1
            if self.fails in (1, 12) or self.fails % 720 == 0:
                log("local read:", e)
            vals = None
        if vals:
            try:
                cloud = json.loads((BOT / "live.json").read_text())
                self.ver.check(vals, cloud)
            except (OSError, ValueError):
                pass
        doc = {"at": now if vals else None, "ok": bool(vals), "fails": self.fails, "values": vals or {},
               "verified": bool(vals) and self.ver.state.get("verified", False), "check": self.ver.state,
               "host": self.host}
        data = json.dumps(doc).encode()
        tmp = BOT / "local.json.tmp"; tmp.write_bytes(data); os.replace(tmp, BOT / "local.json")
        return data


def make_failover():
    """Mac standby (cloud/failover.py): runs the bot here only while the server is unreachable."""
    try:
        from failover import Failover
    except Exception as e:
        log("failover unavailable:", e)
        return None
    host = (HERE / "web_host.txt").read_text().strip() if (HERE / "web_host.txt").exists() else None
    pi = pi_target()
    return Failover(ssh_run=lambda cmd, t: ssh(cmd, timeout=t), web_host=host,
                    peer=(lambda: pi_standby_ok(pi)) if pi else None,
                    announce=(lambda leading: pi_announce(pi, leading)) if pi else None)


# The Orange Pi is the first standby (orangepi/home/standby.py); the Mac's goes second.
PI_CONF = HERE / "orangepi.txt"          # one line: its ssh target, e.g. oleksandr@192.168.86.216
PI_BOT = "/opt/deye-home/bot"
PI_FRESH = 90                            # the Pi's watcher writes its heartbeat every 5 s


def pi_target() -> str:
    try:
        return PI_CONF.read_text().strip()
    except OSError:
        return ""


def _pi(target: str, cmd: str, timeout: int = 12) -> subprocess.CompletedProcess:
    """One short ssh call to the Pi. A Pi that takes the login but never runs the command (2026-12-18: SSH stalled
    after auth for hours) counts as an answer with exit code 124, so the Mac's standby never waits on it."""
    try:
        return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-o", "ServerAliveInterval=4",
                               "-o", "ServerAliveCountMax=2", target, cmd], capture_output=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as e:
        return subprocess.CompletedProcess(["ssh", target, cmd], 124, b"", str(e).encode())


def pi_standby_ok(target: str, now=time.time) -> bool:
    """The Pi's standby watcher runs (fresh heartbeat) and is not switched off: it goes first."""
    r = _pi(target, f"cat {PI_BOT}/.cloud-mirror/pi-standby.json")
    if r.returncode:
        return False
    try:
        hb = json.loads(r.stdout)
    except ValueError:
        return False
    return now() - float(hb.get("at") or 0) < PI_FRESH and hb.get("state") not in ("off", None)


def pi_announce(target: str, leading: bool) -> None:
    """While the Mac's standby bot runs, the Pi sees a fresh .mac-leading and waits."""
    _pi(target, f"date +%s > {PI_BOT}/.mac-leading" if leading else f"rm -f {PI_BOT}/.mac-leading")


def loop() -> None:
    st = Stream()
    fo = make_failover()
    fo_state = None
    lr = LocalReader()
    last_push = 0.0
    fails = 0
    sent: dict = {}          # COPY_UP name -> mtime already delivered
    cams = CamRelay()

    def cam_loop() -> None:
        while True:
            try:
                t = time.time()
                d = cams.door()
                if d:
                    send_up(d)
                if cams.due(t):
                    up = cams.collect(t)
                    if up:
                        send_up(up)
            except Exception as e:
                log("cameras up:", e)
            time.sleep(1)
    threading.Thread(target=cam_loop, daemon=True, name="cams").start()
    log("mirror started")
    while True:
        now = time.time()
        if not MARK.exists():
            st.stop()
            time.sleep(60); continue
        if fo is not None and fo.st.get("leading"):
            st.stop()                        # the Mac bot owns the files now: no stream, nothing goes up
            try:
                state = fo.tick(False)
            except Exception as e:
                state = "error"; log("failover:", e)
            if state != fo_state:
                write_status(failover=state); fo_state = state
            time.sleep(TICK); continue
        # 1. the down stream: (re)start it when it died (sleep, network) or went quiet too long
        if st.alive() and now - st.last_frame > STALL:
            log("stream quiet for too long, reconnecting"); st.stop(); time.sleep(1)
        if not st.alive():
            if st.started:
                fails += 1
                if fails in (1, 5) or fails % 240 == 0:
                    log(f"stream down ({fails}x){': ' + st.error if st.error else ''}")
                write_status(error=st.error or "stream down", failed_at=now)
            try:
                st.start()
            except Exception as e:
                write_status(error=str(e)[:300], failed_at=now)
        elif now - st.started > 60 and fails:
            log(f"link back after {fails} tries"); fails = 0
        online = st.alive() and now - st.last_frame < STALL
        if fo is not None:
            try:
                state = fo.tick(online)
            except Exception as e:
                state = "error"
                log("failover:", e)
            if state != fo_state:
                write_status(failover=state)
                fo_state = state
            if state == "leading":
                st.stop()                    # the Mac bot owns the files now; nothing comes down or goes up
                time.sleep(TICK); continue
        # 2. up: requests from the menu bar, church.json / anker.json
        mtimes: dict = {}
        moving = move_up_names()
        up = up_files(sent, mtimes, moving)
        if up and online:
            try:
                send_up(up)
                for n, b in up.items():
                    if n in moving:
                        p = BOT / n
                        try:
                            if p.read_bytes() == b:   # a newer request written meanwhile goes next tick
                                p.unlink()
                        except OSError:
                            pass
                        log(f"{n} handed to the server bot")
                    else:
                        sent[n] = mtimes[n]
            except Exception as e:
                log("send up:", e)
        # 2a. the inverter over the home Wi-Fi (read only), straight to the server bot
        try:
            data = lr.tick(now)
            if data and online:
                up = {"local.json": data}
                p = lr.peaks_up(now)
                if p:
                    up["peaks.json"] = p          # per-minute peak load, for the server page / Hub later
                send_up(up)
        except Exception as e:
            log("local:", e)
        # 2b. camera frames for the server page: their own thread (cam_loop), only while a screen is looking at it
        # 3. code edited here goes to the server (ssh only when something changed). With .release-mode present
        #    only ./release.sh pushes (all parts go out together, tested first), so a half-done edit stays here.
        if online and now - last_push >= PUSH_EVERY and not (BOT / ".release-mode").exists():
            last_push = now
            try:
                res = push()
                if not res.startswith(("up to date", "waiting")):
                    log("code push:", res)
                    write_status(push_error=None)
            except Exception as e:
                log("code push:", e)
                write_status(push_error=str(e)[:500], push_failed_at=now)
        # 3b. daily: chats and preferences for the Mac standby bot
        if online and fo is not None and now - (read_status().get("standby_state_at") or 0) > 86400:
            try:
                got = pull_standby_state()
                log("standby state:", ", ".join(got)); write_status(standby_state_at=now)
            except Exception as e:
                log("standby state:", e); write_status(standby_state_at=now - 86400 + 3600)
        # 4. weekly: newest server backup to cloud-backups/
        if online and now - (read_status().get("backup_at") or 0) > BACKUP_EVERY:
            try:
                log("backup:", fetch_backup()); write_status(backup_at=now)
            except Exception as e:
                log("backup:", e); write_status(backup_at=now - BACKUP_EVERY + 6 * 3600)
        time.sleep(TICK)


def stream_only() -> None:
    """Data only (the Orange Pi, orangepi/home/): keeps the down stream running. The only thing sent up is what the
    Pi's own hubcast makes (PiUp: church.json, camera frames), and only while hubcast runs here. No standby bot, no
    code push, no backups; safe to run beside the Mac's mirror."""
    st, fails = Stream(), 0
    up = PiUp() if os.getenv("DEYE_PI_UP", "1") != "0" else None
    log("mirror started (stream only)")
    while True:
        now = time.time()
        if st.alive() and now - st.last_frame > STALL:
            log("stream quiet for too long, reconnecting"); st.stop(); time.sleep(1)
        if not st.alive():
            if st.started:
                fails += 1
                if fails in (1, 5) or fails % 240 == 0:
                    log(f"stream down ({fails}x){': ' + st.error if st.error else ''}")
                write_status(error=st.error or "stream down", failed_at=now)
            try:
                st.start()
            except Exception as e:
                write_status(error=str(e)[:300], failed_at=now)
        elif now - st.started > 60 and fails:
            log(f"link back after {fails} tries"); fails = 0
        if up is not None and hubcast_base().startswith("http://127.0.0.1"):
            up.tick(now)
        time.sleep(TICK)


def main(argv: list[str]) -> None:
    cmd = argv[0] if argv else "loop"
    if cmd == "loop":
        loop()
    elif cmd == "stream":
        stream_only()
    elif cmd == "once":
        print("pulled:", pull(with_db=True))
        write_status(ok=time.time(), last_full=time.time(), error=None)
    elif cmd == "push":
        print(push(direct="--direct" in argv, tests="--tests" in argv, force=True))
    elif cmd == "pull-state":
        print("pulled:", pull(with_db=True, state=True))
    elif cmd == "backup":
        print(fetch_backup())
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
