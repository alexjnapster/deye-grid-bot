"""orangepi/home: the server-side gate for the Pi's key, and mirror's stream-only mode."""
import importlib.util, json, os, shlex, sys
from pathlib import Path

HERE = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("stream_gate", HERE / "orangepi/home/stream-gate.py")
gate = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(gate)
sys.path.insert(0, str(HERE / "cloud"))
import mirror  # noqa: E402

R = "deye-grid-bot"
BASE = f"cd {R} && exec /usr/bin/python3 cloud/snapshot.py --stream"


def test_gate_allows_the_stream_mirror_asks_for():
    assert gate.allowed(BASE, R) == []
    assert gate.allowed(BASE + " --full", R) == ["--full"]
    since = {"readings": 123, "events": 4}
    assert gate.allowed(BASE + " --since " + shlex.quote(json.dumps(since)), R) == ["--since", json.dumps(since)]


def test_gate_refuses_everything_else():
    for cmd in ("", "bash", "sh -c id", BASE + "; id", BASE + " && id", BASE + " --up",
                BASE + " --full --up", BASE + " --since '{\"a\": \"x\"}'", BASE + " --since 'not json'",
                BASE + " --since '{\"a\":1}' --up", f"cd {R} && exec /usr/bin/python3 cloud/snapshot.py --db",
                f"cd /etc && exec /usr/bin/python3 cloud/snapshot.py --stream", "scp -t .",
                BASE + " --since " + shlex.quote('{"a":1}') + " ; rm -rf ~"):
        assert gate.allowed(cmd, R) is None, cmd


def test_stream_start_command_passes_the_gate(monkeypatch, tmp_path):
    """The exact command mirror's Stream sends (full and incremental) is what the gate lets through."""
    sent = []
    monkeypatch.setattr(mirror, "ssh_popen", lambda remote: sent.append(remote) or _Dead())
    monkeypatch.setattr(mirror, "STATE", tmp_path / ".cloud-mirror")
    monkeypatch.setattr(mirror, "conf", lambda: {"REMOTE_DIR": R})
    monkeypatch.setattr(mirror.threading, "Thread", lambda **k: _NoThread())
    for since in ({}, {"readings": 7}):
        monkeypatch.setattr(mirror, "local_rowids", lambda s=since: s)
        mirror.write_status(last_full=__import__("time").time())
        mirror.Stream().start()
    assert len(sent) == 2
    for cmd in sent:
        assert gate.allowed(cmd, R) is not None, cmd


def test_cloud_key_override(monkeypatch):
    monkeypatch.setenv("DEYE_CLOUD_KEY", "/home/pi/.ssh/deye_orangepi")
    monkeypatch.delenv("DEYE_CLOUD_SSH", raising=False)
    assert mirror.conf()["KEY"] == "/home/pi/.ssh/deye_orangepi"


class _Dead:
    def poll(self):
        return 1


class _NoThread:
    def start(self):
        pass


# ---------------------------------------------------------------------- standby order: Pi first, Mac second ----
import failover  # noqa: E402

_sp = importlib.util.spec_from_file_location("standby", HERE / "orangepi/home/standby.py")
standby = importlib.util.module_from_spec(_sp); _sp.loader.exec_module(standby)


def _silent_failover(tmp_path, monkeypatch, **kw):
    monkeypatch.setattr(failover, "STATE", tmp_path / ".cloud-mirror")
    monkeypatch.setattr(failover, "FILE", tmp_path / ".cloud-mirror/failover.json")
    monkeypatch.setattr(failover, "OFF", tmp_path / ".no-failover")
    clock = [1_000_000.0]
    fo = failover.Failover(ssh_run=lambda c, t: (_ for _ in ()).throw(OSError("down")), web_host="x.invalid",
                           now=lambda: clock[0], tcp=lambda h, p=443: h == "api.telegram.org", **kw)
    fo.st = {"leading": False, "events": []}
    started = []
    monkeypatch.setattr(fo, "start_bot", lambda why: started.append(why) or fo.st.update(leading=True))
    monkeypatch.setattr(fo, "_running", lambda: bool(fo.st.get("leading")))
    return fo, clock, started


def _run(fo, clock, seconds):
    seen = []
    for _ in range(seconds // 5):
        seen.append(fo.tick(False)); clock[0] += 5
    return seen


def test_mac_never_takes_over_while_the_pi_standby_is_healthy(tmp_path, monkeypatch):
    fo, clock, started = _silent_failover(tmp_path, monkeypatch, peer=lambda: True)
    seen = _run(fo, clock, 600)
    assert "peer standby" in seen and "leading" not in seen and not started


def test_mac_takes_over_when_the_pi_is_gone(tmp_path, monkeypatch):
    for peer in (lambda: False, lambda: (_ for _ in ()).throw(OSError("pi unreachable")), None):
        fo, clock, started = _silent_failover(tmp_path, monkeypatch, peer=peer)
        assert _run(fo, clock, 300)[-1] == "leading" and len(started) == 1


def test_mac_announces_while_it_leads(tmp_path, monkeypatch):
    said = []
    fo, clock, _ = _silent_failover(tmp_path, monkeypatch, peer=lambda: False, announce=said.append)
    fo.st["leading"] = True
    _run(fo, clock, 65)
    assert said and all(x is True for x in said)


def test_pi_waits_while_the_mac_leads(tmp_path):
    class FO:
        st, silent_since = {"leading": False}, 123.0
        def _running(self): return False
        def tick(self, online): raise AssertionError("must not tick")
    fo = FO()
    assert standby.step(fo, 1000.0, False, mac=True) == "mac leading" and fo.silent_since is None
    flag = tmp_path / ".mac-leading"
    flag.write_text("1000")
    assert standby.mac_leading(1050, flag) and not standby.mac_leading(1000 + standby.MAC_FRESH + 1, flag)


def test_pi_stream_status(tmp_path):
    st = tmp_path / "status.json"
    st.write_text('{"ok": 1000}')
    assert standby.stream_online(1100, st) and not standby.stream_online(1000 + standby.STALL + 1, st)
    assert not standby.stream_online(1000, tmp_path / "missing.json")


def test_mac_reads_the_pi_heartbeat(monkeypatch):
    class R:
        def __init__(self, rc, out): self.returncode, self.stdout = rc, out
    for out, rc, now, want in ((b'{"at": 1000, "state": "standby"}', 0, 1030, True),
                               (b'{"at": 1000, "state": "standby"}', 0, 1000 + mirror.PI_FRESH + 1, False),
                               (b'{"at": 1000, "state": "off"}', 0, 1010, False),
                               (b"", 255, 1010, False), (b"garbage", 0, 1010, False)):
        monkeypatch.setattr(mirror, "_pi", lambda t, c, timeout=15, o=out, r=rc: R(r, o))
        assert mirror.pi_standby_ok("pi", now=lambda n=now: n) is want


def test_gate_allows_the_probe_and_state_copy_exactly():
    src = (HERE / "cloud/failover.py").read_text()
    assert gate.PROBE.split("; ")[0] in src and "deye-grid-bot/live.json" in gate.PROBE
    assert gate.allowed(gate.PROBE + "; id", R) is None        # anything else falls through to the stream check


def test_a_hung_pi_never_blocks_the_mac(tmp_path, monkeypatch):
    """2026-12-18: the Pi took SSH logins but never ran the command. The Mac must treat that as 'no Pi standby'."""
    import subprocess as sp
    def hang(*a, **k):
        raise sp.TimeoutExpired(a[0] if a else "ssh", 12)
    monkeypatch.setattr(mirror.subprocess, "run", hang)
    assert mirror._pi("pi", "true").returncode == 124
    assert mirror.pi_standby_ok("pi") is False
    mirror.pi_announce("pi", True)                                   # no exception
    fo, clock, started = _silent_failover(tmp_path, monkeypatch, peer=lambda: mirror.pi_standby_ok("pi"))
    assert _run(fo, clock, 300)[-1] == "leading" and len(started) == 1


def test_mac_takes_over_when_the_pi_heartbeat_is_stale(tmp_path, monkeypatch):
    class R:
        returncode, stdout = 0, b'{"at": 1000, "state": "standby"}'
    monkeypatch.setattr(mirror, "_pi", lambda *a, **k: R())
    fo, clock, started = _silent_failover(tmp_path, monkeypatch, peer=lambda: mirror.pi_standby_ok("pi"))
    assert _run(fo, clock, 300)[-1] == "leading"                     # heartbeat from long ago: the Pi is not covering


# ---------- the Pi's one upload (--up-pi): church.json + camera frames from the Pi's hubcast ----------

def _gate_runs(monkeypatch, cmd):
    """What the gate would exec for SSH_ORIGINAL_COMMAND=cmd (None: refused)."""
    ran = []
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", cmd)
    monkeypatch.setattr(gate.sys, "argv", ["stream-gate.py", R])
    monkeypatch.setattr(gate.os, "chdir", lambda p: None)
    monkeypatch.setattr(gate.os, "execv", lambda path, args: ran.append(args) or (_ for _ in ()).throw(SystemExit(0)))
    try:
        rc = gate.main()
    except SystemExit:
        rc = 0
    return ran[0] if ran else None


def test_gate_runs_the_pi_upload_exactly(monkeypatch):
    up = f"cd {R} && /usr/bin/python3 cloud/snapshot.py --up-pi"
    assert _gate_runs(monkeypatch, up) == ["/usr/bin/python3", "cloud/snapshot.py", "--up-pi"]
    for bad in (up + " ", up + "; id", up.replace("--up-pi", "--up"), up + " --stream",
                f"cd {R} && /usr/bin/python3 cloud/snapshot.py --up-pi --db", up.replace(R, "/etc")):
        assert _gate_runs(monkeypatch, bad) is None, bad


def test_pi_upload_command_is_what_the_gate_allows(monkeypatch):
    sent = []
    monkeypatch.setattr(mirror, "conf", lambda: {"REMOTE_DIR": R})
    monkeypatch.setattr(mirror, "ssh", lambda remote, data=None, timeout=60: sent.append(remote) or
                        __import__("subprocess").CompletedProcess([], 0, b"", b""))
    mirror.send_up({"church.json": b"{}"}, pi=True)
    assert _gate_runs(monkeypatch, sent[0]) == ["/usr/bin/python3", "cloud/snapshot.py", "--up-pi"]


def _snapshot(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("snapshot_t", HERE / "cloud/snapshot.py")
    snap = importlib.util.module_from_spec(spec); spec.loader.exec_module(snap)
    monkeypatch.setattr(snap, "BOT", tmp_path)
    monkeypatch.setattr(snap, "CAMS", tmp_path / "cloud/hub/cams")
    return snap


def test_up_pi_keeps_only_church_and_camera_frames(tmp_path, monkeypatch):
    snap = _snapshot(tmp_path, monkeypatch)
    raw = mirror.up_tar({"church.json": b'{"items": []}', "cams/0.jpg": b"\xff\xd8jpeg", "cams/cams.json": b"[]",
                         "cams/door.json": b"{}", "charge_restore.request": b"x", "local.json": b"{}",
                         "settings.json": b"{}", "watchdog.json": b"{}", "cams/1.jpg": b"not a jpeg",
                         "../x.json": b"{}"})
    got = snap.take_up(raw, only=snap.PI_UP)
    assert sorted(got) == ["cams/0.jpg", "cams/cams.json", "cams/door.json", "church.json"]
    assert not (tmp_path / "charge_restore.request").exists() and not (tmp_path / "local.json").exists()
    assert not (tmp_path / "settings.json").exists() and (tmp_path / "church.json").exists()


def test_up_pi_refuses_a_too_big_upload(tmp_path, monkeypatch):
    snap = _snapshot(tmp_path, monkeypatch)
    monkeypatch.setattr(snap, "PI_UP_MAX", 10)
    import io
    monkeypatch.setattr(snap.sys, "stdin", type("S", (), {"buffer": io.BytesIO(mirror.up_tar({"church.json": b"{}" * 50}))})())
    assert snap.main(["--up-pi"]) == 1 and not (tmp_path / "church.json").exists()


def test_pi_sends_church_once_and_retries_after_a_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(mirror, "BOT", tmp_path)
    (tmp_path / "church.json").write_text("{}")
    calls, fail = [], [True]

    def send(up, pi=False):
        calls.append((sorted(up), pi))
        if fail[0]:
            raise RuntimeError("gate says no")
    monkeypatch.setattr(mirror, "send_up", send)
    monkeypatch.setattr(mirror, "log", lambda *a: None)
    u = mirror.PiUp()
    u.tick(1000.0)                     # fails: church.json stays pending
    u.tick(1005.0)                     # backing off: nothing sent
    fail[0] = False
    u.tick(1011.0)                     # retried and sent
    u.tick(1020.0)                     # unchanged: nothing more
    assert calls == [(["church.json"], True), (["church.json"], True)]


# ---------- the Pi's nightly backup through the gate (--pi-backup) ----------

def test_gate_runs_the_pi_backup_exactly(monkeypatch):
    b = f"cd {R} && /usr/bin/python3 cloud/snapshot.py --pi-backup"
    assert _gate_runs(monkeypatch, b) == ["/usr/bin/python3", "cloud/snapshot.py", "--pi-backup"]
    for bad in (b + " x", b + "; id", b.replace("--pi-backup", "--pi-backup=1"), b + " --up-pi"):
        assert _gate_runs(monkeypatch, bad) is None, bad


def test_server_keeps_only_age_files_and_names_them_itself(tmp_path, monkeypatch):
    import hashlib
    snap = _snapshot(tmp_path, monkeypatch)
    monkeypatch.setattr(snap, "PI_BACKUP_DIR", tmp_path / "in")
    for bad in (b"plain tar", b"", b"age-encryption.org/v1" + b"x" * 100):
        if len(bad) > 50:
            monkeypatch.setattr(snap, "PI_BACKUP_MAX", 50)
        try:
            snap.take_pi_backup(bad)
            assert False, bad
        except ValueError:
            pass
    monkeypatch.setattr(snap, "PI_BACKUP_MAX", 1 << 20)
    got, real_gmtime = [], snap.time.gmtime
    for i in range(5):
        body = b"age-encryption.org/v1\n" + bytes([i]) * 10
        monkeypatch.setattr(snap.time, "gmtime", lambda t=None, i=i: real_gmtime(1_800_000_000 + i))
        name, md5 = snap.take_pi_backup(body).split()
        assert md5 == hashlib.md5(body).hexdigest() and name.startswith("deye-pi-") and "/" not in name
        got.append(name)
    left = sorted(p.name for p in (tmp_path / "in").iterdir())
    assert left == got[-3:]                              # newest 3 wait for Drive
    assert all(oct((tmp_path / "in" / n).stat().st_mode)[-3:] == "600" for n in left)


FAKE_RCLONE = r'''#!/bin/bash
# stands in for rclone: "gdrive:" is the folder $FAKE_DRIVE
p() { echo "${1/gdrive:/$FAKE_DRIVE/}"; }
case "$1" in
  copyto) mkdir -p "$(dirname "$(p "$3")")"; cp "$2" "$(p "$3")" ;;
  moveto) mv "$(p "$2")" "$(p "$3")" ;;
  md5sum) d="$(p "$2")"; n="$4"; [ -f "$d/$n" ] && echo "$(md5 -q "$d/$n" 2>/dev/null || md5sum < "$d/$n" | cut -c1-32)  $n" ;;
  lsf) d="$(p "$3")"; pat="$5"; ls "$d" 2>/dev/null | grep -E "^$(echo "$pat" | sed 's/\./\\./g; s/\*/.*/g')$" || true ;;
  deletefile) rm -f "$(p "$2")" ;;
esac
'''


def test_server_drive_backup_also_uploads_the_pi_bundles(tmp_path):
    import shutil, subprocess
    if not shutil.which("age"):
        import pytest; pytest.skip("age not installed")
    bot = tmp_path / "bot"; (bot / "cloud").mkdir(parents=True)
    (bot / ".env").write_text("A=1\n"); (bot / "live.json").write_text("{}")
    home = tmp_path / "home"; (home / ".config/deye-backup").mkdir(parents=True)
    key = subprocess.run(["age-keygen"], capture_output=True, text=True).stdout
    pub = [l.split(": ")[1] for l in key.splitlines() if l.startswith("# public key")][0]
    (home / ".config/deye-backup/recipient.txt").write_text(pub + "\n")
    pin = home / "deye-pi-backup"; pin.mkdir()
    (pin / "deye-pi-20261218-013000.tar.gz.age").write_bytes(b"age-encryption.org/v1\nPIDATA")
    (pin / "deye-pi-20261218-013500.tar.gz.age").write_bytes(b"not age")
    fakebin = tmp_path / "bin"; fakebin.mkdir()
    (fakebin / "rclone").write_text(FAKE_RCLONE); (fakebin / "rclone").chmod(0o755)
    drive = tmp_path / "drive"
    # PATH_FIRST puts the fake rclone ahead of a real one; RCLONE_CONFIG points nowhere, so even a real rclone that
    # slipped through could never reach the owner's Drive (2026-12-18: it did once, before PATH_FIRST existed).
    env = dict(os.environ, PATH_FIRST=str(fakebin), RCLONE_CONFIG=str(tmp_path / "no-rclone.conf"),
               FAKE_DRIVE=str(drive), BOT_DIR=str(bot),
               BACKUP_HOME=str(home), SYSROOT=str(tmp_path / "nosys"), NO_TELEGRAM="1", RCLONE_DEST="gdrive:DeyeBackup/server")
    r = subprocess.run(["bash", str(HERE / "cloud/server-drive-backup.sh")], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    assert (drive / "DeyeBackup/pi/deye-pi-20261218-013000.tar.gz.age").read_bytes() == b"age-encryption.org/v1\nPIDATA"
    assert not (pin / "deye-pi-20261218-013000.tar.gz.age").exists()          # uploaded and checked: gone here
    assert (pin / "deye-pi-20261218-013500.tar.gz.age").exists() and "not an age file" in r.stderr
    assert len(list((drive / "DeyeBackup/server").glob("deye-server-*.age"))) == 1
def test_stream_keeps_busy_files_in_ram_behind_a_symlink(tmp_path, monkeypatch):
    """On the Pi the stream rewrote history.db/live.json ~450 MB a day on the SD card; they now live in /run."""
    import json as _j
    bot, ram = tmp_path / "bot", tmp_path / "run"
    bot.mkdir(); ram.mkdir()
    monkeypatch.setattr(mirror, "BOT", bot)
    monkeypatch.setenv("DEYE_VOLATILE_DIR", str(ram))
    (bot / "live.json").write_text("{}")             # the old copy on the SD card
    for n in range(2):
        assert mirror.put_file("live.json", _j.dumps({"n": n}).encode(), None)
    assert (bot / "live.json").is_symlink() and _j.loads((bot / "live.json").read_text()) == {"n": 1}
    assert (ram / "live.json").exists() and not list(bot.glob("*tmp"))
    assert mirror.put_file("schedule.json", b"{}", None)
    assert not (bot / "schedule.json").is_symlink()   # slow-changing files stay on the card
    monkeypatch.delenv("DEYE_VOLATILE_DIR")
    assert mirror.put_file("cloud-health.json", b"{}", None) and not (bot / "cloud-health.json").is_symlink()
