"""Air-raid alerts with their cause. Sources, tried in order until one answers:
1. alerts.in.ua (token by request: https://alerts.in.ua/api-request): city/raion level and the threat type.
2. Ukraine Alarm, the official alert system's API (key by request: https://api.ukrainealarm.com/).
3. ubilling.net.ua public relay: no key, oblast level only, no threat type.
The first one that answers wins; if it fails the next one takes over, so alerts keep coming.

The reason (what is flying) comes from NEPTUN (https://neptun.in.ua/developers, free, no key):
live threat tracks with type and position. It is an aggregator, not an official source, so it
never turns an alert on or off; it only fills in the threat type and what is near Dnipro.
Its terms ask for a visible credit: NEPTUN_CREDIT goes next to the data everywhere it is shown."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

import math

import httpx

API = "https://api.alerts.in.ua/v1/alerts/active.json"
UA_ALARM_API = "https://api.ukrainealarm.com/api/v3/alerts"
UBILLING_API = "https://ubilling.net.ua/aerialalerts/"
UA_ALARM_TYPES = {"AIR": "air_raid", "ARTILLERY": "artillery_shelling", "URBAN_FIGHTS": "urban_fights",
                  "CHEMICAL": "chemical", "NUCLEAR": "nuclear"}
# alerts.in.ua oblast uid -> oblast title (ubilling keys states by title)
OBLASTS = {"3": "Хмельницька область", "4": "Вінницька область", "5": "Рівненська область", "8": "Волинська область",
           "9": "Дніпропетровська область", "10": "Житомирська область", "11": "Закарпатська область",
           "12": "Запорізька область", "13": "Івано-Франківська область", "14": "Київська область",
           "15": "Кіровоградська область", "16": "Луганська область", "17": "Миколаївська область",
           "18": "Одеська область", "19": "Полтавська область", "20": "Сумська область", "21": "Тернопільська область",
           "22": "Харківська область", "23": "Херсонська область", "24": "Черкаська область",
           "25": "Чернігівська область", "26": "Чернівецька область", "27": "Львівська область",
           "28": "Донецька область", "31": "м. Київ"}
NEPTUN_API = "https://neptun.in.ua/api/v1/threats"
NEPTUN_CREDIT = {"uk": "Причина: NEPTUN (neptun.in.ua), не офіційне джерело",
                 "en": "Reason: NEPTUN (neptun.in.ua), not an official source"}
NEPTUN_TYPES = {"uav": "drones", "recon": "recon_drones", "missile": "cruise_missiles",
                "ballistic": "ballistic_missiles", "kab": "guided_aerial_bombs", "mig31k": "mig31k_departure",
                "unknown": "unknown"}
SOURCE_NAMES = {"alerts.in.ua": "alerts.in.ua", "ukrainealarm": "Ukraine Alarm", "ubilling": "ubilling (резерв)"}

THREATS_UK = {
    "drones": "ударні дрони (шахеди)",
    "ballistic_missiles": "балістичні ракети",
    "cruise_missiles": "крилаті ракети",
    "unspecified_missiles": "ракети",
    "guided_aerial_bombs": "керовані авіабомби (КАБ)",
    "strategic_aircraft_activity": "активність стратегічної авіації",
    "tactic_aircraft_activity": "активність тактичної авіації",
    "mig31k_departure": "зліт МіГ-31К (кинджали)",
    "air_defense": "робота ППО",
    "recon_drones": "розвідувальні дрони",
    "unknown": "невідома загроза",
}
THREATS_EN = {
    "drones": "attack drones (Shahed)",
    "ballistic_missiles": "ballistic missiles",
    "cruise_missiles": "cruise missiles",
    "unspecified_missiles": "missiles",
    "guided_aerial_bombs": "guided bombs (KAB)",
    "strategic_aircraft_activity": "strategic aviation activity",
    "tactic_aircraft_activity": "tactical aviation activity",
    "mig31k_departure": "MiG-31K takeoff (Kinzhal)",
    "air_defense": "air defence at work",
    "recon_drones": "recon drones",
    "unknown": "unknown threat",
}
ICONS = {"drones": "🛩", "ballistic_missiles": "🚀", "cruise_missiles": "🚀", "unspecified_missiles": "🚀",
         "guided_aerial_bombs": "💣", "mig31k_departure": "✈️", "strategic_aircraft_activity": "✈️",
         "tactic_aircraft_activity": "✈️", "air_defense": "🎯", "recon_drones": "🛸"}
ALERT_TYPES_UK = {"air_raid": "Повітряна тривога", "artillery_shelling": "Загроза артобстрілу",
                  "urban_fights": "Загроза вуличних боїв", "chemical": "Хімічна загроза", "nuclear": "Радіаційна загроза"}
ALERT_TYPES_EN = {"air_raid": "Air raid alert", "artillery_shelling": "Artillery shelling threat",
                  "urban_fights": "Street fighting threat", "chemical": "Chemical threat", "nuclear": "Nuclear threat"}


@dataclass
class AirState:
    active: bool = False
    since: float | None = None
    place: str = ""                      # most local title that has the alert, e.g. "м. Дніпро"
    kinds: list[str] = field(default_factory=list)      # alert types: air_raid, ...
    threats: list[str] = field(default_factory=list)    # threat types: drones, ...
    level: str | None = None             # red / yellow
    checked: float | None = None
    error: str | None = None
    source: str = ""                     # which source answered
    threat_source: str = ""              # "" (the alert source itself) or "neptun"
    nearby: list[dict] = field(default_factory=list)    # NEPTUN tracks near us: {type, text, km}

    def as_dict(self) -> dict:
        return {"active": self.active, "since": self.since, "place": self.place, "kinds": self.kinds,
                "threats": self.threats, "level": self.level, "checked": self.checked, "error": self.error,
                "source": self.source, "threat_source": self.threat_source, "nearby": self.nearby}


@dataclass
class NeptunView:
    """What NEPTUN says about our oblast right now."""
    types: list[str] = field(default_factory=list)      # our threat keys, most serious first
    nearby: list[dict] = field(default_factory=list)    # closest tracks: {type, text, km, heading}
    checked: float | None = None


SERIOUS = ["ballistic_missiles", "mig31k_departure", "cruise_missiles", "guided_aerial_bombs", "drones",
           "recon_drones", "unknown"]


def km_between(lat1, lon1, lat2, lon2) -> float:
    r = math.radians
    a = math.sin(r(lat2 - lat1) / 2) ** 2 + math.cos(r(lat1)) * math.cos(r(lat2)) * math.sin(r(lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(min(1.0, a)))


def summarize_neptun(threats: list[dict], oblast: str, lat: float, lon: float, now: float,
                     radius_km: float = 80, max_age_s: float = 1800) -> NeptunView:
    """Active tracks in our oblast (or within radius_km of us, e.g. just over the oblast border).
    advisory records (an observation, not a reason to take cover) and stale/resolved ones are skipped;
    areaOnly records count for the oblast but have no real position, so they get no distance."""
    v = NeptunView(checked=now)
    stem = oblast.lower()[:10]
    found, near = set(), []
    for t in threats or []:
        if not isinstance(t, dict) or t.get("advisory") or t.get("status", "active") != "active":
            continue
        upd = _ts(t.get("updatedAt"))
        if upd and now - upd > max_age_s:
            continue
        kind = NEPTUN_TYPES.get(str(t.get("type") or "unknown"), "unknown")
        in_oblast = stem and stem in str(t.get("region") or "").lower()
        km = None
        if not t.get("areaOnly") and isinstance(t.get("lat"), (int, float)) and isinstance(t.get("lon"), (int, float)):
            km = km_between(lat, lon, t["lat"], t["lon"])
        if not in_oblast and (km is None or km > radius_km):
            continue
        found.add(kind)
        if km is not None:
            text = str(t.get("explanationShort") or t.get("title") or "")[:120]
            near.append({"type": kind, "text": text, "km": round(km), "heading": t.get("heading")})
    v.types = [k for k in SERIOUS if k in found]
    v.nearby = sorted(near, key=lambda x: x["km"])[:3]
    return v


class Neptun:
    def __init__(self, oblast: str, lat: float, lon: float, min_interval_s: float = 15):
        self.oblast, self.lat, self.lon = oblast, lat, lon
        self.min_interval_s = max(5.0, min_interval_s)   # NEPTUN asks for no more than one call per 5 s
        self.view = NeptunView()
        self.client: httpx.AsyncClient | None = None
        self.error: str | None = None
        self._last = 0.0
        self._fails = 0

    async def fetch(self, now: float) -> NeptunView:
        backoff = min(600, self.min_interval_s * 2 ** min(self._fails, 6)) if self._fails else self.min_interval_s
        if now - self._last < backoff:
            return self.view
        self._last = now
        try:
            if self.client is not None:
                r = await self.client.get(NEPTUN_API, timeout=10)
            else:
                async with httpx.AsyncClient(timeout=10) as c:
                    r = await c.get(NEPTUN_API)
            r.raise_for_status()
            data = r.json()
            self.view = summarize_neptun(data.get("threats") if isinstance(data, dict) else [],
                                         self.oblast, self.lat, self.lon, now)
            self._fails, self.error = 0, None
        except Exception as e:
            self._fails += 1
            self.error = str(e)[:200]
            if self.view.checked and now - self.view.checked > 600:   # don't show a reason older than 10 min
                self.view = NeptunView()
        return self.view


def _ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def relevant(alert: dict, oblast_uid: str, place: str) -> bool:
    """Our oblast as a whole, or the raion/hromada/city whose title contains our place
    (e.g. 'Дніпро' matches 'м. Дніпро', 'Дніпровський район', 'Дніпровська територіальна громада')."""
    if str(alert.get("location_oblast_uid")) != str(oblast_uid):
        return False
    if alert.get("location_type") == "oblast":
        return True
    stem = place.lower()[:5]
    return bool(stem) and any(stem in str(alert.get(k) or "").lower() for k in ("location_title", "location_raion"))


def summarize(alerts: list[dict], oblast_uid: str, place: str, now: float) -> AirState:
    mine = [a for a in alerts if not a.get("finished_at") and relevant(a, oblast_uid, place)]
    st = AirState(checked=now)
    if not mine:
        return st
    st.active = True
    order = {"city": 0, "hromada": 1, "raion": 2, "oblast": 3}
    mine.sort(key=lambda a: order.get(a.get("location_type"), 9))
    st.place = mine[0].get("location_title") or ""
    st.since = min((_ts(a.get("started_at")) or now) for a in mine)
    st.kinds = sorted({a.get("alert_type") or "air_raid" for a in mine})
    threats = []
    for a in mine:
        for t in a.get("threats") or []:
            tt = t.get("threat_type") or "unknown"
            if tt not in threats:
                threats.append(tt)
    st.threats = threats
    levels = {a.get("alert_level") for a in mine}
    st.level = "red" if "red" in levels else "yellow" if "yellow" in levels else None
    return st


def summarize_ukrainealarm(regions: list[dict], region_ids: set[str], now: float) -> AirState:
    """Ukraine Alarm /api/v3/alerts: [{regionId, regionName, regionType, activeAlerts:[{type, lastUpdate}]}]."""
    mine = [r for r in regions if str(r.get("regionId")) in region_ids and r.get("activeAlerts")]
    st = AirState(checked=now)
    if not mine:
        return st
    st.active = True
    order = {"Community": 0, "District": 1, "State": 2}
    mine.sort(key=lambda r: order.get(r.get("regionType"), 9))
    st.place = mine[0].get("regionName") or ""
    alerts = [a for r in mine for a in r.get("activeAlerts") or []]
    st.since = min((_ts(a.get("lastUpdate")) or now) for a in alerts) if alerts else now
    st.kinds = sorted({UA_ALARM_TYPES.get(a.get("type"), "air_raid") for a in alerts}) or ["air_raid"]
    return st


def summarize_ubilling(data: dict, oblast: str, tz, now: float) -> AirState:
    """ubilling: {"states": {"Дніпропетровська область": {"alertnow": true, "changed": "2026-12-12 12:07:21"}}}."""
    st = AirState(checked=now)
    row = (data.get("states") or {}).get(oblast)
    if row is None:
        raise RuntimeError(f"ubilling: no {oblast}")
    if not row.get("alertnow"):
        return st
    st.active, st.place, st.kinds = True, oblast, ["air_raid"]
    try:
        st.since = datetime.fromisoformat(row.get("changed")).replace(tzinfo=tz).timestamp()
    except (TypeError, ValueError):
        st.since = now
    return st


class AirAlerts:
    def __init__(self, token: str = "", oblast_uid: str = "9", place: str = "Дніпро", ua_alarm_key: str = "",
                 ua_alarm_regions: str = "", free_source: bool = True, tz=None):
        self.token, self.oblast_uid, self.place = token, oblast_uid, place
        self.ua_alarm_key = ua_alarm_key
        self.ua_alarm_regions = {x.strip() for x in (ua_alarm_regions or oblast_uid).split(",") if x.strip()}
        self.free_source, self.tz = free_source, tz
        self.state = AirState()
        self._last_modified: str | None = None
        self._cached: list[dict] = []
        self.errors: dict[str, str] = {}
        self.client: httpx.AsyncClient | None = None   # the bot's shared client; a fresh one if not set

    async def _get(self, url: str, **kw) -> httpx.Response:
        if self.client is not None:
            return await self.client.get(url, timeout=15, **kw)
        async with httpx.AsyncClient(timeout=15) as c:
            return await c.get(url, **kw)

    @property
    def sources(self) -> list[str]:
        out = []
        if self.token:
            out.append("alerts.in.ua")
        if self.ua_alarm_key:
            out.append("ukrainealarm")
        if self.free_source and self.oblast_uid in OBLASTS:
            out.append("ubilling")
        return out

    async def fetch(self, now: float) -> AirState:
        last = None
        for name in self.sources:
            try:
                st = await getattr(self, "_fetch_" + name.replace(".", "_"))(now)
                st.source = name
                self.errors.pop(name, None)
                return st
            except Exception as e:
                self.errors[name] = str(e)[:200]
                last = e
        raise last or RuntimeError("no air alert source")

    async def _fetch_alerts_in_ua(self, now: float) -> AirState:
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        if self._last_modified:
            headers["If-Modified-Since"] = self._last_modified
        r = await self._get(API, headers=headers)
        if r.status_code == 304:
            alerts = self._cached
        elif r.status_code == 200:
            self._last_modified = r.headers.get("Last-Modified")
            alerts = self._cached = r.json().get("alerts") or []
        else:
            raise RuntimeError(f"alerts.in.ua HTTP {r.status_code}")
        return summarize(alerts, self.oblast_uid, self.place, now)

    async def _fetch_ukrainealarm(self, now: float) -> AirState:
        r = await self._get(UA_ALARM_API, headers={"Authorization": self.ua_alarm_key, "Accept": "application/json"})
        if r.status_code != 200:
            raise RuntimeError(f"Ukraine Alarm HTTP {r.status_code}")
        return summarize_ukrainealarm(r.json(), self.ua_alarm_regions, now)

    async def _fetch_ubilling(self, now: float) -> AirState:
        r = await self._get(UBILLING_API, headers={"User-Agent": "deye-grid-bot"})
        if r.status_code != 200:
            raise RuntimeError(f"ubilling HTTP {r.status_code}")
        return summarize_ubilling(r.json(), OBLASTS[self.oblast_uid], self.tz, now)


def threat_text(threats: list[str], lang: str) -> str:
    names = THREATS_UK if lang == "uk" else THREATS_EN
    return ", ".join(f"{ICONS.get(t, '⚠️')} {names.get(t, t)}" for t in threats)


def kind_text(kinds: list[str], lang: str) -> str:
    names = ALERT_TYPES_UK if lang == "uk" else ALERT_TYPES_EN
    return " · ".join(names.get(k, k) for k in kinds) or names["air_raid"]
