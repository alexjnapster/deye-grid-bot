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

import json
import logging
import math
import os
import time

import httpx

API = "https://api.alerts.in.ua/v1/alerts/active.json"
# Alert history of one location (own limit: 2 requests a minute; we ask once in 3 hours). Global: 8-10 a minute per IP.
HISTORY_API = "https://api.alerts.in.ua/v1/regions/{uid}/alerts/month_ago.json"
HISTORY_EVERY = 3 * 3600
# A red alert that ends and comes back within this time is one alert (7-day replay, Dec 2026: 8 such flickers of
# 2-3 min, each a needless all-clear + new alert pair). The cost: the all-clear comes this much later.
END_GRACE_S = 180
# Cross-check: ubilling (free) at most this often, and only while alerts.in.ua has no record for the whole oblast.
CROSS_CHECK_EVERY = 60
CROSS_CHECK_AFTER_S = 180              # ubilling must be on this long before alerts.in.ua is called suspect
AIR_STALE_S = 180                      # alert data older than this is called stale on every screen
STATE_MAX_AGE_S = 6 * 3600             # a saved alert older than this is not restored after a restart
# What screens show when the main source can't be trusted: neutral, no source names (owner 2026-12-18).
# The reason, with the source's name, stays in AirAlerts.errors and the log.
MISMATCH_UK = "дані тривог можуть бути неповні"
NEUTRAL_FAIL_UK = "не вдалося оновити дані тривог"
log = logging.getLogger("airalert")


class AirSuspect(RuntimeError):
    """The source answered, but its data can't be trusted (format drift, disagrees with the backup):
    the next source is used and the reason stays visible on the state."""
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
NEPTUN_ALERTS_API = "https://neptun.in.ua/api/v1/alerts"   # official alerts by raion/oblast: {raions, oblasts}
# NEPTUN's API terms (§3, neptun.in.ua/api-terms) ask for a visible link to NEPTUN next to its data. The owner chose
# (2026-12-18, decision card) to show it in Settings → About only, not on alert screens or in Telegram.
NEPTUN_LINK = "https://neptun.in.ua/"
NEPTUN_CREDIT = {"uk": "Дані: NEPTUN (неофіційно)",
                 "en": "Data: NEPTUN (unofficial)"}
NEPTUN_TYPES = {"uav": "drones", "recon": "recon_drones", "fpv": "fpv_drones", "missile": "cruise_missiles",
                "ballistic": "ballistic_missiles", "kab": "guided_aerial_bombs", "mig31k": "mig31k_departure",
                "unknown": "unknown"}
SOURCE_NAMES = {"alerts.in.ua": "alerts.in.ua", "ukrainealarm": "Ukraine Alarm", "ubilling": "ubilling (резерв)"}

def humanize_threat(code: str, lang: str) -> str:
    """A threat type no map knows yet, said as words, never as snake_case: «загроза: some new type»."""
    words = " ".join(str(code or "").replace("_", " ").replace("-", " ").split()).lower()
    if not words or words == "unknown":
        return "невідома загроза" if lang == "uk" else "unknown threat"
    return ("загроза: " if lang == "uk" else "threat: ") + words


class _ThreatNames(dict):
    """A threat map whose .get() never returns a raw code: callers write names.get(code, code)
    (bot.py too), so an unknown code becomes humanize_threat() instead of «unspecified_missiles»."""
    def __init__(self, lang: str, *a, **kw):
        super().__init__(*a, **kw)
        self.lang = lang

    def get(self, key, default=None):  # noqa: D401 - the default is ignored on purpose (it is the raw code)
        if key in self:
            return self[key]
        return humanize_threat(key, self.lang)


# Every threat_type alerts.in.ua documents (devs.alerts.in.ua), what the server saw (unspecified_missiles,
# Dec 2026), and the short codes of other sources (NEPTUN, the widget, the Mac app) so no screen shows a raw code.
THREATS_UK = _ThreatNames("uk", {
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
    "fpv_drones": "FPV-дрони",
    "unknown": "невідома загроза",
    # aliases: other sources' and older codes
    "shahed": "ударні дрони (шахеди)", "shaheds": "ударні дрони (шахеди)", "uav": "ударні дрони (шахеди)",
    "missiles": "ракети", "missile": "ракети", "rockets": "ракети",
    "ballistic": "балістичні ракети", "ballistic_missile": "балістичні ракети",
    "cruise": "крилаті ракети", "cruise_missile": "крилаті ракети",
    "kab": "керовані авіабомби (КАБ)", "kabs": "керовані авіабомби (КАБ)", "guided_bombs": "керовані авіабомби (КАБ)",
    "aviation": "активність авіації", "aircraft_activity": "активність авіації", "mig31k": "зліт МіГ-31К (кинджали)",
    "recon": "розвідувальні дрони", "artillery": "артобстріл", "artillery_shelling": "артобстріл",
})
THREATS_EN = _ThreatNames("en", {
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
    "fpv_drones": "FPV drones",
    "unknown": "unknown threat",
    "shahed": "attack drones (Shahed)", "shaheds": "attack drones (Shahed)", "uav": "attack drones (Shahed)",
    "missiles": "missiles", "missile": "missiles", "rockets": "missiles",
    "ballistic": "ballistic missiles", "ballistic_missile": "ballistic missiles",
    "cruise": "cruise missiles", "cruise_missile": "cruise missiles",
    "kab": "guided bombs (KAB)", "kabs": "guided bombs (KAB)", "guided_bombs": "guided bombs (KAB)",
    "aviation": "aviation activity", "aircraft_activity": "aviation activity", "mig31k": "MiG-31K takeoff (Kinzhal)",
    "recon": "recon drones", "artillery": "artillery shelling", "artillery_shelling": "artillery shelling",
})


def threat_name(code: str, lang: str) -> str:
    """One threat type in the reader's language; an unknown one humanised, never the raw code."""
    return (THREATS_UK if lang == "uk" else THREATS_EN).get(code)
ICONS = {"fpv_drones": "🛸", "drones": "🛩", "ballistic_missiles": "🚀", "cruise_missiles": "🚀", "unspecified_missiles": "🚀",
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
    level: str | None = None             # "red" (a declared alert: active) / "yellow" (possible threat only) / None
    checked: float | None = None
    error: str | None = None
    source: str = ""                     # which source answered
    threat_source: str = ""              # "" (the alert source itself) or "neptun"
    nearby: list[dict] = field(default_factory=list)    # NEPTUN tracks near us: {type, text, km}
    # alerts.in.ua yellow level (user 2026-12-15): a possible threat, never a declared alert. Only while no red one:
    # {"place", "since", "kinds", "threats"}. Same rule as the church kiosks (alert-state.js).
    warn: dict | None = None
    # everything else alerts.in.ua tells (2026-12-15 audit, devs.alerts.in.ua):
    areas: list[dict] = field(default_factory=list)       # each active record for us: {title, type, level, kind, since, uid}
    threat_items: list[dict] = field(default_factory=list)  # {type, level, since, text (source_message)}
    notes: str = ""                      # the alert's notes («За повідомленням голови ОВА»)
    # when a red alert really ended: the moment the source first said so, before the END_GRACE_S hold.
    # Set only on the check that reports the end; the all-clear's time and duration use it.
    ended: float | None = None
    tracks: int = 0                      # NEPTUN: active tracks in our oblast / near us
    inbound: dict | None = None          # NEPTUN: nearest track heading at us {type, name, km, eta_min, ...}
    updated: float | None = None         # newest updated_at of our records
    history: dict | None = None          # month history summary, see history_summary()

    def as_dict(self) -> dict:
        return {"active": self.active, "since": self.since, "place": self.place, "kinds": self.kinds,
                "threats": self.threats, "level": self.level, "checked": self.checked, "error": self.error,
                "source": self.source, "threat_source": self.threat_source, "nearby": self.nearby, "warn": self.warn,
                "areas": self.areas, "threat_items": self.threat_items, "notes": self.notes, "updated": self.updated,
                "history": self.history, "tracks": self.tracks, "inbound": self.inbound}


@dataclass
class NeptunView:
    """What NEPTUN says about our oblast right now."""
    types: list[str] = field(default_factory=list)      # our threat keys, most serious first
    nearby: list[dict] = field(default_factory=list)    # closest tracks: {type, text, km, heading, toward, eta_min, count}
    checked: float | None = None
    tracks: int = 0                      # active tracks in our oblast or within the radius
    inbound: dict | None = None          # the nearest track heading at us: {type, name, km, eta_min, speed_basis, count}


def bearing_deg(lat1, lon1, lat2, lon2) -> float:
    """Initial bearing from point 1 to point 2, degrees from north."""
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360) % 360


def track_speed(t: dict) -> tuple[float | None, str]:
    """km/h and how it was known: NEPTUN's velocity, else its trail (last points at least a minute apart)."""
    v = t.get("velocity")
    if isinstance(v, dict) and isinstance(v.get("speedKmh"), (int, float)) and v["speedKmh"] > 0:
        return float(v["speedKmh"]), "velocity"
    tr = [p for p in (t.get("trail") or []) if isinstance(p, dict) and isinstance(p.get("lat"), (int, float))
          and isinstance(p.get("lon"), (int, float)) and _ts(p.get("t"))]
    if len(tr) >= 2:
        b = tr[-1]
        for a in reversed(tr[:-1]):
            dt = _ts(b["t"]) - _ts(a["t"])
            if dt >= 60:
                kmh = km_between(a["lat"], a["lon"], b["lat"], b["lon"]) / (dt / 3600)
                return (kmh, "trail") if 5 <= kmh <= 3000 else (None, "")
    return None, ""


SERIOUS = ["ballistic_missiles", "mig31k_departure", "cruise_missiles", "guided_aerial_bombs", "drones",
           "recon_drones", "fpv_drones", "unknown"]
# Typical speeds (km/h) for an ETA when a track has neither velocity nor a usable trail: shown as «≈».
TYPICAL_KMH = {"drones": 170, "recon_drones": 120, "cruise_missiles": 750, "fpv_drones": 80}
# «На нас»: on its heading the track passes within this of the city centre (the city is ~15 km across).
# A fixed ±30° let a track 80 km out «aim at us» while missing by 40 km (live check 2026-12-18).
TOWARD_PASS_KM = 20


def km_between(lat1, lon1, lat2, lon2) -> float:
    r = math.radians
    a = math.sin(r(lat2 - lat1) / 2) ** 2 + math.cos(r(lat1)) * math.cos(r(lat2)) * math.sin(r(lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(min(1.0, a)))


def summarize_neptun(threats: list[dict], oblast: str, lat: float, lon: float, now: float,
                     radius_km: float = 80, max_age_s: float = 1800, inbound_km: float = 300) -> NeptunView:
    """Active tracks in our oblast (or within radius_km of us, e.g. just over the oblast border).
    advisory records (an observation, not a reason to take cover) and stale/resolved ones are skipped;
    areaOnly records count for the oblast but have no real position, so they get no distance, heading or ETA.
    inbound: the nearest positioned track within inbound_km whose heading passes within TOWARD_PASS_KM of us, with an ETA
    from NEPTUN's velocity, its trail, or the type's typical speed (ballistic and KAB: no ETA, too fast/too short)."""
    v = NeptunView(checked=now)
    stem = oblast.lower()[:10]
    found, near, inbound = set(), [], []
    for t in threats or []:
        if not isinstance(t, dict) or t.get("advisory") or t.get("status", "active") != "active":
            continue
        upd = _ts(t.get("updatedAt"))
        if upd and now - upd > max_age_s:
            continue
        kind = NEPTUN_TYPES.get(str(t.get("type") or "unknown"), "unknown")
        in_obl = stem and stem in str(t.get("region") or "").lower()
        km = None
        if not t.get("areaOnly") and isinstance(t.get("lat"), (int, float)) and isinstance(t.get("lon"), (int, float)):
            km = km_between(lat, lon, t["lat"], t["lon"])
        toward, eta, basis = False, None, ""
        hd = t.get("heading")
        if km is not None and isinstance(hd, (int, float)) and km > 1:
            to_us = bearing_deg(t["lat"], t["lon"], lat, lon)
            off = abs((hd - to_us + 180) % 360 - 180)            # degrees off the line to us
            toward = off < 90 and km * math.sin(math.radians(off)) <= TOWARD_PASS_KM
            if toward and km <= inbound_km:
                spd, basis = track_speed(t)
                if spd is None and kind in TYPICAL_KMH:
                    spd, basis = TYPICAL_KMH[kind], "typical"
                eta = round(km / spd * 60) if spd else None
        cnt = t.get("count") if isinstance(t.get("count"), int) and t.get("count") > 0 else None
        if toward and km is not None and km <= inbound_km:
            inbound.append({"type": kind, "name": threat_name(kind, "uk"), "km": round(km), "eta_min": eta,
                            "speed_basis": basis, "count": cnt, "confirmed": t.get("lifecycle") == "confirmed"})
        if not in_obl and (km is None or km > radius_km):
            continue
        found.add(kind)
        v.tracks += 1
        if km is not None:
            text = str(t.get("explanationShort") or t.get("title") or "")[:120]
            near.append({"type": kind, "text": text, "km": round(km), "heading": hd, "toward": toward,
                         "eta_min": eta, "count": cnt})
    v.types = [k for k in SERIOUS if k in found]
    v.nearby = sorted(near, key=lambda x: x["km"])[:3]
    v.inbound = min(inbound, key=lambda x: x["km"]) if inbound else None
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


def in_oblast(alert: dict, oblast_uid: str) -> bool:
    """alerts.in.ua puts the location's own uid in location_oblast_uid (м. Дніпро: 332, Дніпровський район: 44),
    so the oblast id alone matched nothing from Dec 2026; the oblast title still names it."""
    return (str(alert.get("location_oblast_uid")) == str(oblast_uid)
            or (OBLASTS.get(str(oblast_uid)) is not None
                and str(alert.get("location_oblast") or "").strip() == OBLASTS[str(oblast_uid)]))


def check_format(alerts: list) -> None:
    """Raise AirSuspect when active.json has alerts but not the fields every match depends on."""
    recs = [a for a in alerts if isinstance(a, dict)]
    if not alerts:
        return
    if not recs:
        raise AirSuspect("alerts.in.ua: змінився формат даних (записи не є об'єктами)")
    if not any(("location_oblast" in a or "location_oblast_uid" in a) for a in recs):
        raise AirSuspect("alerts.in.ua: змінився формат даних (немає location_oblast)")
    if not any(("location_title" in a and "started_at" in a) for a in recs):
        raise AirSuspect("alerts.in.ua: змінився формат даних (немає location_title/started_at)")


def relevant(alert: dict, oblast_uid: str, place: str) -> bool:
    """Our oblast as a whole, or the raion/hromada/city whose title contains our place
    (e.g. 'Дніпро' matches 'м. Дніпро', 'Дніпровський район', 'Дніпровська територіальна громада')."""
    if not in_oblast(alert, oblast_uid):
        return False
    if alert.get("location_type") == "oblast":
        return True
    stem = place.lower()[:5]
    return bool(stem) and any(stem in str(alert.get(k) or "").lower() for k in ("location_title", "location_raion"))


def is_yellow(a: dict) -> bool:
    """Yellow = possible threat. A missing or unknown level counts as red: an alert (the kiosk rule)."""
    return str(a.get("alert_level") or "").lower() == "yellow"


def _threats(alerts: list[dict], red: bool) -> list[str]:
    out = []
    for a in alerts:
        for t in a.get("threats") or []:
            if not isinstance(t, dict):
                continue
            if red and str(t.get("level") or t.get("alert_level") or "").lower() == "yellow":
                continue                       # a yellow threat is not the reason of a red alert
            tt = t.get("threat_type") or t.get("type") or "unknown"
            if tt not in out:
                out.append(tt)
    return out


def _threat_items(alerts: list[dict]) -> list[dict]:
    out, seen = [], set()
    for a in alerts:
        for t in a.get("threats") or []:
            if not isinstance(t, dict):
                continue
            key = t.get("id") or (t.get("threat_type"), t.get("level"), t.get("started_at"))
            if key in seen:
                continue
            seen.add(key)
            lv = str(t.get("level") or a.get("alert_level") or "red").lower()
            tt = t.get("threat_type") or t.get("type") or "unknown"
            # name / name_en: the label every screen shows when the source gave no text of its own
            out.append({"type": tt, "name": threat_name(tt, "uk"), "name_en": threat_name(tt, "en"),
                        "level": "yellow" if lv == "yellow" else "red", "since": _ts(t.get("started_at")),
                        "text": str(t.get("source_message") or "")[:200]})
    out.sort(key=lambda x: (x["level"] != "red", x["since"] or 0))
    return out


def _details(st: AirState, mine: list[dict], now: float) -> AirState:
    """The parts every screen can show: each area (city, hromada, raion, oblast) with its level, threats with
    their own level and source wording, notes, last update."""
    st.areas = [{"title": a.get("location_title") or "", "type": a.get("location_type") or "unknown",
                 "level": "yellow" if is_yellow(a) else "red", "kind": a.get("alert_type") or "air_raid",
                 "since": _ts(a.get("started_at")), "uid": str(a.get("location_uid") or "")} for a in mine]
    st.threat_items = _threat_items(mine)
    notes = []
    for a in mine:
        n = str(a.get("notes") or "").strip()
        if n and n not in notes:
            notes.append(n)
    st.notes = " · ".join(notes)[:300]
    ups = [x for x in (_ts(a.get("updated_at")) for a in mine) if x]
    st.updated = max(ups) if ups else None
    return st


def summarize(alerts: list[dict], oblast_uid: str, place: str, now: float) -> AirState:
    mine = [a for a in alerts if not a.get("finished_at") and relevant(a, oblast_uid, place)]
    st = AirState(checked=now)
    if not mine:
        return st
    order = {"city": 0, "hromada": 1, "raion": 2, "oblast": 3}
    mine.sort(key=lambda a: (0 if (a.get("alert_type") or "air_raid") == "air_raid" else 1,
                             order.get(a.get("location_type"), 9)))
    reds = [a for a in mine if not is_yellow(a)]
    if not reds:                                   # yellow only: a calm warning, not an alert
        y = mine[0]
        st.level = "yellow"
        st.warn = {"place": y.get("location_title") or "", "since": min((_ts(a.get("started_at")) or now) for a in mine),
                   "kinds": sorted({a.get("alert_type") or "air_raid" for a in mine}), "threats": _threats(mine, False)}
        return _details(st, mine, now)
    st.active, st.level = True, "red"
    st.place = reds[0].get("location_title") or ""
    st.since = min((_ts(a.get("started_at")) or now) for a in reds)
    st.kinds = sorted({a.get("alert_type") or "air_raid" for a in reds})
    st.threats = _threats(reds, True)
    return _details(st, mine, now)


def warn_text(warn: dict | None, lang: str) -> str | None:
    """«🟡 Жовтий рівень: можлива загроза · м. Дніпро» (+ what may fly), or None."""
    if not warn:
        return None
    head = "🟡 Жовтий рівень: можлива загроза" if lang == "uk" else "🟡 Yellow level: possible threat"
    line = head + (f" · {warn.get('place')}" if warn.get("place") else "")
    if warn.get("threats"):
        line += "\n" + threat_text(warn["threats"], lang)
    return line


TYPICAL_MIN_SAMPLES = 10               # fewer finished alerts in an hour's window: no «зазвичай» hint at all


def typical_by_hour(periods: list[list[float]], now: float, tz=None) -> list[list[int] | None]:
    """24 entries (local start hour): [median_min, p75_min, n] of finished alerts that started within ±1 h of it,
    None below TYPICAL_MIN_SAMPLES. 30 days of Dnipro (2026-12-18): 33-62 per window, medians 17 min (evenings)
    to 49 min (23 h), overall 29 / p75 55 min."""
    import statistics
    from datetime import datetime
    from zoneinfo import ZoneInfo
    tz = tz or ZoneInfo("Europe/Kyiv")
    by: list[list[float]] = [[] for _ in range(24)]
    for s0, e0 in periods:
        if e0 < now - 60 and e0 > s0:
            by[datetime.fromtimestamp(s0, tz).hour].append((e0 - s0) / 60)
    out: list[list[int] | None] = []
    for h in range(24):
        w = by[(h - 1) % 24] + by[h] + by[(h + 1) % 24]
        if len(w) < TYPICAL_MIN_SAMPLES:
            out.append(None)
            continue
        out.append([round(statistics.median(w)), round(statistics.quantiles(w, n=4)[2]), len(w)])
    return out


def typical_text(st: "AirState", now: float, lang: str, tz=None) -> str | None:
    """A quiet «зазвичай ~29 хв» for an active red alert, from the alerts that started near this hour in the last
    30 days. Past the median it reads «зазвичай до ~55 хв» (p75); past that, nothing (no promise we can't keep)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    typ = (st.history or {}).get("typical") if isinstance(st.history, dict) else None
    if not st.active or st.level == "yellow" or not st.since or not isinstance(typ, list) or len(typ) != 24:
        return None
    e = typ[datetime.fromtimestamp(st.since, tz or ZoneInfo("Europe/Kyiv")).hour]
    if not e:
        return None
    med, p75, _n = e
    lasted = (now - st.since) / 60
    if lasted < med:
        return f"зазвичай ~{med} хв" if lang == "uk" else f"usually ~{med} min"
    if lasted < p75:
        return f"зазвичай до ~{p75} хв" if lang == "uk" else f"usually up to ~{p75} min"
    return None


def history_summary(alerts: list[dict], oblast_uid: str, place: str, now: float, tz=None) -> dict:
    """Month history (alerts.in.ua /regions/{uid}/alerts/month_ago.json) -> counts and hours for our place.
    Red and yellow time come from alert_level_history; finished records only, plus the open one."""
    mine = [a for a in alerts if isinstance(a, dict) and relevant(a, oblast_uid, place)
            and (a.get("alert_type") or "air_raid") == "air_raid"]
    # merge overlapping records (city + oblast) into periods
    spans = sorted((s0, _ts(a.get("finished_at")) or now) for a in mine if (s0 := _ts(a.get("started_at"))))
    merged: list[list[float]] = []
    for s0, e0 in spans:
        if merged and s0 <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e0)
        else:
            merged.append([s0, e0])
    red = yellow = 0.0
    rank = {"city": 0, "hromada": 1, "raion": 2, "oblast": 3}
    best = min((rank.get(a.get("location_type"), 9) for a in mine), default=9)
    for a in mine:
        if rank.get(a.get("location_type"), 9) != best:
            continue                                   # level time from the most local records only
        for h in a.get("alert_level_history") or []:
            s0, e0 = _ts(h.get("started_at")), _ts(h.get("finished_at")) or now
            if s0 and now - s0 < 7 * 86400:
                d = max(0.0, e0 - s0)
                if str(h.get("level")).lower() == "yellow":
                    yellow += d
                else:
                    red += d
    def cnt(sec):
        return sum(1 for s0, _ in merged if now - s0 < sec)
    def hrs(sec):
        return round(sum(max(0.0, e0 - max(s0, now - sec)) for s0, e0 in merged if e0 > now - sec) / 3600, 1)
    last = [e0 for s0, e0 in merged if e0 < now - 1]
    return {"checked": now, "count_24h": cnt(86400), "count_7d": cnt(7 * 86400), "count_30d": cnt(30 * 86400),
            "hours_24h": hrs(86400), "hours_7d": hrs(7 * 86400), "hours_30d": hrs(30 * 86400),
            "red_hours_7d": round(red / 3600, 1), "yellow_hours_7d": round(yellow / 3600, 1),
            "last_end": max(last) if last else None, "typical": typical_by_hour(merged, now, tz)}


def history_text(h: dict | None, lang: str) -> str | None:
    if not h or not h.get("count_30d"):
        return None
    if lang == "uk":
        t = f"За добу тривог: {h['count_24h']} ({h['hours_24h']} год) · за тиждень: {h['count_7d']} ({h['hours_7d']} год)"
        if h.get("yellow_hours_7d"):
            t += f"\nЗ них червоний рівень {h['red_hours_7d']} год, жовтий {h['yellow_hours_7d']} год"
    else:
        t = f"Alerts in 24 h: {h['count_24h']} ({h['hours_24h']} h) · in 7 days: {h['count_7d']} ({h['hours_7d']} h)"
        if h.get("yellow_hours_7d"):
            t += f"\nRed level {h['red_hours_7d']} h, yellow {h['yellow_hours_7d']} h"
    return t


def summarize_neptun_alerts(data: dict, oblast: str, place: str, now: float) -> AirState:
    """NEPTUN /api/v1/alerts: {"raions": [{key, name, oblast, since, level}], "oblasts": [...]}, official alerts as
    NEPTUN relays them. Ours: the whole oblast, or a raion of our oblast whose name has our place's stem
    («Дніпровський район»). Raion level, so coarser than alerts.in.ua's city records. red = alert, yellow = warn."""
    if not isinstance(data, dict) or not isinstance(data.get("raions"), list):
        raise AirSuspect("NEPTUN alerts: unexpected format")
    stem = place.lower()[:5]
    mine = [dict(r, _type="oblast") for r in data.get("oblasts") or []
            if isinstance(r, dict) and oblast in (str(r.get("name") or ""), str(r.get("oblast") or ""))]
    mine += [dict(r, _type="raion") for r in data.get("raions") or []
             if isinstance(r, dict) and str(r.get("oblast") or "") == oblast and stem and stem in str(r.get("name") or "").lower()]
    st = AirState(checked=now, threat_source="neptun")   # threat_source: the credit NEPTUN's terms ask for is shown
    if not mine:
        return st
    mine.sort(key=lambda r: 0 if r["_type"] == "raion" else 1)
    reds = [r for r in mine if str(r.get("level") or "red").lower() != "yellow"]
    if not reds:
        y = mine[0]
        st.level = "yellow"
        st.warn = {"place": y.get("name") or "", "since": min((_ts(r.get("since")) or now) for r in mine),
                   "kinds": ["air_raid"], "threats": []}
        return st
    st.active, st.level, st.kinds = True, "red", ["air_raid"]
    st.place = reds[0].get("name") or ""
    st.since = min((_ts(r.get("since")) or now) for r in reds)
    return st


def neptun_oblast_on(data: dict | None, oblast: str) -> bool:
    """Any red NEPTUN alert anywhere in our oblast (for the cross-check), from its /alerts snapshot."""
    if not isinstance(data, dict):
        return False
    return any(isinstance(r, dict) and str(r.get("level") or "red").lower() != "yellow"
               and oblast in (str(r.get("oblast") or ""), str(r.get("name") or ""))
               for r in (data.get("raions") or []) + (data.get("oblasts") or []))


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
                 ua_alarm_regions: str = "", free_source: bool = False, tz=None, state_path=None,
                 end_grace_s: float = END_GRACE_S, neptun_alerts: bool = True):
        self.token, self.oblast_uid, self.place = token, oblast_uid, place
        self.ua_alarm_key = ua_alarm_key
        self.ua_alarm_regions = {x.strip() for x in (ua_alarm_regions or oblast_uid).split(",") if x.strip()}
        self.free_source, self.tz = free_source, tz
        self.neptun_alerts = neptun_alerts
        self._nep_etag: str | None = None
        self._nep_data: dict | None = None      # last /alerts snapshot (source and cross-check share it)
        self._nep_at = 0.0
        self._nep_since: float | None = None    # since when NEPTUN has had our oblast on (cross-check)
        self.state = AirState()
        self._last_modified: str | None = None
        self._ain_pause_until = 0.0                    # after an HTTP 429: leave alerts.in.ua alone until then
        self._cached: list[dict] = []
        self.errors: dict[str, str] = {}
        self.client: httpx.AsyncClient | None = None   # the bot's shared client; a fresh one if not set
        self.history: dict | None = None
        self._history_at = 0.0
        self.end_grace_s = end_grace_s
        self._end_seen: float | None = None    # when the source first said a red alert ended (grace running)
        self._ub_at, self._ub_state = 0.0, None  # cross-check: last ubilling answer and when
        self._suspect = False
        # state_path: the last alert survives a restart, so a restart during an alert neither repeats
        # «тривога» nor loses the all-clear (the bot restarts on every deploy, several times an alert).
        self.state_path = state_path
        self._saved_key = None
        if state_path:
            self.state = self._restore(time.time())

    async def _get(self, url: str, **kw) -> httpx.Response:
        if self.client is not None:
            return await self.client.get(url, timeout=15, **kw)
        async with httpx.AsyncClient(timeout=15) as c:
            return await c.get(url, **kw)

    @property
    def sources(self) -> list[str]:
        out = []
        # owner 2026-12-18: alerts.in.ua first, then NEPTUN; Ukraine Alarm only with a key; ubilling only if turned on
        if self.token:
            out.append("alerts.in.ua")
        if self.neptun_alerts and self.oblast_uid in OBLASTS:
            out.append("neptun")
        if self.ua_alarm_key:
            out.append("ukrainealarm")
        if self.free_source and self.oblast_uid in OBLASTS:
            out.append("ubilling")
        return out

    async def fetch(self, now: float) -> AirState:
        """The state to show and announce: the first source that answers and can be trusted, a red alert held
        through a short gap (END_GRACE_S), saved for the next start."""
        st = await self._fetch_raw(now)
        st = self._steady(st, now)
        self._save(st)
        return st

    async def _fetch_raw(self, now: float) -> AirState:
        last, suspect = None, None
        for name in self.sources:
            try:
                st = await getattr(self, "_fetch_" + name.replace(".", "_"))(now)
                st.source = name
                if st.active and not st.level:
                    st.level = "red"               # sources without levels only report declared alerts
                self.errors.pop(name, None)
                if suspect and not st.error:
                    st.error = suspect             # visible: why the backup answers
                return st
            except Exception as e:
                self.errors[name] = str(e)[:200]
                if isinstance(e, AirSuspect) and suspect is None:
                    suspect = MISMATCH_UK          # neutral on screens; the reason is in self.errors
                last = e
        raise last or RuntimeError("no air alert source")

    def _steady(self, st: AirState, now: float) -> AirState:
        """A red alert that the source ends is held for end_grace_s: if it comes back meanwhile, it is the same
        alert (same start), not an all-clear plus a new alert."""
        prev = self.state
        if st.active:
            if prev.active and self._end_seen is not None and prev.since and st.since and prev.since < st.since:
                st.since = prev.since              # came back within the grace: one alert, one duration
            self._end_seen = None
            return st
        if not prev.active or self.end_grace_s <= 0:
            self._end_seen = None
            return st
        if self._end_seen is None:
            self._end_seen = now
        if now - self._end_seen >= self.end_grace_s:
            st.ended, self._end_seen = self._end_seen, None
            return st
        held = AirState(active=True, place=prev.place, since=prev.since, kinds=list(prev.kinds),
                        threats=list(prev.threats), level=prev.level or "red", checked=now, source=st.source,
                        threat_source=prev.threat_source, history=st.history or prev.history, areas=prev.areas,
                        threat_items=prev.threat_items, notes=prev.notes, updated=prev.updated, error=st.error)
        return held

    def _restore(self, now: float) -> AirState:
        try:
            with open(self.state_path, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            return AirState()
        if not isinstance(d, dict) or not d.get("active") or now - float(d.get("checked") or 0) > STATE_MAX_AGE_S:
            return AirState()
        self._saved_key = (True, d.get("level"), d.get("since"))
        return AirState(active=True, level=d.get("level") or "red", since=d.get("since"), place=d.get("place") or "",
                        kinds=list(d.get("kinds") or []), threats=list(d.get("threats") or []),
                        source=d.get("source") or "", checked=float(d.get("checked") or now))

    def _save(self, st: AirState) -> None:
        """Written only when the alert starts, ends or changes level, not every check."""
        if not self.state_path:
            return
        key = (bool(st.active), st.level if st.active else None, st.since if st.active else None)
        if key == self._saved_key:
            return
        d = {"active": st.active, "level": st.level, "since": st.since, "place": st.place, "kinds": st.kinds,
             "threats": st.threats, "source": st.source, "checked": st.checked}
        try:
            tmp = f"{self.state_path}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(tmp, self.state_path)
            self._saved_key = key
        except OSError as e:
            self.errors["air state file"] = str(e)[:200]

    async def _cross_check(self, alerts: list, now: float) -> None:
        """alerts.in.ua answered but has no record for our whole oblast. If a backup (NEPTUN's official-alert relay,
        or ubilling when turned on) has had the oblast on alert for CROSS_CHECK_AFTER_S, alerts.in.ua is suspect
        (Dec 2026: a format change hid every alert behind HTTP 200). Only this direction: alerts.in.ua on and the
        backup calm is normal (it is more local)."""
        if self.oblast_uid not in OBLASTS:
            return
        if any(isinstance(a, dict) and in_oblast(a, self.oblast_uid) for a in alerts):
            self._clear_suspect()
            return
        on_since = None
        if self.neptun_alerts:
            try:
                data = await self._neptun_snapshot(now, max_age=CROSS_CHECK_EVERY)
            except Exception as e:
                self.errors["neptun cross-check"] = str(e)[:200]
                data = None
            if neptun_oblast_on(data, OBLASTS[self.oblast_uid]):
                self._nep_since = self._nep_since or now
                on_since = self._nep_since
            else:
                self._nep_since = None
        elif self.free_source:
            if now - self._ub_at >= CROSS_CHECK_EVERY:
                self._ub_at = now
                try:
                    self._ub_state = await self._fetch_ubilling(now)
                except Exception as e:
                    self.errors["ubilling cross-check"] = str(e)[:200]
                    self._ub_state = None
            ub = self._ub_state
            on_since = (ub.since or now) if ub is not None and ub.active else None
        if on_since is not None and now - on_since >= CROSS_CHECK_AFTER_S:
            if not self._suspect:
                log.warning("alerts.in.ua has no record for %s while the backup has had it on alert since %s",
                            OBLASTS[self.oblast_uid], on_since)
                self._suspect = True
            raise AirSuspect("alerts.in.ua: no record for the oblast, the backup has it on alert")
        self._clear_suspect()

    async def _neptun_snapshot(self, now: float, max_age: float = 5.0) -> dict:
        """NEPTUN /api/v1/alerts, at most once in max_age (its terms: REST no more than once in 5 s), ETag aware."""
        if self._nep_data is not None and now - self._nep_at < max(5.0, max_age):
            return self._nep_data
        headers = {"Accept": "application/json", "User-Agent": "deye-grid-bot"}
        if self._nep_etag:
            headers["If-None-Match"] = self._nep_etag
        r = await self._get(NEPTUN_ALERTS_API, headers=headers)
        self._nep_at = now
        if r.status_code == 304 and self._nep_data is not None:
            return self._nep_data
        if r.status_code != 200:
            raise RuntimeError(f"NEPTUN alerts HTTP {r.status_code}")
        self._nep_data, self._nep_etag = r.json(), r.headers.get("etag") or r.headers.get("ETag")
        return self._nep_data

    async def _fetch_neptun(self, now: float) -> AirState:
        return summarize_neptun_alerts(await self._neptun_snapshot(now), OBLASTS[self.oblast_uid], self.place, now)

    def _clear_suspect(self) -> None:
        if self._suspect:
            log.info("alerts.in.ua agrees with the backup again")
            self._suspect = False

    async def _fetch_alerts_in_ua(self, now: float) -> AirState:
        if now < self._ain_pause_until:                # rate-limited: asking again every 15 s would only extend it
            raise RuntimeError(f"alerts.in.ua paused after HTTP 429 ({int(self._ain_pause_until - now)} s left)")
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        if self._last_modified:
            headers["If-Modified-Since"] = self._last_modified
        r = await self._get(API, headers=headers)
        if r.status_code == 304:
            alerts = self._cached
        elif r.status_code == 200:
            self._last_modified = r.headers.get("Last-Modified")
            alerts = r.json().get("alerts") or []
            check_format(alerts)               # before caching: a bad list is never reused on 304
            self._cached = alerts
        elif r.status_code in (401, 403):
            raise RuntimeError(f"alerts.in.ua refused the token (HTTP {r.status_code})")
        elif r.status_code == 429:                     # over its limit (12/min per IP): pause, the next source answers
            try:
                wait = float(r.headers.get("Retry-After") or 60)
            except ValueError:
                wait = 60.0
            self._ain_pause_until = now + min(600.0, max(30.0, wait))
            raise RuntimeError("alerts.in.ua HTTP 429")
        else:
            raise RuntimeError(f"alerts.in.ua HTTP {r.status_code}")
        await self._cross_check(alerts, now)
        st = summarize(alerts, self.oblast_uid, self.place, now)
        await self._refresh_history(now)
        st.history = self.history
        return st

    async def _refresh_history(self, now: float) -> None:
        """Once in 3 hours (its own limit is 2 a minute); a failure keeps the old summary and never fails the check."""
        if now - self._history_at < HISTORY_EVERY:
            return
        self._history_at = now
        uid = self.oblast_uid                          # the oblast's history holds its raions, hromadas and cities
        try:
            r = await self._get(HISTORY_API.format(uid=uid),
                                headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"})
            if r.status_code == 200:
                self.history = history_summary(r.json().get("alerts") or [], self.oblast_uid, self.place, now, self.tz)
            else:
                self.errors["alerts.in.ua history"] = (f"token refused (HTTP {r.status_code})"
                                                       if r.status_code in (401, 403) else f"HTTP {r.status_code}")
        except Exception as e:
            self.errors["alerts.in.ua history"] = str(e)[:200]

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


def stale_text(st: AirState, now: float, lang: str, max_age: float = AIR_STALE_S) -> str | None:
    """«⚠️ Дані тривог застарілі (7 хв)» when no source answered for max_age (or none ever did), else None.
    A silent «no alert» on old data is the failure the owner hit on 2026-12-18."""
    if st.checked and now - st.checked <= max_age:
        return None
    if not st.checked:
        return "⚠️ Дані тривог ще не отримано" if lang == "uk" else "⚠️ No alert data yet"
    m = max(1, int((now - st.checked) // 60))
    return (f"⚠️ Дані тривог застарілі ({m} хв)" if lang == "uk" else f"⚠️ Alert data is stale ({m} min)")


def inbound_text(ib: dict | None, lang: str) -> str | None:
    """«🎯 На місто: ударні дрони (шахеди) ×3 · ~60 км · ≈20 хв» for the nearest track heading at us, else None."""
    if not isinstance(ib, dict) or ib.get("km") is None:
        return None
    name = threat_name(ib.get("type") or "unknown", lang)
    cnt = f" ×{ib['count']}" if isinstance(ib.get("count"), int) and ib["count"] > 1 else ""
    eta = ib.get("eta_min")
    eta_s = (f" · ≈{eta} хв" if lang == "uk" else f" · ≈{eta} min") if isinstance(eta, (int, float)) else ""
    head = "🎯 На місто: " if lang == "uk" else "🎯 Heading for the city: "
    return f"{head}{name}{cnt} · ~{ib['km']} {'км' if lang == 'uk' else 'km'}{eta_s}"


def threat_text(threats: list[str], lang: str) -> str:
    names = THREATS_UK if lang == "uk" else THREATS_EN
    return ", ".join(f"{ICONS.get(t, '⚠️')} {names.get(t)}" for t in threats)


def kind_text(kinds: list[str], lang: str) -> str:
    names = ALERT_TYPES_UK if lang == "uk" else ALERT_TYPES_EN
    return " · ".join(names.get(k, k) for k in kinds) or names["air_raid"]
