"""cloud/mirror.py CamRelay follows hubcast_url.txt (hubcast on the Orange Pi), like the watchdog and the menu bar."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent / "cloud"))
import mirror  # noqa: E402


def _bot(tmp_path, monkeypatch, **files):
    for n, body in files.items():
        (tmp_path / n).write_text(body)
    monkeypatch.setattr(mirror, "BOT", tmp_path)


def test_default_is_this_mac(tmp_path, monkeypatch):
    _bot(tmp_path, monkeypatch)
    assert mirror.hubcast_base() == "http://127.0.0.1:8790"
    _bot(tmp_path, monkeypatch, **{".env": "HUB_PORT=8795\n"})
    assert mirror.hubcast_base() == "http://127.0.0.1:8795"


def test_follows_hubcast_url_txt(tmp_path, monkeypatch):
    _bot(tmp_path, monkeypatch, **{"hubcast_url.txt": "http://192.168.86.216:8790/\n# Orange Pi\n"})
    assert mirror.hubcast_base() == "http://192.168.86.216:8790"


def test_bad_hubcast_url_falls_back(tmp_path, monkeypatch):
    for bad in ("", "ftp://x:1", "http://x/path", "http://x?k=1", "not a url", "\n"):
        _bot(tmp_path, monkeypatch, **{"hubcast_url.txt": bad})
        assert mirror.hubcast_base() == "http://127.0.0.1:8790", bad


def test_collect_asks_that_address(tmp_path, monkeypatch):
    _bot(tmp_path, monkeypatch, **{"hubcast_url.txt": "http://192.168.86.216:8790", "hub_token.txt": "k"})
    asked = []
    import urllib.request
    def fake(url, timeout=5):
        asked.append(url); raise OSError("offline")
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert mirror.CamRelay().collect(1000.0) == {}
    assert asked == ["http://192.168.86.216:8790/api/hub?k=k"]
