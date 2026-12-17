"""tv-agent.py (screens/luma-tv, runs on the Mac): toast delivery rules and the outage / restore texts."""
import datetime
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location("tv_agent", Path(__file__).parent / "screens/luma-tv/tv-agent.py")
tv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tv)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def box(ready=True, ok=True):
    sent, clock = [], Clock()
    o = tv.Outbox("tv", lambda: ready if not callable(ready) else ready(), lambda t: sent.append(t) or ok, clock)
    return o, sent, clock


def test_sends_once_when_ready():
    o, sent, _ = box()
    o.put("grid-off", "Світло зникло")
    assert o.flush() == "sent" and len(sent) == 1
    assert o.flush() is None and len(sent) == 1           # nothing left: never sent twice
    assert (o.sent, o.dropped, o.failed) == (1, 0, 0)


def test_failed_send_is_not_retried():
    o, sent, _ = box(ok=False)
    o.put("alert", "Тривога")
    assert o.flush() == "failed"
    assert o.flush() is None and len(sent) == 1
    assert o.failed == 1


def test_newest_replaces_queued_and_old_is_dropped():
    state = {"up": False}
    o, sent, clock = box(ready=lambda: state["up"])
    o.put("grid-off", "Світло зникло")
    assert o.flush() is None                               # screen away: it waits
    clock.t += 5
    o.put("grid-on", "Світло є")                           # newer state wins the one slot
    assert o.dropped == 1
    state["up"] = True
    assert o.flush() == "sent" and [t["kind"] for t in sent] == ["grid-on"]


def test_older_than_15_s_is_dropped_not_shown():
    state = {"up": False}
    o, sent, clock = box(ready=lambda: state["up"])
    o.put("door", "Дзвінок у двері")
    clock.t += 16
    state["up"] = True
    assert o.flush() == "dropped" and sent == [] and o.slot is None


def test_event_time_rides_along():
    o, sent, clock = box()
    o.put("door", "Дзвінок у двері", at=clock.t - 20)       # the ring itself was 20 s ago
    assert o.flush() == "dropped" and sent == []
    cmd = tv.broadcast("p/.R", {"kind": "grid-on", "text": "Світло є", "sub": "наступне о 18:00", "at": 1700000000.5})
    assert "--el at 1700000000500" in cmd and "--es sub 'наступне о 18:00'" in cmd


def test_broadcast_is_shell_safe_and_optional_fields_absent():
    cmd = tv.broadcast("p/.R", {"kind": "alert", "text": "it's\nhere"})
    assert "'it’s here'" in cmd and "--es sub" not in cmd and "--el at" not in cmd


HUB = {"power": {"soc": 41.6},
       "smart": {"runtime_learned": {"text": "4 год 32 хв"}, "readiness": {"hours": 3.0}},
       "schedule": {"today": [[0, 330], [540, 960], [1170, 1440]], "tomorrow": [[0, 120]]}}
AT_10 = datetime.datetime(2026, 12, 17, 10, 0)


def test_outage_text_full():
    l1, l2 = tv.outage_text(HUB, AT_10)
    assert l1 == "Світло зникло · батарея 42%"
    assert l2 == "вистачить ≈ 4 год 32 хв · за графіком до 16:00"


def test_outage_text_runs_into_tomorrow_and_readiness_fallback():
    d = {"power": {"soc": 20}, "smart": {"readiness": {"hours": 2.5}}, "schedule": HUB["schedule"]}
    l1, l2 = tv.outage_text(d, datetime.datetime(2026, 12, 17, 20, 0))
    assert l2 == "вистачить ≈ 2 год 30 хв · за графіком до 02:00 завтра"


def test_outage_text_missing_fields():
    assert tv.outage_text({}, AT_10) == ("Світло зникло", "")
    assert tv.outage_text({"power": {"unusable": "реле розімкнене"}}, AT_10)[0] == "Світло зникло · реле розімкнене"


def test_restore_text():
    assert tv.restore_text(HUB, 3 * 3600 + 60, datetime.datetime(2026, 12, 17, 16, 5)) == \
        ("Світло є · не було 3 год 1 хв", "наступне відключення о 19:30")
    assert tv.restore_text(HUB, None, datetime.datetime(2026, 12, 17, 23, 59))[1] == ""   # 00:00 is the same span
    assert tv.restore_text({}, None, AT_10) == ("Світло є", "")
