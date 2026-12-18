"""The owner's charging rule (2026-12-17) can't be bypassed: every charge-current raise is +5 A at most after a checked
hold, and grid peak shaving goes on only in the bot's safe mode. Both live in charge_safety.StepPolicy, which
control_log.OrderLog applies to every order; deye_client refuses the charging writers outside that wrapper.

This test fails when someone adds a new path to those writers (a menu, a CLI, a script) that skips the bot."""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import pytest

import control_log
import deye_client
from charge_safety import StepPolicy

HERE = Path(__file__).resolve().parent
WRITERS = set(deye_client.GUARDED_WRITERS)                  # set_battery_param, set_grid_charge, set_peak_shaving
ALLOWED_MODULES = {"bot.py", "charge_safety.py", "control_log.py", "deye_client.py"}
SKIP_DIRS = {".venv", "venv", "__pycache__", "node_modules", ".git", "releases", "backup-stations", "cloud-backups",
             "macapp-backup-20261212", "patches"}


def _modules():
    for p in HERE.rglob("*.py"):
        rel = p.relative_to(HERE)
        if any(part in SKIP_DIRS for part in rel.parts) or p.name.startswith(("test_", "_")) or p.name == "conftest.py":
            continue
        yield rel, p


def _writer_calls(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in WRITERS:
            yield node


def test_no_module_outside_the_bot_calls_the_charging_writers():
    bad = []
    for rel, p in _modules():
        if str(rel) in ALLOWED_MODULES:
            continue
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        bad += [f"{rel}:{n.lineno} {n.func.attr}" for n in _writer_calls(tree)]
    assert not bad, "charging writes outside the bot's guarded wrapper:\n" + "\n".join(bad)


def test_bot_calls_the_writers_only_on_its_wrapped_client():
    """In bot.py every call goes through self.deye (control_log.OrderLog with the step policy)."""
    tree = ast.parse((HERE / "bot.py").read_text(encoding="utf-8"))
    bad = []
    for n in _writer_calls(tree):
        obj = n.func.value
        if not (isinstance(obj, ast.Attribute) and obj.attr == "deye" and isinstance(obj.value, ast.Name)
                and obj.value.id == "self"):
            bad.append(f"bot.py:{n.lineno} {ast.unparse(n.func)}")
    assert not bad, bad
    src = (HERE / "bot.py").read_text(encoding="utf-8")
    assert "control_log.OrderLog(DeyeClient(" in src and "policy=self.steps" in src


def test_guarded_is_entered_only_by_the_order_log():
    bad = []
    for rel, p in _modules():
        if str(rel) in ("control_log.py", "deye_client.py"):
            continue
        if "guarded()" in p.read_text(encoding="utf-8", errors="replace"):
            bad.append(str(rel))
    assert not bad, bad


@pytest.mark.parametrize("call", [
    lambda c: c.set_battery_param("SN", "MAX_CHARGE_CURRENT", 95),
    lambda c: c.set_grid_charge("SN", 95),
    lambda c: c.set_peak_shaving("SN", 7000),
])
def test_bare_client_refuses_the_charging_writers(call):
    c = deye_client.DeyeClient("a", "b", "c", "d", "http://127.0.0.1:9/v1.0")
    posted = []

    async def post(*a, **k):
        posted.append(a)
        return {}
    c._post = post

    async def go():
        with pytest.raises(deye_client.DeyeError, match="only through the bot"):
            await call(c)
        await c.close()
    asyncio.run(go())
    assert posted == []


def test_order_log_without_the_step_policy_is_not_enough():
    c = deye_client.DeyeClient("a", "b", "c", "d", "http://127.0.0.1:9/v1.0")
    log = control_log.OrderLog(c, lambda *a: None)              # no policy: not the guarded wrapper

    async def go():
        with pytest.raises(deye_client.DeyeError, match="only through the bot"):
            await log.set_battery_param("SN", "MAX_CHARGE_CURRENT", 5)
        await c.close()
    asyncio.run(go())


def test_order_log_with_the_step_policy_passes_and_clamps():
    c = deye_client.DeyeClient("a", "b", "c", "d", "http://127.0.0.1:9/v1.0")
    sent = []

    async def cmd(path, body):
        sent.append(body)
        return {"orderId": 1}
    c._command = cmd
    p = StepPolicy(None, hold_s=60)
    p.observe(grid_on=True, relay_closed=True, volts=200, hz=50, at=1)
    log = control_log.OrderLog(c, lambda *a: None, policy=p)

    async def go():
        await log.set_battery_param("SN", "MAX_CHARGE_CURRENT", 95)     # unknown start: 5 A, never 95
        with pytest.raises(control_log.OrderHeld):
            await log.set_peak_shaving("SN", 7000)                    # never on outside the safe mode
        await log.set_peak_shaving("SN", None)                         # off is always allowed
        await c.close()
    asyncio.run(go())
    assert sent[0]["value"] == 5 and sent[1]["action"] == "off"


@pytest.mark.parametrize("action", ["max_charge", "grid_charge_amps", "peak_kw", "max_discharge", "batt_low",
                                    "solar_sell", "tou", "work_mode", "energy_pattern"])
def test_deye_ctl_set_refuses_before_any_network(action, monkeypatch):
    import deye_ctl

    def no_client(cfg):
        raise AssertionError("deye_ctl must refuse before it builds a client")
    monkeypatch.setattr(deye_ctl, "client", no_client)
    with pytest.raises(ValueError):
        asyncio.run(deye_ctl.cmd_set(object(), action, "5"))


def test_menubar_has_no_charging_writes():
    if not (HERE / "menubar.py").exists():
        pytest.skip("menubar.py is Mac-only (mirror.HOME_ONLY): checked on the Mac, absent on the server")
    src = (HERE / "menubar.py").read_text(encoding="utf-8")
    for w in WRITERS | {"set_work_mode", "set_energy_pattern", "set_solar_sell", "set_tou_switch"}:
        assert w not in src, w


# ---- owner 2026-12-18 03:03: the one exception, Charge now climbs +15 A per stable hold ------------------------------
def _held_policy(step_a):
    p = StepPolicy(None, hold_s=60)
    p.rules_on = False
    p.observe(grid_on=True, relay_closed=True, volts=200, hz=50, at=1000)
    p.sent("MAX_CHARGE_CURRENT", 20, 1000)
    for t in (1030, 1061, 1090):
        p.observe(grid_on=True, relay_closed=True, volts=200, hz=50, at=t)
    p.step_a = step_a
    return p


@pytest.mark.parametrize("step_a, expect", [(5, 25), (15, 35), (10, 25), (50, 25), (0, 25)])
def test_raises_are_5_a_except_15_a_for_charge_now_and_nothing_else(step_a, expect):
    verdict, new, _ = _held_policy(step_a).decide("MAX_CHARGE_CURRENT", 95, 1090)
    assert verdict == "clamp" and new == expect


def test_charge_now_step_keeps_the_start_and_the_hold():
    p = StepPolicy(None, hold_s=60)
    p.step_a = 15
    p.observe(grid_on=True, relay_closed=True, volts=200, hz=50, at=1)
    assert p.decide("MAX_CHARGE_CURRENT", 95, 1)[1] == 5                  # the start is still 5 A
    p.sent("MAX_CHARGE_CURRENT", 5, 1)
    p.observe(grid_on=True, relay_closed=True, volts=200, hz=50, at=20)
    assert p.decide("MAX_CHARGE_CURRENT", 95, 20)[0] == "hold"           # and the hold is still there
