"""⚡ "Charge now": a time-limited PRIORITY REQUEST to the existing automatic charge controller (2026-12-17).

What a tap does: the widget / Mini App / Telegram / Hub asks for 15, 30 or 60 minutes (at most 120). The bot keeps one
charge_now.json; a second request replaces (extends) it. While it is active the controller only changes its OBJECTIVE:
its fastest safe pace (the existing "hurry" pace, the boost pace in grid-limit mode) and its highest allowed grid limit
(GRID_LIMIT_KW, the owner's preset and the trip memory still cap it). It never switches to manual mode, never touches
charge_mode and never writes to the inverter itself: every write still goes through the controller with its read-back.

Every protection VETOES it: a paused bot, an inverter alarm (e.g. F56), an open grid relay, a bad frequency, a voltage
under the hard floor (150 V), the BMS allowing 0 A, battery temperature, a full battery, and stale telemetry (unknown:
nothing is forced and nothing is retried; the request just waits). Cancel or expiry removes only the request.

Status (live.json "charge_now"): requested -> active (allowed, no charging seen yet) -> confirmed (telemetry < 3 min old
shows the battery charging) | blocked (+ reason) | unknown (no fresh data) ; then expired / cancelled (kept 10 min).
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

MAX_MINUTES = 120
MIN_MINUTES = 5
DEFAULT_MINUTES = 30
CHOICES = (30, 60, 120)        # the same durations as the presets (design audit 2026-12-18 §3.5)
FRESH_S = 180                 # telemetry older than this is "unknown"
CHARGING_W = 50               # battery power below -50 W = charging (Deye sign: negative = charge)
SOURCES = ("widget", "miniapp", "telegram", "hub", "auto")
SHOW_ENDED_S = 600            # an expired / cancelled request stays visible this long

REASONS = {   # veto -> (uk, en) for every screen
    "bot_paused": ("бот на паузі", "bot paused"),
    "unknown": ("немає свіжих даних", "no fresh data"),
    "grid_off": ("світла немає", "no grid"),
    "inverter_alarm": ("інвертор у захисті (аварія, напр. F56), чекаю", "inverter in protection (alarm, e.g. F56), waiting"),
    "relay_open": ("інвертор не під'єднаний до мережі (реле розімкнене)", "inverter not connected to the grid (relay open)"),
    "frequency": ("частота мережі не 50 Гц", "grid frequency is not 50 Hz"),
    "voltage_low": ("напруга нижче безпечної", "voltage below the safe floor"),
    "bms_limit": ("BMS батареї зараз дозволяє 0 А", "the battery BMS allows 0 A now"),
    "battery_temperature": ("температура батареї поза межами", "battery temperature out of range"),
    "battery_full": ("батарея повна", "battery full"),
}


@dataclass
class Telemetry:
    """Measured values only (never settings)."""
    at: float | None
    grid_v: float | None = None
    grid_hz: float | None = None
    relay: str | None = None            # "Pull-in" / "Break" / None (not reported)
    soc: float | None = None
    batt_w: float | None = None         # negative = charging
    bms_ccl: float | None = None        # BMS charge current limit, A
    batt_temp: float | None = None
    alarm: bool = False
    grid_on: bool = True

    @classmethod
    def from_reading(cls, r, grid_on: bool = True) -> "Telemetry":
        if r is None:
            return cls(at=None)
        n = r.number
        rel = r.values.get("GridRelayStatus")
        temp = None
        for k in ("BMSTemperature", "Temperature- Battery"):
            temp = n(k)
            if temp is not None and -40 < temp < 90:
                break
            temp = None
        return cls(at=r.collected_at, grid_v=n("GridVoltageL1L2") or n("GridVoltage"), grid_hz=n("GridFrequency"),
                   relay=str(rel[0]).strip() if rel else None, soc=n("SOC"), batt_w=n("BatteryPower"),
                   bms_ccl=n("ChargeCurrentLimit"), batt_temp=temp, alarm=bool(getattr(r, "alarm", False)),
                   grid_on=grid_on)


@dataclass
class Protections:
    hard_volts: float = 150.0
    min_hz: float = 47.5
    max_hz: float = 51.5
    cold_c: float = 3.0
    hot_c: float = 45.0
    full_soc: float = 100.0


def veto(t: Telemetry, p: Protections, now: float, paused: bool = False) -> str | None:
    """A protection that blocks charging right now (the request never overrides these)."""
    if paused:
        return "bot_paused"
    if t.at is None or now - t.at > FRESH_S:
        return "unknown"
    if t.alarm:
        return "inverter_alarm"
    if not t.grid_on:
        return "grid_off"
    if t.relay is not None and t.relay.lower() in ("break", "open", "off", "disconnected"):
        return "relay_open"
    if t.grid_hz is not None and t.grid_hz > 1 and not (p.min_hz <= t.grid_hz <= p.max_hz):
        return "frequency"
    if t.grid_v is None or t.grid_v < p.hard_volts:
        return "voltage_low"
    if t.bms_ccl is not None and t.bms_ccl <= 0:
        return "bms_limit"
    if t.batt_temp is not None and not (p.cold_c <= t.batt_temp <= p.hot_c):
        return "battery_temperature"
    if t.soc is not None and t.soc >= p.full_soc:
        return "battery_full"
    return None


@dataclass
class Request:
    id: str
    created: float
    expires: float
    source: str
    minutes: int = DEFAULT_MINUTES
    status: str = "requested"
    reason: str | None = None
    since: float | None = None          # when the current status began
    ended: float | None = None          # expired / cancelled at


class ChargeNow:
    """Owns only charge_now.json. The controller reads objective(); nothing here writes to the inverter."""

    def __init__(self, path, clock=time.time):
        self.path, self.clock = Path(path), clock
        self.events: list[dict] = []        # the bot drains these into its history / log

    # ---- the file ---------------------------------------------------------------------------------
    def load(self) -> Request | None:
        try:
            d = json.loads(self.path.read_text())
            return Request(**{k: d[k] for k in Request.__dataclass_fields__ if k in d})
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def _save(self, r: Request | None) -> None:
        if r is None:
            self.path.unlink(missing_ok=True)
            return
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(r)))
        tmp.replace(self.path)

    def _event(self, kind: str, r: Request | None, **kw) -> None:
        self.events.append({"at": self.clock(), "kind": kind, "id": r.id if r else None,
                            "source": r.source if r else None, **kw})

    def drain(self) -> list[dict]:
        ev, self.events = self.events, []
        return ev

    # ---- owner actions ------------------------------------------------------------------------------
    @staticmethod
    def clamp(minutes) -> int:
        try:
            m = int(float(minutes))
        except (TypeError, ValueError):
            m = DEFAULT_MINUTES
        return max(MIN_MINUTES, min(MAX_MINUTES, m))

    def request(self, rid: str, minutes=DEFAULT_MINUTES, source: str = "widget") -> Request:
        minutes = self.clamp(minutes)
        source = source if source in SOURCES else "widget"
        now = self.clock()
        r = Request(str(rid), now, now + minutes * 60, source, minutes, since=now)
        self._save(r)                                  # a second tap replaces (extends) the first
        self._event("requested", r, minutes=minutes)
        return r

    def cancel(self, rid: str | None = None, source: str = "widget", why: str = "cancelled") -> bool:
        r = self.load()
        if not r or r.ended or (rid and r.id != rid):
            return False
        r.status, r.reason, r.ended, r.since = "cancelled", why, self.clock(), self.clock()
        self._save(r)                                  # only the request ends: no restore, no write
        self._event("cancelled", r, by=source, why=why)
        return True

    # ---- controller side ------------------------------------------------------------------------------
    def objective(self, t: Telemetry, p: Protections, paused: bool = False) -> dict:
        """What the automatic controller should aim for on this tick, plus the status to show.
        priority=True only lets the controller use its fastest SAFE pace and its top allowed grid limit;
        every protection still applies inside the controller as well."""
        now = self.clock()
        r = self.load()
        if r is None:
            return {"priority": False, "status": None}
        if r.ended:
            if now - r.ended > SHOW_ENDED_S:
                self._save(None)
            return {"priority": False, "status": r.status}
        if now >= r.expires:
            r.status, r.reason, r.ended, r.since = "expired", None, now, now
            self._save(r)
            self._event("expired", r)
            return {"priority": False, "status": "expired"}
        why = veto(t, p, now, paused)
        if why == "unknown":
            status = "unknown"                         # don't force, don't retry: wait for fresh data
        elif why:
            status = "blocked"
        elif t.batt_w is not None and t.batt_w < -CHARGING_W:
            status = "confirmed"
        else:
            status = "active"
        if status != r.status or why != r.reason:
            r.status, r.reason, r.since = status, why, now
            self._save(r)
            self._event("status", r, status=status, reason=why)
        return {"priority": why is None, "status": status, "expires": r.expires, "reason": why}

    def live(self, lang: str = "uk", t: Telemetry | None = None) -> dict | None:
        """The block for live.json (and the widget / Mini App / Telegram / Hub)."""
        r = self.load()
        if r is None:
            return None
        now = self.clock()
        uk = lang == "uk"
        reason_text = REASONS.get(r.reason or "", (r.reason, r.reason))[0 if uk else 1] if r.reason else None
        d = {"id": r.id, "status": r.status, "reason": r.reason, "reason_text": reason_text, "source": r.source,
             "minutes": r.minutes, "created": r.created, "expires": r.expires, "since": r.since, "ended": r.ended,
             "remaining_s": max(0, int(r.expires - now)) if not r.ended else 0, "active": not r.ended,
             "text": status_text(r, now, uk, t)}
        if t is not None and t.at is not None:
            d["telemetry_age_s"] = int(now - t.at)
            d["batt_w"] = t.batt_w
        return d


def status_text(r: Request, now: float, uk: bool = True, t: Telemetry | None = None) -> str:
    left = max(0, int((r.expires - now) // 60))
    if r.status == "requested":
        return "Запускаю заряд…" if uk else "Starting the charge…"
    if r.status == "active":
        return (f"Заряд увімкнено · ще {left} хв" if uk else f"Charge on · {left} min left")
    if r.status == "confirmed":
        kw = f"{abs(t.batt_w) / 1000:.1f}" if t and t.batt_w else None
        if kw and uk:
            kw = kw.replace(".", ",")                           # decimal comma in Ukrainian copy (design audit #2)
        age = int((now - t.at) / 60) if t and t.at else None
        what = (f"Заряджається {kw} кВт" if uk else f"Charging {kw} kW") if kw else ("Заряджається" if uk else "Charging")
        tail = ((" · дані щойно" if uk else " · data just now") if age == 0 else
                (f" · дані {age} хв тому" if uk else f" · data {age} min ago")) if kw and age is not None and age >= 0 else ""
        return (f"{what} · ще {left} хв{tail}" if uk else f"{what} · {left} min left{tail}")
    if r.status == "blocked":
        why = REASONS.get(r.reason or "", (r.reason or "?", r.reason or "?"))[0 if uk else 1]
        return (f"Заряд чекає: {why}" if uk else f"Charge waiting: {why}")
    if r.status == "unknown":
        return "Невідомо: немає свіжих даних" if uk else "Unknown: no fresh data"
    if r.status == "expired":
        return "Заряд завершено" if uk else "Charge finished"
    if r.status == "cancelled" and r.reason == "target":       # a 🎛 target preset reached its SOC
        return "Ціль досягнута ✓" if uk else "Target reached ✓"
    if r.status == "cancelled":
        return "Заряд скасовано" if uk else "Charge cancelled"
    return r.status
