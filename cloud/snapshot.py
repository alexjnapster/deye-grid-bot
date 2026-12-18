#!/usr/bin/env python3
"""Server side of the cloud <-> Mac link (stdlib only, run over SSH by the Mac's mirror.py).

    python3 cloud/snapshot.py [--db] [--state]      one tar on stdout (setup checks, rollback)
    python3 cloud/snapshot.py --up                  take files from home (tar on stdin), then exit
    python3 cloud/snapshot.py --stream [--full] [--since JSON]
                                                    keep running: send only what changed

Traffic matters (Google's free server has 1 GB/month out), so --stream sends a gzip'd frame only
when a shared file changed, (it looks every 0.5 s, so home sees a new reading within ~0.5 s) and history as NEW ROWS since the Mac's last ones (rowid per table),
not the whole database. A full database copy goes only with --full (first start, a schema change)
and once a week, to clean up rows the bot pruned. Frames: b"DEYE" + 4-byte length + gzip(tar).

Shared down: live.json, schedule.json, stations.json, tuning_suggestion.json, cloud-health.json, settings.json.
Up (--up): the menu bar's request files (any name.request / name.dismiss, e.g. charge_restore.request =
"Повернути мої налаштування", charge_ramp_reset.request, charge_bands.request / .dismiss) and
church.json / anker.json, which home processes write.
Up from the Orange Pi (its key may run only these two uploads): --up-pi: church.json and camera frames (cams/*);
--pi-backup: its age-encrypted nightly bundle into ~/deye-pi-backup (the Drive backup takes it from there).
"""
from __future__ import annotations
import gzip, io, json, os, re, sqlite3, struct, sys, tarfile, tempfile, time
from pathlib import Path

BOT = Path(__file__).resolve().parent.parent
SHARED = ["live.json", "schedule.json", "stations.json", "cloud-health.json", "tuning_suggestion.json", "settings.json",
          "stations_wanted.json"]    # a screen shows the stations: the Anker reader at home streams (anker_wanted.py)
SHARED.append("door_ring.json")   # the last ring + a small base64 thumbnail (door_card.py) for the Mac widget
UP = {"church.json", "anker.json", "local.json", "peaks.json", "watchdog.json", "nightly.json", "livelan_status.json"}   # local.json: home Wi-Fi inverter reads (read only); peaks.json: their per-minute peak grid load (cloud/peaks.py); watchdog/nightly: Mac checks for the status page
REQUEST = re.compile(r"^[a-z0-9_]+\.(request|dismiss)$")   # menu bar requests, any kind
CAM_UP = re.compile(r"^cams/(cams\.json|[0-9]{1,2}\.jpg|door\.json|door\.jpg|door\.mp4|door_state\.json)$")   # camera frames from home for the server page
PI_UP = re.compile(r"^(church\.json|cams/(cams\.json|[0-9]{1,2}\.jpg|door\.json|door\.jpg|door\.mp4|door_state\.json))$")   # --up-pi: the Orange Pi's key
PI_UP_MAX = 8 * 1024 * 1024                                    # one --up-pi tar at most (a few JPEGs + JSON)
PI_BACKUP_DIR = Path.home() / "deye-pi-backup"                 # --pi-backup: the Pi's encrypted bundles wait here
PI_BACKUP_MAX, PI_BACKUP_KEEP = 64 * 1024 * 1024, 3            # cloud/server-drive-backup.sh moves them to Drive
CAMS = BOT / "cloud" / "hub" / "cams"
CAM_WANTED = CAMS / "wanted.json"                              # the server page asks home for frames
DB = BOT / "history.db"
FULL_EVERY = 7 * 86400
LOOK_EVERY = float(os.getenv("DEYE_STREAM_LOOK", "0.25"))   # seconds between mtime checks (a stat each: ~free)


def take_up(raw: bytes, only: "re.Pattern | None" = None) -> list[str]:
    """only: a name pattern every member must match (the Pi's --up-pi); anything else in the tar is skipped."""
    got = []
    if not raw:
        return got
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        for m in tar.getmembers():
            if only is not None and not (m.isfile() and only.match(m.name)):
                continue
            if m.isfile() and CAM_UP.match(m.name) and m.size < 2_000_000:
                data = tar.extractfile(m).read()
                if m.name.endswith(".json"):
                    try:
                        json.loads(data)
                    except ValueError:
                        continue
                elif m.name.endswith(".mp4"):
                    if data[4:8] != b"ftyp":                  # the doorbell's preview clip (MP4) only
                        continue
                elif not data.startswith(b"\xff\xd8"):      # JPEG only
                    continue
                CAMS.mkdir(parents=True, exist_ok=True)
                dst = CAMS / m.name.split("/", 1)[1]
                tmp = dst.with_name("." + dst.name + ".up-tmp")
                tmp.write_bytes(data)
                os.chmod(tmp, 0o600)
                os.replace(tmp, dst)
                got.append(m.name)
                continue
            if not m.isfile() or not (m.name in UP or REQUEST.match(m.name)):
                continue
            data = tar.extractfile(m).read()
            if m.name.endswith(".json"):
                try:
                    json.loads(data)
                except ValueError:
                    continue
            tmp = BOT / (m.name + ".up-tmp")
            tmp.write_bytes(data)
            os.replace(tmp, BOT / m.name)
            got.append(m.name)
    return got


def take_pi_backup(raw: bytes) -> str:
    """The Orange Pi's nightly bundle, already age-encrypted there (orangepi/home/pi-backup.sh). Kept only if it is
    an age file under the size cap; the server picks the name; the newest PI_BACKUP_KEEP wait for the Drive upload.
    Answers "<name> <md5>" so the Pi can check what arrived."""
    import hashlib
    if len(raw) > PI_BACKUP_MAX or not raw.startswith(b"age-encryption.org/v1"):
        raise ValueError("not an age file, or too big")
    PI_BACKUP_DIR.mkdir(mode=0o700, exist_ok=True)
    name = time.strftime("deye-pi-%Y%m%d-%H%M%S.tar.gz.age", time.gmtime())
    tmp = PI_BACKUP_DIR / ("." + name + ".tmp")
    tmp.write_bytes(raw); os.chmod(tmp, 0o600); os.replace(tmp, PI_BACKUP_DIR / name)
    for old in sorted(PI_BACKUP_DIR.glob("deye-pi-*.tar.gz.age"))[:-PI_BACKUP_KEEP]:
        old.unlink()
    return f"{name} {hashlib.md5(raw).hexdigest()}"


def db_snapshot() -> bytes | None:
    if not DB.exists():
        return None
    with tempfile.TemporaryDirectory() as td:
        dst_path = Path(td) / "h.db"
        s = sqlite3.connect(DB, timeout=10)
        d = sqlite3.connect(dst_path)
        try:
            s.backup(d)
            d.execute("PRAGMA journal_mode=DELETE")
            d.commit()
        finally:
            d.close(); s.close()
        return dst_path.read_bytes()


def db_delta(since: dict) -> dict:
    """New rows per rowid table since the given max rowids; updates `since` in place."""
    out = {}
    if not DB.exists():
        return out
    c = sqlite3.connect(DB, timeout=10)
    try:
        for name, sql in c.execute("SELECT name, sql FROM sqlite_master WHERE type='table' "
                                   "AND name NOT LIKE 'sqlite_%'").fetchall():
            if not sql or "WITHOUT ROWID" in sql.upper():
                continue
            last = int(since.get(name, 0))
            cur = c.execute(f'SELECT rowid, * FROM "{name}" WHERE rowid > ? ORDER BY rowid LIMIT 5000', (last,))
            rows = cur.fetchall()
            if rows:
                out[name] = {"sql": sql, "cols": [d[0] for d in cur.description][1:], "rows": rows}
                since[name] = rows[-1][0]
    finally:
        c.close()
    return out


def max_rowids() -> dict:
    out = {}
    if DB.exists():
        c = sqlite3.connect(DB, timeout=10)
        try:
            for (name,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
                try:
                    out[name] = c.execute(f'SELECT max(rowid) FROM "{name}"').fetchone()[0] or 0
                except sqlite3.OperationalError:
                    pass
        finally:
            c.close()
    return out


def add(tar: tarfile.TarFile, name: str, data: bytes, mtime: float) -> None:
    ti = tarfile.TarInfo(name)
    ti.size, ti.mtime, ti.mode = len(data), int(mtime), 0o600
    tar.addfile(ti, io.BytesIO(data))


def read_json_file(n: str) -> tuple[bytes, float] | None:
    p = BOT / n
    try:
        raw = p.read_bytes()
        json.loads(raw)            # never ship a half-written or broken file
        return raw, p.stat().st_mtime
    except (OSError, ValueError):
        return None


def build(members: list[tuple[str, bytes, float]], gz: bool) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz" if gz else "w", **({"compresslevel": 9} if gz else {})) as tar:
        for n, data, mt in members:
            add(tar, n, data, mt)
    return buf.getvalue()


def one_shot(argv: list[str]) -> None:
    names = list(SHARED)
    if "--state" in argv:
        names += sorted(p.name for p in BOT.glob("*.json") if p.name not in names)
    members = []
    for n in names:
        got = read_json_file(n)
        if got:
            members.append((n, got[0], got[1]))
    if "--db" in argv or "--state" in argv:
        data = db_snapshot()
        if data:
            members.append(("history.db", data, time.time()))
    sys.stdout.buffer.write(build(members, gz=False))


def stream(argv: list[str]) -> None:
    out = sys.stdout.buffer
    since: dict = {}
    if "--since" in argv:
        try:
            since = json.loads(argv[argv.index("--since") + 1])
        except (IndexError, ValueError):
            since = {}
    full = "--full" in argv or not since
    sent: dict[str, float] = {}
    last_db_check = last_full = 0.0
    while True:
        now = time.time()
        members = []
        for n in SHARED:
            p = BOT / n
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            if sent.get(n) != mt:
                got = read_json_file(n)
                if got:
                    members.append((n, got[0], got[1]))
                    sent[n] = got[1]
        try:   # a screen is looking at the server page: tell home to send camera frames
            mt = CAM_WANTED.stat().st_mtime
            if sent.get("cams_wanted.json") != mt:
                raw = CAM_WANTED.read_bytes()
                json.loads(raw)
                members.append(("cams_wanted.json", raw, mt))
                sent["cams_wanted.json"] = mt
        except (OSError, ValueError):
            pass
        if full or now - last_full > FULL_EVERY and last_full:
            data = db_snapshot()
            if data:
                members.append(("history.db", data, now))
                since = max_rowids()
            last_full = now
            full = False
        elif now - last_db_check >= 30:
            last_db_check = now
            delta = db_delta(since)
            if delta:
                members.append(("history.delta.json", json.dumps(delta, separators=(",", ":")).encode(), now))
        if not last_full:
            last_full = now
        if members:
            frame = build(members, gz=True)
            out.write(b"DEYE" + struct.pack(">I", len(frame)) + frame)
            out.flush()
        # live.json changes once a poll; look often so home sees it within ~0.5 s (was every 5 s).
        # Only changed files are sent, so traffic stays the same.
        time.sleep(LOOK_EVERY)


def note_home_ip(env: dict | None = None) -> str | None:
    """home_ip.json: the public address the Mac's mirror comes from (SSH_CONNECTION), so the Mini App can tell a
    phone on the home Wi-Fi (same address) for "Live on home Wi-Fi" (webapp.py /api/live). Written at most once a
    minute unless it changed."""
    env = os.environ if env is None else env
    ip = (env.get("SSH_CONNECTION") or env.get("SSH_CLIENT") or "").split(" ")[0].strip()
    if not ip or len(ip) > 45:
        return None
    p = BOT / "home_ip.json"
    try:
        old = json.loads(p.read_text())
        if old.get("ip") == ip and time.time() - float(old.get("at", 0)) < 60:
            return ip
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    try:
        tmp = BOT / "home_ip.json.up-tmp"
        tmp.write_text(json.dumps({"ip": ip, "at": time.time()}))
        os.replace(tmp, p)
    except OSError:
        return None
    return ip


def main(argv: list[str]) -> int:
    if argv == ["--pi-backup"]:                  # the Orange Pi's encrypted nightly bundle (stream-gate.py)
        raw = sys.stdin.buffer.read(PI_BACKUP_MAX + 1)
        try:
            print(take_pi_backup(raw))
        except ValueError as e:
            print(f"--pi-backup: {e}", file=sys.stderr)
            return 1
        return 0
    if argv == ["--up-pi"]:                      # the Orange Pi (orangepi/home/stream-gate.py): church.json + camera frames
        raw = sys.stdin.buffer.read(PI_UP_MAX + 1)
        if len(raw) > PI_UP_MAX:
            print("--up-pi: too big", file=sys.stderr)
            return 1
        take_up(raw, only=PI_UP)
        return 0
    if "--up" in argv:
        take_up(sys.stdin.buffer.read())
        note_home_ip()
        if "--stream" not in argv and "--db" not in argv:
            return 0
    try:
        stream(argv) if "--stream" in argv else one_shot(argv)
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
