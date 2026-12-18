"""Small async client for the Deye Cloud OpenAPI (developer.deyecloud.com).

Only what the grid bot needs: log in, find the inverter, read its latest data.
"""
from __future__ import annotations

import hashlib
import asyncio
import math
import re
import time
from dataclasses import dataclass, field

import httpx

REGIONS = {
    "eu": "https://eu1-developer.deyecloud.com/v1.0",
    "us": "https://us1-developer.deyecloud.com/v1.0",
}

# Grid input voltage keys look like GridVoltageL1L2 (single phase) or
# GridVoltageL1 / GridVoltageL2 / GridVoltageL3 (three phase).
# LoadVoltage* and ACVoltage* are the inverter's OUTPUT and stay ~230 V on
# battery, so they must never be used to detect the grid.
GRID_VOLTAGE_RE = re.compile(r"^grid[_ ]?voltage", re.IGNORECASE)
GRID_FREQ_RE = re.compile(r"^grid[_ ]?freq", re.IGNORECASE)


class DeyeError(Exception):
    pass


class DeyeAuthError(DeyeError):
    pass


class DeyeUpstreamError(DeyeError):
    """Deye Cloud itself is down or overloaded ("Service Currently Unavailable", HTTP 5xx). Not our fault and not a
    wrong login: the bot keeps polling at a gentle pace and does not alarm owners for it."""


UPSTREAM_RE = re.compile(r"service\s+(currently\s+)?unavailable|temporarily unavailable|bad gateway|gateway time-?out|"
                         r"system (is )?busy|server busy|too many requests", re.IGNORECASE)


def upstream(msg: str | None, status: int | None = None) -> bool:
    return bool(status and (status >= 500 or status == 429)) or bool(msg and UPSTREAM_RE.search(str(msg)))


@dataclass
class Reading:
    """One snapshot of the inverter, as Deye Cloud reports it."""

    device_sn: str
    online: bool
    collected_at: float | None  # epoch seconds, inverter upload time
    values: dict[str, tuple[str, str]] = field(default_factory=dict)  # key -> (value, unit)
    alarm: bool = False         # deviceState 2: the inverter reports a fault (e.g. grid out of range) but its data is live

    def number(self, key: str) -> float | None:
        item = self.values.get(key)
        if not item:
            return None
        try:
            v = float(item[0])
        except (TypeError, ValueError):
            return None
        return v if math.isfinite(v) else None

    def grid_voltage_keys(self) -> list[str]:
        return sorted(k for k in self.values if GRID_VOLTAGE_RE.match(k))

    def grid_frequency(self) -> float | None:
        for k in self.values:
            if GRID_FREQ_RE.match(k):
                return self.number(k)
        return None

    def age(self, now: float | None = None) -> float | None:
        if self.collected_at is None:
            return None
        return (now or time.time()) - self.collected_at


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest().lower()


class DeyeClient:
    def __init__(
        self,
        app_id: str,
        app_secret: str,
        login: str,
        password: str,
        base_url: str = REGIONS["eu"],
        timeout: float = 20.0,
    ):
        self.app_id = app_id
        self.app_secret = app_secret
        self.login = login.strip()
        self.password_hash = sha256_hex(password)
        self.base_url = base_url.rstrip("/")
        self._http = httpx.AsyncClient(timeout=timeout)
        self._token: str | None = None
        self._token_expires = 0.0

    async def close(self) -> None:
        await self._http.aclose()

    # ---- auth ---------------------------------------------------------------
    def _login_fields(self) -> dict:
        if "@" in self.login:
            return {"email": self.login}
        return {"username": self.login}

    async def authenticate(self, force: bool = False) -> None:
        if not force and self._token and time.monotonic() < self._token_expires:
            return
        url = f"{self.base_url}/account/token"
        body = {"appSecret": self.app_secret, **self._login_fields(), "password": self.password_hash}
        try:
            r = await self._http.post(url, params={"appId": self.app_id}, json=body)
        except httpx.HTTPError as e:
            raise DeyeError(f"Deye login request failed: {e}") from e
        data = _json(r)
        token = data.get("accessToken")
        if not data.get("success", False) or not token:
            if upstream(data.get("msg"), r.status_code):          # Deye is down, the password is fine
                raise DeyeUpstreamError(f"Deye login: {data.get('msg') or r.status_code}")
            raise DeyeAuthError(f"Deye login failed: {data.get('msg') or data.get('code') or r.status_code}")
        token = str(token).strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        self._token = token
        try:
            expires_in = float(data.get("expiresIn") or 0)
        except (TypeError, ValueError):
            expires_in = 0
        # Refresh a bit early; fall back to 1 h if Deye gives no lifetime.
        self._token_expires = time.monotonic() + (expires_in - 300 if expires_in > 600 else 3600)

    async def _post(self, path: str, body: dict | None, _retry: bool = True, method: str = "POST") -> dict:
        if method == "POST" and (path.startswith("/order/") or path.startswith("/strategy/")):
            refused = order_refused(path, body or {})   # also a write that skips _command
            if refused:
                raise DeyeError(f"refused by the allowlist: {refused}")
        await self.authenticate()
        try:
            r = await self._http.request(
                method,
                f"{self.base_url}{path}",
                json=body if method == "POST" else None,
                headers={"Authorization": f"bearer {self._token}"},
            )
        except httpx.HTTPError as e:
            raise DeyeError(f"Deye request {path} failed: {e}") from e
        if r.status_code in (401, 403) and _retry:
            await self.authenticate(force=True)
            return await self._post(path, body, _retry=False, method=method)
        data = _json(r)
        if not data.get("success", False):
            msg = str(data.get("msg") or "")
            if _retry and "token" in msg.lower():
                await self.authenticate(force=True)
                return await self._post(path, body, _retry=False, method=method)
            err = DeyeUpstreamError if upstream(msg, r.status_code) else DeyeError
            raise err(f"Deye {path} error: {msg or data.get('code') or r.status_code}")
        return data

    # ---- control commands: one at a time --------------------------------------
    order_poll_seconds = 3.0      # how often to ask Deye whether the last order finished
    order_wait_seconds = 45.0     # give up waiting after this; the next command still goes

    async def _command(self, path: str, body: dict) -> dict:
        """Deye runs one control order per inverter at a time ("command concurrent running").
        Send commands one by one, wait until the previous order is done, and retry a busy answer."""
        refused = order_refused(path, body)          # owner 2026-12-17: the battery's own settings are never changed
        if refused:
            raise DeyeError(f"refused by the allowlist: {refused}")
        if getattr(self, "_cmd_lock", None) is None:
            self._cmd_lock = asyncio.Lock()
        async with self._cmd_lock:
            delay = 5.0
            for attempt in range(5):
                try:
                    res = await self._post(path, body)
                    break
                except DeyeError as e:
                    if "concurrent" not in str(e).lower() or attempt == 4:
                        raise
                    await asyncio.sleep(delay)
                    delay = min(delay * 1.5, 20)
            data = res.get("data") if isinstance(res.get("data"), dict) else {}
            oid = res.get("orderId") or data.get("orderId")
            if oid:
                waited = 0.0
                while waited < self.order_wait_seconds:
                    await asyncio.sleep(self.order_poll_seconds)
                    waited += self.order_poll_seconds
                    try:
                        st = (await self.order_status(oid)).get("status")
                    except Exception:
                        continue
                    if st in (ORDER_DONE,) + ORDER_FAILED:
                        res = dict(res, final_status=st)
                        break
            return res

    # ---- data ---------------------------------------------------------------
    async def find_inverters(self) -> list[dict]:
        """Return [{'sn', 'station', 'type'}] for every inverter on the account."""
        stations = (await self._post("/station/list", {"page": 1, "size": 100})).get("stationList") or []
        ids = {}
        for s in stations:
            if isinstance(s, dict) and s.get("id") is not None:
                ids[s["id"]] = s.get("name") or str(s["id"])
        if not ids:
            return []
        data = await self._post("/station/device", {"page": 1, "size": 100, "stationIds": list(ids)})
        out = []
        for d in data.get("deviceListItems") or []:
            if not isinstance(d, dict) or not d.get("deviceSn"):
                continue
            dtype = str(d.get("deviceType") or "")
            if dtype and dtype.upper() != "INVERTER":
                continue
            out.append({"sn": str(d["deviceSn"]), "station": ids.get(d.get("stationId"), ""), "type": dtype})
        return out

    async def latest(self, device_sn: str) -> Reading:
        data = await self._post("/device/latest", {"deviceList": [device_sn]})
        device = next(
            (d for d in data.get("deviceDataList") or [] if isinstance(d, dict) and str(d.get("deviceSn")) == str(device_sn)),
            None,
        )
        if device is None:
            raise DeyeError(f"Inverter {device_sn} is not in the Deye response")
        collected = device.get("collectionTime")
        if isinstance(collected, str) and collected.strip().isdigit():
            collected = int(collected.strip())
        if isinstance(collected, (int, float)) and not isinstance(collected, bool) and math.isfinite(collected):
            collected = collected / 1000 if collected > 1e12 else float(collected)
        else:
            collected = None
        values = {}
        for item in device.get("dataList") or []:
            if isinstance(item, dict) and item.get("key"):
                values[str(item["key"])] = (str(item.get("value")), str(item.get("unit") or ""))
        return Reading(
            device_sn=str(device_sn),
            online=device.get("deviceState") not in (3, "3"),     # 1 online, 2 alarm (data still live), 3 offline
            alarm=device.get("deviceState") in (2, "2"),
            collected_at=collected,
            values=values,
        )

    # ---- control (used only when CHARGE_CONTROL=on) --------------------------
    MIN_CHARGE_AMPS = 5      # hard floor (user, 2026-12-13): the bot never sets a charge current to 0 A

    async def set_grid_charge(self, device_sn: str, amps: int, allow_off: bool = False) -> dict:
        """Grid charging on with this current. Off (amps 0) only with allow_off, i.e. when putting back
        the owner's own saved settings that had grid charge off. Anything else is raised to 5 A.
        Settings not sent keep their current values on the inverter."""
        _require_guard("set_grid_charge")
        if amps <= 0 and not allow_off:
            amps = self.MIN_CHARGE_AMPS
        elif 0 < amps < self.MIN_CHARGE_AMPS:
            amps = self.MIN_CHARGE_AMPS
        body = {"deviceSn": device_sn, "gridChargeAction": "on" if amps > 0 else "off"}
        if amps > 0:
            body["gridChargeAmpere"] = int(amps)
        return await self._command("/strategy/dynamicControl", body)

    async def set_peak_shaving(self, device_sn: str, watts: int | None) -> dict:
        """Limit power taken from the grid (grid peak shaving), or turn it off."""
        _require_guard("set_peak_shaving")
        body = {"deviceSn": device_sn, "action": "on" if watts else "off"}
        if watts:
            body["power"] = int(watts)
        return await self._command("/order/gridPeakShaving/control", body)


    # ---- inverter settings (menu bar app) -------------------------------------
    # Reading is safe. Every change below is sent only after the user confirms
    # it in the app; Deye answers with an orderId, see order_status().
    async def read_system(self, device_sn: str) -> dict:
        """workMode (systemWorkMode), energyPattern, maxSellPower, maxSolarPower, zeroExportPower."""
        return await self._post("/config/system", {"deviceSn": device_sn})

    async def read_battery(self, device_sn: str) -> dict:
        """maxChargeCurrent, maxDischargeCurrent, battLowCapacity, battShutDownCapacity, battCapacity."""
        return await self._post("/config/battery", {"deviceSn": device_sn})

    async def read_tou(self, device_sn: str) -> dict:
        """touAction and the six time-of-use slots (timeUseSettingItems)."""
        return await self._post("/config/tou", {"deviceSn": device_sn})

    async def set_battery_param(self, device_sn: str, param: str, value: int) -> dict:
        """param: MAX_CHARGE_CURRENT | MAX_DISCHARGE_CURRENT | GRID_CHARGE_AMPERE | BATT_LOW"""
        _require_guard("set_battery_param")
        assert param in BATTERY_PARAMS
        if param in ("MAX_CHARGE_CURRENT", "GRID_CHARGE_AMPERE") and int(value) < self.MIN_CHARGE_AMPS:
            value = self.MIN_CHARGE_AMPS          # never 0 A: a zero charge limit stops charging altogether
        # 'paramterType' is Deye's own spelling.
        return await self._command("/order/battery/parameter/update",
                                {"deviceSn": device_sn, "paramterType": param, "value": int(value)})

    async def set_battery_mode(self, device_sn: str, mode: str, on: bool) -> dict:
        """mode: GRID_CHARGE | GEN_CHARGE"""
        return await self._command("/order/battery/modeControl",
                                {"deviceSn": device_sn, "batteryModeType": mode, "action": "on" if on else "off"})

    async def set_work_mode(self, device_sn: str, mode: str) -> dict:
        assert mode in WORK_MODES
        return await self._command("/order/sys/workMode/update", {"deviceSn": device_sn, "workMode": mode})

    async def set_energy_pattern(self, device_sn: str, pattern: str) -> dict:
        assert pattern in ENERGY_PATTERNS
        return await self._command("/order/sys/energyPattern/update", {"deviceSn": device_sn, "energyPattern": pattern})

    async def set_solar_sell(self, device_sn: str, on: bool) -> dict:
        return await self._command("/order/sys/solarSell/control", {"deviceSn": device_sn, "action": "on" if on else "off"})

    async def set_tou_switch(self, device_sn: str, on: bool) -> dict:
        return await self._command("/order/sys/tou/switch", {"deviceSn": device_sn, "action": "on" if on else "off"})

    async def alert_list(self, device_sn: str, start: float, end: float) -> list:
        """The inverter's alarms in a time window (READ ONLY): alertName (e.g. "F56DC_VoltLow_Fault"),
        alertStartTime, alertEndTime (none while still active)."""
        d = await self._post("/device/alertList", {"deviceSn": device_sn, "startTimestamp": int(start),
                                                    "endTimestamp": int(end), "page": 1, "size": 100})
        return list(d.get("alertList") or [])

    async def order_status(self, order_id) -> dict:
        """status: 0 to send, 100 sending, 400 terminated, 500 failed, 666 done."""
        return await self._post(f"/order/{int(order_id)}", None, method="GET")


BATTERY_PARAMS = ("MAX_CHARGE_CURRENT", "MAX_DISCHARGE_CURRENT", "GRID_CHARGE_AMPERE", "BATT_LOW")
WORK_MODES = ("SELLING_FIRST", "ZERO_EXPORT_TO_LOAD", "ZERO_EXPORT_TO_CT")
ENERGY_PATTERNS = ("BATTERY_FIRST", "LOAD_FIRST")
ORDER_DONE, ORDER_FAILED = 666, (400, 500)


def _json(r: httpx.Response) -> dict:
    try:
        data = r.json()
    except ValueError:
        err = DeyeUpstreamError if upstream(r.text[:300] if hasattr(r, "text") else None, r.status_code) else DeyeError
        raise err(f"Deye returned HTTP {r.status_code} without JSON")
    if not isinstance(data, dict):
        raise DeyeError("Deye returned an unexpected response")
    return data


# ---- the allowlist (owner 2026-12-17: "Make sure that we not changing that") ------------------------------------------
# The only writes that may ever reach the inverter: the charge current (Max A Charge, grid-charge amps), grid charge
# on/off, and grid peak shaving (on only in the owner's safe mode, which the bot checks before; "off" always). Battery
# type / capacity / low, shutdown and restart %, discharge current, voltages, BMS / protocol, TOU, work mode, energy
# pattern, solar sell and grid protection are refused here, whoever asks. The BMS ChargeCurrentLimit is read-only:
# the battery decides it, the bot only keeps its own current at or below it.
ALLOWED_ORDERS = {
    "/strategy/dynamicControl": {"deviceSn", "gridChargeAction", "gridChargeAmpere"},
    "/order/gridPeakShaving/control": {"deviceSn", "action", "power"},
    "/order/battery/parameter/update": {"deviceSn", "paramterType", "value"},
    "/order/battery/modeControl": {"deviceSn", "batteryModeType", "action"},
}
ALLOWED_BATTERY_PARAMS = ("MAX_CHARGE_CURRENT", "GRID_CHARGE_AMPERE")


def order_refused(path: str, body: dict) -> str | None:
    """None when this order is on the allowlist, else why it is refused."""
    path = path.replace("/v1.0", "", 1) if path.startswith("/v1.0") else path
    keys = ALLOWED_ORDERS.get(path)
    if keys is None:
        return f"{path} is not a write the bot may send"
    extra = set(body or {}) - keys
    if extra:
        return f"{path} with {sorted(extra)}"
    if path == "/order/battery/parameter/update" and body.get("paramterType") not in ALLOWED_BATTERY_PARAMS:
        return f"battery parameter {body.get('paramterType')} is never changed"
    if path == "/order/battery/modeControl" and body.get("batteryModeType") != "GRID_CHARGE":
        return f"battery mode {body.get('batteryModeType')} is never changed"
    return None


# ---- the guarded wrapper (owner 2026-12-17: every raise +5 A after a checked hold; peak only in safe mode) -----------
# The charging writers below refuse unless the call comes through the bot's control_log.OrderLog with its
# charge_safety.StepPolicy: that wrapper (and only that wrapper) enters guarded() around the call. A menu, a CLI or a
# script holding a plain DeyeClient can no longer change the charge current or peak shaving.
import contextlib as _contextlib
import contextvars as _contextvars

_GUARD: _contextvars.ContextVar[bool] = _contextvars.ContextVar("deye_charging_write_guard", default=False)
GUARDED_WRITERS = ("set_battery_param", "set_grid_charge", "set_peak_shaving")


@_contextlib.contextmanager
def guarded():
    """Only control_log.OrderLog (with the step policy) uses this. Tests use it to call a bare client."""
    tok = _GUARD.set(True)
    try:
        yield
    finally:
        _GUARD.reset(tok)


def _require_guard(method: str) -> None:
    if not _GUARD.get():
        raise DeyeError(f"refused: {method} goes only through the bot (its +5 A step rule and safe peak mode); "
                        "use the bot's settings, ⚡ Charge now or «Restore my settings»")
