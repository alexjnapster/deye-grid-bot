"""Read the inverter over the home Wi-Fi (Deye logger Link2 = Modbus TCP, port 502). READ ONLY.

Only function 0x03 (read holding registers) is ever sent; there is no write code in this file.
Register map: Deye single-phase hybrid (SUN-xK-SG0xLP1 family, protocol 0201). Each value is
checked against Deye Cloud before anyone relies on it (see Verifier), because maps differ by model.

    python3 deye_local.py 192.168.86.65            one read, printed (unit 1)
    python3 deye_local.py 192.168.86.65 --raw      also the raw registers
"""
from __future__ import annotations

import json
import socket
import struct
import sys
import time

PORT = 502
BLOCKS = ((79, 1), (108, 1), (150, 1), (167, 28))   # 167..194

# cloud key -> (register, scale, signed, offset)
MAP = {
    "GridFrequency": (79, 0.01, False, 0),
    "BatteryMaxChargeA": (108, 1, False, 0),
    "GridVoltageL1L2": (150, 0.1, False, 0),
    "TotalGridPower": (169, 1, True, 0),
    "InverterOutputPowerL1L2": (175, 1, True, 0),
    "UPSLoadPower": (178, 1, False, 0),
    "Temperature- Battery": (182, 0.1, False, -1000),
    "BatteryVoltage": (183, 0.01, False, 0),
    "SOC": (184, 1, False, 0),
    "DCPowerPV1": (186, 1, False, 0),
    "DCPowerPV2": (187, 1, False, 0),
    "BatteryPower": (190, 1, True, 0),
    "BatteryCurrent": (191, 0.01, True, 0),
}


class LocalError(Exception):
    pass


def _recv(s: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise LocalError("connection closed")
        buf += chunk
    return buf


def read_registers(host: str, start: int, count: int, unit: int = 1, timeout: float = 4.0,
                   tid: int = 1, sock: socket.socket | None = None) -> list[int]:
    """Function 0x03 only."""
    pdu = struct.pack(">BHH", 0x03, start, count)
    frame = struct.pack(">HHHB", tid & 0xFFFF, 0, len(pdu) + 1, unit) + pdu
    own = sock is None
    s = sock or socket.create_connection((host, PORT), timeout=timeout)
    try:
        s.settimeout(timeout)
        s.sendall(frame)
        head = _recv(s, 7)
        _, proto, length, _ = struct.unpack(">HHHB", head)
        body = _recv(s, length - 1)
        if body[0] & 0x80:
            raise LocalError(f"modbus exception {body[1] if len(body) > 1 else '?'} at {start}")
        if body[0] != 0x03:
            raise LocalError("unexpected reply")
        n = body[1]
        data = body[2:2 + n]
        return list(struct.unpack(f">{n // 2}H", data))
    finally:
        if own:
            s.close()


def decode(regs: dict[int, int]) -> dict[str, float]:
    out = {}
    for key, (reg, scale, signed, offset) in MAP.items():
        if reg not in regs:
            continue
        v = regs[reg]
        if signed and v >= 0x8000:
            v -= 0x10000
        out[key] = round((v + offset) * scale, 2)
    return out


def read_all(host: str, unit: int = 1, timeout: float = 4.0) -> tuple[dict[str, float], dict[int, int]]:
    regs: dict[int, int] = {}
    with socket.create_connection((host, PORT), timeout=timeout) as s:
        for i, (start, count) in enumerate(BLOCKS):
            vals = read_registers(host, start, count, unit, timeout, tid=i + 1, sock=s)
            regs.update({start + k: v for k, v in enumerate(vals)})
    return decode(regs), regs


class Verifier:
    """Local values are trusted only after they agree with Deye Cloud several times in a row:
    SOC within 3 %, grid voltage within 8 V (when the grid is on), battery power sign the same
    when it is clearly charging or discharging. One disagreement resets the count."""
    NEED = 3

    def __init__(self, state: dict | None = None):
        self.state = state or {"ok": 0, "bad": 0, "verified": False, "last_cloud": None}

    def check(self, local: dict, cloud: dict) -> bool | None:
        at = cloud.get("collected_at")
        if not at or at == self.state.get("last_cloud"):
            return None                       # nothing new from the cloud to compare with
        self.state["last_cloud"] = at
        if abs(time.time() - at) > 300:
            return None
        ok = True
        if cloud.get("soc") is not None and local.get("SOC") is not None:
            ok &= abs(cloud["soc"] - local["SOC"]) <= 3
        v_cloud = max((cloud.get("voltages") or {}).values(), default=None)
        if v_cloud and v_cloud > 100 and local.get("GridVoltageL1L2") is not None:
            ok &= abs(v_cloud - local["GridVoltageL1L2"]) <= 8
        bp = cloud.get("battery_power")
        if bp is not None and abs(bp) > 800 and local.get("BatteryPower") is not None and abs(local["BatteryPower"]) > 300:
            ok &= (bp > 0) == (local["BatteryPower"] > 0)
        if ok:
            self.state["ok"] += 1
            if self.state["ok"] >= self.NEED:
                self.state["verified"] = True
        else:
            self.state["ok"] = 0
            self.state["bad"] += 1
            self.state["verified"] = False
        return ok


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    vals, regs = read_all(sys.argv[1], int(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[2] == "--unit" else 1)
    print(json.dumps(vals, indent=1))
    if "--raw" in sys.argv:
        print(json.dumps({str(k): v for k, v in sorted(regs.items())}))
