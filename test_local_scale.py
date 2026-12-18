"""Local battery current: register 191 is in 0.1 A (2026-12-18, checked against BatteryPower / BatteryVoltage)."""
import deye_local


def test_battery_current_matches_power_over_voltage():
    d = deye_local.decode({183: 5167, 190: 65359, 191: 65502})
    assert d["BatteryCurrent"] == -3.4
    assert abs(d["BatteryPower"] / d["BatteryVoltage"] - d["BatteryCurrent"]) < 0.2
