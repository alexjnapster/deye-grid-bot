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


# ---- cameras on request (2026-12-18): snapshots until a camera is opened, a stream only for the opened one ----
import json  # noqa: E402
import time  # noqa: E402
sys.path.insert(0, str(Path(__file__).parent))
import hubcast  # noqa: E402


class _Cfg:
    cameras = [("A", "rtsp://a"), ("B", "rtsp://b")]
    cam_seconds = 15


def _cams(monkeypatch):
    c = hubcast.Cameras(_Cfg())
    c.ffmpeg = "/bin/ffmpeg"
    grabs = []
    def grab(i, url):
        grabs.append(i); c.frames[i] = (b"\xff\xd8jpg", time.time())
    monkeypatch.setattr(c, "grab", grab)
    return c, grabs


def test_no_ask_no_camera_contact(monkeypatch):
    c, grabs = _cams(monkeypatch)
    c.wanted_until = time.time() + 75          # an /api/hub poll (TV agent, watchdog) no longer wakes cameras
    for _ in range(3):
        c.snap_round()
    assert grabs == [] and not c.is_live(0)


def test_ask_takes_one_snapshot_per_round_then_waits(monkeypatch):
    c, grabs = _cams(monkeypatch)
    c.ask(0); c.ask(1)
    c.snap_round(); c.snap_round(); c.snap_round()
    assert grabs == [0, 1]                       # one at a time, then both fresh: nothing more until snap_every
    c.frames[0] = (b"\xff\xd8", time.time() - c.snap_every - 1)
    c.snap_round()
    assert grabs == [0, 1, 0]


def test_live_ask_streams_that_camera_only(monkeypatch):
    c, grabs = _cams(monkeypatch)
    c.ask(1, live=True)
    assert c.is_live(1) and not c.is_live(0)
    c.snap_round()
    assert grabs == []                           # the live camera streams; it is not also snapshotted
    c.live_until[1] = time.time() - 1
    assert not c.is_live(1)


def test_failed_snapshot_backs_off(monkeypatch):
    c, _ = _cams(monkeypatch)
    calls = []
    monkeypatch.setattr(c, "grab", lambda i, u: calls.append(i))   # no picture comes back
    c.ask(0)
    c.snap_round(); c.snap_round()
    assert calls == [0]


def test_old_error_stops_hiding_the_camera(monkeypatch):
    c, _ = _cams(monkeypatch)
    c.errors[0] = "timeout"
    assert c.info()[0]["error"] == "timeout"
    c.errors.at[0] = time.time() - 301
    assert c.info()[0]["error"] is None          # screens ask again, so a camera that came back is retried


def test_mirror_reads_live_cameras(tmp_path, monkeypatch):
    _bot(tmp_path, monkeypatch, **{"cams_wanted.json": json.dumps({"at": 1000.0, "live": [1]})})
    r = mirror.CamRelay()
    assert r.due(1001.0) and r.live == {1}


def test_mirror_asks_cameras_without_a_picture(tmp_path, monkeypatch):
    _bot(tmp_path, monkeypatch, **{"hub_token.txt": "k", "cams_wanted.json": json.dumps({"at": 1000.0, "live": [0]})})
    asked = []
    import urllib.request, io
    def fake(url, timeout=5):
        asked.append(url)
        if "/api/hub" in url:
            return io.BytesIO(json.dumps({"cams": [{"i": 0, "name": "A", "at": None}, {"i": 1, "name": "B", "at": None}]}).encode())
        raise OSError("404 until the snapshot is taken")
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    r = mirror.CamRelay(); r.due(1001.0)
    assert r.collect(1001.0) == {}
    assert "http://127.0.0.1:8790/cam/0.jpg?k=k&live=1" in asked and "http://127.0.0.1:8790/cam/1.jpg?k=k" in asked


def test_hub_tile_stream_uses_one_decoder_and_one_filter_thread():
    """Pi bench 18 Dec: with keyframes only, one decoder and one filter thread took a tile from 42 to 33 MB."""
    src = (Path(__file__).parent / "hubcast.py").read_text()
    i = src.index("    def stream(self, i: int, url: str) -> None:")
    body = src[i:src.index("    def run(self)", i)]
    assert '"-threads", "1", "-skip_frame", "nokey"' in body and '"-filter_threads", "1"' in body


def test_health_line_reads_this_process():
    line = hubcast.health_line()
    assert line.startswith("threads ") and "ffmpeg" in line
