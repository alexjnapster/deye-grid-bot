"""Command-line helper for the native menu bar app (Deye Energy.app).

Reuses the bot's .env and Deye client, so the app never holds credentials.
Every command prints one JSON object on stdout. Errors: {"error": "..."} and exit 1.

  latest                       live data straight from Deye (only used when the bot is down)
  history [--hours N]          samples + outage events for charts, and outage stats
  read                         current inverter settings (/config/system, battery, tou)
  set ACTION VALUE --confirmed change ONE inverter setting (refused without --confirmed)
  charge-mode test|on|off --confirmed   set CHARGE_CONTROL in .env and restart the bot

ACTION: max_charge | max_discharge | grid_charge_amps | batt_low (numbers)
        grid_charge | solar_sell | tou (on/off)
        work_mode (SELLING_FIRST | ZERO_EXPORT_TO_LOAD | ZERO_EXPORT_TO_CT)
        energy_pattern (BATTERY_FIRST | LOAD_FIRST)
        peak_kw (kW, 0 = off)
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.chdir(HERE)
sys.path.insert(0, str(HERE))

from bot import Config, battery_info, grid_voltages  # noqa: E402
from deye_client import (ENERGY_PATTERNS, ORDER_DONE, ORDER_FAILED, WORK_MODES,  # noqa: E402
                         DeyeClient)
from history import History, day_start  # noqa: E402

NUMBERS = {  # action -> (Deye battery param, min, max)
    "max_charge": ("MAX_CHARGE_CURRENT", 0, 240),
    "max_discharge": ("MAX_DISCHARGE_CURRENT", 0, 240),
    "grid_charge_amps": ("GRID_CHARGE_AMPERE", 0, 240),
    "batt_low": ("BATT_LOW", 5, 60),
}


def out(obj, code: int = 0):
    print(json.dumps(obj, ensure_ascii=False))
    sys.exit(code)


def client(cfg: Config) -> DeyeClient:
    return DeyeClient(cfg.app_id, cfg.app_secret, cfg.login, cfg.password, cfg.base_url)


async def find_sn(cfg: Config, deye: DeyeClient) -> str:
    if cfg.device_sn:
        return cfg.device_sn
    try:
        sn = json.loads(cfg.state_file.with_name("live.json").read_text()).get("sn")
        if sn:
            return sn
    except (OSError, ValueError):
        pass
    inv = await deye.find_inverters()
    if not inv:
        raise RuntimeError("no inverter on this Deye account")
    return inv[0]["sn"]


async def cmd_latest(cfg: Config) -> dict:
    deye = client(cfg)
    try:
        r = await deye.latest(await find_sn(cfg, deye))
    finally:
        await deye.close()
    b = battery_info(r, cfg)
    volts = grid_voltages(r, cfg.voltage_keys)
    v = max(volts.values()) if volts else None
    grid = None if v is None else "on" if v >= cfg.on_voltage else "off" if v < cfg.off_voltage else None
    since = None
    try:
        st = json.loads(cfg.state_file.read_text())
        if grid is None or st.get("grid") == grid:
            grid, since = st.get("grid"), st.get("since")
    except (OSError, ValueError):
        pass
    return {"written": time.time(), "error": None, "grid": grid, "since": since, "sn": r.device_sn,
            "online": r.online, "collected_at": r.collected_at, "voltages": volts, "frequency": r.grid_frequency(),
            "soc": b.soc, "battery_power": b.power, "load": b.load, "hours_left": b.hours_left,
            "values": {k: list(x) for k, x in r.values.items()}, "on_voltage": cfg.on_voltage,
            "off_voltage": cfg.off_voltage, "poll_seconds": cfg.poll_seconds,
            "charge": {"mode": cfg.charge_mode, "max_amps": cfg.charge_max_amps, "grid_limit_kw": cfg.grid_limit_kw,
                       "hold_minutes": cfg.charge_hold_minutes, "bands": cfg.charge_bands}}


def cmd_history(cfg: Config, hours: float) -> dict:
    h = History(cfg.history_file)
    try:
        now = time.time()
        start = now - hours * 3600
        # rows are (ts, voltage, soc, [load,] grid): take the first three and the last
        samples = [[round(r[0]), r[1], r[2], r[-1]] for r in h.samples(start, now)]
        events = [[round(ts), s] for ts, s in h.events(start, now)]
        tz = cfg.tz
        stats = []
        for key, a, b in (("today", day_start(tz), now), ("yesterday", day_start(tz, 1), day_start(tz)),
                          ("week", day_start(tz, 6), now)):
            p = h.period(a, b)
            stats.append({"key": key, "covered": p.covered, "off": p.off_seconds, "outages": p.outages,
                          "longest": p.longest, "vmin": p.v_min, "vavg": p.v_avg, "vmax": p.v_max})
    finally:
        h.close()
    return {"samples": samples, "events": events, "stats": stats, "now": now}


async def cmd_read(cfg: Config) -> dict:
    deye = client(cfg)
    res: dict = {"read_at": time.time()}
    try:
        sn = await find_sn(cfg, deye)
        res["sn"] = sn
        for name, fn in (("system", deye.read_system), ("battery", deye.read_battery), ("tou", deye.read_tou)):
            try:
                d = await fn(sn)
                res[name] = {k: v for k, v in d.items() if k not in ("requestId", "success", "code", "msg")}
            except Exception as e:
                res[name + "_error"] = str(e)[:200]
    finally:
        await deye.close()
    return res


def on_off(value: str) -> bool:
    v = value.strip().lower()
    if v not in ("on", "off"):
        raise ValueError("value must be on or off")
    return v == "on"


async def cmd_set(cfg: Config, action: str, value: str) -> dict:
    deye = client(cfg)
    try:
        sn = await find_sn(cfg, deye)
        if action in NUMBERS:
            param, lo, hi = NUMBERS[action]
            n = int(float(value))
            if not lo <= n <= hi:
                raise ValueError(f"value must be {lo}..{hi}")
            res = await deye.set_battery_param(sn, param, n)
        elif action == "grid_charge":
            res = await deye.set_battery_mode(sn, "GRID_CHARGE", on_off(value))
        elif action == "solar_sell":
            res = await deye.set_solar_sell(sn, on_off(value))
        elif action == "tou":
            res = await deye.set_tou_switch(sn, on_off(value))
        elif action == "work_mode":
            if value not in WORK_MODES:
                raise ValueError(f"work mode must be one of {WORK_MODES}")
            res = await deye.set_work_mode(sn, value)
        elif action == "energy_pattern":
            if value not in ENERGY_PATTERNS:
                raise ValueError(f"energy pattern must be one of {ENERGY_PATTERNS}")
            res = await deye.set_energy_pattern(sn, value)
        elif action == "peak_kw":
            kw = float(value)
            if not 0 <= kw <= 20:
                raise ValueError("kW must be 0..20")
            res = await deye.set_peak_shaving(sn, int(kw * 1000) or None)
        else:
            raise ValueError(f"unknown action {action}")
        order = res.get("orderId")
        if not order:
            return {"ok": True, "state": "done", "sn": sn}
        status = None
        for _ in range(20):  # the inverter confirms within a minute or so
            await asyncio.sleep(3)
            try:
                o = await deye.order_status(order)
            except Exception:
                continue
            status = o.get("status")
            if status == ORDER_DONE:
                return {"ok": True, "state": "done", "order": order, "sn": sn}
            if status in ORDER_FAILED:
                return {"ok": False, "state": "failed", "order": order, "status": status,
                        "error": str(o.get("error") or o.get("analysisResult") or f"status {status}")}
        return {"ok": True, "state": "pending", "order": order, "status": status, "sn": sn}
    finally:
        await deye.close()


def cmd_charge_mode(mode: str) -> dict:
    if mode not in ("test", "on", "off"):
        raise ValueError("mode must be test, on or off")
    env = HERE / ".env"
    text = env.read_text()
    if re.search(r"(?m)^CHARGE_CONTROL=.*$", text):
        text = re.sub(r"(?m)^CHARGE_CONTROL=.*$", f"CHARGE_CONTROL={mode}", text)
    else:
        text = text.rstrip("\n") + f"\nCHARGE_CONTROL={mode}\n"
    env.write_text(text)
    r = subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/com.deye-grid-bot"],
                       capture_output=True, text=True)
    return {"ok": True, "mode": mode, "bot_restarted": r.returncode == 0}


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = [a for a in sys.argv[1:] if a.startswith("--")]
    if not args:
        out({"error": __doc__.strip().splitlines()[0]}, 2)
    cmd = args[0]
    try:
        cfg = Config.from_env(need_telegram=False)
        if cmd == "latest":
            out(asyncio.run(cmd_latest(cfg)))
        if cmd == "history":
            hours = 24.0
            for f in flags:
                if f.startswith("--hours="):
                    hours = float(f.split("=", 1)[1])
            out(cmd_history(cfg, min(max(hours, 1), 24 * 30)))
        if cmd == "read":
            out(asyncio.run(cmd_read(cfg)))
        if cmd in ("set", "charge-mode"):
            if "--confirmed" not in flags:
                out({"error": "refused: changes need --confirmed (the app adds it only after you confirm)"}, 1)
            if cmd == "set":
                if len(args) != 3:
                    out({"error": "usage: set ACTION VALUE --confirmed"}, 2)
                res = asyncio.run(cmd_set(cfg, args[1], args[2]))
                out(res, 0 if res.get("ok") else 1)
            if len(args) != 2:
                out({"error": "usage: charge-mode test|on|off --confirmed"}, 2)
            out(cmd_charge_mode(args[1]))
        out({"error": f"unknown command {cmd}"}, 2)
    except SystemExit:
        raise
    except BaseException as e:
        out({"error": str(e)[:300] or e.__class__.__name__}, 1)


if __name__ == "__main__":
    main()
