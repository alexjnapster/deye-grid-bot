"""Compact home-screen widget feed, built from the bot's files (read-only).

summary(live, church, now) -> small dict: light on/off and since when, battery %, time left / to full,
next planned outage, air alert, the church's next meeting. html(summary) -> a tiny self-refreshing page.
Texts are Ukrainian, times are Kyiv time. Nothing here writes a file or talks to the inverter.
"""
from __future__ import annotations
import base64, hashlib, hmac, html as _h, time
from datetime import datetime

try:
    from zoneinfo import ZoneInfo
    KYIV = ZoneInfo("Europe/Kyiv")
except Exception:                        # pragma: no cover - very old Python
    KYIV = None

STALE_S = 600
THREATS = {"drones": "дрони", "missiles": "ракети", "ballistic": "балістика", "kab": "КАБ",
           "aviation": "авіація", "artillery": "артилерія", "unknown": "загроза",
           # alerts.in.ua threat_type codes, as the bot passes them (unspecified_missiles showed raw, Dec 2026)
           "unspecified_missiles": "ракети", "ballistic_missiles": "балістика", "cruise_missiles": "крилаті ракети",
           "guided_aerial_bombs": "КАБ", "mig31k_departure": "МіГ-31К", "strategic_aircraft_activity": "стратегічна авіація",
           "tactic_aircraft_activity": "тактична авіація", "air_defense": "робота ППО", "recon_drones": "розвідувальні дрони"}


def threat_word(code: str) -> str:
    """A threat code in words: the map, else «загроза: some new type», never raw snake_case."""
    if code in THREATS:
        return THREATS[code]
    words = " ".join(str(code).replace("_", " ").replace("-", " ").split()).lower()
    return "загроза: " + words if words else "загроза"
AIR_STALE_S = 180
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]


def derive_key(screens_key: str) -> str:
    """The widget's own key: derived from the screens' key, so it needs no extra secret file.
    It opens /v1/widget only. A file cloud/hub/widget_token.txt, when present, replaces it (to revoke)."""
    d = hmac.new(screens_key.encode(), b"deye-widget-v1", hashlib.sha256).digest()
    return base64.urlsafe_b64encode(d).decode().rstrip("=")[:24]


def _dt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, KYIV) if KYIV else datetime.fromtimestamp(ts)


def hm(ts: float) -> str:
    return _dt(ts).strftime("%H:%M")


def when(ts: float, now: float) -> str:
    """'14:30', 'завтра 07:00', 'пт 18:30', '21.12 10:00'."""
    a, b = _dt(ts).date(), _dt(now).date()
    days = (a - b).days
    if days == 1 and hm(ts) == "00:00":
        return "24:00"
    if days == 0:
        return hm(ts)
    if days == 1:
        return "завтра " + hm(ts)
    if days == -1:
        return "вчора " + hm(ts)
    if 1 < days < 7:
        return WEEKDAYS[_dt(ts).weekday()] + " " + hm(ts)
    return _dt(ts).strftime("%d.%m %H:%M")


def dur(seconds: float) -> str:
    m = max(0, int(round(seconds / 60)))
    if m < 60:
        return f"{m} хв"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h} год {m} хв" if m and h < 10 else f"{h} год"
    return f"{h // 24} д {h % 24} год"


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def summary(live: dict | None, church: dict | None, now: float | None = None) -> dict:
    now = now or time.time()
    live = live or {}
    written = _num(live.get("written")) or 0
    age = now - written if written else None
    stale = age is None or age > STALE_S or live.get("online") is False

    g = live.get("grid")
    on = True if g == "on" else False if g == "off" else None
    if stale:
        on = None
    since = _num(live.get("since"))
    light = {"on": on, "since": since, "since_text": when(since, now) if since else None,
             "for_text": dur(now - since) if since and since <= now else None}
    if on is True:
        light["text"] = "💡 Світло є" + (f" {light['for_text']} · з {light['since_text']}" if light["for_text"] else "")
    elif on is False:
        light["text"] = "🕯 Світла немає" + (f" {light['for_text']} · з {light['since_text']}" if light["for_text"] else "")
    else:
        light["text"] = "❔ Немає свіжих даних"

    soc = _num(live.get("soc"))
    eta = live.get("eta_full") or (live.get("charge") or {}).get("eta_full") or None
    rt = live.get("runtime_learned") or None
    bat = {"soc": round(soc) if soc is not None else None, "charging": bool(eta), "time_left": None,
           "time_to_full": None}
    if rt and _num(rt.get("seconds")):
        bat["time_left"] = {"seconds": int(rt["seconds"]), "until": rt.get("until"),
                            "text": rt.get("text") or dur(rt["seconds"])}
    elif _num(live.get("hours_left")):
        s = _num(live["hours_left"]) * 3600
        bat["time_left"] = {"seconds": int(s), "until": now + s, "text": dur(s)}
    if eta and _num(eta.get("seconds")):
        bat["time_to_full"] = {"seconds": int(eta["seconds"]), "at": eta.get("at"),
                               "text": eta.get("short") or dur(eta["seconds"])}
    if bat["soc"] is None:
        bat["text"] = "🔋 —"
    elif on is True and bat["time_to_full"]:
        bat["text"] = f"🔋 {bat['soc']}% · повна за {bat['time_to_full']['text']}"
    elif on is True and bat["soc"] >= 99:
        bat["text"] = f"🔋 {bat['soc']}% · заряджена"
    elif bat["time_left"]:
        bat["text"] = f"🔋 {bat['soc']}% · вистачить на {bat['time_left']['text']}"
    else:
        bat["text"] = f"🔋 {bat['soc']}%"

    nxt = None
    for c in (live.get("outage_forecast") or {}).get("cuts") or []:
        s, e = _num(c.get("start")), _num(c.get("end"))
        if s is None or e is None or e <= now:
            continue
        nxt = {"start": s, "end": e, "now": s <= now, "confidence": c.get("confidence")}
        break
    if nxt:
        nxt["text"] = (f"⚡ За графіком відключення до {when(nxt['end'], now)}"
                       + (" (світло поки є)" if on is True else "") if nxt["now"]
                       else f"⚡ Відключення {when(nxt['start'], now)}–{hm(nxt['end'])}")
        hist = (live.get("outage_forecast") or {}).get("history") or 0
        if nxt.get("confidence") is not None and hist >= 5:
            nxt["text"] += f" · ймовірність ~{nxt['confidence']}%"
    out = {"start": None, "end": None, "now": False, "text": "⚡ Відключень за графіком немає"} if not nxt else nxt

    a = live.get("air_alert") or {}
    alert = {"active": bool(a.get("active")), "since": _num(a.get("since")), "place": a.get("place"),
             "threats": [threat_word(t) for t in (a.get("threats") or []) if t],
             "level": a.get("level") or ("red" if a.get("active") else None)}
    w = a.get("warn") if not alert["active"] else None
    if alert["active"]:
        alert["text"] = "🚨 Тривога" + (f" з {hm(alert['since'])}" if alert["since"] else "") + \
            (": " + ", ".join(alert["threats"]) if alert["threats"] else "")
    elif w:
        alert["level"] = "yellow"
        alert["text"] = "🟡 Жовтий рівень: можлива загроза" + (f" з {hm(_num(w.get('since')))}" if _num(w.get("since")) else "")
    else:
        alert["text"] = "✅ Тривоги немає"
    if not a:
        alert["text"] = "Тривога: немає даних"
    elif "checked" in a:                                # bots before 2026-12-18 don't send it: no judgement then
        chk = _num(a.get("checked"))
        if chk is None or now - chk > AIR_STALE_S:     # old data never reads as «no alert» (owner 2026-12-18)
            alert["stale"] = True
            note = f"⚠️ Дані тривог застарілі ({max(1, int((now - chk) // 60))} хв)" if chk else "⚠️ Дані тривог ще не отримано"
            alert["text"] = (alert["text"] + " · " + note) if (alert["active"] or w) else note

    ch = None
    for it in sorted((church or {}).get("items") or [], key=lambda i: _num(i.get("start")) or 0):
        s, e = _num(it.get("start")), _num(it.get("end"))
        if s is None or (e or s) <= now:
            continue
        ch = {"title": it.get("title") or "Зібрання", "start": s, "end": e, "place": it.get("place"),
              "now": s <= now}
        ch["text"] = f"⛪ {ch['title']} " + ("зараз" if ch["now"] else when(s, now))
        break

    head = " · ".join(x for x in [
        "💡" if on is True else "🕯" if on is False else "❔",
        f"{bat['soc']}%" if bat["soc"] is not None else None,
        "🚨" if alert["active"] else "🟡" if alert.get("level") == "yellow" else None] if x)
    return {"ok": True, "updated": written or None, "age_s": int(age) if age is not None else None,
            "stale": stale, "headline": head, "light": light, "battery": bat, "next_outage": out,
            "alert": alert, "church": ch, "tz": "Europe/Kyiv"}


def html(s: dict) -> str:
    e = _h.escape
    lines = [s["light"]["text"], s["battery"]["text"], s["next_outage"]["text"], s["alert"]["text"]]
    if s.get("church"):
        lines.append(s["church"]["text"])
    color = "#1f7a3a" if s["light"]["on"] is True else "#7a1f1f" if s["light"]["on"] is False else "#555"
    if s["alert"]["active"]:
        color = "#8a5a00" if s["light"]["on"] is not False else color
    rows = "".join(f"<div class=r>{e(x)}</div>" for x in lines)
    upd = f"оновлено {hm(s['updated'])}" if s.get("updated") else ""
    return ("<!doctype html><html lang=uk><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<meta http-equiv=refresh content=60><title>Світло вдома</title><style>"
            "body{margin:0;font:16px/1.35 -apple-system,system-ui,sans-serif;background:#111;color:#f2f2f2}"
            f".c{{margin:10px;padding:14px 16px;border-radius:18px;background:{color}}}"
            ".r{padding:3px 0}.u{opacity:.6;font-size:12px;margin-top:6px}"
            "</style></head><body><div class=c>" + rows + f"<div class=u>{e(upd)}</div></div></body></html>")
