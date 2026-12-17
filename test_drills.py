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
