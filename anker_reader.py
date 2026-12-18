"""Read Anker SOLIX power stations (F3800 and others) from Anker's cloud and write anker.json.

Runs on its own (it needs Python 3.12+, the bot runs on an older Python):
    bash anker-setup.sh          install and start in the background
    .venv-anker/bin/python anker_reader.py --once     print once and exit

Read-only. It logs in with ANKER_EMAIL / ANKER_PASSWORD from .env, listens to
the stations' live data over Anker's MQTT cloud, and every few minutes asks the
stations to send live values (the same "realtime" request the Anker app makes
while you look at a station): often while a screen shows the stations, otherwise a short
snapshot every 8 minutes (anker_wanted.py). It never sends a setting or switch command.

Anker has no public API: this uses the community library
https://github.com/thomluther/anker-solix-api and can break when Anker changes
its cloud. Tip from that project: use a second Anker account that the stations
are shared with, so the bot's login does not log the Anker app out.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

from aiohttp import ClientSession
from dotenv import load_dotenv

import anker_wanted
from anker_solix_api.api import AnkerSolixApi
from anker_solix_api.mqtt_factory import SolixMqttDeviceFactory

log = logging.getLogger("anker-reader")
HERE = Path(__file__).resolve().parent
OUT = HERE / "anker.json"

KEEP = {  # values passed on to the bot; everything else stays here
    "battery_soc", "main_battery_soc", "expansion_soc", "expansion_packs", "battery_soh",
    "remaining_time_hours", "ac_input_power", "photovoltaic_power", "dc_input_power", "input_power_total",
    "ac_output_power", "output_power_total", "usbc_1_power", "usbc_2_power", "usbc_3_power",
    "usba_1_power", "usba_2_power", "dc_12v_1_power", "bat_charge_power", "bat_discharge_power",
    "charging_status", "battery_status", "temperature", "ac_output_power_switch", "dc_output_power_switch",
}


def write(devices: list[dict], error: str | None = None) -> None:
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps({"written": time.time(), "error": error, "devices": devices}, ensure_ascii=False))
    tmp.replace(OUT)


def describe(api: AnkerSolixApi, sns: list[str], seen: dict[str, float]) -> list[dict]:
    out = []
    for sn in sns:
        d = api.devices.get(sn) or {}
        raw = d.get("mqtt_data") or {}
        status = {k: v for k, v in raw.items() if k in KEEP}
        # "updated" = when the station last sent anything. The library stamps every message in last_update, so an
        # idle station whose values never change (full, nothing plugged in) is not mistaken for an offline one.
        stamp = (raw.get("last_update"), status)
        if status and stamp != seen.get(sn + ":last"):
            seen[sn] = time.time()
            seen[sn + ":last"] = stamp
        out.append({
            "sn": sn, "model": d.get("device_pn") or d.get("product_code") or "",
            "name": d.get("alias") or d.get("name") or sn,
            "online": d.get("wifi_online", True) is not False,
            "updated": seen.get(sn), "status": status,
        })
    return out


async def run(once: bool = False) -> None:
    load_dotenv(HERE / ".env")
    email, password = os.getenv("ANKER_EMAIL", "").strip(), os.getenv("ANKER_PASSWORD", "").strip()
    country = os.getenv("ANKER_COUNTRY", "UA").strip().upper()
    if not email or not password:
        sys.exit("Set ANKER_EMAIL and ANKER_PASSWORD in .env")
    # on demand (2026-12-17): fast only while a screen shows the stations (anker_wanted.py), else short snapshots
    fast = max(30, int(os.getenv("ANKER_FAST_SECONDS", "60")))
    slow = max(120, min(540, int(os.getenv("ANKER_SLOW_SECONDS", os.getenv("ANKER_TRIGGER_SECONDS", "480")))))
    async with ClientSession() as web:
        api = AnkerSolixApi(email, password, country, web, log)
        await api.update_sites()
        await api.get_bind_devices()
        sns = [sn for sn, d in api.devices.items() if d.get("mqtt_supported")]
        others = [(d.get("device_pn"), d.get("alias") or d.get("name")) for sn, d in api.devices.items() if sn not in sns]
        log.info("Anker stations with live data: %s", [(api.devices[s].get("device_pn"), api.devices[s].get("alias")) for s in sns])
        if others:
            log.info("Other Anker devices (no live data): %s", others)
        if not sns:
            write([], "no Anker station with live data on this account")
            return
        if not await api.startMqttSession():
            raise RuntimeError("could not connect to Anker MQTT")
        mq = {sn: SolixMqttDeviceFactory(api_instance=api, device_sn=sn).create_device() for sn in sns}
        mq = {sn: dev for sn, dev in mq.items() if dev is not None}
        seen: dict = {}
        last_trigger = 0.0
        was_fast = False
        last_devices = time.time()
        while True:
            now = time.time()
            due, timeout, is_fast = anker_wanted.plan(HERE, now, last_trigger, was_fast, fast, slow)
            if is_fast != was_fast:
                log.info("Anker live data: %s", "fast (a screen shows the stations)" if is_fast else "slow snapshots")
            was_fast = is_fast
            if due:
                last_trigger = now
                for sn, dev in mq.items():
                    try:  # ask for live values for `timeout` s; changes nothing on the station
                        await dev.realtime_trigger(timeout=timeout)
                    except Exception as e:
                        log.warning("Realtime request to %s failed: %s", sn, e)
            if api.mqttsession is None or not api.mqttsession.is_connected():
                log.warning("Anker MQTT disconnected, reconnecting")
                await api.startMqttSession()
            if now - last_devices > 6 * 3600:   # names, Wi-Fi state
                last_devices = now
                try:
                    await api.get_bind_devices()
                except Exception as e:
                    log.warning("Device list refresh failed: %s", e)
            devices = describe(api, sns, seen)
            write(devices)
            if once and all(d["status"] for d in devices):
                print(json.dumps(devices, indent=2, ensure_ascii=False))
                return
            if once and now - last_devices > 60:
                print(json.dumps(devices, indent=2, ensure_ascii=False))
                return
            await asyncio.sleep(10)


def main() -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if os.getenv("LOG_FILE"):
        from logging.handlers import RotatingFileHandler
        handlers = [RotatingFileHandler(os.environ["LOG_FILE"], maxBytes=1_000_000, backupCount=2, encoding="utf-8")]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    once = "--once" in sys.argv
    delay = 30
    while True:
        try:
            asyncio.run(run(once))
            return
        except SystemExit:
            raise
        except Exception as e:  # login or network trouble: keep the last values, retry with backoff
            log.warning("Anker reader stopped: %s (retry in %ss)", e, delay)
            try:
                old = json.loads(OUT.read_text())
                write(old.get("devices", []), str(e)[:200])
            except (OSError, ValueError):
                write([], str(e)[:200])
            if once:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 900)


if __name__ == "__main__":
    main()
