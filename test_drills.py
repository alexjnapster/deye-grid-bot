"""Failure drills for the parts around the bot: the status page with the server gone quiet, damaged state files,
the watchdog with everything down at once, and the release's test bookkeeping. Nothing here talks to the inverter,
the server or Telegram.  python -m pytest -q test_drills.py   (the nightly run does this on a copy)"""
from __future__ import annotations

import json
import sys
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "cloud"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import hubcast  # noqa: E402
import watchdog  # noqa: E402


def fake_hub(data: Path, cams=None):
    return types.SimpleNamespace(cfg=types.SimpleNamespace(data=data),
                                 cams=types.SimpleNamespace(info=lambda: cams or []))


def test_status_page_with_no_files_at_all(tmp_path):
    html = hubcast.status_page(fake_hub(tmp_path), "k&<>").decode()
    assert "Стан домашньої системи" in html and "k&<>" not in html      # key is escaped in links


def test_status_page_with_damaged_and_stale_files(tmp_path):
    (tmp_path / "live.json").write_text('{"grid": "off", "soc": 41.6, "wri')                 # half-written
    (tmp_path / "cloud-health.json").write_text(json.dumps({"ok": False, "checked": time.time() - 7200,
                                                            "problems": ["bot service is not running"]}))
    (tmp_path / "watchdog.json").write_text(json.dumps({"checked": time.time(), "parts": {
        "server_bot": {"ok": False, "detail": "no server health report for 120 min", "fails": 60}}}))
    html = hubcast.status_page(fake_hub(tmp_path, [{"name": "Кухня", "error": "timeout", "at": None}]), "k").decode()
    assert "bot service is not running" in html and 'class="bad"' in html and "timeout" in html


def test_watchdog_everything_down_fixes_once_and_alerts_once(tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "STATE", tmp_path / "wd.json")
    monkeypatch.setattr(watchdog, "online", lambda: True)
    sent, fixes = [], []
    monkeypatch.setattr(watchdog, "telegram", lambda t: sent.append(t) or True)
    monkeypatch.setattr(watchdog, "CHECKS", [
        (n, n, lambda: (False, "down"), (lambda n=n: fixes.append(n) or "restarted"), False) for n in ("a", "b", "c")
    ] + [("d", "d", lambda: (False, "dead"), None, False)])
    for _ in range(12):
        watchdog.round_()
    assert sorted(fixes) == ["a", "b", "c"]                     # one gentle fix each, not one per round
    assert len(sent) == 4                                         # one "couldn't fix" per part, never repeated


def test_watchdog_offline_mac_does_not_alert_about_the_server(tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "STATE", tmp_path / "wd.json")
    monkeypatch.setattr(watchdog, "online", lambda: False)
    sent = []
    monkeypatch.setattr(watchdog, "telegram", lambda t: sent.append(t) or True)
    monkeypatch.setattr(watchdog, "CHECKS", [("s", "s", lambda: (False, "x"), None, True)])
    for _ in range(20):
        watchdog.round_()
    assert not sent and json.loads((tmp_path / "wd.json").read_text())["parts"]["s"]["ok"] is None


def test_watchdog_blip_is_not_fixed(tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "STATE", tmp_path / "wd.json")
    monkeypatch.setattr(watchdog, "online", lambda: True)
    state, fixes = iter([False, True, True]), []
    monkeypatch.setattr(watchdog, "CHECKS", [("x", "x", lambda: (next(state), ""), lambda: fixes.append(1) or "", False)])
    for _ in range(3):
        watchdog.round_()
    assert not fixes


def test_release_reads_pytest_failures():
    import release
    out = "FAILED test_bot.py::test_a - AssertionError\nERROR cloud/release-check/test_x.py::test_b\n1 failed, 2 passed"
    assert release.failed_ids(out) == {"test_bot.py::test_a", "test_x.py::test_b"}


def test_hub_poll_marks_stations_wanted_only_when_shown(tmp_path):
    """A Hub client reading /api/hub while the page shows station chips asks the Anker reader to stream
    (stations_wanted.local.json, by "hub"); no stations, no file; rewritten at most every 10 s."""
    import anker_wanted as W
    from types import SimpleNamespace
    live = {"stations": {}}
    h = SimpleNamespace(cfg=SimpleNamespace(data=tmp_path), live=lambda: live)
    assert not hubcast.Hub.mark_stations(h, now=1000.0)
    assert not (tmp_path / W.WANTED_LOCAL).exists()
    live["stations"] = {"units": [{"name": "F3800", "soc": 80}]}
    assert hubcast.Hub.mark_stations(h, now=1000.0)
    j = json.loads((tmp_path / W.WANTED_LOCAL).read_text())
    assert j == {"at": 1000.0, "by": "hub"}
    assert not hubcast.Hub.mark_stations(h, now=1005.0)       # within 10 s: not rewritten
    assert hubcast.Hub.mark_stations(h, now=1011.0)
    assert W.plan(tmp_path, 1050.0, 0, False)[2]              # the reader goes fast


def _local_doc(at, amps, volts=200.0, verified=True, amps_ok=True, ok=True):
    return {"at": at, "ok": ok, "verified": verified, "check": {"amps_verified": amps_ok},
            "values": {"GridCurrentL1L2": amps, "GridVoltageL1L2": volts}}


def test_peaks_per_minute_from_verified_fresh_reads_only(tmp_path):
    """Per-minute peak grid load (cloud/peaks.py): peak, its second, kVA and average per minute; only fresh,
    verified reads; a minute without reads has no row; 24 h kept; a restart inside a minute keeps its peak."""
    import peaks as P
    t0 = 1_800_000_000.0 - (1_800_000_000 % 60)            # a minute boundary
    # what counts as a reading
    assert P.usable(_local_doc(t0, 16.2), t0 + 2) == (t0, 16.2, 200.0)
    assert P.usable(_local_doc(t0, -3.0), t0) == (t0, 3.0, 200.0)                # export counts by size
    assert P.usable(_local_doc(t0, 16.2, verified=False), t0) is None
    assert P.usable(_local_doc(t0, 16.2, amps_ok=False), t0) is None             # grid current not checked yet
    assert P.usable(_local_doc(t0, 16.2, ok=False), t0) is None
    assert P.usable(_local_doc(t0, 16.2), t0 + 60) is None                       # stale
    assert P.usable(_local_doc(t0, 999), t0) is None                             # garbled
    assert P.usable({"ok": True}, t0) is None
    pk = P.Peaks(tmp_path / "peaks.json")
    for s, a in ((0, 5.0), (5, 16.0), (10, 9.0), (55, 7.0)):
        assert pk.add(t0 + s, a, 200.0)
    assert not pk.add(t0 + 55, 30.0, 200.0)                                     # the same read twice
    assert pk.rows == [[t0, 16.0, 5, 3.2, 9.25, None]]                          # no power factor yet: no kW
    pk.add(t0 + 65, 4.0, 190.0)
    pk.add(t0 + 185, 6.0, 190.0)                                                 # minutes 2 and 3 were a gap
    assert [r[0] for r in pk.rows] == [t0, t0 + 60, t0 + 180]
    assert pk.now == {"amps": 6.0, "kva": 1.14, "volts": 190.0, "at": t0 + 185, "pf": None}
    pk.save(t0 + 186)
    d = json.loads((tmp_path / "peaks.json").read_text())
    assert d["v"] == 1 and len(d["rows"]) == 3 and d["now"]["amps"] == 6.0
    assert not list(tmp_path.glob(".*.tmp"))
    # restart inside the minute in progress: its peak stays unless beaten
    pk2 = P.Peaks(tmp_path / "peaks.json")
    pk2.add(t0 + 190, 5.0, 190.0)
    assert pk2.rows[-1][:3] == [t0 + 180, 6.0, 5]
    pk2.add(t0 + 195, 8.0, 190.0)
    assert pk2.rows[-1][:3] == [t0 + 180, 8.0, 15]
    # older than 24 h falls off
    pk2.add(t0 + 86400 + 61, 1.0, 190.0)
    assert [r[0] for r in pk2.rows] == [t0 + 180, t0 + 86400 + 60]   # minutes 0 and 1 are over 24 h old


def test_verifier_checks_grid_current_apart(monkeypatch):
    """The cloud's grid current runs minutes late: it must fall inside the recent local range. A miss resets
    only amps_verified, never the main verified flag."""
    import deye_local
    now = 1_800_000_000.0
    v = deye_local.Verifier()
    base = {"SOC": 50, "GridVoltageL1L2": 195, "BatteryPower": -2000}
    for i in range(5):
        v.check(dict(base, GridCurrentL1L2=16.0 if i < 3 else 5.5), {}, now=now + i * 5)   # local reads, no cloud yet
    cloud = lambda at, amps: {"collected_at": at, "soc": 50, "voltages": {"a": 195}, "battery_power": -2000,
                              "values": {"GridCurrentL1L2": [str(amps), "A"]}}
    for k in range(3):                                                                    # late cloud: still 16 A
        assert v.check(dict(base, GridCurrentL1L2=5.5), cloud(now + 30 + k, 16.2), now=now + 30 + k) is True
    assert v.state["verified"] and v.state["amps_verified"]
    v.check(dict(base, GridCurrentL1L2=5.5), cloud(now + 40, 40.0), now=now + 40)       # nowhere near
    assert v.state["verified"] and not v.state["amps_verified"]


def test_peaks_real_power_estimate_from_cloud_power_factor(tmp_path):
    """peak_kw_est = peak kVA x the cloud's power factor (grid W / (V x A)): only from a cloud reading under 6 min
    old and above 2 A, clamped 0.3-1.0, carried 30 min, then none; old 5-value rows still load."""
    import peaks as P
    t0 = 1_800_000_000.0 - (1_800_000_000 % 60)
    live = lambda age, w, v, a: {"collected_at": t0 - age, "values": {
        "TotalGridPower": [str(w), "W"], "GridVoltageL1L2": [str(v), "V"], "GridCurrentL1L2": [str(a), "A"]}}
    assert P.cloud_pf(live(30, 680, 194, 5.12), t0) == 0.685
    assert P.cloud_pf(live(30, 3020, 192.9, 16.2), t0) == 0.966
    assert P.cloud_pf(live(400, 3020, 192.9, 16.2), t0) is None                  # older than 6 min
    assert P.cloud_pf(live(30, 50, 194, 1.5), t0) is None                       # too little current
    assert P.cloud_pf(live(30, 50, 194, 5), t0) == 0.3                          # clamped
    assert P.cloud_pf(live(30, 5000, 194, 5), t0) == 1.0
    assert P.cloud_pf({}, t0) is None
    # old file with 5-value rows: still read, 6th value missing
    (tmp_path / "peaks.json").write_text(json.dumps({"v": 1, "rows": [[t0 - 60, 10.0, 3, 2.0, 8.0]]}))
    pk = P.Peaks(tmp_path / "peaks.json")
    assert pk.rows == [[t0 - 60, 10.0, 3, 2.0, 8.0, None]]
    assert pk.update_pf(live(30, 680, 194, 5.12), t0) == 0.685
    pk.add(t0 + 5, 20.0, 200.0)
    assert pk.rows[-1] == [t0, 20.0, 5, 4.0, 20.0, 2.74] and pk.now["pf"] == 0.685
    assert pk.update_pf(live(1000, 0, 0, 0), t0 + 1000) == 0.685                # stale cloud: last pf carried
    assert pk.update_pf(live(2000, 0, 0, 0), t0 + 1900) is None                 # over 30 min: none
    pk.add(t0 + 1900, 30.0, 200.0)
    assert pk.rows[-1][5] is None and pk.now["pf"] is None


def test_photo_frame_over_our_page_brings_the_page_back(monkeypatch):
    """18 Dec: the Hub kept our app running under its photo frame for hours; the page's heartbeat said hidden."""
    import hubcast
    class Cast:
        quits = 0
        def quit_app(self): Cast.quits += 1
    class Hub:
        def want_cast(self): return True
    s = hubcast.Supervisor.__new__(hubcast.Supervisor) if hasattr(hubcast, "Supervisor") else None
    if s is None:
        import pytest; pytest.skip("no Supervisor")
    s.cast, s.hub, s.ours_since, s.hold_until, s.last_cast = Cast(), Hub(), 1.0, 0, 5.0
    s._alive_h = 1
    assert not s.hidden_check(1000, 30)             # one hidden heartbeat: wait
    assert s.hidden_check(1060, 30) and Cast.quits == 1 and s.ours_since is None
    s._alive_h = 1
    assert not s.hidden_check(1120, 30)             # within 3 min of the last relaunch: no
    s._alive_h = 0
    assert not s.hidden_check(1500, 30) and s._hidden_n == 0
    s._alive_h = 1                                    # stale heartbeat: unknown, nothing done
    assert not s.hidden_check(2000, 400)
def test_keepalive_is_off_by_default_and_never_counts_as_someone_playing(tmp_path, monkeypatch):
    """HUB_KEEPAWAKE (R&D 18 Dec): the receiver's silent track must not make the Hub look busy to hubcast."""
    import hubcast
    class MS:
        def __init__(self, cid, ps="PLAYING"): self.content_id, self.player_state = cid, ps
    assert not hubcast.real_media(MS("hub-keepalive")) and hubcast.real_media(MS("https://radio/x.mp3"))
    page = (Path(hubcast.__file__).parent / "hub.html").read_text()
    assert "mi.contentId = 'hub-keepalive'" in page and "el.volume = 0" in page and "D.night" in page
    snd = hubcast.SILENCE_MP3   # in code, so it ships with hubcast.py to the cloud page server and the Pi
    assert len(snd) == 72 * 1669 and snd[:2] == b"\xff\xe3" and len(set(snd[i:i + 72] for i in range(0, len(snd), 72))) == 1
def test_keepalive_never_passes_for_our_radio(monkeypatch):
    """Review fixes: real radio after the silence is not muted; the silence never counts as our radio PLAYING or as a song."""
    import hubcast
    page = (Path(hubcast.__file__).parent / "hub.html").read_text()
    assert "el.muted = quiet; el.volume = quiet ? 0 : 1;" in page
    assert "quiet ? cast.framework.messages.StreamType.BUFFERED" in page
    class St:
        content_id, player_state, media_session_id = "hub-keepalive", "PLAYING", 9
    class Media:
        status = St()
    m = hubcast.Music.__new__(hubcast.Music)
    import time as _t
    t0 = _t.time(); m._wait(Media(), 0.3, old=1)
    assert _t.time() - t0 >= 0.29   # the silence's PLAYING never ends the wait early as if our load played


def _sup(connected=True):
    import hubcast
    class Sock: is_connected = connected
    class Cast:
        socket_client = Sock()
        quits = 0
        disconnected = 0
        def quit_app(self): Cast.quits += 1
        def disconnect(self, timeout=0): Cast.disconnected += 1
    s = hubcast.Supervisor.__new__(hubcast.Supervisor)
    s.cast = Cast()
    return s, Cast


def test_a_socket_stuck_connecting_is_rebuilt_from_the_last_known_address():
    """18 Dec 11:35: pychromecast sat "connecting…" for 20 min after a heartbeat timeout, waiting for mDNS."""
    s, Cast = _sup(connected=False)
    s._last_info = ("192.168.86.73", 8009, None, "Google Nest Hub", "Dining Room Display")
    assert not s.stuck_check(1000) and not s.stuck_check(1100)       # under 2 min: wait for its own reconnect
    assert s.stuck_check(1121) and s.cast is None and s._rebuild_from[0] == "192.168.86.73"
    s2, _ = _sup(connected=True)
    s2._last_info, s2._disc_since = ("h", 8009, None, "m", "n"), 1.0
    assert not s2.stuck_check(5000) and s2._disc_since == 0.0          # connected: nothing, timer reset


def test_b_no_relaunch_from_a_status_older_than_the_socket():
    """18 Dec 11:52:39: a "no heartbeat" relaunch was decided on the status from before the socket dropped."""
    s, Cast = _sup(connected=False)
    class Cfg: cast_app = "01ECA33C"
    class Hub: cfg = Cfg()
    s.hub, s.rx, s.ours_since = Hub(), object(), 1.0
    assert s.alive_check(10_000, "01ECA33C") is False and Cast.quits == 0


def test_c_a_restart_reattaches_to_our_page_instead_of_recasting():
    """18 Dec: after every caster restart the Hub fell to its home screen within seconds (server page assumed to be
    the LAN page, so 'switching to it' quit our app)."""
    import hubcast
    src = (Path(hubcast.__file__)).read_text()
    i = src.index("    def step(self) -> None:")
    body = src[i:src.index("recheck_target(", i)]
    assert 'self.cast_to = "server"' in body and "re-attached" in body
    assert body.index('self.cast_to = "server"') < body.index("self.rx_at")   # decided before anything else acts
