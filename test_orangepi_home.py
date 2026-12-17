"""orangepi/home: the server-side gate for the Pi's key, and mirror's stream-only mode."""
import importlib.util, json, shlex, sys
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
