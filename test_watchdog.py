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
