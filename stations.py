"""Portable power stations next to the Deye inverter: EcoFlow and Anker SOLIX.

Read-only monitoring. Nothing here changes a setting on any device.

* EcoFlow: the official developer API (developer-eu.ecoflow.com). You create an
  access key and secret key there and put them in .env.
* Anker SOLIX: Anker has no public API. anker_reader.py (a separate helper, it
  needs Python 3.12+) uses the community anker-solix-api library to read the
  stations over Anker's cloud and writes anker.json; this module only reads that
  file. If Anker changes its cloud, that part can stop working until the library
  is updated.

Each unit becomes one dict:
  {id, brand, model, name, important, online, soc, in_w, out_w, minutes_left,
   state ("charging" | "discharging" | "idle"), updated, error}
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

log = logging.getLogger("deye-grid-bot.stations")

ECOFLOW_HOSTS = {"eu": "api-e.ecoflow.com", "us": "api-a.ecoflow.com"}

TEXTS = {
    "uk": {
        "title": "🔋 <b>Зарядні станції</b>",
        "none": "Станцій ще немає. Додайте ключі EcoFlow або вхід Anker у .env (див. .env.example).",
        "charging": "заряджається",
        "discharging": "живить",
        "idle": "очікує",
        "offline": "не на зв'язку",
        "full_in": "повна через {d}",
        "left": "вистачить на {d}",
        "low": "🪫 <b>{name}: {soc}%</b>",
        "low_left": "Вистачить приблизно на {d}.",
        "back": "🔋 {name} знову заряджається: {soc}%",
        "lost": "📡 <b>{name}</b> не на зв'язку вже {d}. Перевірте Wi-Fi станції.",
        "found": "📡 {name} знову на зв'язку: {soc}%",
        "stale": "дані {d} тому",
        "anker_note": "Anker: неофіційне підключення, може зламатися після оновлень Anker.",
        "h": "год", "m": "хв",
        "btn": "🔋 Станції",
    },
    "en": {
        "title": "🔋 <b>Power stations</b>",
        "none": "No stations yet. Add EcoFlow keys or the Anker login to .env (see .env.example).",
        "charging": "charging",
        "discharging": "powering",
        "idle": "idle",
        "offline": "offline",
        "full_in": "full in {d}",
        "left": "lasts {d}",
        "low": "🪫 <b>{name}: {soc}%</b>",
        "low_left": "About {d} left.",
        "back": "🔋 {name} is charging again: {soc}%",
        "lost": "📡 <b>{name}</b> has been offline for {d}. Check the station's Wi-Fi.",
        "found": "📡 {name} is back online: {soc}%",
        "stale": "data from {d} ago",
        "anker_note": "Anker: unofficial connection, may break after Anker updates.",
        "h": "h", "m": "min",
        "btn": "🔋 Stations",
    },
}


def fmt_minutes(m: Optional[float], t: dict) -> str:
    if m is None:
        return "—"
    m = int(max(0, m))
    h, r = divmod(m, 60)
    if h and r:
        return f"{h} {t['h']} {r} {t['m']}"
    if h:
        return f"{h} {t['h']}"
    return f"{max(r, 1)} {t['m']}"


def _num(x: Any) -> Optional[float]:
    try:
        if x is None or isinstance(x, bool):
            return None
        return float(x)
    except (TypeError, ValueError):
        return None


def _norm(key: str) -> str:
    return "".join(ch for ch in key.lower() if ch.isalnum())


# ---------------------------------------------------------------------------
# EcoFlow
# ---------------------------------------------------------------------------

# The quota keys differ by generation. Keys are compared without case, dots and
# underscores, so "pd.wattsInSum" and "pd_watts_in_sum" match the same entry.
EF_SOC = ["ems.f32LcdShowSoc", "ems.lcdShowSoc", "bms_emsStatus.f32LcdShowSoc", "bms_emsStatus.lcdShowSoc",
          "pd.soc", "cmsBattSoc", "bmsBattSoc", "bms_bmsStatus.f32ShowSoc", "bms_bmsStatus.soc", "bmsMaster.soc"]
EF_IN = ["pd.wattsInSum", "powInSumW", "inv.inputWatts"]
EF_OUT = ["pd.wattsOutSum", "powOutSumW", "inv.outputWatts"]
EF_CHG_MIN = ["ems.chgRemainTime", "bms_emsStatus.chgRemainTime", "cmsChgRemTime", "bmsChgRemTime"]
EF_DSG_MIN = ["ems.dsgRemainTime", "bms_emsStatus.dsgRemainTime", "cmsDsgRemTime", "bmsDsgRemTime"]
EF_REMAIN = ["pd.remainTime"]   # older units: + minutes to full, - minutes to empty


def _pick(flat: Dict[str, Any], keys: List[str]) -> Optional[float]:
    for k in keys:
        v = _num(flat.get(_norm(k)))
        if v is not None:
            return v
    return None


def _minutes(v: Optional[float]) -> Optional[float]:
    # EcoFlow sends 5999 (or more) when it can't estimate
    if v is None or v <= 0 or v >= 5999:
        return None
    return v


def ecoflow_unit(device: Dict[str, Any], quota: Dict[str, Any], now: float) -> Dict[str, Any]:
    flat = {_norm(k): v for k, v in (quota or {}).items()}
    soc = _pick(flat, EF_SOC)
    in_w = _pick(flat, EF_IN)
    out_w = _pick(flat, EF_OUT)
    state = classify_state(in_w, out_w)
    minutes = None
    if state == "charging":
        minutes = _minutes(_pick(flat, EF_CHG_MIN))
    elif state == "discharging":
        minutes = _minutes(_pick(flat, EF_DSG_MIN))
    if minutes is None:
        r = _pick(flat, EF_REMAIN)
        if r is not None and state == "charging" and r > 0:
            minutes = _minutes(r)
        elif r is not None and state == "discharging" and r < 0:
            minutes = _minutes(-r)
    sn = str(device.get("sn") or "")
    return {
        "id": "ecoflow:" + sn, "brand": "EcoFlow", "sn": sn,
        "model": device.get("productName") or "",
        "name": device.get("deviceName") or device.get("productName") or sn,
        "online": bool(int(device.get("online", 1) or 0)) and bool(quota),
        "soc": soc, "in_w": in_w, "out_w": out_w, "minutes_left": minutes, "state": state,
        "updated": now if quota else None, "error": None,
    }


def classify_state(in_w: Optional[float], out_w: Optional[float]) -> str:
    i, o = in_w or 0, out_w or 0
    if i - o > 15:
        return "charging"
    if o - i > 15:
        return "discharging"
    return "idle"


class EcoFlowError(Exception):
    pass


class EcoFlowClient:
    """Signed GET requests to EcoFlow's open API. Only the two read endpoints are used."""

    def __init__(self, access_key: str, secret_key: str, host: str = ECOFLOW_HOSTS["eu"],
                 client: Optional[httpx.AsyncClient] = None):
        self.access_key, self.secret_key, self.host = access_key, secret_key, host
        self._client = client or httpx.AsyncClient(timeout=20)

    def sign(self, params: Dict[str, str], nonce: str, ts: str) -> str:
        q = "&".join(f"{k}={params[k]}" for k in sorted(params))
        target = (q + "&" if q else "") + f"accessKey={self.access_key}&nonce={nonce}&timestamp={ts}"
        return hmac.new(self.secret_key.encode(), target.encode(), hashlib.sha256).hexdigest()

    async def get(self, path: str, params: Optional[Dict[str, str]] = None) -> Any:
        params = params or {}
        nonce, ts = str(random.randint(100000, 999999)), str(int(time.time() * 1000))
        headers = {"accessKey": self.access_key, "nonce": nonce, "timestamp": ts,
                   "sign": self.sign(params, nonce, ts)}
        r = await self._client.get(f"https://{self.host}/iot-open/sign{path}", params=params, headers=headers)
        r.raise_for_status()
        body = r.json()
        if str(body.get("code")) != "0":
            raise EcoFlowError(f"EcoFlow {path}: {body.get('code')} {body.get('message')}")
        return body.get("data")

    async def devices(self) -> List[Dict[str, Any]]:
        return list(await self.get("/device/list") or [])

    async def quota(self, sn: str) -> Dict[str, Any]:
        return dict(await self.get("/device/quota/all", {"sn": sn}) or {})

    async def close(self) -> None:
        await self._client.aclose()


# ---------------------------------------------------------------------------
# Anker (anker.json from anker_reader.py)
# ---------------------------------------------------------------------------

def anker_unit(d: Dict[str, Any], now: float, max_age: float) -> Dict[str, Any]:
    s = d.get("status") or {}
    soc = _num(s.get("battery_soc"))
    if soc is None:
        soc = _num(s.get("main_battery_soc"))
    in_w = _num(s.get("input_power_total"))
    if in_w is None:
        parts = [_num(s.get(k)) for k in ("ac_input_power", "photovoltaic_power", "dc_input_power")]
        in_w = sum(p for p in parts if p is not None) if any(p is not None for p in parts) else None
    out_w = _num(s.get("output_power_total"))
    if out_w is None:
        parts = [_num(s.get(k)) for k in ("ac_output_power", "usbc_1_power", "usbc_2_power", "usbc_3_power",
                                          "usba_1_power", "usba_2_power", "dc_12v_1_power")]
        out_w = sum(p for p in parts if p is not None) if any(p is not None for p in parts) else None
    state = classify_state(in_w, out_w)
    hours = _num(s.get("remaining_time_hours"))
    minutes = hours * 60 if hours and hours > 0 else None
    updated = _num(d.get("updated"))
    fresh = updated is not None and now - updated <= max_age
    return {
        "id": "anker:" + str(d.get("sn") or ""), "brand": "Anker", "sn": str(d.get("sn") or ""),
        "model": d.get("model") or "", "name": d.get("name") or d.get("model") or str(d.get("sn") or ""),
        "online": bool(d.get("online", True)) and fresh,
        "soc": soc, "in_w": in_w, "out_w": out_w, "minutes_left": minutes, "state": state,
        "updated": updated, "error": d.get("error"),
    }


# ---------------------------------------------------------------------------
# Monitor: poll, remember, alert
# ---------------------------------------------------------------------------

class Stations:
    def __init__(self, folder: Path, lang: str = "uk", env: Optional[Dict[str, str]] = None,
                 ecoflow: Optional[EcoFlowClient] = None):
        e = env if env is not None else os.environ
        self.dir = Path(folder)
        self.t = TEXTS["en" if lang == "en" else "uk"]
        ak, sk = e.get("ECOFLOW_ACCESS_KEY", "").strip(), e.get("ECOFLOW_SECRET_KEY", "").strip()
        region = e.get("ECOFLOW_REGION", "eu").strip().lower()
        host = e.get("ECOFLOW_HOST", "").strip() or ECOFLOW_HOSTS.get(region, ECOFLOW_HOSTS["eu"])
        self.ecoflow = ecoflow or (EcoFlowClient(ak, sk, host) if ak and sk else None)
        self.anker_file = self.dir / "anker.json"
        self.anker = bool(e.get("ANKER_EMAIL", "").strip()) or self.anker_file.exists()
        self.poll_seconds = max(30, int(e.get("STATIONS_POLL_SECONDS", "60") or 60))
        self.important = [x.strip().lower() for x in e.get("STATIONS_IMPORTANT", "").split(",") if x.strip()]
        self.hidden = [x.strip().lower() for x in e.get("STATIONS_HIDE", "").split(",") if x.strip()]
        self.alerts = sorted({int(x) for x in e.get("STATIONS_LOW_ALERTS", "30,15").replace(" ", "").split(",") if x},
                             reverse=True)
        self.important_alerts = sorted({int(x) for x in e.get("STATIONS_IMPORTANT_ALERTS", "50,30,20,10")
                                        .replace(" ", "").split(",") if x}, reverse=True)
        self.offline_minutes = float(e.get("STATIONS_OFFLINE_MINUTES", "15") or 15)
        self.state_file = self.dir / "stations_state.json"
        self.out_file = self.dir / "stations.json"
        self.units: List[Dict[str, Any]] = []
        self.updated: Optional[float] = None
        self.error: Optional[str] = None
        self._ef_devices: List[Dict[str, Any]] = []
        self._ef_devices_at = 0.0
        self._ef_quota: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._ef_fails = 0
        self._ef_skip_until = 0.0
        self._last_poll = 0.0
        self.mem = self._load_state()

    @property
    def enabled(self) -> bool:
        return bool(self.ecoflow) or self.anker

    def _load_state(self) -> Dict[str, Any]:
        try:
            return json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return {}

    def _save_state(self) -> None:
        try:
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.mem))
            tmp.replace(self.state_file)
        except OSError as e:
            log.warning("Could not save stations state: %s", e)

    def is_important(self, u: Dict[str, Any]) -> bool:
        hay = f"{u.get('name', '')} {u.get('sn', '')}".lower()
        return any(x in hay for x in self.important)

    # ---- reading ----------------------------------------------------------
    async def _read_ecoflow(self, now: float) -> List[Dict[str, Any]]:
        if not self.ecoflow:
            return []
        if now < self._ef_skip_until:   # backing off after errors: keep the last values
            return [u for u in self.units if u["brand"] == "EcoFlow"]
        try:
            if not self._ef_devices or now - self._ef_devices_at > 3600:
                self._ef_devices = await self.ecoflow.devices()
                self._ef_devices_at = now
                log.info("EcoFlow devices: %s", [(d.get("deviceName"), d.get("productName"), d.get("online"))
                                                 for d in self._ef_devices])
            units = []
            for d in self._ef_devices:
                sn = str(d.get("sn") or "")
                q: Dict[str, Any] = {}
                if int(d.get("online", 1) or 0):
                    try:
                        q = await self.ecoflow.quota(sn)
                        self._ef_quota[sn] = (now, q)
                    except Exception as e:
                        log.warning("EcoFlow %s: %s", sn, e)
                        q = self._ef_quota.get(sn, (now, {}))[1]
                u = ecoflow_unit(d, q, self._ef_quota.get(sn, (now, {}))[0])
                if q and now - self._ef_quota[sn][0] > 600:
                    u["online"] = False
                units.append(u)
            self._ef_fails = 0
            return units
        except Exception as e:
            self._ef_fails += 1
            self._ef_skip_until = now + min(900, 60 * 2 ** min(self._ef_fails, 4))
            self.error = f"EcoFlow: {e}"[:200]
            log.warning("EcoFlow read failed (%d in a row): %s", self._ef_fails, e)
            return [u for u in self.units if u["brand"] == "EcoFlow"]

    def _read_anker(self, now: float) -> List[Dict[str, Any]]:
        if not self.anker_file.exists():
            return []
        try:
            data = json.loads(self.anker_file.read_text())
        except (OSError, ValueError):
            return [u for u in self.units if u["brand"] == "Anker"]   # mid-write: keep the last good ones
        if data.get("error"):
            self.error = f"Anker: {data['error']}"[:200]
        # slow snapshots come every ~8 min (anker_wanted.py): allow one missed snapshot before "offline"
        return [anker_unit(d, now, max_age=1200) for d in data.get("devices", [])]

    async def refresh(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now = now or time.time()
        self.error = None
        units = await self._read_ecoflow(now) + self._read_anker(now)
        units = [u for u in units if not any(h in f"{u['name']} {u['sn']}".lower() for h in self.hidden)]
        for u in units:
            u["important"] = self.is_important(u)
        units.sort(key=lambda u: (not u["important"], u["brand"], u["name"].lower()))
        self.units, self.updated, self._last_poll = units, now, now
        self.write()
        return units

    def due(self, now: Optional[float] = None) -> bool:
        return (now or time.time()) - self._last_poll >= self.poll_seconds - 1

    def snapshot(self) -> Dict[str, Any]:
        return {"updated": self.updated, "error": self.error, "units": self.units}

    def write(self) -> None:
        try:
            tmp = self.out_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.snapshot(), ensure_ascii=False))
            tmp.replace(self.out_file)
        except OSError as e:
            log.warning("Could not write stations.json: %s", e)

    # ---- alerts -----------------------------------------------------------
    def check_alerts(self, now: Optional[float] = None) -> List[Tuple[str, bool]]:
        """(text, important) for each new event: low charge, charging again, offline, back online.
        Each threshold fires once and re-arms after the unit charges 10 % above it."""
        now = now or time.time()
        t, out = self.t, []
        for u in self.units:
            m = self.mem.setdefault(u["id"], {"alerted": [], "offline_since": None, "offline_told": False})
            name = u["name"] + (" ⭐" if u["important"] else "")
            if not u["online"]:
                m["offline_since"] = m["offline_since"] or now
                if (u["important"] and not m["offline_told"]
                        and now - m["offline_since"] >= self.offline_minutes * 60):
                    m["offline_told"] = True
                    out.append((t["lost"].format(name=name, d=fmt_minutes((now - m["offline_since"]) / 60, t)), True))
                continue
            if m.get("offline_told"):
                out.append((t["found"].format(name=name, soc=_fmt_soc(u["soc"])), False))
            m["offline_since"], m["offline_told"] = None, False
            soc = u["soc"]
            if soc is None:
                continue
            levels = self.important_alerts if u["important"] else self.alerts
            m["alerted"] = [x for x in m["alerted"] if soc < x + 10]
            due = [x for x in levels if soc <= x and x not in m["alerted"]]
            if due and u["state"] != "charging":
                m["alerted"] += due
                msg = t["low"].format(name=name, soc=_fmt_soc(soc))
                if u["minutes_left"]:
                    msg += "\n" + t["low_left"].format(d=fmt_minutes(u["minutes_left"], t))
                out.append((msg, u["important"] and min(due) <= 20))
        self._save_state()
        return out

    # ---- text for Telegram --------------------------------------------------
    def text(self, now: Optional[float] = None) -> str:
        now = now or time.time()
        t = self.t
        if not self.units:
            return t["title"] + "\n\n" + (self.error or t["none"])
        lines = [t["title"], ""]
        for u in self.units:
            star = "⭐ " if u["important"] else ""
            head = f"{star}<b>{_esc(u['name'])}</b>"
            if not u["online"]:
                lines.append(f"{head} · ⚪️ {t['offline']}")
                continue
            soc = u["soc"]
            dot = "🟢" if soc is not None and soc >= 50 else "🟡" if soc is not None and soc >= 25 else "🔴"
            parts = [f"{dot} {_fmt_soc(soc)}", t[u["state"]]]
            if u["in_w"]:
                parts.append(f"⬇️ {_fmt_w(u['in_w'])}")
            if u["out_w"]:
                parts.append(f"⬆️ {_fmt_w(u['out_w'])}")
            if u["minutes_left"]:
                key = "full_in" if u["state"] == "charging" else "left"
                parts.append(t[key].format(d=fmt_minutes(u["minutes_left"], t)))
            lines.append(head)
            lines.append("    " + " · ".join(parts))
        if any(u["brand"] == "Anker" for u in self.units):
            lines += ["", f"<i>{t['anker_note']}</i>"]
        if self.error:
            lines += ["", f"⚠️ {_esc(self.error)}"]
        return "\n".join(lines)

    async def close(self) -> None:
        if self.ecoflow:
            await self.ecoflow.close()


def _fmt_soc(s: Optional[float]) -> str:
    return "—" if s is None else f"{s:.0f}%"


def _fmt_w(w: Optional[float]) -> str:
    if w is None:
        return "—"
    return f"{w / 1000:.1f} kW" if abs(w) >= 1000 else f"{w:.0f} W"


def _esc(s: str) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def _main() -> None:
    """python stations.py: check the keys in .env and print every station once."""
    from dotenv import load_dotenv
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    st = Stations(Path("."), lang=os.getenv("LANGUAGE", "uk"))
    if not st.enabled:
        print("No EcoFlow keys and no Anker login in .env.")
        return
    try:
        await st.refresh()
        import re
        print(re.sub(r"<[^>]+>", "", st.text()))
        if st.ecoflow and st._ef_quota:
            print("\nEcoFlow keys seen (for debugging):")
            for sn, (_, q) in st._ef_quota.items():
                print(" ", sn, sorted(q)[:60])
    finally:
        await st.close()


if __name__ == "__main__":
    asyncio.run(_main())
