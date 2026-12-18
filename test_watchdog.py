"""cloud/watchdog.py: where hubcast and the TV agent are checked (this Mac by default, the Orange Pi when set)."""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location("watchdog", Path(__file__).parent / "cloud/watchdog.py")
wd = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(wd)


def _bot(tmp_path, monkeypatch, **files):
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    monkeypatch.setattr(wd, "BOT", tmp_path)
    monkeypatch.delenv("HUBCAST_URL", raising=False); monkeypatch.delenv("TV_AGENT", raising=False)


def test_defaults_unchanged(tmp_path, monkeypatch):
    _bot(tmp_path, monkeypatch)
    assert wd.hubcast_url() == "http://127.0.0.1:8790" and wd.hubcast_local()
    assert wd.tv_agent_where() == "mac"


def test_file_and_env_move_hubcast(tmp_path, monkeypatch):
    _bot(tmp_path, monkeypatch, **{"hubcast_url.txt": "http://192.168.86.216:8790/\n"})
    assert wd.hubcast_url() == "http://192.168.86.216:8790" and not wd.hubcast_local()
    monkeypatch.setenv("HUBCAST_URL", "http://localhost:8791")
    assert wd.hubcast_url() == "http://localhost:8791" and wd.hubcast_local()


def test_bad_values_fall_back(tmp_path, monkeypatch):
    for bad in ("192.168.86.216:8790", "ftp://x", "http://x/api/hub?k=1", ""):
        _bot(tmp_path, monkeypatch, **{"hubcast_url.txt": bad})
        assert wd.hubcast_url() == "http://127.0.0.1:8790", bad
    for bad in ("pi; rm -rf /", "192.168.86.216", "mac"):
        _bot(tmp_path, monkeypatch, **{"tv_agent.txt": bad})
        assert wd.tv_agent_where() == "mac", bad


def test_remote_parts_are_checked_not_restarted(tmp_path, monkeypatch):
    _bot(tmp_path, monkeypatch, **{"hubcast_url.txt": "http://192.168.86.216:8790", "tv_agent.txt": "oleksandr@192.168.86.216"})
    monkeypatch.setattr(wd, "kickstart", lambda label: (_ for _ in ()).throw(AssertionError("no local restart")))
    seen = []
    class R: returncode, stdout, stderr = 0, "active\n", ""
    monkeypatch.setattr(wd, "sh", lambda *cmd, **k: seen.append(cmd) or R())
    good, detail = wd.c_tv_agent()
    assert good and seen[0][0] == "ssh" and seen[0][-2] == "oleksandr@192.168.86.216" and "192.168.86.216" in detail
    fixes = {name: fix for name, _, _, fix, _ in wd.CHECKS}
    assert fixes["hubcast"]() == fixes["cameras"]() == fixes["tv_agent"]() == "runs elsewhere: not restarted"


# ---------- the Pi / Mac split (2026-12-18) ----------

def _names(cs):
    return [c[0] for c in cs]


def test_mac_alone_keeps_every_check(tmp_path, monkeypatch):
    _bot(tmp_path, monkeypatch)
    monkeypatch.setattr(wd, "ROLE", "mac")
    assert wd.checks() is wd.CHECKS


def test_mac_hands_the_pi_parts_over_once_hubcast_runs_there(tmp_path, monkeypatch):
    (tmp_path / "cloud").mkdir()
    _bot(tmp_path, monkeypatch, **{"hubcast_url.txt": "http://192.168.86.216:8790", "cloud/orangepi.txt": "oleksandr@192.168.86.216\n"})
    monkeypatch.setattr(wd, "ROLE", "mac")
    names = _names(wd.checks())
    assert {"mirror", "widget", "disk", "tv_agent", "pi_watchdog"} <= set(names)
    assert not {"hubcast", "cameras", "server_bot", "server_page"} & set(names)     # the Pi reports those


def test_pi_watches_its_own_parts_and_restarts_units_not_launchd(tmp_path, monkeypatch):
    _bot(tmp_path, monkeypatch)
    monkeypatch.setattr(wd, "ROLE", "pi")
    ran = []
    class R: returncode, stdout, stderr = 0, "enabled\n", ""
    monkeypatch.setattr(wd, "sh", lambda *cmd, **k: ran.append(cmd) or R())
    monkeypatch.setattr(wd, "kickstart", lambda label: (_ for _ in ()).throw(AssertionError("no launchctl on the Pi")))
    cs = wd.checks()
    assert _names(cs) == ["server_bot", "server_page", "mirror", "hubcast", "cameras", "standby", "pi", "tv_agent"]
    fixes = {n: f for n, _, _, f, _ in cs}
    assert fixes["hubcast"]() == "restarted deye-home-hubcast"
    assert ran[-1] == ("sudo", "-n", "systemctl", "restart", "deye-home-hubcast")
    assert fixes["server_page"] is None            # the Pi's key can't restart anything on the server


def test_pi_standby_heartbeat(tmp_path, monkeypatch):
    import json, time
    (tmp_path / "bot/.cloud-mirror").mkdir(parents=True)
    _bot(tmp_path, monkeypatch)
    hb = tmp_path / "bot/.cloud-mirror/pi-standby.json"
    hb.write_text(json.dumps({"at": time.time() - 20, "state": "standby"}))
    assert wd.c_pi_standby()[0]
    hb.write_text(json.dumps({"at": time.time() - 900, "state": "standby"}))
    assert not wd.c_pi_standby()[0]


def test_mac_sees_a_silent_or_unreachable_pi(tmp_path, monkeypatch):
    import json, time
    (tmp_path / "cloud").mkdir()
    _bot(tmp_path, monkeypatch, **{"cloud/orangepi.txt": "oleksandr@192.168.86.216"})
    def fake(out, rc=0):
        class R: returncode, stdout, stderr = rc, out, ""
        return lambda *cmd, **k: R()
    monkeypatch.setattr(wd, "sh", fake(json.dumps({"checked": time.time() - 60, "parts": {"hubcast": {"ok": False, "fails": 4}}})))
    good, detail = wd.c_pi_watchdog()
    assert good and "hubcast" in detail
    monkeypatch.setattr(wd, "sh", fake(json.dumps({"checked": time.time() - 3600, "parts": {}})))
    assert not wd.c_pi_watchdog()[0]
    monkeypatch.setattr(wd, "sh", fake("", rc=255))
    good, detail = wd.c_pi_watchdog()
    assert not good and "not reachable" in detail


def test_round_drops_parts_handed_over_and_uses_the_pi_env(tmp_path, monkeypatch):
    import json
    _bot(tmp_path, monkeypatch)
    monkeypatch.setattr(wd, "STATE", tmp_path / "watchdog.json")
    (tmp_path / "watchdog.json").write_text(json.dumps({"parts": {"hubcast": {"ok": True, "fails": 0}, "gone": {"ok": False}}}))
    monkeypatch.setattr(wd, "online", lambda: True)
    monkeypatch.setattr(wd, "checks", lambda: [("hubcast", "x", lambda: (True, "fine"), None, False)])
    st = wd.round_()
    assert set(st["parts"]) == {"hubcast"} and st["role"] in ("mac", "pi")
    env = tmp_path / "standby.env"; env.write_text("TELEGRAM_BOT_TOKEN=t\nALLOWED_CHAT_IDS=1\n")
    monkeypatch.setenv("WATCHDOG_ENV", str(env))
    sent = []
    monkeypatch.setattr(wd.urllib.request, "urlopen", lambda url, data=None, timeout=0: sent.append(url) or type("R", (), {"read": lambda s: b"{}"})())
    assert wd.telegram("hi") and "/bott/sendMessage" in sent[0]


def test_pi_never_restarts_a_caster_that_was_switched_off(tmp_path, monkeypatch):
    _bot(tmp_path, monkeypatch)
    monkeypatch.setattr(wd, "ROLE", "pi")
    class R: returncode, stdout, stderr = 0, "disabled\n", ""
    monkeypatch.setattr(wd, "sh", lambda *cmd, **k: R())
    names = [c[0] for c in wd.checks()]
    assert "hubcast" not in names and "cameras" not in names and "mirror" in names


# ---- server health: Orange Pi watch (2026-12-18) ----
_hs = importlib.util.spec_from_file_location("health", Path(__file__).parent / "cloud/health.py")
health = importlib.util.module_from_spec(_hs); _hs.loader.exec_module(health)


def _proc(tmp_path, pid, cmd, env):
    d = tmp_path / str(pid); d.mkdir()
    (d / "cmdline").write_bytes(b"\0".join(cmd) + b"\0")
    (d / "environ").write_bytes(b"\0".join(env) + b"\0")


def test_pi_stream_is_the_forced_command_one(tmp_path):
    stream = [b"/usr/bin/python3", b"cloud/snapshot.py", b"--stream", b"--since", b"{}"]
    _proc(tmp_path, 10, stream, [b"SSH_CONNECTION=1 2 3 4", b"HOME=/home/ubuntu"])            # the Mac's stream
    assert not health.pi_stream_open(tmp_path)
    _proc(tmp_path, 11, stream, [b"SSH_ORIGINAL_COMMAND=cd x && exec ...", b"SSH_CONNECTION=1"])  # the Pi's, via its gate
    assert health.pi_stream_open(tmp_path)


def test_pi_silent_tells_once_and_once_more_when_back(monkeypatch):
    told = []
    monkeypatch.setattr(health, "tell_owner", lambda e, t: told.append(t) or True)
    monkeypatch.setattr(health, "env", lambda: {})
    mem, t0 = {}, 1_000_000.0
    def run(now, seen):
        rep = {"problems": [], "actions": []}
        health.pi_check(rep, mem, now, heal=True, seen=seen)
        return rep
    assert run(t0, False)["problems"] == [] and told == []              # never seen: no Pi here, nothing to watch
    run(t0, True)
    assert run(t0 + 9 * 60, False)["problems"] == []                     # a short gap is fine
    r = run(t0 + 11 * 60, False)
    assert r["problems"] and len(told) == 1 and "Orange Pi" in told[0]
    run(t0 + 30 * 60, False)
    assert len(told) == 1                                                # one message per outage
    r = run(t0 + 31 * 60, True)
    assert r["problems"] == [] and len(told) == 2 and "знову" in told[1]
    run(t0 + 32 * 60, True)
    assert len(told) == 2
