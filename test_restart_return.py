"""After a restart (a release) the bot starts at 5 A as always, then goes back fast (40 s holds from 170 V) to the
level that last passed its hold, if that was within 30 min and the grid stayed on across the restart."""
from __future__ import annotations

import json

from charge_safety import StepPolicy

K = "MAX_CHARGE_CURRENT"


def _obs(p, at, v=175.0, grid=True, relay=True):
    p.observe(grid_on=grid, relay_closed=relay, volts=v, hz=50.0, at=at)


def _running(path, t0=10_000.0):
    """A policy that sits at 55 A, holds it, and approves the step to 60 A (so 55 A 'held')."""
    p = StepPolicy(path, hold_s=100)
    p.rules_on = False
    _obs(p, t0, 200)
    p.sent(K, 55, t0)
    for i in range(1, 4):
        _obs(p, t0 + 50 * i, 200)
    verdict, new, _ = p.decide(K, 95, t0 + 150)
    assert verdict == "clamp" and new == 60
    p.sent(K, 60, t0 + 150)
    _obs(p, t0 + 200, 200)
    return p, t0 + 200


def _restarted(path, at):
    q = StepPolicy(path, hold_s=100)
    q.rules_on = False
    return q


def test_restart_goes_back_fast_to_the_level_that_held_and_no_further(tmp_path):
    path = tmp_path / "charge_steps.json"
    p, t = _running(path)
    q = _restarted(path, t)
    t += 90                                                   # the bot was gone 90 s; grid on throughout
    _obs(q, t)
    assert q.decide(K, 5, t)[0] == "send"                      # the start at 5 A is unchanged
    q.sent(K, 5, t)
    assert q.fast_return_to(K, t) == 55
    _obs(q, t + 20)
    _obs(q, t + 41)
    need, fresh, fast = q.hold_needed(K, t + 41)
    assert fast and need == 40 and fresh >= 2                  # 175 V is enough on the way back (normally 180 V)
    assert q.decide(K, 95, t + 41)[1] == 10                    # still +5 A per step
    amps, at = 5, t + 41
    while amps < 55:
        amps = q.decide(K, 95, at)[1]
        q.sent(K, amps, at)
        _obs(q, at + 20)
        _obs(q, at + 41)
        at += 41
    assert amps == 55 and q.fast_return_to(K, at) is None      # capped at the level that held
    need, _, fast = q.hold_needed(K, at)
    assert not fast and need == 100                            # above it at 175 V: the normal hold


def test_restart_with_a_stale_level_climbs_normally(tmp_path):
    path = tmp_path / "charge_steps.json"
    p, t = _running(path)
    d = json.loads(path.read_text())
    for k in d["held"]:
        d["held"][k]["at"] -= 31 * 60                         # it held 31 min ago
    for k in d["last_stable"]:
        d["last_stable"][k]["at"] -= 31 * 60
    path.write_text(json.dumps(d))
    q = _restarted(path, t)
    _obs(q, t + 60)
    q.sent(K, 5, t + 60)
    assert q.fast_return_to(K, t + 60) is None


def test_restart_after_a_grid_off_or_a_long_gap_climbs_normally(tmp_path):
    path = tmp_path / "charge_steps.json"
    p, t = _running(path)
    q = _restarted(path, t)
    _obs(q, t + 60, 0, grid=False)                            # the first reading after the start: no grid
    _obs(q, t + 120)
    q.sent(K, 5, t + 120)
    assert q.fast_return_to(K, t + 120) is None
    p, t = _running(tmp_path / "b.json")
    q = _restarted(tmp_path / "b.json", t)
    _obs(q, t + 400)                                          # gone almost 7 min: can't know the grid stayed on
    q.sent(K, 5, t + 400)
    assert q.fast_return_to(K, t + 400) is None
    q = _restarted(tmp_path / "b.json", t)
    _obs(q, t + 60, relay=False)                              # relay open after the start
    q.sent(K, 5, t + 60)
    assert q.fast_return_to(K, t + 60) is None


def test_a_corrupt_state_file_is_ignored(tmp_path):
    for bad in ("garbage{", '{"last": {"MAX_CHARGE_CURRENT": "x"}}', '{"held": {"MAX_CHARGE_CURRENT": 5}}', "[]"):
        path = tmp_path / "s.json"
        path.write_text(bad)
        q = StepPolicy(path, hold_s=100)
        _obs(q, 1000)
        assert q.decide(K, 95, 1000) == ("clamp", 5, "start from 5 A")
        assert q.fast_return_to(K, 1000) is None


def test_charge_now_15_a_never_overshoots_the_return_level(tmp_path):
    path = tmp_path / "charge_steps.json"
    p, t = _running(path)
    q = _restarted(path, t)
    _obs(q, t + 60)
    q.sent(K, 45, t + 60)                                     # e.g. stepped down to 45 after the start
    q.step_a = 15
    _obs(q, t + 80)
    _obs(q, t + 101)
    assert q.decide(K, 95, t + 101)[1] == 55                  # +15 would be 60: capped at the 55 A that held
