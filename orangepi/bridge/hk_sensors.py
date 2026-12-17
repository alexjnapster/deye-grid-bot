#!/usr/bin/env python3
"""Deye -> Apple Home sensor bridge.

Reads the bot's live.json (written every poll) and publishes a few HomeKit
accessories so your grid / battery / air-raid state shows up in Apple Home and can
drive Apple automations (e.g. when the grid drops, set a scene; when an air-raid
alert starts, flash the lights). Read-only: it never changes the inverter.

It exposes four sensors, all light enough for the 512 MB board:
  * "Grid Power"     ContactSensor  -> detected (closed) when the grid is ON
  * "Battery"        HumiditySensor -> shows the battery % as a 0-100 value
  * "Air Raid"       ContactSensor  -> open (triggered) during an air-raid alert
  * "Threat Nearby"  ContactSensor  -> open when drones/threats are tracked nearby

Pairing: on first start it logs an 8-digit setup code (and a QR if HAP-python[QRCode]
is installed). In Apple Home: Add Accessory -> More options -> "Deye Bridge" ->
enter the code. See the code any time with:  journalctl -u deye-hk-sensors | grep -i setup

Run standalone to test:  python3 orangepi/bridge/hk_sensors.py
Env: LIVE_JSON (default /opt/deye-grid-bot/live.json), HK_PORT (default 51826).
"""
from __future__ import annotations

import json
import logging
import os
import signal

from pyhap.accessory import Accessory, Bridge
from pyhap.accessory_driver import AccessoryDriver
from pyhap.const import CATEGORY_SENSOR

LIVE_JSON = os.environ.get("LIVE_JSON", "/opt/deye-grid-bot/live.json")
PERSIST = os.environ.get("HK_PERSIST", "/opt/deye-grid-bot/hk_sensors.state")
PORT = int(os.environ.get("HK_PORT", "51826"))
POLL_SECONDS = int(os.environ.get("HK_POLL_SECONDS", "15"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("deye-hk")


def read_live() -> dict:
    try:
        with open(LIVE_JSON) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# HomeKit ContactSensorState: 0 = contact detected (closed), 1 = not detected (open).
DETECTED, OPEN = 0, 1


class GridPower(Accessory):
    category = CATEGORY_SENSOR

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        serv = self.add_preload_service("ContactSensor")
        self.state = serv.configure_char("ContactSensorState")

    @Accessory.run_at_interval(POLL_SECONDS)
    async def run(self):
        on = read_live().get("grid") == "on"
        self.state.set_value(DETECTED if on else OPEN)


class BatterySOC(Accessory):
    category = CATEGORY_SENSOR

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        serv = self.add_preload_service("HumiditySensor")
        self.pct = serv.configure_char("CurrentRelativeHumidity")

    @Accessory.run_at_interval(POLL_SECONDS)
    async def run(self):
        soc = read_live().get("soc")
        if isinstance(soc, (int, float)):
            self.pct.set_value(max(0, min(100, round(float(soc)))))


class AirRaid(Accessory):
    category = CATEGORY_SENSOR

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        serv = self.add_preload_service("ContactSensor")
        self.state = serv.configure_char("ContactSensorState")

    @Accessory.run_at_interval(POLL_SECONDS)
    async def run(self):
        air = read_live().get("air_alert") or {}
        active = bool(air.get("active")) if isinstance(air, dict) else bool(air)
        self.state.set_value(OPEN if active else DETECTED)


class ThreatNearby(Accessory):
    category = CATEGORY_SENSOR

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        serv = self.add_preload_service("ContactSensor")
        self.state = serv.configure_char("ContactSensorState")

    @Accessory.run_at_interval(POLL_SECONDS)
    async def run(self):
        air = read_live().get("air_alert") or {}
        nearby = air.get("nearby") if isinstance(air, dict) else None
        self.state.set_value(OPEN if nearby else DETECTED)


def build_bridge(driver: AccessoryDriver) -> Bridge:
    bridge = Bridge(driver, "Deye Bridge")
    bridge.add_accessory(GridPower(driver, "Grid Power"))
    bridge.add_accessory(BatterySOC(driver, "Battery"))
    bridge.add_accessory(AirRaid(driver, "Air Raid"))
    bridge.add_accessory(ThreatNearby(driver, "Threat Nearby"))
    return bridge


def main():
    driver = AccessoryDriver(port=PORT, persist_file=PERSIST)
    driver.add_accessory(accessory=build_bridge(driver))
    signal.signal(signal.SIGTERM, driver.signal_handler)
    signal.signal(signal.SIGINT, driver.signal_handler)
    log.info("Deye HomeKit bridge starting on port %s (live=%s)", PORT, LIVE_JSON)
    driver.start()


if __name__ == "__main__":
    main()
