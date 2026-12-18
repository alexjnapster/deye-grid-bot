"""Replay of real 2026-12-18 readings through a preset climb to 95 A (set_climb(95, "auto", "climb")).

The data is the server's history.db input_samples: Deye Cloud readings about one every 1-2 minutes, around the raises
that were followed by a disconnect / F56 / step-down, plus two clean climbs (replay_20261218.json). At that resolution
the real delay between a step and a sag can't be measured; what the test can check honestly is that after every step
up the next step waits for fresh readings that confirm it (MIN_FRESH), so no step up happens between a step and the
next reading that shows its effect. The simulator does what the bot does on each reading: grid off, relay open or an
alarm -> 5 A; the climb rules' step-down; then the step policy for min(95, BMS, the 7 kW grid cap)."""
import json
from pathlib import Path

import charge_presets
from charge_safety import MIN_FRESH, StepPolicy

K = "MAX_CHARGE_CURRENT"
DATA = json.loads((Path(__file__).with_name("testdata") / "replay_20261218.json").read_text())["segments"]
CLEAN = ("2026-12-18 05:40 Kyiv", "2026-12-18 13:08 Kyiv")


def _cap(load):
    return max(5, int((7000 - load) / 52 // 5 * 5))


def run(rows, target=95):
    p = StepPolicy(None, hold_s=100)
    p.high_min_v = 190
    cur, events, since_step = None, [], None
    for ts, v, relay, alarm, bms, load in rows:
        grid, closed = v > 100, relay != "Break"
        p.observe(grid_on=grid, relay_closed=closed, volts=v if grid else None, hz=50.0 if grid else 0.0,
                  alarm=bool(alarm), bms_amps=bms or None, at=ts, source="cloud")
        if since_step is not None:
            since_step += 1
        if not grid or not closed or alarm:
            if cur != 5:
                cur = 5
                p.sent(K, 5, ts)
                events.append(dict(at=ts, v=v, kind="drop", amps=5))
            continue
        if cur is None:
            cur = 5
            p.sent(K, 5, ts)
            events.append(dict(at=ts, v=v, kind="start", amps=5))
            continue
        amps, _ = p.rules.down(ts, v, cur)
        if amps is not None and amps < cur:
            cur = amps
            p.sent(K, cur, ts)
            events.append(dict(at=ts, v=v, kind="down", amps=cur))
            continue
        want = min(target, int(bms) if bms else 95, _cap(load))
        act, nxt, _ = p.decide(K, want, ts)
        if act != "hold" and nxt is not None and nxt > cur:
            events.append(dict(at=ts, v=v, kind="up", amps=nxt, frm=cur, readings_since=since_step,
                               limit=min(95, int(bms) if bms else 95, _cap(load))))
            cur = nxt
            p.sent(K, nxt, ts)
            since_step = 0
        elif act != "hold" and nxt is not None and nxt < cur:
            cur = nxt
            p.sent(K, nxt, ts)
            events.append(dict(at=ts, v=v, kind="set", amps=cur))
    return events


def test_the_preset_sets_a_climb_to_95(tmp_path):
    ps = charge_presets.Presets(tmp_path / "p.json")
    c = ps.set_climb(95, mode="auto", up="climb")
    assert c["climb_target_a"] == 95 and ps.climb_target()["preset_up"] == "climb"


def test_replay_every_step_up_is_safe():
    for seg in DATA:
        for e in run(seg["rows"]):
            if e["kind"] != "up":
                continue
            where = (seg["name"], e)
            assert e["v"] >= 175, where                              # (a) never up on a reading under 175 V here
            assert e["amps"] - e["frm"] <= 15, where                 # never more than +15 A
            assert e["amps"] - e["frm"] <= 5 or e["v"] >= 190, where # +15 A only at 190 V+
            assert e["amps"] <= e["limit"] <= 95, where              # (d) 95 A, BMS and the 7 kW cap
            # (c) at 1-minute data: no step up before fresh readings after the last step confirmed it
            assert e["readings_since"] is None or e["readings_since"] >= MIN_FRESH, where


def test_replay_after_a_relay_open_or_f56_it_restarts_at_5_a():
    for seg in DATA:
        ev = run(seg["rows"])
        for a, b in zip(ev, ev[1:]):
            if a["kind"] == "drop":
                assert a["amps"] == 5
                assert b["kind"] in ("drop", "start", "down", "set") or b["frm"] == 5, (seg["name"], a, b)


def test_replay_02_52_the_falling_hold_gets_only_5_a():
    seg = next(s for s in DATA if s["name"] == "2026-12-18 02:40 Kyiv")
    ups = [e for e in run(seg["rows"]) if e["kind"] == "up"]
    assert ups and ups[0]["amps"] - ups[0]["frm"] == 5           # 214 -> 193 V in the hold: not +15 A


def test_replay_clean_climbs_reach_95_a():
    for name in CLEAN:
        seg = next(s for s in DATA if s["name"] == name)
        ev = run(seg["rows"])
        assert max(e["amps"] for e in ev) == 95, (name, ev)       # (e)


def test_a_fall_toward_158_v_steps_down_and_never_up_into_it():
    t0 = 1_800_000_000
    rows = [[t0 + 60 * i, v, "Pull-in", 0, 100.0, 1000.0]
            for i, v in enumerate([205, 206, 205, 206, 205, 206, 205, 206, 200, 190, 180, 170, 162, 157, 155, 150, 149])]
    ev = run(rows)
    under = [e for e in ev if e["v"] < 158]
    assert all(e["kind"] != "up" for e in ev if e["v"] < 175)       # (b) never up while it falls under 175 V
    first_under = next(e for e in ev if e["v"] < 158) if under else None
    assert first_under is not None and first_under["kind"] == "down"   # (b) steps down at the first reading < 158 V
    assert ev[-1]["amps"] == 5                                      # under 150 V: 5 A


# ---- 2026-12-18 14:15 (fastlog, 3 s Wi-Fi readings): 95 A, the grid sagging towards the inverter's 185 V trip ----
def _policy_at(amps, readings, t0=1_800_000_000):
    p = StepPolicy(None, hold_s=100)
    p.high_min_v, p.trip_v = 190, 185
    p.observe(grid_on=True, relay_closed=True, volts=readings[0], hz=50.0, at=t0, source="local")
    p.sent(K, amps, t0)
    t = t0
    for v in readings[1:]:
        t += 3
        p.observe(grid_on=True, relay_closed=True, volts=v, hz=50.0, at=t, source="local")
    return p, t


def test_1415_the_step_95_to_100_at_185_8_v_falling_is_blocked():
    seq = [190.9, 188.2, 188.5, 188.8, 186.5, 186.5, 186.5, 187.3, 186.1, 186.2, 186.2, 186.2, 185.8]
    p, t = _policy_at(95, seq)
    act, nxt, why = p.decide(K, 100, t + 30)
    assert nxt == 95                                     # the hard cap: 100 A is never sent
    p1, t1 = _policy_at(90, seq)                         # and even under the cap: no step at 185.8 V, falling
    act, nxt, why = p1.decide(K, 95, t1 + 30)
    assert act == "hold" and "185" in why
    p2, t2 = _policy_at(85, [196.0, 195.5, 195.0, 194.4, 193.0, 192.0, 191.0])   # falling 5 V near the trip
    assert p2.decide(K, 95, t2 + 30)[0] == "hold"


def test_never_above_95_a():
    p, t = _policy_at(90, [205.0] * 12)
    act, nxt, _ = p.decide(K, 110, t + 30)
    assert nxt == 95
    p.sent(K, 95, t + 30)
    p2, t2 = _policy_at(95, [205.0] * 12)
    assert p2.decide(K, 100, t2 + 30)[1] in (None, 95)


def test_a_strong_grid_still_climbs():
    p, t = _policy_at(50, [205.0] * 12)
    assert p.decide(K, 95, t + 30)[1] == 65
