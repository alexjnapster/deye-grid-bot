"""Weather forecast from Open-Meteo (free, no key): https://open-meteo.com/

Used to plan charging: frost and storms mean more load and a higher chance of the grid
going down, so the bot keeps a bigger reserve and says so. No solar panels are needed."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime

import httpx

API = "https://api.open-meteo.com/v1/forecast"

# WMO weather codes -> (icon, uk, en)
CODES = {
    0: ("☀️", "ясно", "clear"), 1: ("🌤", "переважно ясно", "mostly clear"), 2: ("⛅️", "мінлива хмарність", "partly cloudy"),
    3: ("☁️", "хмарно", "cloudy"), 45: ("🌫", "туман", "fog"), 48: ("🌫", "паморозь", "rime fog"),
    51: ("🌦", "мряка", "drizzle"), 53: ("🌦", "мряка", "drizzle"), 55: ("🌦", "сильна мряка", "heavy drizzle"),
    56: ("🧊", "крижана мряка", "freezing drizzle"), 57: ("🧊", "крижана мряка", "freezing drizzle"),
    61: ("🌧", "дощ", "rain"), 63: ("🌧", "дощ", "rain"), 65: ("🌧", "злива", "heavy rain"),
    66: ("🧊", "крижаний дощ", "freezing rain"), 67: ("🧊", "сильний крижаний дощ", "heavy freezing rain"),
    71: ("🌨", "сніг", "snow"), 73: ("🌨", "сніг", "snow"), 75: ("❄️", "сильний снігопад", "heavy snow"),
    77: ("🌨", "снігова крупа", "snow grains"), 80: ("🌦", "зливи", "showers"), 81: ("🌧", "зливи", "showers"),
    82: ("⛈", "сильні зливи", "violent showers"), 85: ("🌨", "снігопад", "snow showers"),
    86: ("❄️", "сильний снігопад", "heavy snow showers"), 95: ("⛈", "гроза", "thunderstorm"),
    96: ("⛈", "гроза з градом", "thunderstorm, hail"), 99: ("⛈", "сильна гроза з градом", "severe thunderstorm"),
}
# codes that often break power lines
RISKY_CODES = {56, 57, 66, 67, 75, 82, 86, 95, 96, 99}
FROST_C = -10.0
GUST_KMH = 60.0


@dataclass
class Day:
    date: str
    tmin: float | None
    tmax: float | None
    code: int | None
    gust: float | None
    precip: float | None

    def risks(self) -> list[str]:
        out = []
        if self.tmin is not None and self.tmin <= FROST_C:
            out.append("frost")
        if self.gust is not None and self.gust >= GUST_KMH:
            out.append("wind")
        if self.code in RISKY_CODES:
            out.append("storm")
        return out


@dataclass
class Forecast:
    fetched: float
    hours: list[tuple[float, float | None]] = field(default_factory=list)   # (epoch, °C)
    days: list[Day] = field(default_factory=list)
    now_temp: float | None = None
    now_code: int | None = None

    def min_temp(self, start: float, end: float) -> float | None:
        xs = [t for ts, t in self.hours if start <= ts < end and t is not None]
        return min(xs) if xs else None

    def as_dict(self) -> dict:
        return {"fetched": self.fetched, "now_temp": self.now_temp, "now_code": self.now_code,
                "icon": icon(self.now_code), "days": [d.__dict__ | {"risks": d.risks()} for d in self.days]}


def icon(code: int | None) -> str:
    return CODES.get(code, ("🌡", "", ""))[0]


def describe(code: int | None, lang: str) -> str:
    c = CODES.get(code)
    return (c[1] if lang == "uk" else c[2]) if c else ""


def parse(data: dict, tz, now: float) -> Forecast:
    f = Forecast(fetched=now)
    h = data.get("hourly") or {}
    for ts, temp in zip(h.get("time") or [], h.get("temperature_2m") or []):
        f.hours.append((datetime.fromisoformat(ts).replace(tzinfo=tz).timestamp(), temp))
    codes = dict(zip(h.get("time") or [], h.get("weather_code") or []))
    d = data.get("daily") or {}
    n = len(d.get("time") or [])
    g = lambda k, i: (d.get(k) or [None] * n)[i]
    for i in range(n):
        f.days.append(Day(d["time"][i], g("temperature_2m_min", i), g("temperature_2m_max", i), g("weather_code", i),
                          g("wind_gusts_10m_max", i), g("precipitation_sum", i)))
    past = [(ts, t) for ts, t in f.hours if ts <= now]
    if past:
        f.now_temp = past[-1][1]
        key = datetime.fromtimestamp(past[-1][0], tz).strftime("%Y-%m-%dT%H:%M")
        f.now_code = codes.get(key)
    return f


def cold_margin(min_temp: float | None) -> float:
    """Extra reserve for heating load when it is cold: +2% per degree below 0 °C, up to +35%."""
    if min_temp is None or min_temp >= 0:
        return 1.0
    return 1.0 + min(0.35, -min_temp * 0.02)


class Weather:
    def __init__(self, lat: float, lon: float, tz, every_s: int = 3 * 3600):
        self.lat, self.lon, self.tz, self.every_s = lat, lon, tz, every_s
        self.forecast: Forecast | None = None
        self.error: str | None = None
        self.client: httpx.AsyncClient | None = None

    async def fetch(self, now: float | None = None) -> Forecast:
        now = now or time.time()
        params = {"latitude": self.lat, "longitude": self.lon, "timezone": str(self.tz), "forecast_days": 3,
                  "hourly": "temperature_2m,weather_code",
                  "daily": "weather_code,temperature_2m_max,temperature_2m_min,wind_gusts_10m_max,precipitation_sum"}
        if self.client is not None:     # the bot's shared, pooled client
            r = await self.client.get(API, params=params, timeout=20)
        else:
            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.get(API, params=params)
        r.raise_for_status()
        self.forecast = parse(r.json(), self.tz, now)
        self.error = None
        return self.forecast

    async def get(self) -> Forecast | None:
        if self.forecast is None or time.time() - self.forecast.fetched > self.every_s:
            try:
                await self.fetch()
            except Exception as e:
                self.error = str(e)[:200]
        return self.forecast
