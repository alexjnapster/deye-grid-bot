"""Telegram bot that watches a Deye inverter through Deye Cloud and tells you
when grid power (electricity from the mains) appears or disappears.

Commands:
  /start    subscribe this chat to grid on/off alerts
  /voltage  grid voltage, battery and load right now (also the ⚡ button)
  /stats    outage hours today, yesterday and this week
  /chart    24-hour chart of voltage, battery and outages
  /charge   grid-charging ramp status (CHARGE_CONTROL=test|on)
  /schedule planned outage times for your queue (from the power company's channel)
  /users    (owner) people who have access; /revoke <id> removes one
  /stop     stop alerts for this chat
  /keys     list the grid values the inverter reports (for setup)

Run `python bot.py --check` to test the Deye login and see your inverter
without starting Telegram.
"""
from __future__ import annotations

import asyncio
import hmac
import html
import httpx
import json
import re
import logging
import os
import sys
import statistics
import time
from dataclasses import dataclass, replace as dc_replace
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from deye_client import ORDER_DONE, ORDER_FAILED, REGIONS, DeyeAuthError, DeyeClient, DeyeError, DeyeUpstreamError, Reading
from charge import ChargeRamp, Decision, fine_bands, parse_bands
from history import History, chart_png, day_start, schedule_png
from cards import CardData, status_png, week_png
import smart
import airalert
import safeio
import settings
from inbox import Inbox
import control_log
import charge_safety
import grid_sense
import trip_line
import drop_report
import charge_now as chargenow
import charge_forecast
import charge_presets
import night_watch
from control_log import OrderHeld, order_source
import weather
from stations import Stations
from schedule import ScheduleStore, day_label, fetch_posts, fmt_range, invert, parse_posts

REQUEST_SOURCES = ("widget", "miniapp", "telegram", "hub")


def _req_source(text: str | None, default: str = "widget") -> str:
    """The "source" field of a JSON request file (widget | miniapp | telegram | hub); empty files are the widget's."""
    try:
        d = json.loads(text) if text and text.strip().startswith("{") else {}
    except ValueError:
        d = {}
    src = str(d.get("source", "")).strip().lower() if isinstance(d, dict) else ""
    return src if src in REQUEST_SOURCES else default


def _plain_html(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text or ""))


# Mac standby (cloud/failover.py starts it only while the server is unreachable): alerts only, no inverter
# writes, no Mini App, steps aside as soon as Telegram reports another bot polling the same token.
FAILOVER = os.getenv("DEYE_FAILOVER", "") == "1"

log = logging.getLogger("deye-grid-bot")


# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
@dataclass
class Config:
    telegram_token: str
    app_id: str
    app_secret: str
    login: str
    password: str
    base_url: str
    device_sn: str
    voltage_keys: list[str]
    allowed_chats: set[int]
    on_voltage: float
    off_voltage: float
    confirm: int
    poll_seconds: int
    max_data_age: int
    stale_alert_seconds: int
    tz: ZoneInfo
    lang: str
    state_file: Path
    history_file: str = ":memory:"
    soc_key: str = "SOC"
    battery_power_key: str = "BatteryPower"
    load_key: str = "UPSLoadPower"
    battery_capacity_key: str = "BatteryRatedCapacity"
    battery_voltage_key: str = "BatteryVoltage"
    battery_kwh: float = 0.0
    battery_empty: float = 10.0
    low_battery_alerts: tuple = (50, 30, 15)
    low_voltage_alert: float = 160.0
    high_voltage_alert: float = 250.0
    daily_summary: str = "21:00"
    quiet_hours: str = "23:00-07:00"
    miniapp: bool = True
    announce: bool = True
    precharge: str = "suggest"       # off | suggest | auto
    tune: str = "suggest"            # off | suggest
    weekly_report: str = "Sun 20:00"
    deepseek_key: str = ""
    deepseek_model: str = "deepseek-flash"
    air_alerts: bool = False
    alerts_token: str = ""
    air_oblast_uid: str = "9"
    air_place: str = "Дніпро"
    air_check_seconds: int = 15     # alerts.in.ua: hard limit 12/min per IP; 4/min + If-Modified-Since is cheap
    ua_alarm_key: str = ""
    ua_alarm_regions: str = ""
    air_free_source: bool = False   # ubilling: off unless turned on (owner 2026-12-18: alerts.in.ua, then NEPTUN)
    air_silent: bool = True
    appliance_hints: bool = True
    backup_time: str = "03:30"
    morning_brief: str = "07:00"
    review_time: str = "06:50"
    grid_low_volts: float = 160         # steady limit: lower it when the 5-min average is under this
    grid_low_step_kw: float = 0.5       # ... by this much per 4 min
    grid_hard_to_min: bool = False      # under CHARGE_HARD_VOLTS: straight to the 1 kW minimum (else -1 kW)
    grid_dip_soft: bool = False         # 150-160 V dip: limit to 1 kW, hold GRID_SOFT_WAIT_MIN, then +0.5 kW / 5 min
    grid_soft_kw: float = 0.0           # soft start: limit preset during an outage (0 = off)
    grid_preset_kw: float = 0.0         # owner's grid cap preset (2 / 3 / 4.5 / 6.3 kW), never above grid_limit_kw (0 = off)
    grid_soft_wait_min: float = 10      # ... held this long after the grid returns, then +0.5 kW / 5 min at >= 175 V
    grid_up_volts: float = 170          # steady grid limit: +0.5 kW only after 15 min at or above this
    charge_strategy: str = "voltage"    # voltage = 5 A steps by grid voltage; grid_dry = steady grid limit, log only; grid_limit = live
    bms_nudge: str = "auto"             # BMS blocks charge near full: auto = short battery discharge by itself, ask, off          # nightly charging review for the owner (silent; "" = off)
    neptun: bool = True              # threat reasons from NEPTUN (neptun.in.ua)
    neptun_seconds: float = 15
    air_default_on: bool = False     # Telegram alert messages: off until a chat turns them on
    healthcheck_url: str = ""
    weather: bool = True
    downtime_notices: bool = False   # tell the owner when the bot itself (the Mac) was offline
    panel_min_seconds: float = 0       # live panel edited at most this often (urgent changes go at once)
    weather_lat: float = 48.4647
    weather_lon: float = 35.0462
    miniapp_port: int = 8787
    miniapp_url: str = ""
    charge_mode: str = "off"
    charge_bands: str = "145:20,160:40,170:60,180:100"
    charge_max_amps: int = 100
    charge_hold_minutes: float = 10
    charge_min_amps: int = 5
    charge_step_notices: bool = False  # Telegram message on every charge step (user: no, 22:52)
    charge_setting: str = "max"        # what the ramp drives: "max" = battery Max A Charge (+ grid charge A), "grid" = grid charge A only
    charge_sag_reset: bool = False     # on any band sag back to CHARGE_MIN_AMPS (replaced by the floor rule)
    charge_up_volts: float = 165       # user 23:49: climb only above this; 160-165 hold; below the floor -5 A (0 = bands)
    charge_floor_volts: float = 160    # under load below this: -5 A, then wait for +CHARGE_RECOVER_VOLTS
    charge_recover_volts: float = 10
    charge_hard_volts: float = 150     # user 23:56: below 150 V straight to CHARGE_MIN_AMPS; 150-160 only -5 A
    hold_min_volts: float = 158        # owner 2026-12-17: a +5 A step only after a hold with every reading >= this
    hold_fast_seconds: float = 40.0    # owner's card 2026-12-18: the hold when every reading in it is >= hold_fast_min_volts
    hold_fast_min_volts: float = 175.0  # owner's card 2026-12-18 03:54 (was 180)
    fast_return: str = "on"            # after a short drop, climb back to the last stable level with the fast hold
    fast_return_min_volts: float = 170.0   # owner's card 02:19: on the way back, the 40 s hold from 170 V
    climb_rules: str = "on"            # owner's picks 2026-12-18 (climb_rules.py)
    charge_now_step_amps: int = 15     # owner 2026-12-18 03:03: Charge now climbs +15 A per stable hold (5 = off)
    local_holds: str = "on"            # LOCAL_HOLDS=off: holds count only Deye Cloud readings (~1 a minute)
    # fast mode, owner 2026-12-18 12:01 «Do all that»; each part has its own switch (0 = off)
    fast_hold_local_s: float = 20.0    # FAST_HOLD_LOCAL_S: 20 s holds on Wi-Fi readings all >= 175 V
    fast_rules_min_v: float = 180.0    # FAST_RULES_MIN_V: trend / steadiness / sag / ceiling waits only under this
    fast_recover_s: float = 600.0
    inverter_trip_v: float = 185.0     # INVERTER_TRIP_V: the inverter's own under-voltage trip; no step up within 5 V
    auto_step_high_min_v: float = 190.0   # AUTO_STEP_HIGH_MIN_V: +15 A steps when every hold reading is >= this (0 = off)
    fast_f56_keep: str = "on"
    trip_learn: str = "on"             # TRIP_LEARN: the step guard's trip line follows the relay (never below 155 V)
    restart_keep: str = "on"           # RESTART_KEEP: a restart with the grid on keeps the level (off = 5 A as before)          # FAST_F56_KEEP: no repeat order after F56 alone (relay closed all along)      # FAST_RECOVER_S: back within this from F56 / relay open: +15 A to the last good level
    sag_margin_volts: float = 2.0
    relay_floor_margin_volts: float = 5.0
    hold_max_swing_volts: float = 12.0
    fast_fall_volts: float = 8.0
    post_down_hold_seconds: float = 180.0
    standby_alert_min: float = 5       # grid present but the inverter's relay open this long -> tell the owner
    reserve_soc: float = 30            # below this with the grid connected: an automatic "Charge now" (gentle pace)
    peak_safe: str = "off"             # owner 17:50: optional safe grid peak shaving (needs a watched test first)
    peak_safe_kw: float = 7.0          # owner 17:51: "On with 7 kW" (separate from the GRID_LIMIT_KW amps cap)
    charge_down_amps: int = 10         # on a mild sag lower by this much (with gentle steps)
    charge_step_amps: int = 5          # raise/lower in steps this small (0 = jump band to band)
    grid_power_key: str = "TotalGridPower"
    grid_limit_kw: float = 0.0
    schedule_channel: str = ""
    schedule_queue: str = "1.1"
    schedule_city: str = ""
    schedule_check_minutes: int = 60
    schedule_reminder: int = 30
    schedule_file: Path = Path("schedule.json")

    @classmethod
    def from_env(cls, need_telegram: bool = True) -> "Config":
        load_dotenv()

        def req(name: str) -> str:
            v = os.getenv(name, "").strip()
            if not v:
                sys.exit(f"Missing {name} in .env (see .env.example)")
            return v

        region = os.getenv("DEYE_REGION", "eu").strip().lower()
        base_url = os.getenv("DEYE_BASE_URL", "").strip() or REGIONS.get(region)
        if not base_url:
            sys.exit("DEYE_REGION must be eu or us (or set DEYE_BASE_URL)")
        return cls(
            telegram_token=req("TELEGRAM_BOT_TOKEN") if need_telegram else os.getenv("TELEGRAM_BOT_TOKEN", ""),
            app_id=req("DEYE_APP_ID"),
            app_secret=req("DEYE_APP_SECRET"),
            login=req("DEYE_EMAIL"),
            password=req("DEYE_PASSWORD"),
            base_url=base_url,
            device_sn=os.getenv("DEYE_DEVICE_SN", "").strip(),
            voltage_keys=[k.strip() for k in os.getenv("GRID_VOLTAGE_KEYS", "").split(",") if k.strip()],
            allowed_chats={int(x) for x in os.getenv("ALLOWED_CHAT_IDS", "").replace(" ", "").split(",") if x},
            on_voltage=float(os.getenv("ON_VOLTAGE", "150")),
            off_voltage=float(os.getenv("OFF_VOLTAGE", "100")),
            confirm=max(1, int(os.getenv("CONFIRM_READINGS", "1"))),
            poll_seconds=max(30, int(os.getenv("POLL_SECONDS", "60"))),
            max_data_age=int(os.getenv("MAX_DATA_AGE_SECONDS", "900")),
            stale_alert_seconds=int(os.getenv("STALE_ALERT_MINUTES", "20")) * 60,
            tz=ZoneInfo(os.getenv("TIMEZONE", "Europe/Kyiv")),
            lang="en" if os.getenv("LANGUAGE", "uk").lower().startswith("en") else "uk",
            state_file=Path(os.getenv("STATE_FILE", "state.json")),
            history_file=os.getenv("HISTORY_FILE", "history.db"),
            soc_key=os.getenv("SOC_KEY", "SOC"),
            battery_power_key=os.getenv("BATTERY_POWER_KEY", "BatteryPower"),
            load_key=os.getenv("LOAD_KEY", "UPSLoadPower"),
            battery_capacity_key=os.getenv("BATTERY_CAPACITY_KEY", "BatteryRatedCapacity"),
            battery_voltage_key=os.getenv("BATTERY_VOLTAGE_KEY", "BatteryVoltage"),
            battery_kwh=float(os.getenv("BATTERY_KWH", "0") or 0),
            battery_empty=float(os.getenv("BATTERY_EMPTY_PERCENT", "10")),
            low_battery_alerts=tuple(sorted({int(x) for x in os.getenv("LOW_BATTERY_ALERTS", "50,30,15").replace(" ", "").split(",") if x}, reverse=True)),
            low_voltage_alert=float(os.getenv("LOW_VOLTAGE_ALERT", "160") or 0),
            high_voltage_alert=float(os.getenv("HIGH_VOLTAGE_ALERT", "250") or 0),
            daily_summary=os.getenv("DAILY_SUMMARY_TIME", "21:00").strip(),
            quiet_hours=os.getenv("QUIET_HOURS", "23:00-07:00").strip(),
            miniapp=os.getenv("MINIAPP", "on").strip().lower() not in ("off", "0", "no", "false"),
            miniapp_port=int(os.getenv("MINIAPP_PORT", "8787") or 8787),
            miniapp_url=os.getenv("MINIAPP_URL", "").strip(),
            precharge=os.getenv("PRECHARGE", "suggest").strip().lower(),
            tune=os.getenv("AUTO_TUNE", "suggest").strip().lower(),
            weekly_report=os.getenv("WEEKLY_REPORT", "Sun 20:00").strip(),
            deepseek_key=os.getenv("DEEPSEEK_API_KEY", "").strip(),
            deepseek_model=os.getenv("DEEPSEEK_MODEL", "deepseek-flash").strip(),
            air_alerts=os.getenv("AIR_ALERTS", "on").strip().lower() in ("on", "1", "yes", "true"),
            alerts_token=os.getenv("ALERTS_IN_UA_TOKEN", "").strip(),
            air_oblast_uid=os.getenv("AIR_ALERT_OBLAST_UID", "9").strip(),
            air_place=os.getenv("AIR_ALERT_PLACE", "Дніпро").strip(),
            air_check_seconds=int(os.getenv("AIR_ALERT_CHECK_SECONDS", "15") or 15),
            ua_alarm_key=os.getenv("UKRAINEALARM_API_KEY", "").strip(),
            ua_alarm_regions=os.getenv("UKRAINEALARM_REGION_IDS", "").strip(),
            air_free_source=os.getenv("AIR_ALERT_FREE_SOURCE", "off").strip().lower() in ("on", "1", "yes", "true"),
            air_default_on=os.getenv("AIR_ALERT_DEFAULT", "off").strip().lower() in ("on", "1", "yes", "true"),
            neptun=os.getenv("NEPTUN", "on").strip().lower() in ("on", "1", "yes", "true"),
            neptun_seconds=float(os.getenv("NEPTUN_SECONDS", "15") or 15),
            backup_time=os.getenv("BACKUP_TIME", "03:30").strip(),
            appliance_hints=os.getenv("APPLIANCE_HINTS", "on").strip().lower() in ("on", "1", "yes", "true"),
            morning_brief=os.getenv("MORNING_BRIEF", "07:00").strip(),
            review_time=os.getenv("REVIEW_TIME", "06:50").strip(),
            bms_nudge=os.getenv("BMS_NUDGE", "auto").strip().lower(),
            charge_strategy=os.getenv("CHARGE_STRATEGY", "voltage").strip().lower(),
            grid_up_volts=float(os.getenv("GRID_UP_VOLTS", "170") or 170),
            grid_low_volts=float(os.getenv("GRID_LOW_VOLTS", "160") or 160),
            grid_low_step_kw=float(os.getenv("GRID_LOW_STEP_KW", "0.5") or 0.5),
            grid_hard_to_min=os.getenv("GRID_HARD_TO_MIN", "0").strip().lower() in ("1", "true", "on", "yes"),
            grid_soft_kw=float(os.getenv("GRID_SOFT_KW", "0") or 0),
            grid_preset_kw=float(os.getenv("GRID_PRESET_KW", "0") or 0),
            grid_dip_soft=os.getenv("GRID_DIP_SOFT", "0").strip().lower() in ("1", "true", "on", "yes"),
            grid_soft_wait_min=float(os.getenv("GRID_SOFT_WAIT_MIN", "10") or 10),
            air_silent=os.getenv("AIR_ALERT_SILENT", "on").strip().lower() in ("on", "1", "yes", "true"),
            healthcheck_url=os.getenv("HEALTHCHECK_URL", "").strip(),
            downtime_notices=os.getenv("DOWNTIME_NOTICES", "off").strip().lower() in ("on", "1", "yes", "true"),
            panel_min_seconds=float(os.getenv("PANEL_MIN_SECONDS", "0") or 0),
            weather=os.getenv("WEATHER", "on").strip().lower() in ("on", "1", "yes", "true"),
            weather_lat=float(os.getenv("WEATHER_LAT", "48.4647") or 48.4647),
            weather_lon=float(os.getenv("WEATHER_LON", "35.0462") or 35.0462),
            charge_mode=os.getenv("CHARGE_CONTROL", "off").strip().lower(),
            charge_bands=os.getenv("CHARGE_BANDS", "145:20,160:40,170:60,180:100"),
            charge_max_amps=int(os.getenv("CHARGE_MAX_AMPS", "100")),
            charge_hold_minutes=float(os.getenv("CHARGE_HOLD_MINUTES", "10")),
            charge_min_amps=int(os.getenv("CHARGE_MIN_AMPS", "5")),
            charge_step_amps=int(os.getenv("CHARGE_STEP_AMPS", "5") or 0),
            charge_down_amps=int(os.getenv("CHARGE_DOWN_AMPS", "10") or 0),
            charge_sag_reset=os.getenv("CHARGE_SAG_RESET", "off").strip().lower() in ("on", "1", "yes", "true"),
            charge_step_notices=os.getenv("CHARGE_STEP_NOTICES", "off").strip().lower() in ("on", "1", "yes", "true"),
            charge_setting=(os.getenv("CHARGE_SETTING", "max").strip().lower() or "max"),
            charge_floor_volts=float(os.getenv("CHARGE_FLOOR_VOLTS", "160") or 0),
            charge_up_volts=float(os.getenv("CHARGE_UP_VOLTS", "165") or 0),
            charge_recover_volts=float(os.getenv("CHARGE_RECOVER_VOLTS", "10") or 0),
            charge_hard_volts=float(os.getenv("CHARGE_HARD_VOLTS", "150") or 0),
            hold_min_volts=float(os.getenv("HOLD_MIN_VOLTS", "158") or 158),
            hold_fast_seconds=float(os.getenv("HOLD_FAST_SECONDS", "40") or 40),
            hold_fast_min_volts=float(os.getenv("HOLD_FAST_MIN_VOLTS", "175") or 175),
            fast_return=(os.getenv("FAST_RETURN", "on") or "on").strip().lower(),
            fast_return_min_volts=float(os.getenv("FAST_RETURN_MIN_VOLTS", "170") or 170),
            climb_rules=(os.getenv("CLIMB_RULES", "on") or "on").strip().lower(),
            charge_now_step_amps=int(os.getenv("CHARGE_NOW_STEP_AMPS", "15") or 15),
            local_holds=(os.getenv("LOCAL_HOLDS", "on") or "on").strip().lower(),
            fast_hold_local_s=float(os.getenv("FAST_HOLD_LOCAL_S", "20") or 0),
            fast_rules_min_v=float(os.getenv("FAST_RULES_MIN_V", "180") or 0),
            fast_recover_s=float(os.getenv("FAST_RECOVER_S", "600") or 0),
            fast_f56_keep=(os.getenv("FAST_F56_KEEP", "on") or "on").strip().lower(),
            restart_keep=(os.getenv("RESTART_KEEP", "on") or "on").strip().lower(),
            trip_learn=(os.getenv("TRIP_LEARN", "on") or "on").strip().lower(),
            auto_step_high_min_v=float(os.getenv("AUTO_STEP_HIGH_MIN_V", "190") or 0),
            inverter_trip_v=float(os.getenv("INVERTER_TRIP_V", "185") or 0),
            sag_margin_volts=float(os.getenv("SAG_MARGIN_VOLTS", "2") or 2),
            relay_floor_margin_volts=float(os.getenv("RELAY_FLOOR_MARGIN_VOLTS", "5") or 5),
            hold_max_swing_volts=float(os.getenv("HOLD_MAX_SWING_VOLTS", "12") or 12),
            fast_fall_volts=float(os.getenv("FAST_FALL_VOLTS", "8") or 8),
            post_down_hold_seconds=float(os.getenv("POST_DOWN_HOLD_SECONDS", "180") or 180),
            standby_alert_min=float(os.getenv("STANDBY_ALERT_MIN", "5") or 5),
            reserve_soc=float(os.getenv("RESERVE_SOC", "30") or 0),
            peak_safe=os.getenv("PEAK_SAFE", "off").strip().lower(),
            peak_safe_kw=float(os.getenv("PEAK_SAFE_KW", "7") or 0),
            grid_power_key=os.getenv("GRID_POWER_KEY", "TotalGridPower"),
            grid_limit_kw=float(os.getenv("GRID_LIMIT_KW", "0") or 0),
            schedule_channel=os.getenv("SCHEDULE_CHANNEL", "").strip().lstrip("@"),
            schedule_queue=os.getenv("SCHEDULE_QUEUE", "1.1").strip(),
            schedule_city=os.getenv("SCHEDULE_CITY", "").strip(),
            schedule_check_minutes=max(10, int(os.getenv("SCHEDULE_CHECK_MINUTES", "60"))),
            schedule_reminder=int(os.getenv("SCHEDULE_REMINDER_MINUTES", "30") or 0),
            schedule_file=Path(os.getenv("SCHEDULE_FILE", "schedule.json")),
        )


# ----------------------------------------------------------------------------
# Texts
# ----------------------------------------------------------------------------
TEXTS = {
    "uk": {
        "btn": "💡 Світло",
        "btn_batt": "🔋 Батарея",
        "btn_more": "⋯ Ще",
        "btn_app": "✨ Застосунок",
        "air_on": "🚨 <b>{k}</b> · {p}\n<b>Прямуйте в укриття.</b>",
        "btn_air_on": "🚨 Тривоги: увімкнено ✓", "btn_air_off": "🔕 Тривоги: вимкнено",
        "air_pref_on": "🚨 Сповіщення про повітряні тривоги в Дніпрі увімкнено для цього чату.",
        "air_pref_off": "🔕 Сповіщення про тривоги вимкнено для цього чату. Увімкнути знову: ⋯ Ще або /alerts on.",
        "air_group_owner": "У групі тривоги вмикає чи вимикає власник бота.",
        "air_not_set": "(Тривоги почнуть приходити, щойно власник підключить джерело.)",
        "air_threat": "Загроза: {x}",
        "air_more": "🚨 <b>Нова загроза</b>: {x}",
        "air_off": "✅ <b>Відбій тривоги</b> · {p}\nТривала {d}",
        "air_now": "🚨 <b>{k}</b> · {p} з {s}",
        "btn_week": "📊 Підсумок тижня",
        "btn_weather": "🌤 Погода",
        "wx_title": "<b>🌤 Погода, {p}</b>",
        "wx_now": "Зараз {i} {t}°, {d}",
        "wx_day": "{n}: {i} {lo}…{hi}°, {d}{g}",
        "wx_gust": ", пориви до {g} км/год",
        "wx_today": "Сьогодні", "wx_tomorrow": "Завтра", "wx_after": "Післязавтра",
        "wx_risk": "⚠️ {n}: {r}. Мережа може зникнути, краще тримати батарею зарядженою.",
        "wx_risk_frost": "мороз до {t}°", "wx_risk_wind": "вітер до {g} км/год", "wx_risk_storm": "{d}",
        "wx_none": "Прогноз поки недоступний.",
        "wx_cold": "Мороз до {t}° під час відключення: запас +{m}% на обігрів.",
        "btn_tune": "📐 Підлаштувати кроки",
        "gap": "⚠️ Бот не працював з {a} до {b} ({d}). Мабуть, Mac спав або не було інтернету. Сповіщення за цей час могли не прийти.",
        "anom_load": "⚠️ <b>Незвично велике споживання: {p}</b>. Зазвичай о цій порі до {u}. Перевірте, чи не забули щось увімкнене.",
        "pc_offer": "🔋 <b>Варто підзарядитися</b>: за графіком відключення {s}–{e} (через {h}). При звичному споживанні знадобиться ≈ {need} кВт·год, а в батареї зараз ≈ {have}. Раджу зарядити до {soc}%.",
        "pc_yes": "⚡ Зарядити швидше", "pc_no": "Не треба",
        "pc_started": "⚡ Підзаряджаю: кроки вгору кожну хвилину, поки дозволяє напруга і ліміт 7 кВт.",
        "tune_wait": "🎛 Ще збираю дані про мережу ({d} дн. з потрібних 2). Запропоную кроки, коли буде достатньо.",
        "tune_text": "🎛 <b>Кроки зарядки під вашу мережу</b>\nЗа 2 тижні напруга: зазвичай {p50} В, низька {p10} В, висока {p90} В.{drop}\nЗараз: {now}\nПропоную: <b>{new}</b>, крок вгору кожні {hold} хв.",
        "tune_drop": "\nОдразу після відключення напруга нижча на ≈ {v} В.",
        "tune_same": "✅ Поточні кроки вже підходять.",
        "tune_yes": "✅ Застосувати", "tune_no": "Залишити як є",
        "tune_done": "✅ Нові кроки застосовано.",
        "wk_title": "🗓 <b>Підсумок тижня</b>",
        "wk_out": "🔌 {n} відключень, без світла {h} год{tr}",
        "wk_more": " (на {d} год більше, ніж минулого тижня)", "wk_less": " (на {d} год менше, ніж минулого тижня)", "wk_same": " (як минулого тижня)",
        "wk_house": "🏠 Будинок спожив {k} кВт·год (≈ {d} на день)",
        "wk_grid": "↘️ З мережі взято {k} кВт·год",
        "wk_charged": "🔋 Батарея набрала від мережі {k} кВт·год",
        "wk_peak_ok": "✅ Пік з мережі {p} кВт, ліміт {l} кВт дотримано",
        "wk_peak_over": "⚠️ Пік з мережі {p} кВт, понад ліміт {l} кВт ≈ {m} хв",
        "wk_volt": "📶 Середня напруга {v} В, низька напруга {h} год",
        "wk_days": "Найкращий день: {b} · найгірший: {w}",
        "wk_batt": "🔋 Реальна ємність батареї ≈ {k} кВт·год ({p}% від паспортної)",
        "wk_batt_low": "⚠️ Батарея помітно втратила ємність",
        "wk_peak_hour": "⏰ Найбільше споживаєте о {h}:00 (≈ {p})",
        "bf_usual": "🧠 За вашим звичним споживанням по годинах: <b>{d}</b> (до ≈ {at})",
        "ask_nokey": "Напишіть питання, і я відповім, щойно в .env з'явиться DEEPSEEK_API_KEY. А поки: 💡 світло, 🔋 батарея, 🗓 графік.",
        "ask_fail": "Не вдалося отримати відповідь. Спробуйте ще раз трохи згодом.",
        "btn_share": "📤 Надіслати запрошення",
        "invite_share": "Запрошення до бота про світло й батарею",
        "whatsnew": "✨ <b>Бот оновився</b>\n\n⚡ Стан тепер картинкою: напруга, батарея й графік на день\n📌 Жива панель: закріплене повідомлення оновлюється саме (⋯ Ще)\n✨ Застосунок: кнопка біля поля вводу, графіки й налаштування\n🔋 На скільки вистачить батареї: кнопка 🔋\n🚨 Сповіщення про аварійні відключення\n🌙 Тихі години 23:00–07:00",
        "btn_dash": "📌 Жива панель",
        "btn_refresh": "↻ Оновити",
        "btn_charge": "⚙️ Зарядка",
        "btn_invite": "🔗 Запросити",
        "btn_users": "👥 Доступ",
        "placeholder": "Світло, батарея, графік…",
        "menu": "<b>Меню</b>\n📌 Жива панель: одне закріплене повідомлення, яке оновлюється само.\n🌙 Тихі години {q}: повідомлення без звуку, кроки зарядки не надсилаються. Про світло й аварійні відключення сповіщаю завжди.",
        "dash_caption": "<i>Оновлено {t}</i>",
        "dash_refreshing": "Оновлюю…",
        "card_step": "крок {l} з {n}",
        "card_test": "тест",
        "bf_title": "🔋 <b>Батарея {soc}%</b> · доступно ≈ {kwh} з {tot} кВт·год (до {e}%)",
        "bf_now": "⏳ Зараз будинок {p}: вистачить на <b>{d}</b> (до ≈ {at})",
        "bf_avg": "📉 Середнє за 3 год {p}: на <b>{d}</b> (до ≈ {at})",
        "bf_peak": "⚠️ Якщо як у пік {p}: на {d} (до ≈ {at})",
        "bf_full": "⬆️ Заряджається {p}: повна через {d} (≈ {at})",
        "bf_unknown": "🔋 Немає даних про батарею від інвертора.",
        "btn_stats": "📊 Статистика",
        "btn_chart": "📈 Динаміка",
        "battery": "🔋 {soc}",
        "charging": "⬆️ заряджається {p}",
        "discharging": "⬇️ віддає {p}",
        "load": "🏠 будинок {p}",
        "left": "⏳ вистачить ≈ на {d}",
        "low_batt": "🪫 <b>Батарея {soc}%</b>\nСвітла немає {d}",
        "batt_short": "⚠️ <b>Може не вистачити</b>\nСяде ≈ {e}, світло о {t}\nПорада: /economy",
        "batt_ok_till": "✅ Вистачить до світла о {t}",
        "volt_low": "📶 <b>Низька напруга: {v}</b>",
        "volt_high": "📶 <b>Висока напруга: {v}</b>",
        "volt_ok": "✅ <b>Напруга в нормі</b> · {v}",
        "stats_title": "📊 <b>Статистика відключень</b>",
        "stats_line": "<b>{name}:</b> без світла {d}",
        "stats_count": " ({n} відкл., найдовше {l})",
        "stats_none": "<b>{name}:</b> світло було весь час",
        "stats_nodata": "<b>{name}:</b> ще немає даних",
        "stats_volt": "   Напруга: мін {a} / сер {b} / макс {c}",
        "today": "Сьогодні", "yesterday": "Вчора", "week": "7 днів",
        "summary": "🌙 <b>Підсумок дня</b>",
        "no_chart": "Ще недостатньо даних для графіка. Спробуйте за кілька хвилин.",
        "ch_test": "🧪 <b>Тест:</b> зарядку від мережі змінив би на <b>{a}</b> (напруга {v}, {why})",
        "ch_live": "⚙️ Зарядка від мережі: <b>{a}</b> (напруга {v}, {why})",
        "ch_fail": "❗ Не вдалося змінити зарядку на {a}: {e}",
        "ch_confirmed": "✅ Інвертор підтвердив: зарядка від мережі {a}",
        "ch_unconfirmed": "⚠️ Команду {a} відправлено, але інвертор не підтвердив (статус {s}). Перевірте в Deye Cloud.",
        "ch_sent_noid": "⚠️ Команду {a} прийнято Deye Cloud, але без номера замовлення, підтвердження не отримав.",
        "auto_not_live": "Зараз тестовий режим, налаштування інвертора не змінюються.",
        "auto_on": "✅ Автокерування зарядкою знову увімкнено.",
        "auto_off": "⏸ Автокерування вимкнено, повертаю ваші налаштування:",
        "auto_state_on": "✅ Автокерування увімкнено. /auto off — ручний режим (бот зупиняється, нічого не записує).",
        "auto_state_off": "⏸ Автокерування на паузі. /auto on щоб увімкнути.",
        "auto_peak_off": "• ліміт споживання з мережі вимкнено",
        "auto_max": "• макс. струм заряду батареї {a} А, як було",
        "max_set": "⚙️ Макс. струм заряду батареї: {old} А → <b>{new} А</b>, щоб зарядка могла дійти до 5,5 кВт",
        "max_what": "макс. струм заряду {a} А",
        "auto_gc_off": "• зарядку від мережі вимкнено, як було",
        "auto_gc_amps": "• зарядка від мережі {a} А, як було",
        "auto_gc_unknown": "• попередній струм зарядки невідомий, перевірте в Deye Cloud",
        "auto_resume_hint": "Увімкнути знову: /auto on",
        "restore_btn": "↩️ Повернути мої налаштування",
        "restore_ask": "Вимкнути автокерування зарядкою і повернути налаштування інвертора, які були до нього?",
        "restore_yes": "Так",
        "restore_no": "Скасувати",
        "restore_cancel": "Гаразд, нічого не змінюю.",
        "restore_owner_only": "Тільки власник бота може це зробити.",
        "ch_off": "вимкнено",
        "ch_up": "напруга тримається, крок вгору",
        "ch_outage": "світло зникло: почнемо з малого струму, коли повернеться",
        "ch_limit_down": "будинок споживає багато, тримаю мережу до {kw} кВт",
        "ch_limit_up": "споживання впало, в межах {kw} кВт можна більше",
        "ch_down": "напруга просіла, крок вниз",
        "ch_status": "⚙️ <b>Керування зарядкою</b>: {mode}\nЗараз: {a} (рівень {lvl} з {n})\nСмуги: {bands}\nМакс: {max} А, крок вгору після {hold} хв стабільної напруги",
        "ch_limit": "Ліміт споживання з мережі: {kw} кВт{note}",
        "ch_limit_test": " (тест: лише рахую)",
        "ch_applied": "Остання команда (з урахуванням ліміту): {a}",
        "ch_started": "🧪 Керування зарядкою запущено в <b>тестовому режимі</b>: я лише писатиму, що змінив би, налаштування інвертора не змінюються.\nЗараз напруга {v}. Перший крок буде після {hold} хв стабільної напруги.",
        "ch_mode": {"off": "вимкнено", "test": "🧪 тест (налаштування не змінюються)", "on": "✅ увімкнено"},
        "btn_sched": "🗓 Графік",
        "btn_evening": "🌆 Що буде ввечері?",
        "sch_title": "🗓 <b>Графік відключень, черга {q}</b>",
        "sch_day": "<b>{d}:</b>",
        "sch_off": "   🔌 Немає світла: {r}",
        "sch_on": "   💡 Світло: {r}",
        "sch_none_day": "   ✅ Відключень не заплановано",
        "sch_unknown": "Графіка на сьогодні й завтра ще немає в каналі.",
        "sch_now_off": "🗓 За графіком зараз відключення до {t}",
        "sch_next_off": "🗓 За графіком наступне відключення о {t}{day}",
        "sch_next_on": "🗓 За графіком світло з {t}",
        "sch_tomorrow": " (завтра)",
        "sch_new": "🗓 <b>Новий графік на {d}</b> (черга {q})",
        "sch_changed": "🔄 <b>Графік на {d} змінився</b> (черга {q})",
        "sch_notice": "📢 <b>Повідомлення від енергокомпанії:</b>\n{t}",
        "sch_remind": "⏰ За графіком о {t} відключення світла (до {e})",
        "sch_src": "Джерело: t.me/{c}",
        "sch_em_on": "🚨 <b>Екстрені аварійні відключення{c}</b>\nГрафіки погодинних відключень зараз не діють. Світло можуть вимкнути будь-коли.",
        "sch_em_off": "✅ <b>Аварійні відключення скасовано{c}</b>\nПовертаються графіки погодинних відключень.",
        "sch_em_banner": "🚨 <b>Діють аварійні відключення{c}</b> з {t}. Графік нижче зараз не діє.",
        "req_sent": "Запит на доступ надіслано власнику бота. Я напишу, коли він підтвердить.",
        "invite": "🔗 <b>Посилання-запрошення</b> (одноразове, діє 7 днів):\n{link}\n\nПерешліть його людині: вона відкриє бота й одразу отримає доступ.",
        "invite_used": "✅ {name} приєднався за запрошенням.",
        "req_owner": "🙋 <b>{name}</b> просить доступ до бота (id <code>{id}</code>).",
        "req_ok_btn": "✅ Дозволити", "req_no_btn": "❌ Відхилити",
        "req_approved": "✅ Доступ надано: {name}",
        "req_denied": "❌ Відхилено: {name}",
        "req_you_ok": "✅ Власник надав вам доступ!",
        "req_you_no": "Власник відхилив запит на доступ.",
        "users": "👥 <b>Мають доступ</b>\n{u}\n\nНатисніть ✕, щоб забрати доступ.",
        "revoked": "Доступ забрано: {id}",
        "on": "💡 <b>Світло з'явилося!</b> · {v}",
        "off": "🔌 <b>Світло зникло</b>",
        "was_off": "Не було {d}",
        "was_on": "Було {d}",
        "now": "📶 <b>{v}</b>",
        "phases": "Фази: {p}",
        "freq": " · {f} Гц",
        "status_on": "💡 Світло є",
        "status_off": "🔌 Світла немає",
        "status_unknown": "❔ Стан невідомий",
        "since": " з {t} · {d}",
        "data_time": "<i>Дані інвертора {d} тому · {t}</i>",
        "stale": "⚠️ Дані старі: інвертор не оновлювався {d}. Можливо, немає зв'язку з Deye Cloud.",
        "offline": "⚠️ Deye Cloud показує інвертор офлайн.",
        "stale_alert": "📡 <b>Немає даних {d}</b>\nСповіщення можуть запізнитися",
        "stale_ok": "✅ Дані від інвертора знову надходять.",
        "error": "❗ Не вдалося отримати дані з Deye Cloud: {e}",
        "start": "Привіт! Я надсилатиму сповіщення, коли світло з'являється і зникає.\nНатисніть «💡 Світло» або /voltage, щоб перевірити напругу зараз.\n/stop — вимкнути сповіщення.",
        "stop": "Сповіщення вимкнено. /start — увімкнути знову.",
        "denied": "⛔ Немає доступу. Попросіть власника бота надіслати вам запрошення (/invite).",
        "denied_group": "⛔ Бот ще не підключений до цієї групи. Власник бота має надіслати тут /start.",
        "no_keys": "Інвертор не повідомляє напругу мережі (немає ключа GridVoltage…). Вкажіть GRID_VOLTAGE_KEYS у .env, див. /keys.",
        "keys": "Ключі інвертора {sn}, пов'язані з мережею/напругою:\n{k}\n\nЗараз використовуються: {used}",
        "h": "год", "m": "хв", "lt1m": "менше хвилини", "d": "д",
        "v": "В", "w": "Вт", "kw": "кВт",
    },
    "en": {
        "btn": "💡 Power",
        "btn_batt": "🔋 Battery",
        "btn_more": "⋯ More",
        "btn_app": "✨ App",
        "air_on": "🚨 <b>{k}</b> · {p}\nGo to a shelter.",
        "btn_air_on": "🚨 Alerts: on ✓", "btn_air_off": "🔕 Alerts: off",
        "air_pref_on": "🚨 Air-raid alerts for Dnipro are on for this chat.",
        "air_pref_off": "🔕 Air-raid alerts are off for this chat. Turn back on: ⋯ More or /alerts on.",
        "air_group_owner": "In a group, the bot owner turns alerts on or off.",
        "air_not_set": "(Alerts start once the owner connects the source.)",
        "air_threat": "Threat: {x}",
        "air_more": "⚠️ <b>New threat</b>: {x}",
        "air_off": "✅ <b>All clear</b> · {p}\nLasted {d}.",
        "air_now": "🚨 <b>{k}</b> · {p} since {s}",
        "btn_week": "🗓 Weekly summary",
        "btn_weather": "🌤 Weather",
        "wx_title": "<b>🌤 Weather, {p}</b>",
        "wx_now": "Now {i} {t}°, {d}",
        "wx_day": "{n}: {i} {lo}…{hi}°, {d}{g}",
        "wx_gust": ", gusts up to {g} km/h",
        "wx_today": "Today", "wx_tomorrow": "Tomorrow", "wx_after": "Day after",
        "wx_risk": "⚠️ {n}: {r}. The grid may go down, better keep the battery charged.",
        "wx_risk_frost": "frost down to {t}°", "wx_risk_wind": "wind up to {g} km/h", "wx_risk_storm": "{d}",
        "wx_none": "No forecast yet.",
        "wx_cold": "Frost down to {t}° during the outage: +{m}% reserve for heating.",
        "btn_tune": "🎛 Tune steps",
        "gap": "⚠️ The bot was offline from {a} to {b} ({d}). The Mac was probably asleep or offline. Alerts from that time may be missing.",
        "anom_load": "⚠️ <b>Unusually high load: {p}</b>. At this hour it is usually up to {u}. Check if something was left on.",
        "pc_offer": "🔋 <b>Worth topping up</b>: scheduled outage {s}–{e} (in {h}). At your usual load it needs ≈ {need} kWh, the battery has ≈ {have}. I suggest charging to {soc}%.",
        "pc_yes": "⚡ Charge faster", "pc_no": "No thanks",
        "pc_started": "⚡ Topping up: stepping up every minute as far as voltage and the 7 kW limit allow.",
        "tune_wait": "🎛 Still learning your grid ({d} of the 2 days needed). I'll suggest steps when there's enough data.",
        "tune_text": "🎛 <b>Charge steps fitted to your grid</b>\nOver 2 weeks the voltage was usually {p50} V, low {p10} V, high {p90} V.{drop}\nNow: {now}\nSuggested: <b>{new}</b>, stepping up every {hold} min.",
        "tune_drop": "\nRight after an outage the voltage is ≈ {v} V lower.",
        "tune_same": "✅ Your current steps already fit.",
        "tune_yes": "✅ Apply", "tune_no": "Keep as is",
        "tune_done": "✅ New steps applied.",
        "wk_title": "🗓 <b>Weekly summary</b>",
        "wk_out": "🔌 {n} outages, {h} h without power{tr}",
        "wk_more": " ({d} h more than last week)", "wk_less": " ({d} h less than last week)", "wk_same": " (same as last week)",
        "wk_house": "🏠 House used {k} kWh (≈ {d} a day)",
        "wk_grid": "↘️ Took {k} kWh from the grid",
        "wk_charged": "🔋 Battery charged {k} kWh from the grid",
        "wk_peak_ok": "✅ Grid peak {p} kW, the {l} kW limit held",
        "wk_peak_over": "⚠️ Grid peak {p} kW, over the {l} kW limit for ≈ {m} min",
        "wk_volt": "📶 Average voltage {v} V, low voltage for {h} h",
        "wk_days": "Best day: {b} · worst: {w}",
        "wk_batt": "🔋 Real battery capacity ≈ {k} kWh ({p}% of rated)",
        "wk_batt_low": "⚠️ The battery has lost noticeable capacity",
        "wk_peak_hour": "⏰ You use the most at {h}:00 (≈ {p})",
        "bf_usual": "🧠 At your usual hour-by-hour load: <b>{d}</b> (until ≈ {at})",
        "ask_nokey": "Type a question and I'll answer once DEEPSEEK_API_KEY is in .env. Meanwhile: 💡 power, 🔋 battery, 🗓 schedule.",
        "ask_fail": "Couldn't get an answer. Please try again a bit later.",
        "btn_share": "📤 Send invite",
        "invite_share": "Invite to the power and battery bot",
        "whatsnew": "✨ <b>The bot got an upgrade</b>\n\n⚡ Status is now a picture: voltage, battery and today's schedule\n📌 Live panel: a pinned message that updates itself (⋯ More)\n✨ App: button next to the message box, charts and settings\n🔋 Battery time left: the 🔋 button\n🚨 Emergency outage alerts\n🌙 Quiet hours 23:00–07:00",
        "btn_dash": "📌 Live panel",
        "btn_refresh": "↻ Refresh",
        "btn_charge": "⚙️ Charging",
        "btn_invite": "🔗 Invite",
        "btn_users": "👥 Access",
        "placeholder": "Power, battery, schedule…",
        "menu": "<b>Menu</b>\n📌 Live panel: one pinned message that updates itself.\n🌙 Quiet hours {q}: messages arrive silently and charge steps are not sent. Power on/off and emergency outages always notify.",
        "dash_caption": "<i>Updated {t}</i>",
        "dash_refreshing": "Refreshing…",
        "card_step": "step {l} of {n}",
        "card_test": "test",
        "bf_title": "🔋 <b>Battery {soc}%</b> · ≈ {kwh} of {tot} kWh usable (down to {e}%)",
        "bf_now": "⏳ House now {p}: lasts <b>{d}</b> (until ≈ {at})",
        "bf_avg": "📉 3 h average {p}: <b>{d}</b> (until ≈ {at})",
        "bf_peak": "⚠️ At peak {p}: {d} (until ≈ {at})",
        "bf_full": "⬆️ Charging {p}: full in {d} (≈ {at})",
        "bf_unknown": "🔋 No battery data from the inverter.",
        "btn_stats": "📊 Stats",
        "btn_chart": "📈 Chart",
        "battery": "🔋 {soc}",
        "charging": "⬆️ charging {p}",
        "discharging": "⬇️ supplying {p}",
        "load": "🏠 house {p}",
        "left": "⏳ lasts ≈ {d}",
        "low_batt": "🪫 <b>Battery {soc}%</b>, grid has been off for {d}",
        "batt_short": "⚠️ <b>The battery may not last</b> until {t}: at this load it runs out ≈ {e}",
        "batt_ok_till": "✅ The battery will last until {t}, when power is due back",
        "volt_low": "⚠️ <b>Low grid voltage: {v}</b>",
        "volt_high": "⚠️ <b>High grid voltage: {v}</b>",
        "volt_ok": "✅ Grid voltage is back to normal: {v}",
        "stats_title": "📊 <b>Outage stats</b>",
        "stats_line": "<b>{name}:</b> off for {d}",
        "stats_count": " ({n} outages, longest {l})",
        "stats_none": "<b>{name}:</b> grid was on all the time",
        "stats_nodata": "<b>{name}:</b> no data yet",
        "stats_volt": "   Voltage: min {a} / avg {b} / max {c}",
        "today": "Today", "yesterday": "Yesterday", "week": "7 days",
        "summary": "🌙 <b>Daily summary</b>",
        "no_chart": "Not enough data for a chart yet. Try again in a few minutes.",
        "ch_test": "🧪 <b>Test:</b> would set grid charging to <b>{a}</b> (voltage {v}, {why})",
        "ch_live": "⚙️ Grid charging set to <b>{a}</b> (voltage {v}, {why})",
        "ch_fail": "❗ Could not set grid charging to {a}: {e}",
        "ch_confirmed": "✅ Inverter confirmed: grid charging {a}",
        "ch_unconfirmed": "⚠️ Sent {a}, but the inverter did not confirm (status {s}). Check Deye Cloud.",
        "ch_sent_noid": "⚠️ Deye Cloud accepted {a} but gave no order id, so it could not be confirmed.",
        "auto_not_live": "Test mode: inverter settings are not being changed.",
        "auto_on": "✅ Automatic charge control is on again.",
        "auto_off": "⏸ Automatic control off, restoring your settings:",
        "auto_state_on": "✅ Automatic charge control is on. /auto off = manual (the bot stops and writes nothing).",
        "auto_state_off": "⏸ Automatic charge control is paused. /auto on resumes it.",
        "auto_peak_off": "• grid draw limit turned off",
        "auto_max": "• battery max charge current {a} A, as before",
        "max_set": "⚙️ Battery max charge current: {old} A → <b>{new} A</b>, so charging can reach 5.5 kW",
        "max_what": "max charge current {a} A",
        "auto_gc_off": "• grid charging off, as before",
        "auto_gc_amps": "• grid charging {a} A, as before",
        "auto_gc_unknown": "• previous grid charge current unknown, check Deye Cloud",
        "auto_resume_hint": "Turn it back on: /auto on",
        "restore_btn": "↩️ Restore my settings",
        "restore_ask": "Turn off automatic charge control and put back the inverter settings you had before?",
        "restore_yes": "Yes, restore",
        "restore_no": "Cancel",
        "restore_cancel": "OK, nothing changed.",
        "restore_owner_only": "Only the bot owner can do this.",
        "ch_off": "off",
        "ch_up": "voltage holding, step up",
        "ch_outage": "grid is off: start low when it returns",
        "ch_limit_down": "house uses a lot, keeping the grid under {kw} kW",
        "ch_limit_up": "house uses less now, more fits under {kw} kW",
        "ch_down": "voltage sagged, step down",
        "ch_status": "⚙️ <b>Charge control</b>: {mode}\nNow: {a} (level {lvl} of {n})\nBands: {bands}\nMax: {max} A, step up after {hold} min of steady voltage",
        "ch_limit": "Grid draw limit: {kw} kW{note}",
        "ch_limit_test": " (test: only calculated)",
        "ch_applied": "Last command (after the limit): {a}",
        "ch_started": "🧪 Charge control started in <b>test mode</b>: I only report what I would change; inverter settings stay as they are.\nVoltage now {v}. The first step comes after {hold} min of steady voltage.",
        "ch_mode": {"off": "off", "test": "🧪 test (no settings change)", "on": "✅ on"},
        "btn_sched": "🗓 Schedule",
        "btn_evening": "🌆 Tonight?",
        "sch_title": "🗓 <b>Outage schedule, queue {q}</b>",
        "sch_day": "<b>{d}:</b>",
        "sch_off": "   🔌 Off: {r}",
        "sch_on": "   💡 On: {r}",
        "sch_none_day": "   ✅ No outages planned",
        "sch_unknown": "No schedule for today or tomorrow in the channel yet.",
        "sch_now_off": "🗓 Scheduled outage now, until {t}",
        "sch_next_off": "🗓 Next scheduled outage at {t}{day}",
        "sch_next_on": "🗓 Scheduled power from {t}",
        "sch_tomorrow": " (tomorrow)",
        "sch_new": "🗓 <b>New schedule for {d}</b> (queue {q})",
        "sch_changed": "🔄 <b>Schedule for {d} changed</b> (queue {q})",
        "sch_notice": "📢 <b>Notice from the power company:</b>\n{t}",
        "sch_remind": "⏰ Scheduled outage at {t} (until {e})",
        "sch_src": "Source: t.me/{c}",
        "sch_em_on": "🚨 <b>Emergency outages{c}</b>\nHourly schedules are suspended. Power can go off at any time.",
        "sch_em_off": "✅ <b>Emergency outages cancelled{c}</b>\nHourly schedules apply again.",
        "sch_em_banner": "🚨 <b>Emergency outages in effect{c}</b> since {t}. The schedule below is suspended.",
        "req_sent": "Your request was sent to the bot owner. I'll tell you when they answer.",
        "invite": "🔗 <b>Invite link</b> (one use, valid 7 days):\n{link}\n\nSend it to the person: they open the bot and get access right away.",
        "invite_used": "✅ {name} joined with an invite.",
        "req_owner": "🙋 <b>{name}</b> asks for access to the bot (id <code>{id}</code>).",
        "req_ok_btn": "✅ Allow", "req_no_btn": "❌ Deny",
        "req_approved": "✅ Access given: {name}",
        "req_denied": "❌ Denied: {name}",
        "req_you_ok": "✅ The owner gave you access!",
        "req_you_no": "The owner denied your request.",
        "users": "👥 <b>Have access</b>\n{u}\n\nTap ✕ to remove someone.",
        "revoked": "Access removed: {id}",
        "on": "💡 <b>Grid power is back!</b> · {v}",
        "off": "🔌 <b>Grid power is off</b>",
        "was_off": "It was off for {d}",
        "was_on": "It was on for {d}",
        "now": "📶 <b>{v}</b>",
        "phases": "Phases: {p}",
        "freq": " · {f} Hz",
        "status_on": "💡 Grid on",
        "status_off": "🔌 Grid off",
        "status_unknown": "❔ State unknown",
        "since": " since {t} · {d}",
        "data_time": "<i>Inverter data: {t}, {d} ago</i>",
        "stale": "⚠️ Data is old: the inverter has not updated for {d}. It may have lost its connection to Deye Cloud.",
        "offline": "⚠️ Deye Cloud shows the inverter as offline.",
        "stale_alert": "⚠️ No fresh data from the inverter for {d}. Grid alerts may be delayed.",
        "stale_ok": "✅ The inverter is sending data again.",
        "error": "❗ Could not get data from Deye Cloud: {e}",
        "start": "Hi! I will message you when grid power comes on and goes off.\nTap “💡 Power” or send /voltage to check the voltage now.\n/stop turns alerts off.",
        "stop": "Alerts are off. /start turns them on again.",
        "denied": "⛔ No access. Ask the bot owner for an invite (/invite).",
        "denied_group": "⛔ The bot is not connected to this group yet. The bot owner has to send /start here.",
        "no_keys": "The inverter reports no grid voltage (no GridVoltage… key). Set GRID_VOLTAGE_KEYS in .env, see /keys.",
        "keys": "Grid and voltage keys of inverter {sn}:\n{k}\n\nIn use now: {used}",
        "h": "h", "m": "min", "lt1m": "under a minute", "d": "d",
        "v": "V", "w": "W", "kw": "kW",
    },
}


# Reply-keyboard labels renamed 2026-12-18 (design audit): old keyboards keep working until the next /start.
LEGACY_VOLTAGE_BTNS = ("⚡ Напруга", "⚡ Voltage")


def num(x: float, d: int = 1, uk: bool = True) -> str:
    """A number for people: Ukrainian copy uses the decimal comma (design audit 2026-12-18 #2): 1,4 · 16,2 · 50."""
    s = f"{float(x):.{d}f}"
    return s.replace(".", ",") if uk else s


_NBSP_UNITS = re.compile(r"(\d) (кВт·год|кВт|Вт|В|А|Гц|грн|год|хв|дн|°C|kWh|kW|W|V|A|Hz|h|min)(?![\w·])")


def nbsp_units(text):
    """Design audit 2026-12-18 §2.2: a number never splits from its unit at a line break (1,4 кВт, 203 В, 2 год 13 хв),
    and «≈» keeps to its number. Applied to every text the bot sends to Telegram (TgBot), so the tests keep reading
    plain spaces."""
    if not isinstance(text, str) or not text:
        return text
    return _NBSP_UNITS.sub("\\1\u00a0\\2", text).replace("≈ ", "≈\u00a0")


def tg_bot_class():
    """telegram.ext.ExtBot that puts non-breaking spaces between numbers and units in every text and caption."""
    from telegram.ext import ExtBot

    class TgBot(ExtBot):
        async def send_message(self, chat_id, text, *a, **kw):
            return await super().send_message(chat_id, nbsp_units(text), *a, **kw)

        async def edit_message_text(self, text, *a, **kw):
            return await super().edit_message_text(nbsp_units(text), *a, **kw)

        async def edit_message_caption(self, *a, **kw):
            if "caption" in kw:
                kw["caption"] = nbsp_units(kw["caption"])
            return await super().edit_message_caption(*a, **kw)

        async def send_photo(self, chat_id, photo, *a, **kw):
            if "caption" in kw:
                kw["caption"] = nbsp_units(kw["caption"])
            return await super().send_photo(chat_id, photo, *a, **kw)
    return TgBot


def fmt_duration(seconds: float, t: dict) -> str:
    minutes = int(max(0, seconds) // 60)
    if minutes < 1:
        return t["lt1m"]
    h, m = divmod(minutes, 60)
    if h >= 48:                                   # «2 д 3 год» reads better than «51 год»
        return f"{h // 24} {t.get('d', 'd')} {h % 24} {t['h']}" if h % 24 else f"{h // 24} {t.get('d', 'd')}"
    if h and m:
        return f"{h} {t['h']} {m} {t['m']}"
    if h:
        return f"{h} {t['h']}"
    return f"{m} {t['m']}"


# ----------------------------------------------------------------------------
# Grid logic (pure, unit-tested)
# ----------------------------------------------------------------------------
def grid_voltages(reading: Reading, keys: list[str]) -> dict[str, float]:
    keys = keys or reading.grid_voltage_keys()
    out = {}
    for k in keys:
        v = reading.number(k)
        if v is not None:
            out[k] = v
    return out


def classify(voltage: float | None, previous: str | None, on_v: float, off_v: float) -> str | None:
    """'on' / 'off' with hysteresis; between thresholds keep the previous state."""
    if voltage is None:
        return previous
    if voltage >= on_v:
        return "on"
    if voltage < off_v:
        return "off"
    return previous


def grid_unusable(r) -> str | None:
    """Voltage alone can lie: a dead line can float at 150+ V. 'frequency' when the grid frequency is
    far from 50 Hz (not a real grid: counts as off); 'relay' when the inverter keeps its grid relay open
    (grid there but not used, e.g. out of its voltage range or still in the reconnect delay)."""
    f = r.number("GridFrequency")
    if f is not None and f > 1 and not (45.0 <= f <= 55.0):
        return "frequency"
    rel = r.values.get("GridRelayStatus")
    if rel and str(rel[0]).strip().lower() in ("break", "open", "off", "disconnected"):
        return "relay"
    return None


def voltage_alert_state(v: float, previous: str | None, low: float, high: float, margin: float = 5) -> str | None:
    """'low' / 'high' / None (normal), with a margin so it does not flap."""
    if low and v < low:
        return "low"
    if high and v > high:
        return "high"
    if previous == "low" and low and v < low + margin:
        return "low"
    if previous == "high" and high and v > high - margin:
        return "high"
    return None


@dataclass
class Battery:
    soc: float | None
    power: float | None  # W, positive = discharging, negative = charging (Deye's sign)
    load: float | None   # W used by the house (backup output)
    hours_left: float | None


def battery_kwh(r: Reading, cfg: Config) -> float | None:
    kwh = cfg.battery_kwh
    if not kwh:
        ah = r.number(cfg.battery_capacity_key)
        volts = r.number(cfg.battery_voltage_key) or 51.2
        if ah:
            kwh = ah * (volts if 40 <= volts <= 60 else 51.2) / 1000
    return kwh or None


def battery_info(r: Reading, cfg: Config) -> Battery:
    soc = r.number(cfg.soc_key)
    power = r.number(cfg.battery_power_key)
    load = r.number(cfg.load_key)
    hours = None
    kwh = battery_kwh(r, cfg)
    draw = power if power is not None and power > 0 else (load / 0.95 if load else None)
    if soc is not None and kwh and draw and draw > 30:
        usable = kwh * max(0.0, soc - cfg.battery_empty) / 100
        hours = usable * 1000 / draw
    return Battery(soc, power, load, hours)


class Obj_ctx:
    """Minimal stand-in for a handler context when only .bot is needed."""
    def __init__(self, bot, application=None):
        self.bot = bot
        self.application = application


class State:
    """Persisted between restarts so a restart never sends a false alert."""

    def __init__(self, path: Path):
        self.path = path
        self.grid: str | None = None  # 'on' | 'off' | None
        self.since: float | None = None
        self.chats: set[int] = set()
        self.owner_claimed = False
        self.owners: set[int] = set()  # Telegram user ids allowed to add chats
        self.approved: dict[str, str] = {}  # user id -> name, approved by an owner
        self.stale_alerted = False
        self.pending: str | None = None
        self.pending_count = 0
        self.pending_last_collected: float | None = None
        self.battery_alerted: list[int] = []  # low-battery thresholds already sent this outage
        self.volt_alert: str | None = None    # 'low' / 'high' while an alert is active
        self.volt_pending: str | None = None
        self.volt_pending_count = 0
        self.last_collected: float | None = None
        self.last_ok: float = time.time()
        self.load()

    def load(self) -> None:
        try:
            d = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return
        self.grid = d.get("grid")
        self.since = d.get("since")
        self.chats = {int(c) for c in d.get("chats", [])}
        self.owner_claimed = bool(d.get("owner_claimed"))
        self.owners = {int(u) for u in d.get("owners", [])}
        self.approved = dict(d.get("approved", {}))
        if self.owner_claimed and not self.owners:  # state from an older version
            self.owners = {c for c in self.chats if c > 0}
        self.stale_alerted = bool(d.get("stale_alerted"))
        self.battery_alerted = list(d.get("battery_alerted", []))
        self.volt_alert = d.get("volt_alert")

    def save(self) -> None:
        safeio.write_json(self.path, {
            "grid": self.grid, "since": self.since, "chats": sorted(self.chats),
            "owner_claimed": self.owner_claimed,
            "owners": sorted(self.owners), "stale_alerted": self.stale_alerted,
            "battery_alerted": self.battery_alerted, "volt_alert": self.volt_alert,
            "approved": self.approved,
        }, durable=True, indent=2)

    def observe(self, new: str | None, at: float, collected: float | None, confirm: int) -> str | None:
        """Feed one classified reading. Returns 'on'/'off' when the grid state
        changes and an alert should go out, else None."""
        if new is None:
            return None
        if self.grid is None:  # first ever reading: remember it, no alert
            self.grid, self.since = new, at
            self.pending, self.pending_count = None, 0
            self.save()
            return None
        if new == self.grid:
            self.pending, self.pending_count = None, 0
            return None
        # A different state: count it only once per inverter upload.
        if new != self.pending:
            self.pending, self.pending_count, self.pending_last_collected = new, 1, collected
        elif collected is None or collected != self.pending_last_collected:
            self.pending_count += 1
            self.pending_last_collected = collected
        if self.pending_count < confirm:
            return None
        self.grid, self.since = new, at
        self.pending, self.pending_count = None, 0
        self.save()
        return new


# ----------------------------------------------------------------------------
# Bot
# ----------------------------------------------------------------------------
def _photo_id(msg) -> str | None:
    """Telegram file_id of the largest size of a sent photo, to resend it without uploading again."""
    try:
        fid = msg.photo[-1].file_id
        return fid if isinstance(fid, str) else None
    except (AttributeError, IndexError, TypeError):
        return None


class GridBot:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.t = TEXTS[cfg.lang]
        # every order is logged with its source (B2, 2026-12-17): see control_log.OrderLog
        # safeguards (owner 2026-12-17): every charge-current raise is +5 A at most, after a stable hold (no reading
        # under HOLD_MIN_VOLTS, relay closed, Hz in range, no alarm, BMS allows); peak shaving is never turned on
        self.steps = charge_safety.StepPolicy(Path(cfg.state_file).with_name("charge_steps.json"),
                                              charge_safety.hold_seconds(cfg.charge_hold_minutes), cfg.hold_min_volts)
        self.deye = control_log.OrderLog(DeyeClient(cfg.app_id, cfg.app_secret, cfg.login, cfg.password, cfg.base_url),
                                         self._order_sink, gate=self.hold_reason,   # F56 hold: see update_alarm_hold
                                         policy=self.steps)
        self.steps.peak_ok = lambda: self.peak_safe_reason()      # PEAK_SAFE off -> never on
        self.state = State(cfg.state_file)
        self.history = History(cfg.history_file)
        self._seed_climb_rules()
        if self.state.grid and self.state.since:
            self.history.add_event(self.state.since, self.state.grid)
        self.sn = cfg.device_sn
        self.ramp = None
        settings.load_overrides(cfg)          # widget changes (settings_override.json) win over .env
        self.retire_grid_limit()              # owner 2026-12-17: the grid peak-shaving modes are gone for good
        self.steps.hold_s = charge_safety.hold_seconds(cfg.charge_hold_minutes)
        self.steps.min_volts = float(cfg.hold_min_volts or charge_safety.HOLD_MIN_VOLTS)
        self.inbox = Inbox(Path(cfg.state_file).parent)
        if cfg.charge_mode in ("test", "on"):
            self.ramp = self._build_ramp()
        self._ramp_mem_file = Path(cfg.state_file).with_name("ramp_memory.json")
        if self.ramp:
            self.ramp.load_state(safeio.read_json(self._ramp_mem_file, {}) or {})   # learned line sag + pauses
            # owner 2026-12-17 ("never jump right away"): a restart starts again from 5 A and climbs in checked
            # 5 A steps; the reached level is no longer resumed
            self.ramp.level = 0
        self._limit_applied = False
        self._backup_file = Path(cfg.state_file).with_name("charge_backup.json")
        self._pause_file = Path(cfg.state_file).with_name("charge_paused.json")
        if FAILOVER:
            # standby on the Mac while the server is down: alerts only, never touch the inverter
            cfg.charge_mode = "test"
            cfg.miniapp = False                      # the server's Mini App address stays as it is
            cfg.healthcheck_url = ""
        self._live_mode = cfg.charge_mode == "on"
        if self._live_mode and self._pause_file.exists():
            cfg.charge_mode = "test"   # paused with /auto off; /auto on resumes
        self._confirmed_once = False
        self._order_wait = 10.0
        self._max_checked = False
        self.miniapp = None
        self._tg_bot = None
        self._announced = False
        self._code_seen: float | None = None
        self.profile: smart.LoadProfile | None = None
        self._profile_at = 0.0
        self._anomaly_at: dict[str, float] = {}
        self._precharge: dict | None = None
        self._precharge_offered: set[float] = set()
        self._prev_live = None
        air = (airalert.AirAlerts(cfg.alerts_token, cfg.air_oblast_uid, cfg.air_place, cfg.ua_alarm_key,
                                  cfg.ua_alarm_regions, cfg.air_free_source, cfg.tz,
                                  # a restart during an alert neither repeats «тривога» nor loses the all-clear
                                  state_path=Path(cfg.state_file).with_name("air_state.json"),
                                  neptun_alerts=cfg.neptun)     # NEPTUN's official-alert relay: the second source
               if cfg.air_alerts else None)
        self.air = air if air and air.sources else None
        self.neptun = (airalert.Neptun(airalert.OBLASTS.get(cfg.air_oblast_uid, ""), cfg.weather_lat, cfg.weather_lon,
                                       cfg.neptun_seconds)
                       if self.air and cfg.neptun and cfg.air_oblast_uid in airalert.OBLASTS else None)
        self.weather = weather.Weather(cfg.weather_lat, cfg.weather_lon, cfg.tz) if cfg.weather else None
        self._hc_last: float = 0.0
        self._awake_since = time.time()   # when the bot last started or the Mac woke up
        self._started_at = time.time()
        self._card_cache: tuple | None = None
        # one pooled HTTP client for the side services (alerts, weather, watchdog, DeepSeek):
        # connections and TLS sessions are reused instead of a new handshake on every check
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(15, connect=8), follow_redirects=True,
                                      limits=httpx.Limits(max_connections=8, max_keepalive_connections=4,
                                                          keepalive_expiry=60),
                                      headers={"User-Agent": "deye-grid-bot"})
        if self.air:
            self.air.client = self.http
        if self.neptun:
            self.neptun.client = self.http
        if self.weather:
            self.weather.client = self.http
        self._proc: dict = {}
        self._last_tick = time.time()
        self._air_fails = 0
        try:
            self._prev_live = json.loads(cfg.state_file.with_name("live.json").read_text()).get("written")
        except (OSError, ValueError):
            pass
        self._tuning_file = Path(cfg.state_file).with_name("tuning.json")
        if self.ramp and self._tuning_file.exists():
            try:
                tun = json.loads(self._tuning_file.read_text())
                self.ramp.bands = self._ramp_bands(tun["bands"])
                cfg.charge_bands = tun["bands"]
                if tun.get("hold"):
                    cfg.charge_hold_minutes = tun["hold"]
                    self.ramp.hold_seconds = self._step_hold(tun["hold"])
                if tun.get("gap"):
                    self.ramp.min_gap_seconds = self._step_gap(float(tun["gap"]))
            except Exception as e:
                log.warning("Ignoring tuning.json: %s", e)
        self._poll_error: str | None = None
        self._last_decision: dict | None = None
        self._ramp_announced = False
        self._fails = 0
        self._skip_until = 0.0
        self._last_ok_poll: float | None = None
        self._started = time.time()
        self._applied_amps: int | None = None
        self._verify_scale = 1.0          # tests shrink the read-back waits
        self._applied_at = 0.0
        self.sched = ScheduleStore(cfg.schedule_file) if cfg.schedule_channel else None
        self._requests: set[int] = set()
        self._cache: tuple[float, Reading] | None = None
        self._lock = asyncio.Lock()
        self.stations = Stations(Path(cfg.state_file).resolve().parent, cfg.lang)

    # ---- data ---------------------------------------------------------------
    async def ensure_sn(self) -> str:
        if not self.sn:
            # remembered across restarts: saves the station/device lookup (1-4 s) on every start
            cache = self.cfg.state_file.with_name("inverter_sn.json")
            c = safeio.read_json(cache, {}) or {}
            if c.get("sn") and time.time() - float(c.get("at") or 0) < 7 * 86400:
                self.sn, self._sn_cached = c["sn"], True
                return self.sn
            inverters = await self.deye.find_inverters()
            if not inverters:
                raise DeyeError("no inverter found on this Deye account")
            self.sn, self._sn_cached = inverters[0]["sn"], False
            safeio.write_json(cache, {"sn": self.sn, "at": time.time()})
            log.info("Using inverter %s (%s); all: %s", self.sn, inverters[0]["station"], inverters)
        return self.sn

    LOCAL_KEYS = {"SOC", "GridFrequency", "BatteryPower", "BatteryVoltage", "BatteryCurrent", "Temperature- Battery"}
    LOCAL_FRESH = 30          # local.json (home Wi-Fi reads, verified against the cloud) younger than this is used

    def local_values(self) -> tuple[float, dict] | None:
        """Verified home Wi-Fi readings (cloud/mirror.py LocalReader -> local.json), or None."""
        d = safeio.read_json(self.cfg.state_file.with_name("local.json"), None)
        if not d or not d.get("ok") or not d.get("verified") or not d.get("at"):
            return None
        if time.time() - float(d["at"]) > self.LOCAL_FRESH:
            return None
        return float(d["at"]), d.get("values") or {}

    # Only values the home Wi-Fi reads the same as the cloud. Its grid/load power registers see only the
    # inverter's own side (335 W local vs 3300 W cloud on 2026-12-14), and 108 is not Max A Charge here,
    # so power totals and charge settings always stay the cloud's.
    def merge_local(self, r: Reading | None) -> Reading | None:
        """The cloud reading with the newer home Wi-Fi values on top (seconds old instead of minutes).
        Without a cloud reading (Deye Cloud down) the last one is reused as the base."""
        loc = self.local_values()
        base = r or (self._cache[1] if self._cache else None)
        if not loc or base is None or (base.collected_at and loc[0] <= base.collected_at):
            return r
        at, vals = loc
        merged = dict(base.values)
        for k, v in vals.items():
            if k == "GridVoltageL1L2":
                for vk in (self.cfg.voltage_keys or base.grid_voltage_keys() or ["GridVoltageL1L2"]):
                    merged[vk] = (str(v), "V")
            elif k in self.LOCAL_KEYS:
                merged[k] = (str(v), base.values.get(k, ("", ""))[1])
        self._local_used = at
        return Reading(device_sn=base.device_sn, online=True, collected_at=at, values=merged, alarm=base.alarm)

    LOCAL_HOLD_FRESH = 20     # a home Wi-Fi reading counts for a charging hold only while younger than this
    RELAY_VERIFY_NEED = 5     # local relay register 194 must agree with the cloud this many times before "closed" counts

    def local_relay(self, vals: dict) -> bool | None:
        """The home Wi-Fi relay register: False = open (always believed: it only makes the bot wait), True = closed
        (only once it agreed with the cloud RELAY_VERIFY_NEED times in a row), None = unknown / not verified."""
        x = vals.get("GridRelayLocal")
        if x is None:
            return None
        if float(x) == 0:
            return False
        rv = getattr(self, "_relay_ver", None) or {}
        return True if rv.get("ok", 0) >= self.RELAY_VERIFY_NEED else None

    def verify_local_relay(self, r: Reading) -> None:
        """At each cloud reading: does the local relay register say the same as the cloud's GridRelayStatus?"""
        loc = self.local_values()
        rel = (r.values.get("GridRelayStatus") or [""])[0] if r is not None else ""
        if not loc or loc[1].get("GridRelayLocal") is None or rel not in ("Pull-in", "Break"):
            return
        rv = self._relay_ver = getattr(self, "_relay_ver", None) or {"ok": 0, "bad": 0}
        if (float(loc[1]["GridRelayLocal"]) == 1) == (rel == "Pull-in"):
            rv["ok"] = rv.get("ok", 0) + 1
        else:
            rv["ok"], rv["bad"] = 0, rv.get("bad", 0) + 1

    def local_hold_reading(self, at: float, vals: dict, now: float) -> bool:
        """Feed one home Wi-Fi reading (seconds old) to the step policy, for holds only: grid volts and Hz from the
        Wi-Fi; relay, alarm and BMS from the newest cloud reading (and the Wi-Fi relay register when it says open
        or is verified). Never feeds a reading older than LOCAL_HOLD_FRESH s or while the grid is off."""
        if now - at > self.LOCAL_HOLD_FRESH or self.state.grid != "on" or not self._cache:
            return False
        v = vals.get("GridVoltageL1L2")
        if v is None:
            return False
        base = self._cache[1]
        if base.collected_at and now - base.collected_at > 180:     # no recent cloud relay/alarm view: don't count
            return False
        cloud_closed = grid_unusable(base) is None
        lr = self.local_relay(vals)
        closed = cloud_closed and lr is not False
        b = battery_info(base, self.cfg)
        try:
            self.steps.observe(grid_on=float(v) > 100, relay_closed=closed, volts=float(v),
                               hz=vals.get("GridFrequency"), alarm=bool(self.hold_reason()),
                               bms_amps=base.number("ChargeCurrentLimit"), at=at,
                               battery_low=(b.soc is not None and b.soc <= self._low_limits()[0] + 2), source="local")
        except Exception as e:
            log.debug("local hold reading: %s", e)
            return False
        return True

    @property
    def gsense(self) -> grid_sense.GridSense:
        g = getattr(self, "_gsense", None)
        if g is None:
            g = self._gsense = grid_sense.GridSense()
        return g

    def local_grid_veto(self) -> str | None:
        """A step up waits while the home Wi-Fi feed is live and says neither on nor off (e.g. 60 V, or volts without
        watts). A Wi-Fi feed that stopped (the Mac asleep) vetoes nothing: the cloud alone decides then."""
        now = time.time()
        g = self.gsense
        if g.stale(now) or g.current(now) != "unknown":
            return None
        return "мережа за Wi-Fi: стан невідомий" if self.cfg.lang == "uk" else "grid on the home Wi-Fi: state unknown"

    async def local_grid_sense(self, context, at: float, vals: dict) -> bool:
        """Tri-state grid from the home Wi-Fi (grid_sense.py). A confirmed "off" (0 V and 0 W, twice) sends the
        existing outage 5 A order at once instead of after the cloud's next minute; a confirmed "on" only polls (the
        cloud still has to confirm before any step above 5 A). Disagreeing with the cloud for 3 min: logged, the
        cloud wins. Returns True when it acted."""
        now = time.time()
        ch = self.gsense.feed(at, vals.get("GridVoltageL1L2"), vals.get("TotalGridPower"))
        gap = self.gsense.disagreement(self.state.grid, now)
        if gap >= grid_sense.DISAGREE_S and not getattr(self, "_gs_told", False):
            self._gs_told = True
            log.warning("Home Wi-Fi says the grid is %s, the cloud %s, for %d min: going by the cloud",
                        self.gsense.current(now), self.state.grid, gap // 60)
        elif gap == 0:
            self._gs_told = False
        if ch == "off" and self.state.grid == "on":
            log.info("Home Wi-Fi: grid off confirmed (0 V, 0 W twice)")
            if (self.cfg.charge_mode == "on" and self.ramp and not self.outage_keeps_max()
                    and self._applied_amps is not None and int(self._applied_amps) > self.ramp.amps_for(0)):
                self.ramp.grid_lost(0.0)                 # the same outage order the cloud's "off" would send
                await self.apply_charge(context, Decision(0, self.ramp.amps_for(0), "outage", 0.0))
            await self.poll(context)
            return True
        if ch == "on" and self.state.grid == "off":
            log.info("Home Wi-Fi: grid on confirmed (%.0f V): polling the cloud to confirm",
                     float(vals.get("GridVoltageL1L2") or 0))
            await self.poll(context)
            return True
        return False

    async def local_tick(self, context) -> None:
        """Every 10 s: if the home Wi-Fi shows the grid changed, poll now instead of waiting a minute. While the
        charge is climbing, the Wi-Fi reading also counts for the hold, and a hold that is done polls at once (at
        most every 30 s) instead of waiting for the next minute's poll."""
        loc = self.local_values()
        if not loc or loc[0] == getattr(self, "_local_seen", None):
            return
        self._local_seen = loc[0]
        now = time.time()
        try:
            if await self.local_grid_sense(context, loc[0], loc[1]):
                return
        except Exception as e:
            log.debug("grid sense: %s", e)
        try:
            self.learn_trip(loc[0], loc[1])
        except Exception as e:
            log.debug("trip line: %s", e)
        if self.cfg.charge_mode == "on" and getattr(self.cfg, "local_holds", "on") != "off":
            if self.local_hold_reading(loc[0], loc[1], now):
                wait = getattr(self, "_step_wait", None)
                if (wait and wait.get("want") and not self._lock.locked() and self.climb_active()
                        and now - getattr(self, "_polled_at", 0) >= self.fast_poll_gap() and self.steps.ready("MAX_CHARGE_CURRENT", loc[0])):
                    log.info("Hold done on home Wi-Fi readings: polling now for the next step")
                    await self.poll(context)
                    return
        v = loc[1].get("GridVoltageL1L2")
        if v is not None and self.state.grid is not None and (
                (self.state.grid == "on" and v < self.cfg.off_voltage) or (self.state.grid == "off" and v >= self.cfg.on_voltage)):
            log.info("Home Wi-Fi shows %.0f V with the grid %s: polling now", v, self.state.grid)
            await self.poll(context)
            return
        # no change: refresh the shown values (voltage, SOC, battery) every tick for all screens, without a
        # Deye call; the cache keeps its age, so cloud polls and charging decisions stay on their own schedule
        if self._cache and not self._lock.locked():
            m = self.merge_local(self._cache[1])
            if m is not None and m is not self._cache[1]:
                self._cache = (self._cache[0], m)
                if self.live_changed(loc[1], now):
                    self.write_live()

    async def fetch(self, max_cache: float = 0) -> Reading:
        async with self._lock:
            if self._cache and time.monotonic() - self._cache[0] < max_cache:
                return self._cache[1]
            try:
                reading = await self.deye.latest(await self.ensure_sn())
            except Exception:
                local = self.merge_local(None)        # Deye Cloud down: the home Wi-Fi still knows
                if local is None:
                    raise
                reading = local
            reading = self.merge_local(reading) or reading
            self._cache = (time.monotonic(), reading)
            return reading

    def fmt_v(self, v: float | None) -> str:
        return "—" if v is None else f"{v:.0f} {self.t['v']}" if v >= 100 or v == 0 else f"{self.n(v)} {self.t['v']}"

    def fmt_w(self, w: float | None) -> str:
        if w is None:
            return "—"
        w = abs(w)
        return f"{self.n(w / 1000)} {self.t['kw']}" if w >= 1000 else f"{w:.0f} {self.t['w']}"

    def data_time(self, at: float, age: float) -> str:
        """«Дані інвертора щойно · 04:47» / «… 5 хв тому · 04:47» (design audit §3.14)."""
        if age < 60 and self.cfg.lang == "uk":
            return f"<i>Дані інвертора щойно · {self.clock(at)}</i>"
        return self.t["data_time"].format(t=self.clock(at), d=fmt_duration(age, self.t))

    def n(self, x: float, d: int = 1) -> str:
        """num() in the bot's language: «1,4» in Ukrainian, «1.4» in English."""
        return num(x, d, self.cfg.lang == "uk")

    def ng(self, x: float) -> str:
        """Like f"{x:g}", with the decimal comma in Ukrainian: 1,5 · 2 · 6,3."""
        s = f"{float(x):g}"
        return s.replace(".", ",") if self.cfg.lang == "uk" else s

    def battery_lines(self, r: Reading, with_left: bool) -> list[str]:
        t, b = self.t, battery_info(r, self.cfg)
        lines = []
        if b.soc is not None:
            parts = [t["battery"].format(soc=f"<b>{b.soc:.0f}%</b>")]
            if b.power is not None and abs(b.power) >= 30:
                parts.append(t["charging" if b.power < 0 else "discharging"].format(p=self.fmt_w(b.power)))
            lines.append(" · ".join(parts))
        extra = []
        if b.load is not None:
            extra.append(t["load"].format(p=self.fmt_w(b.load)))
        if with_left and b.hours_left is not None:
            extra.append(t["left"].format(d=fmt_duration(b.hours_left * 3600, t)))
        if extra:
            lines.append(" · ".join(extra))
        eta = self.charge_eta(r) if self.state.grid != "off" else None   # never a charging ETA in an outage message
        if eta:
            lines.append(eta["text"])
        return lines

    FULL_RESUME_SOC = 99     # after 100 % top up again as soon as it slips to 99 % (user 2026-12-13: always full on grid)
    # gentle top (user 2026-12-13, after the BMS blocked charging at 0 A when we charged at 95 A to 99 %):
    # at most 50 A from 90 %, at most 20 A from 95 %, like the battery's original 70 A charging tapered
    TAPER_STEPS = ()          # replaced by the manufacturer's own end of charge (NATIVE_FROM), user 2026-12-13 09:41
    # the top of the charge belongs to the inverter + BMS (user 2026-12-13 09:41 "let the original settings work,
    # the manufacturer made it charge with lower power at the end"): from 90 % the bot puts back the original
    # Max A Charge (70 A) and grid charge current and stops steering; below 88 % (after an outage) it steers again
    NATIVE_FROM = 90
    NATIVE_UNTIL = 88

    async def native_top(self, context, soc: float, v: float) -> None:
        """Hand the end of the charge to the inverter's original settings, once per handover (backup first)."""
        orig = self._backup_value("battery", "maxChargeCurrent")
        orig = int(orig) if orig else 70
        if getattr(self, "_native", False) and self._applied_amps == orig:
            return
        if self.cfg.charge_mode != "on":
            self._native = True
            return
        if self.hold_reason():
            return                                     # F56 hold: the handover waits until the alarm clears
        uk = self.cfg.lang == "uk"
        snap = await self.backup_before_change("native-top")
        _, gc = self._backup_grid_amps()
        try:
            sn = await self.ensure_sn()
            await self.deye.set_battery_param(sn, "MAX_CHARGE_CURRENT", orig)
            if gc:
                await self.deye.set_grid_charge(sn, max(5, int(gc)))
        except Exception as e:
            log.warning("Native top handover failed: %s", e)
            self._applied_amps = None
            return
        first = not getattr(self, "_native", False)
        self._native = True
        self._applied_amps, self._applied_at = orig, time.time()
        self._note_own_write(orig)
        self._read_back(context, orig)
        text = (f"Батарея {soc:.0f}%: кінець заряду веде інвертор і BMS за заводськими налаштуваннями ({orig} А)" if uk else
                f"Battery {soc:.0f}%: the inverter and BMS finish the charge on the original settings ({orig} A)")
        self._last_decision = {"at": time.time(), "amps": orig, "level": self.ramp.level if self.ramp else 0,
                               "reason": "native", "voltage": v, "mode": self.cfg.charge_mode, "text": text}
        log.info("Native top: Max A Charge %s A, grid charge %s A at %s%%", orig, gc, soc)
        last = (self.changes() or [{}])[-1]
        recent = any(c.get("what") == "native-top" and time.time() - c.get("at", 0) < 6 * 3600
                     for c in self.changes()[-20:])
        if first and not recent:                       # a restart above 90 % must not repeat the message
            self.record_change("native-top", "auto", [{"key": "CHARGE_MAX_AMPS", "old": "bot", "new": f"{orig} A (заводські)"}],
                               snap, revertable=False)
            await self.notify_owners(context, "🔋 " + html.escape(text), silent=True)

    def taper_cap(self, r: Reading) -> int | None:
        soc = battery_info(r, self.cfg).soc if r else None
        self._taper_soc = soc
        if soc is None:
            return None
        for at_soc, amps in self.TAPER_STEPS:
            if soc >= at_soc:
                return amps
        return None

    TAPER_FROM = 95          # LiFePO4: the last few percent go at about half the power
    TAPER = 0.5

    def charge_eta(self, r: Reading) -> dict | None:
        """Time to 100 % while charging. Taken from charge_forecast() (the one ETA source, design audit 2026-12-18 #1:
        two different «до 100%» times were on screen at once); the plain linear estimate below is only the fallback
        when the forecast has no time."""
        try:
            fc = self.charge_forecast(r, 100.0)
        except Exception as e:
            log.debug("charge forecast: %s", e)
            fc = None
        b0 = battery_info(r, self.cfg)
        if fc and fc.get("at") and fc.get("basis") != "reached" and b0.power is not None and b0.power <= -30:
            now = time.time()
            sec = max(0.0, fc["at"] - now)
            out = {"seconds": round(sec), "at": fc["at"], "watts": round(-b0.power), "soc": b0.soc,
                   "basis": fc.get("basis"), "text": fc["text"], "short": fmt_duration(sec, self.t)}
            lin = self._charge_eta_linear(r) or {}
            out.update({k: lin[k] for k in ("fast_amps", "fast_seconds") if k in lin})   # the "if it climbs" what-if
            return out
        return self._charge_eta_linear(r)

    def _charge_eta_linear(self, r: Reading) -> dict | None:
        """Fallback: time to 100 % at the current charging speed (smoothed over readings, slower last 5 %)."""
        b, kwh = battery_info(r, self.cfg), battery_kwh(r, self.cfg)
        if b.soc is None or not kwh or b.soc >= 99.5 or b.power is None or b.power > -30:
            self._chg_w = None
            return None
        raw = -b.power
        prev, at = getattr(self, "_chg_w", None), getattr(self, "_chg_at", None)
        if r.collected_at != at:
            self._chg_w = raw if prev is None else 0.5 * prev + 0.5 * raw
            self._chg_at = r.collected_at
        w = self._chg_w or raw

        def hours(watts: float) -> float:
            bulk = kwh * max(0.0, self.TAPER_FROM - b.soc) / 100
            tail = kwh * (100 - max(b.soc, self.TAPER_FROM)) / 100
            return (bulk + tail / self.TAPER) * 1000 / watts

        now = time.time()
        sec = hours(w) * 3600
        out = {"seconds": round(sec), "at": now + sec, "watts": round(w), "soc": b.soc}
        if self.ramp and self.state.grid == "on" and self.cfg.charge_mode == "on" and self._applied_amps:
            volts = r.number(self.cfg.battery_voltage_key) or 52.0
            volts = volts if 40 <= volts <= 60 else 52.0
            cap = self.grid_cap_amps(r)
            top = self.cfg.charge_max_amps if cap is None else min(self.cfg.charge_max_amps, cap)   # cap = total A allowed
            if top > self._applied_amps + 4 and top * volts > w * 1.15:
                fsec = hours(top * volts) * 3600
                out.update(fast_seconds=round(fsec), fast_amps=int(top))
        t, uk = self.t, self.cfg.lang == "uk"
        txt = (f"⏱ Повна ≈ {self.clock(now + sec)} ({fmt_duration(sec, t)}) при {self.fmt_w(w)}" if uk else
               f"⏱ Full ≈ {self.clock(now + sec)} ({fmt_duration(sec, t)}) at {self.fmt_w(w)}")
        if out.get("fast_seconds"):
            txt += (f"\n   якщо струм виросте до {out['fast_amps']} А: ≈ {fmt_duration(out['fast_seconds'], t)}" if uk else
                    f"\n   if the current climbs to {out['fast_amps']} A: ≈ {fmt_duration(out['fast_seconds'], t)}")
        out["text"] = txt
        out["short"] = fmt_duration(sec, t)
        return out

    def charge_forecast(self, r: Reading | None, target: float | None = None) -> dict | None:
        """«до 80% ≈ 05:40»: an estimate (charge_forecast.py), smoothed; unknown when not charging or during F56.
        Target: the given one, else the preset target, else 100 %. The ONE time-to-full source (design audit
        2026-12-18 #1): charge_eta(), the panel, the replies and live.json all take it from here."""
        if r is None:
            return None
        b, kwh = battery_info(r, self.cfg), battery_kwh(r, self.cfg)
        now = time.time()
        hist = getattr(self, "_soc_hist", None)
        if hist is None:
            hist = self._soc_hist = []
        if b.soc is not None and (not hist or hist[-1][0] != r.collected_at):
            hist.append((r.collected_at or now, float(b.soc)))
            del hist[:-40]
        if target is None:
            try:
                tg = (self.presets.load().get("target") or {}).get("soc")
            except Exception:
                tg = None
            target = float(tg) if tg else 100.0
        have = self._applied_amps or self.steps.last.get("MAX_CHARGE_CURRENT")
        if not have and b.power is not None and b.power < -30:     # not steering (test / pause): the measured amps
            bv = r.number(self.cfg.battery_voltage_key) or 52.0
            have = max(1.0, -b.power / (bv if 40 <= bv <= 60 else 52.0))
        tops = [float(self.cfg.charge_max_amps or 95)] + ([float(self.steps.hard_max_a)] if self.steps.hard_max_a else [])
        ru = self.steps.rules if getattr(self.steps, "rules_on", False) else None
        if ru:
            c, ceil = ru.cap(now), ru.ceiling(now)
            tops += [c[0]] if c else []
            tops += [ceil - 5] if ceil else []
        bms = r.number("ChargeCurrentLimit")
        if bms and bms > 0:
            tops.append(bms)
        pcap = self.preset_cap(r)
        if pcap:
            tops.append(pcap)
        if self.cfg.charge_mode != "on":
            tops = [have or 0]                         # paused / test: the bot doesn't climb
        need = self.steps.hold_needed("MAX_CHARGE_CURRENT")[0] if have else self.steps.hold_s
        pace = charge_forecast.climb_pace(getattr(self, "_climb_steps", []), now)
        est = charge_forecast.estimate(now=now, soc=b.soc, target=target, batt_w=b.power, amps=have, kwh=kwh,
                                       top_amps=min(tops), hold_s=need, hist=hist, f56=bool(self.hold_reason()),
                                       step_a=pace[0] if pace else None, step_s=pace[1] if pace else None)
        sms = getattr(self, "_eta_smooths", None)
        if sms is None:
            sms = self._eta_smooths = {}
        sm = sms.setdefault(int(target), charge_forecast.Smoother())   # one per target: they don't reset each other
        est = sm.feed(est, now)
        uk = self.cfg.lang == "uk"
        full = int(target) >= 100
        if est["basis"] == "reached":
            est["text"] = ((("✅ Батарея повна" if full else f"🎯 Ціль {est['target']}% досягнуто")) if uk else
                           ("✅ Battery full" if full else f"🎯 {est['target']}% reached"))
        elif est.get("at") is None:
            why = ((" (захист інвертора)" if est["basis"] == "f56" else " (не заряджається)") if uk else
                   (" (inverter protection)" if est["basis"] == "f56" else " (not charging)"))
            est["text"] = ((("⏱ Повна: невідомо" if full else f"⏱ До {est['target']}%: невідомо") + why) if uk else
                           (("⏱ Full: unknown" if full else f"⏱ To {est['target']}%: unknown") + why))
        else:
            when = self.clock(est["at"])
            est["text"] = ((f"⏱ Повна ≈ {when}" if full else f"⏱ {est['target']}% ≈ {when}") + " (оцінка)" if uk else
                           (f"⏱ Full ≈ {when}" if full else f"⏱ {est['target']}% ≈ {when}") + " (estimate)")
        return est

    def clock(self, ts: float) -> str:
        dt = datetime.fromtimestamp(ts, self.cfg.tz)
        today = datetime.now(self.cfg.tz).date()
        return dt.strftime("%H:%M") if dt.date() == today else dt.strftime("%d.%m %H:%M")

    def card_data(self, r: Reading) -> CardData:
        t, st, cfg, now = self.t, self.state, self.cfg, time.time()
        volts = grid_voltages(r, cfg.voltage_keys)
        b = battery_info(r, cfg)
        today = self._now_min()[0] if self.sched else None
        charge = None
        eta = self.charge_eta(r)
        if self.ramp and st.grid == "on" and self._applied_amps is not None:
            charge = (f"{self._applied_amps} А" if cfg.lang == "uk" else f"{self._applied_amps} A") + \
                (" · " + t["card_step"].format(l=self.ramp.level, n=len(self.ramp.bands)))
            if cfg.charge_mode != "on":
                charge += " · " + t["card_test"]
        fc = None
        try:
            fc = self.charge_forecast(r)           # owner's pick 9: to the preset target at this pace (an estimate)
        except Exception as e:
            log.debug("charge forecast: %s", e)
        cut = self.soc_before_cut(r, fc) if fc else None
        if cut:                                        # a planned cut comes before full: what the battery will have
            full = (f"≈ {cut['soc']}% до відключення о {self.clock(cut['at'])}" if cfg.lang == "uk" else
                    f"≈ {cut['soc']}% by the outage at {self.clock(cut['at'])}")
            charge = f"{charge} · {full}" if charge else full
        elif fc and fc.get("at") and fc.get("basis") != "reached":
            tgt = int(fc.get("target") or 100)
            full = (((f"повна ≈ {self.clock(fc['at'])}") if tgt >= 100 else f"{tgt}% ≈ {self.clock(fc['at'])}")
                    if cfg.lang == "uk" else
                    ((f"full ≈ {self.clock(fc['at'])}") if tgt >= 100 else f"{tgt}% ≈ {self.clock(fc['at'])}"))
            charge = f"{charge} · {full}" if charge else full
        elif eta:
            full = ("повна за " if cfg.lang == "uk" else "full in ") + eta["short"]
            charge = f"{charge} · {full}" if charge else full
        pz = self.pause_live()
        if pz and st.grid == "on":                     # ⏸ the pause is visible on the card too (owner 2026-12-18)
            short = (f"⏸ авто на паузі з {self.clock(pz['since'])}" if cfg.lang == "uk" else
                     f"⏸ auto paused since {self.clock(pz['since'])}") if pz.get("since") else "⏸"
            charge = f"{short} · {charge}" if charge else short
        return CardData(
            grid=st.grid, voltage=max(volts.values()) if volts else None,
            since=self.clock(st.since) if st.since else None,
            since_for=fmt_duration(now - st.since, t) if st.since else None,
            soc=b.soc, battery_w=b.power, load_w=b.load,
            hours_left=("≈ " + fmt_duration(b.hours_left * 3600, t)) if b.hours_left and not eta else None,
            charge=charge, sched=list(self.sched.days.get(today, [])) if self.sched else [],
            next_line=self.schedule_next(),
            emergency=(self.air_card_text() or self.emergency_banner()),
            updated=self.clock(r.collected_at) if r.collected_at else None,
            lang=cfg.lang, on_v=cfg.on_voltage, low_v=cfg.low_voltage_alert or 160)

    async def render_card(self, r: Reading) -> bytes | None:
        try:
            data = self.card_data(r)
            key = (repr(data), int(time.time() // 60))   # the card draws a "now" marker
            if self._card_cache and self._card_cache[0] == key:   # same picture: don't draw it again
                return self._card_cache[1]
            png = await asyncio.to_thread(status_png, data, self.cfg.tz)
            self._card_cache = (key, png)
            return png
        except Exception as e:
            log.warning("Status card failed: %s", e)
            return None

    # ---- live pinned dashboard ------------------------------------------------
    def _dash(self) -> dict:
        try:
            return {int(k): v for k, v in json.loads(self.cfg.state_file.with_name("dashboard.json").read_text()).items()}
        except (OSError, ValueError):
            return {}

    def _save_dash(self, d: dict) -> None:
        safeio.write_json(self.cfg.state_file.with_name("dashboard.json"), d)

    def _dash_sig(self, r: Reading) -> tuple:
        c = self.card_data(r)
        return (c.grid, round((c.voltage or 0) / 3), c.soc, round((c.load_w or 0) / 200), round((c.battery_w or 0) / 200),
                c.charge, c.next_line, c.emergency, int(time.time() // 900))

    async def cmd_dashboard(self, update, context) -> None:
        """Send the live panel to this chat and pin it; it then updates itself."""
        from telegram import InputFile
        if update.callback_query:
            await update.callback_query.answer()
        chat = update.effective_chat.id
        if not self.allowed(chat, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        try:
            r = await self.fetch(max_cache=30)
        except Exception as e:
            return await update.effective_message.reply_html(self.t["error"].format(e=e))
        await self.send_panel(context, chat, r)

    async def ensure_owner_panels(self, context) -> None:
        """Once per owner chat: put the live pinned panel there, so the status is one message updated in place
        (user 2026-12-14). /panel moves it down again; unpinning it is respected (we never re-add)."""
        done_f = self.cfg.state_file.with_name("dash_auto.json")
        done = set(safeio.read_json(done_f, []) or [])
        d = self._dash()
        todo = [c for c in self.state.owners if c > 0 and c in self.state.chats and c not in d and c not in done]
        if not todo or not self._cache:
            return
        for chat in todo:
            try:
                await self.send_panel(context, chat, self._cache[1])
            except Exception as e:
                log.info("Could not add the panel in %s: %s", chat, e)
            done.add(chat)
        safeio.write_json(done_f, sorted(done))

    async def send_panel(self, context, chat: int, r: Reading) -> None:
        png = await self.render_card(r)
        if not png:
            return
        msg = await context.bot.send_photo(chat, png, caption=self.dash_caption(r), parse_mode="HTML",
                                           disable_notification=True, reply_markup=self.dash_kb())
        try:
            await context.bot.pin_chat_message(chat, msg.message_id, disable_notification=True)
        except Exception as e:
            log.info("Could not pin the panel in %s: %s", chat, e)
        d = self._dash()
        old = d.get(chat)
        d[chat] = {"id": msg.message_id, "sig": None, "at": time.time()}
        self._save_dash(d)
        if old:
            try:
                await context.bot.unpin_chat_message(chat, old["id"])
            except Exception:
                pass

    def dash_caption(self, r: Reading) -> str:
        t = self.t
        return self.status_line(r) + "\n" + t["dash_caption"].format(t=datetime.now(self.cfg.tz).strftime("%H:%M"))

    def soc_before_cut(self, r: Reading | None, fc: dict | None = None) -> dict | None:
        """While charging: when a planned outage starts before the battery reaches its target, the SOC it will have
        then («≈ 85% до відключення о 16:30»), so «повна ≈ 18:00» doesn't promise a full battery that the cut
        will interrupt. A straight line from now to the forecast (an estimate, like the forecast itself)."""
        if r is None or self.state.grid != "on":
            return None
        try:
            fc = fc or self.charge_forecast(r)
            out = self.next_outage()
        except Exception:
            return None
        if not fc or not fc.get("at") or fc.get("basis") == "reached" or not out:
            return None
        b = battery_info(r, self.cfg)
        now, start, done = time.time(), float(out[0]), float(fc["at"])
        if b.soc is None or not (now < start < done):
            return None
        tgt = float(fc.get("target") or 100)
        soc = b.soc + (tgt - b.soc) * (start - now) / (done - now)
        return {"at": start, "soc": int(round(min(tgt, max(b.soc, soc)))), "target": int(tgt)}

    def status_line(self, r: Reading) -> str:
        """One glance: light now and since when, battery, how long it lasts or time to full, next outage."""
        c = self.card_data(r)
        uk = self.cfg.lang == "uk"
        if c.grid == "on":
            head = ("💡 <b>Світло є</b>" if uk else "💡 <b>Power on</b>")
        elif c.grid == "off":
            head = ("🔌 <b>Світла немає</b>" if uk else "🔌 <b>Power off</b>")
        else:
            head = "❔"
        if c.since:
            head += (f" · з {c.since}" if uk else f" · since {c.since}")
        parts = [head]
        if c.soc is not None:
            b = f"🔋 <b>{c.soc:.0f}%</b>"
            learned = self.learned_runtime(r) if c.grid == "off" else None
            if learned:
                b += (f" · вистачить до ≈ {self.clock(time.time() + learned)}" if uk else
                      f" · lasts until ≈ {self.clock(time.time() + learned)}")
            elif c.grid == "off" and c.hours_left:
                b += (f" · вистачить {c.hours_left}" if uk else f" · lasts {c.hours_left}")
            elif c.grid == "on" and c.soc < 100:
                fc = None
                try:
                    fc = self.charge_forecast(r)
                except Exception:
                    pass
                cut = self.soc_before_cut(r, fc)
                if cut:                                  # the planned cut comes first: say what the battery will have
                    b += (f" · ≈ {cut['soc']}% до відключення о {self.clock(cut['at'])}" if uk else
                          f" · ≈ {cut['soc']}% by the outage at {self.clock(cut['at'])}")
                elif fc and fc.get("at") and fc.get("basis") != "reached":
                    tgt = int(fc.get("target") or 100)
                    b += ((" · повна ≈ " if tgt >= 100 else f" · {tgt}% ≈ ") if uk else
                          (" · full ≈ " if tgt >= 100 else f" · {tgt}% ≈ ")) + self.clock(fc["at"])
            parts.append(b)
        line = "\n".join(parts)
        if c.emergency:
            line += "\n" + c.emergency
        elif c.next_line:
            line += "\n" + c.next_line
        return line

    def dash_kb(self):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        t = self.t
        row = [InlineKeyboardButton(t["btn_refresh"], callback_data="dash_refresh"),
               InlineKeyboardButton(t["btn_batt"], callback_data="battery")]
        row2 = [InlineKeyboardButton(t["btn_sched"], callback_data="schedule"),
                InlineKeyboardButton(t["btn_chart"], callback_data="chart")]
        return InlineKeyboardMarkup([row, row2])

    async def update_dashboards(self, context, force: bool = False) -> None:
        d = self._dash()
        if not d or not self._cache:
            return
        from telegram import InputMediaPhoto
        r = self._cache[1]
        sig = list(self._dash_sig(r))
        png = None
        file_id = None          # upload the picture once, then reuse Telegram's copy for the other chats
        changed = False
        gap = self.cfg.panel_min_seconds
        for chat, info in list(d.items()):
            if not force and info.get("sig") == sig:
                continue
            old = info.get("sig") or []
            urgent = len(old) != len(sig) or [old[i] for i in (0, 5, 7)] != [sig[i] for i in (0, 5, 7)]  # grid, charge, emergency
            if not force and gap and not urgent and time.time() - info.get("at", 0) < gap:
                continue
            if png is None:
                png = await self.render_card(r)
                if not png:
                    return
            try:
                m = await context.bot.edit_message_media(
                    InputMediaPhoto(file_id or png, caption=self.dash_caption(r), parse_mode="HTML"),
                    chat_id=chat, message_id=info["id"], reply_markup=self.dash_kb())
                if file_id is None:
                    file_id = _photo_id(m)
                info["sig"], info["at"] = sig, time.time()
                changed = True
            except Exception as e:
                text = str(e).lower()
                if "not modified" in text:
                    info["sig"] = sig
                elif "not found" in text or type(e).__name__ == "Forbidden":
                    log.info("Panel in %s is gone, forgetting it", chat)
                    del d[chat]
                    changed = True
                else:
                    log.warning("Could not update panel in %s: %s", chat, e)
        if changed or force:
            self._save_dash(d)

    async def on_dash_refresh(self, update, context) -> None:
        q = update.callback_query
        await q.answer(self.t["dash_refreshing"])
        try:
            await self.fetch(max_cache=30)
        except Exception:
            pass
        d = self._dash()
        if update.effective_chat.id in d:
            d[update.effective_chat.id]["sig"] = None
            self._save_dash(d)
        await self.update_dashboards(context)

    def voltage_report(self, r: Reading) -> str:
        t, now = self.t, time.time()
        volts = grid_voltages(r, self.cfg.voltage_keys)
        if not volts:
            return t["no_keys"]
        head = t["now"].format(v=self.fmt_v(max(volts.values())))
        f = r.grid_frequency()
        if f:
            head += t["freq"].format(f=self.ng(round(f, 1)))
        lines = [head]
        air = self.air_line()
        if air:
            lines.insert(0, air + "\n")
        if len(volts) > 1:
            lines.append(t["phases"].format(p=", ".join(f"{k.replace('GridVoltage', '')} {self.fmt_v(v)}" for k, v in volts.items())))
        st = self.state
        key = {"on": "status_on", "off": "status_off"}.get(st.grid or "", "status_unknown")
        line = t[key]
        if st.grid and st.since:
            line += t["since"].format(t=self.clock(st.since), d=fmt_duration(now - st.since, t))
        lines.append(line)
        lines += self.battery_lines(r, with_left=st.grid == "off")
        if st.grid == "off":
            verdict = self.battery_vs_schedule(battery_info(r, self.cfg))
            if verdict:
                lines.append(verdict)
        nxt = self.schedule_next()
        if nxt:
            lines.append(nxt)
        age = r.age(now)
        lines.append("")
        if r.collected_at:
            lines.append(self.data_time(r.collected_at, age))
        if not r.online:
            lines.append(t["offline"])
        elif age is not None and age > self.cfg.max_data_age:
            lines.append(t["stale"].format(d=fmt_duration(age, t)))
        return "\n".join(lines)

    # ---- polling ------------------------------------------------------------
    async def poll(self, context) -> None:
        self._poll_error = None
        self._polled_at = time.time()
        try:
            if self._live_mode and not self._backup_file.exists():
                try:  # save the inverter's own settings as soon as real mode starts
                    await self.backup_settings()
                except Exception as e:
                    log.warning("Could not save inverter settings yet: %s", e)
            if not FAILOVER:                          # on standby the requests wait for the server
                await self.run_inbox(context)         # widget requests, one at a time, never twice
            self.write_settings_json()
            if self._live_mode and self.cfg.charge_mode == "on" and not self._max_checked:
                await self.ensure_max_current(context)
            await self._poll(context)
            await self.update_dashboards(context)
            self.check_code_update(context)
            await self.smart_tick(context)
            await self.stations_tick(context)
            if self._cache and not self._announced and self.cfg.announce:
                self._announced = True
                await self.announce_upgrade(context)
        finally:
            self.write_live()

    def write_live(self) -> None:
        """live.json next to state.json: the latest reading and charge-control
        status, for the menu bar app (so it needs no Deye calls of its own)."""
        try:
            d = self.live_dict()
            safeio.write_json(self.cfg.state_file.with_name("live.json"), d, separators=(",", ":"))
        except Exception as e:  # never let the menu bar feed break the bot
            log.warning("Could not write live.json: %s", e)

    def live_dict(self) -> dict:
        if True:
            r = self._cache[1] if self._cache else None
            st, cfg = self.state, self.cfg
            bad = getattr(self, "_grid_bad", None)
            d = {"written": time.time(), "error": self._poll_error, "grid": st.grid, "since": st.since,
                 "grid_usable": st.grid == "on" and not bad, "grid_unusable_reason": bad,
                 "volt_alert": st.volt_alert, "on_voltage": cfg.on_voltage, "off_voltage": cfg.off_voltage,
                 "lang": cfg.lang, "poll_seconds": cfg.poll_seconds, "runner": "mac-standby" if FAILOVER else "main"}
            if r:
                b = battery_info(r, cfg)
                d.update(sn=r.device_sn, online=r.online, collected_at=r.collected_at,
                         voltages=grid_voltages(r, cfg.voltage_keys), frequency=r.grid_frequency(),
                         soc=b.soc, battery_power=b.power, load=b.load, hours_left=b.hours_left,
                         values={k: list(v) for k, v in r.values.items()})
                d["eta_full"] = self.charge_eta(r)          # time to 100 % while charging (everywhere)
                if d["eta_full"]:
                    d["hours_left"] = None                  # charging: "lasts" makes no sense, show time to full
            ch = {"mode": cfg.charge_mode, "max_amps": cfg.charge_max_amps, "grid_limit_kw": cfg.grid_limit_kw,
                  "hold_minutes": cfg.charge_hold_minutes, "bands": cfg.charge_bands,
                  "eta_full": d.get("eta_full"),
                  "eta": self.charge_forecast(r),          # owner's pick 9: to the preset target (else 100 %)
                  "before_cut": self.soc_before_cut(r) if r else None,   # {at, soc, target}: a cut comes first
                  # the rule actually in force (the old voltage bands are not used while CHARGE_UP_VOLTS is set)
                  "rules": {"up": cfg.charge_up_volts, "floor": cfg.charge_floor_volts, "hard": cfg.charge_hard_volts,
                            "start": max(5, int(cfg.charge_min_amps or 0)), "step": cfg.charge_step_amps or 5,
                            "max": cfg.charge_max_amps, "native_from": self.NATIVE_FROM},
                  "grid_mode": self.grid_limit_summary()}
            try:                                             # ⚡ Charge now + grid presets + measured history (2026-12-17)
                d["charge_now"] = self.charge_now_live(r)
                d["hold"] = self.hold_live()                 # F56 hold (null when none)
                d["safety"] = self.safety_live()             # safeguards 2026-12-17 (steps, alerts, safe peak)
                d["grid_preset"] = self.grid_preset_live()
                d["presets"] = self.presets.live(self.cfg.lang == "uk")
                d["night"] = self.night_live(r)
                d["pause"] = self.pause_live()             # ⏸ auto paused: since when, why (owner 2026-12-18)
                d["restore_question"] = self.restore_question()   # the confirm text the widget / Mini App show
                d["orders"] = self.orders_summary(15)
                d["measured"] = self.measured_live()
            except Exception as e:
                log.debug("live charge_now fields: %s", e)
            if getattr(self, "inbox", None):
                d["changes"] = self.changes_summary(10)       # change history, newest first (undo by id)
                d["inbox"] = self.inbox.recent()             # widget requests: pending / applied / ignored / failed
            if self.ramp:
                ch.update(level=self.ramp.level, levels=len(self.ramp.bands),
                          amps=self.ramp.amps_for(self.ramp.level), changed_at=self.ramp.changed_at or None,
                          last=self._last_decision,
                          reason_text=(self._last_decision or {}).get("text"),
                          reason_at=(self._last_decision or {}).get("at"),
                          volts_per_amp=round(self.ramp.volts_per_amp, 3) or None)
                if self.state.grid != "on":
                    self._charging = None                     # a charge check belongs to a grid-on period only
                if getattr(self, "_charging", None) is not None:
                    ch["charging_check"] = self._charging
                if getattr(self, "_plan", None):
                    ch["plan"] = self._plan
                if getattr(self, "_max_verified", None):
                    ch["max_verified"] = self._max_verified
                cap = self.ramp.capped()
                if cap is not None:
                    ch["paused"] = {"max_level": cap, "max_amps": self.ramp.amps_for(cap), "until": self.ramp.cap_until}
                ch.update(self.charge_live(r))
                if cfg.charge_strategy == "grid_limit" and cfg.charge_mode == "on" and self._applied_amps:
                    ch["amps"] = self._applied_amps        # steady grid limit: Max A Charge is fixed, the limit moves
                    ch["status_text"] = (f"Сталий ліміт мережі {self.ng(self._gl_state()['kw'])} кВт · до {self._applied_amps} А"
                                         if cfg.lang == "uk" else
                                         f"Steady grid limit {self._gl_state()['kw']:g} kW · up to {self._applied_amps} A")
            if self._live_mode:
                on, amps = self._backup_grid_amps()
                saved = None
                if self._backup_file.exists():
                    try:
                        saved = json.loads(self._backup_file.read_text()).get("saved_at")
                    except ValueError:
                        pass
                ch.update(live=True, paused=cfg.charge_mode != "on", confirmed=self._confirmed_once,
                          backup={"saved_at": saved, "grid_charge_on": on, "grid_charge_amps": amps})
            d["charge"] = ch
            if self.air:
                st_air = self.air.state
                d["air_alert"] = dict(st_air.as_dict(),
                                      threat_credit=None,   # owner 2026-12-18: the NEPTUN credit lives in Settings → About only
                                      threat_text=airalert.threat_text(self.air.state.threats, cfg.lang),
                                      kind_text=airalert.kind_text(self.air.state.kinds, cfg.lang),
                                      warn_text=airalert.warn_text(st_air.warn, cfg.lang),
                                      history_text=airalert.history_text(st_air.history, cfg.lang),
                                      stale_text=airalert.stale_text(st_air, time.time(), cfg.lang),
                                      typical_text=airalert.typical_text(st_air, time.time(), cfg.lang, cfg.tz))
            if self.stations.enabled:
                d["stations"] = self.stations.snapshot()
            if self.weather and self.weather.forecast:
                d["weather"] = self.weather.forecast.as_dict()
            if getattr(self, "_hint", None):
                d["appliance_hint"] = self._hint
            if getattr(self, "_brief", None) and time.time() - self._brief["at"] < 6 * 3600:
                d["morning_brief"] = {k: self._brief[k] for k in ("title", "lines", "at")}
            if time.time() - getattr(self, "_acc_at", 0) > 1800:
                try:
                    self._acc = self.schedule_accuracy()
                except Exception as e:
                    log.debug("accuracy: %s", e)
                    self._acc = None
                self._acc_at = time.time()
            if getattr(self, "_acc", None):
                d["schedule_accuracy"] = self._acc
            if getattr(self, "_bweek", None):
                d["battery_week"] = self._bweek          # weekly battery report for the Mac widget
            try:
                if r is not None:
                    lr = self.learned_runtime(r)
                    if lr:
                        d["runtime_learned"] = {"seconds": round(lr), "until": round(time.time() + lr),
                                                "text": fmt_duration(lr, self.t)}
                    fc = self.soc_forecast()
                    if fc:
                        d["soc_forecast"] = {k: fc[k] for k in ("min", "empty_at", "full_at", "assumed_off")}
                        d["soc_forecast"]["points"] = fc["points"][::2]       # 30 min steps for screens
                d["status_text"] = _plain_html(self.status_line(r)) if r is not None else None
                if self.sched:
                    d["schedule_stale"] = ({"text": self.sched.stale_text(self.cfg.tz, self.cfg.lang),
                                            "saved_at": self.sched.saved_at, "reason": self.sched.stale_reason}
                                           if self.sched.stale else None)
                d["house_off"] = self.house_off(r) if r is not None else None
            except Exception as e:
                log.debug("screen fields: %s", e)
            try:
                a = self.attack_insight()
                if a:
                    d["attack_pattern"] = a
                if getattr(self, "_tf_info", None):
                    d["temp_factor"] = self._tf_info
                op = self.outage_prediction()
                if op:
                    d["outage_forecast"] = op
            except Exception as e:
                log.debug("outage forecast: %s", e)
            try:
                d["readiness"] = self.readiness(r)
            except Exception as e:
                log.debug("readiness: %s", e)
            if getattr(self, "_health", None):
                d["battery_health"] = self._health
            if self._proc:
                d["proc"] = self._proc
            return d

    async def _poll(self, context) -> None:
        now = time.time()
        if now - self._last_tick > 300:   # the Mac was asleep: its downtime is not the inverter's fault
            self._awake_since = now
        self._last_tick = now
        if now < self._skip_until:  # backing off after repeated Deye errors
            await self.check_stale(context, now)
            return
        try:
            r = await self.fetch()
        except Exception as e:  # network, auth, Deye errors: keep running
            self._fails += 1
            up = isinstance(e, DeyeUpstreamError)         # Deye Cloud is down: not our error, nothing to "fix" here
            self._upstream_fails = getattr(self, "_upstream_fails", 0) + 1 if up else 0
            if self._fails == 3 and not up and getattr(self, "_sn_cached", False) and not self.cfg.device_sn:
                self.sn, self._sn_cached = None, False          # the remembered inverter may be wrong: look it up
                self.cfg.state_file.with_name("inverter_sn.json").unlink(missing_ok=True)
            # 1, 2, 4, 8, 15 min pauses; a wrong login backs off faster so Deye doesn't lock the account.
            # An upstream outage keeps a flat 1-min pace instead, so the bot is back within a minute of Deye.
            wait = 0 if self._fails < 3 else min(900, 60 * 2 ** (self._fails - 3))
            if up:
                wait = 0 if self._fails < 3 else 60
            elif isinstance(e, DeyeAuthError):
                wait = max(wait, 300)
            self._skip_until = now + wait
            log.warning("Poll failed (%d in a row%s, next try in %ds): %s", self._fails,
                        ", Deye Cloud unavailable" if up else "", wait or self.cfg.poll_seconds, e)
            self._poll_error = ("Deye Cloud unavailable (upstream): " if up else "") + str(e)[:200]
            await self.check_stale(context, now)
            return
        if self._fails:
            log.info("Deye is answering again after %d failed polls", self._fails)
        self._fails, self._skip_until, self._upstream_fails = 0, 0.0, 0
        self._last_ok_poll = now
        age = r.age(now)
        fresh = r.online and (age is None or age <= self.cfg.max_data_age)
        if not fresh:
            log.info("Reading not fresh (online=%s, age=%s)", r.online, age)
            await self.check_stale(context, now)
            return
        self.state.last_ok = now
        await self.check_schedule_reminder(context)
        if self.state.stale_alerted:
            self.state.stale_alerted = False
            self.state.save()
            if getattr(self, "_offline_kind", None) == "home":
                uk = self.cfg.lang == "uk"
                await self.broadcast(context, ("✅ Інтернет вдома повернувся, дані знову йдуть." if uk else
                                               "✅ The home internet is back; data is flowing again."), kind="data")
            else:
                await self.broadcast(context, self.t["stale_ok"], kind="data")
            self._offline_kind = None

        volts = grid_voltages(r, self.cfg.voltage_keys)
        if not volts:
            log.warning("No grid voltage keys in reading; keys: %s", sorted(r.values))
            return
        v = max(volts.values())
        new = classify(v, self.state.grid, self.cfg.on_voltage, self.cfg.off_voltage)
        bad = grid_unusable(r)
        if bad != getattr(self, "_grid_bad", None):
            log.info("Grid usable: %s", "yes" if not bad else f"no ({bad}, {r.number('GridFrequency')} Hz)")
        self._grid_bad = bad
        if bad == "frequency" and new == "on":
            new = "off"           # voltage without a real 50 Hz grid behind it: the house is on battery
        prev_since = self.state.since
        at = r.collected_at or now
        new_upload = r.collected_at is None or r.collected_at != self.state.last_collected
        self.state.last_collected = r.collected_at
        changed = self.state.observe(new, at, r.collected_at, self.cfg.confirm)
        log.info("Grid %.1f V -> %s (state %s)", v, new, self.state.grid)
        b = battery_info(r, self.cfg)
        if new_upload:
            self.history.add_sample(at, v, b.soc, b.load, b.power, self.state.grid,
                                    r.number(self.cfg.grid_power_key), self._applied_amps)
            self.record_measured(r, at, now)
            await self.update_alarm_hold(r, at)
        self.charge_now_tick(r, new)
        await self.safety_tick(context, r, v, at, now)          # safeguards 2026-12-17 (charge_safety.py)
        t = self.t
        outage_decision = None
        if changed == "off" and self.ramp and self.outage_keeps_max():
            self.ramp.grid_lost(v)                       # B4: the grid limit's soft start guards the next window
        elif changed == "off" and self.ramp:
            # grid gone: Max A Charge back to the minimum (5 A) now, so the next window starts low and climbs again
            outage_decision = self.ramp.grid_lost(v)
            if outage_decision is None and self._applied_amps != self.ramp.amps_for(0):
                outage_decision = Decision(0, self.ramp.amps_for(0), "outage", v)
        if changed:
            self.history.add_event(at, changed)
            head = t["on"].format(v=self.fmt_v(v)) if changed == "on" else t["off"]
            sub = [f"🕒 {self.clock(at)}"]
            if prev_since:
                sub.append(t["was_off" if changed == "on" else "was_on"].format(d=fmt_duration(at - prev_since, t)))
            lines = self.battery_lines(r, with_left=changed == "off")
            if changed == "on":
                lines = lines[:1]
            else:
                verdict = self.battery_vs_schedule(battery_info(r, self.cfg))
                if verdict:
                    lines.append(verdict)
            nxt = self.schedule_next()
            if nxt:
                lines.append(nxt)
            self._relay_wait = None
            if changed == "on" and grid_unusable(r) == "relay":
                # voltage is back but the inverter keeps its relay open (Dec 16/18: 150-190 V): the house is still
                # on the battery. Say so now, and say again when it really connects (relay_tick).
                self._relay_wait = at
                lines.append(("⚠️ Інвертор ще не під'єднався до мережі (реле розімкнене): будинок поки живе від батареї. "
                              "Напишу, коли під'єднається." if self.cfg.lang == "uk" else
                              "⚠️ The inverter has not connected to the grid yet (relay open): the house still runs on "
                              "the battery. I'll say when it connects."))
            msg = head + "\n" + " · ".join(sub) + "".join("\n" + x for x in lines)
            self.state.battery_alerted = []
            self.state.volt_alert = self.state.volt_pending = None
            self.state.save()
            await self.grid_message(context, changed, at, msg, await self.render_card(r))
            await self.update_dashboards(context, force=True)
            if outage_decision:
                await self.apply_charge(context, outage_decision)
            return
        await self.relay_tick(context, r, v, now)
        await self.flicker_settle(context, now)
        await self.release_night(context)
        await self.check_pause_end(context)
        if self.state.grid == "off":
            await self.check_battery(context, b, now)
            if self.outage_keeps_max():
                await self.grid_soft_prepare(context)    # B4: the soft-start preset first, it replaces the 5 A drop
            if self.ramp and new_upload and self._applied_amps != self.ramp.amps_for(0) \
                    and not self.outage_keeps_max(need_preset=True):
                # e.g. restarted during an outage, or the first order failed: keep it at the minimum
                self.ramp.grid_lost(v)
                await self.apply_charge(context, Decision(0, self.ramp.amps_for(0), "outage", v))
        elif self.state.grid == "on" and new_upload:
            await self.check_voltage(context, v)
            if self.ramp and getattr(self, "_grid_bad", None) == "relay":
                # the grid is there (voltage present) but the inverter cut itself off: restart two 5 A steps
                # lower than before the trip (user's choice 2026-12-13), not from 5 A
                r_ = self.ramp
                if getattr(self, "_hold", None):
                    self._hold["trip"] = True               # the relay opened during this hold (fast mode part 4)
                if not getattr(self, "_tripped", False):
                    self._tripped = True
                    self._amps_before_trip = self._applied_amps
                    r_.level = 0            # owner 2026-12-17: every off-grid event starts again from 5 A
                    r_.changed_at, r_.recover_target, r_._probe = at, None, None
                    r_.samples.clear()
                    log.info("Inverter tripped off the grid at %.0f V: will restart at %s A", v, r_.amps_for(r_.level))
                    trips = safeio.read_json(self.cfg.state_file.with_name("trips.json"), []) or []
                    trips = [x for x in trips if isinstance(x, dict) and x.get("at", 0) > time.time() - 14 * 86400]
                    trips.append({"at": at, "v": round(v, 1), "amps_before": self._applied_amps,
                                  "amps_after": r_.amps_for(r_.level)})
                    safeio.write_json(self.cfg.state_file.with_name("trips.json"), trips)
                    self.drop_start("relay", at, v)
                if False:                   # retired 2026-12-17 (grid peak shaving soft start)
                    g = self._gl_state()
                    if not (g.get("soft") or {}).get("dip") or g["kw"] > self.GL_MIN_KW:
                        # learn (user 2026-12-13 21:02): what the house drew when the inverter dropped off
                        drew = getattr(self, "_last_draw_kw", None)
                        at_trip = min(g["kw"], drew) if drew and drew > 0.3 else g["kw"]
                        g["trips"] = ([t for t in g.get("trips", []) if t["at"] > at - self.GL_TRIP_MEMORY]
                                      + [{"at": at, "kw": round(at_trip, 1), "v": round(v, 1)}])[-20:]
                        g["soft"] = {"target": max(g["kw"], (g.get("soft") or {}).get("target", 0)), "at": at, "dip": True}
                        g["log"] = (g["log"] + [{"at": at, "from": g["kw"], "to": self.GL_MIN_KW, "v": round(v, 1),
                                                  "why": "інвертор сам від'єднався: м'який старт", "live": True}])[-200:]
                        g["kw"], g["changed_at"] = self.GL_MIN_KW, at
                        try:
                            await self.deye.set_peak_shaving(await self.ensure_sn(), int(self.GL_MIN_KW * 1000))
                        except Exception as e:
                            log.warning("Trip soft start failed: %s", e)
                    else:
                        g["soft"]["at"] = at
                else:
                    want = r_.amps_for(r_.level)
                    if self._applied_amps != want:
                        await self.apply_charge(context, Decision(r_.level, want, "trip", v))
            elif self.ramp:
                self._tripped = False
                if not self._ramp_announced:
                    self._ramp_announced = True
                    if self.cfg.charge_step_notices:
                        await self.notify_owners(context, self.t["ch_started"].format(
                            v=self.fmt_v(v), hold=f"{self.cfg.charge_hold_minutes:g}"))
                self.apply_charge_plan(r, now)
                soc = battery_info(r, self.cfg).soc
                # full battery with the grid on (user, 2026-12-13): back to the 5 A start; the climb resumes
                # once the battery has dropped to FULL_RESUME_SOC
                native = False      # 2026-12-17: no automatic handover jump to the original Max A (never jump)
                if soc is not None and not native and getattr(self, "_native", False):
                    self._native = False
                    self._applied_amps = None          # steering again: the next reading sends the ramp's current
                self._full = False
                if native:
                    await self.native_top(context, soc, v)
                    d = None
                elif False:
                    if self.ramp.level != 0 or self._applied_amps != self.ramp.amps_for(0):
                        self.ramp.level, self.ramp.changed_at = 0, at
                        self.ramp.samples.clear()
                        await self.apply_charge(context, Decision(0, self.ramp.amps_for(0), "full", v))
                    d = None
                else:
                    d = self.ramp.update(self._ramp_volts(v, at), at)
                if self.ramp.dirty or self.ramp.level != getattr(self, "_saved_level", None) or \
                        time.time() - getattr(self, "_saved_at", 0) > 120:
                    self.ramp.dirty = False
                    self._saved_level, self._saved_at = self.ramp.level, time.time()
                    safeio.write_json(self._ramp_mem_file, self.ramp.state())
                gl_live = self.cfg.charge_strategy == "grid_limit"
                held = self.hold_reason()                 # F56 hold: no charge / grid-limit commands at all
                if not getattr(self, "_native", False) and not gl_live and not held:
                    await self.steer_charge(context, d, r, v, at)
                await self.drop_check(context, time.time())
                if self.cfg.charge_strategy in ("grid_dry", "grid_limit") and not getattr(self, "_native", False) \
                        and not held:
                    gw = r.number(self.cfg.grid_power_key)
                    self._last_draw_kw = (gw / 1000) if gw is not None else None
                    await self.grid_limit_step(context, v, at)
                if not gl_live and not held:
                    await self.apply_grid_limit(context)
            await self.check_charging(context, r, v, now)
            await self.check_bms_nudge(context, r, now)
            await self.check_battery_guard(context, r, now)
            await self.check_battery_temp(context, r, now)
            await self.check_manual_override(context, now)
        await self.grid_soft_prepare(context)

    CHARGE_CHECK_MINUTES = 8
    WEAK_DRAIN_W = 150        # battery discharge while the grid is on that means "the grid can't carry the house"
    HOUSE_OFF_W = 25          # house load below this with the inverter output on: the house is switched off
    HOUSE_OFF_MIN = 5         # ... for this long
    IDLE_W = 75               # the inverter's own draw with nothing on (measured 2026-12-16/17: 72-80 W)

    def charge_plan(self, r: Reading, now: float) -> dict | None:
        """Wartime learning: how long will this grid window last (schedule, else the learned usual window),
        how much the battery still needs, and so whether to climb at the quickest safe pace.
        Voltage rules (155/160/170 V) never change; only the pause between 5 A steps does."""
        if not self.ramp or self.state.grid != "on":
            return None
        b = battery_info(r, self.cfg)
        kwh = battery_kwh(r, self.cfg)
        if b.soc is None or not kwh:
            return None
        need_kwh = max(0.0, (100 - b.soc) / 100 * kwh)
        uk = self.cfg.lang == "uk"
        out = self.next_outage()
        until, source = None, None
        if out and out[0] > now:
            until, source = out[0], "schedule"
        else:
            if now - getattr(self, "_windows_at", 0) > 1800:      # relearn every 30 min
                self._windows_at = now
                try:
                    self._windows = smart.grid_windows(self.history.events(now - 14 * 86400, now), now)
                except Exception as e:
                    log.warning("Grid window learning failed: %s", e)
                    self._windows = {}
            w = getattr(self, "_windows", {}) or {}
            if w and self.state.since:
                # plan for a shorter-than-usual window (25th percentile): the war makes them uneven
                until, source = self.state.since + w["p25_on_h"] * 3600, "learned"
        hours = max(0.25, (until - now) / 3600) if until else None
        need_amps = None
        if hours:
            need_amps = int(need_kwh * 1000 / hours / 52 / 0.95 + 0.999)
        urgent = bool(need_kwh > 0.2 and (b.soc < 40 or (need_amps is not None and need_amps > self.ramp.amps_for(self.ramp.level))))
        if hours:
            hm = time.strftime("%H:%M", time.localtime(until))
            why = ((f"До {hm} ({'за графіком' if source == 'schedule' else 'зазвичай стільки триває світло'}) "
                    f"треба ще {self.n(need_kwh)} кВт·год ≈ {need_amps} А") if uk else
                   f"By {hm} ({'schedule' if source == 'schedule' else 'usual window'}) {need_kwh:.1f} kWh more ≈ {need_amps} A")
        else:
            why = (f"Батарея {b.soc:.0f}%: треба ще {self.n(need_kwh)} кВт·год" if uk else
                   f"Battery {b.soc:.0f}%: {need_kwh:.1f} kWh to go")
        if need_kwh < 0.1:
            why = None                            # full: nothing to plan, don't show «треба ще 0.0 кВт·год»
        if urgent and why:
            why += " · поспішаю: крок щохвилини, поки напруга дозволяє" if uk else " · hurrying: a step every minute while voltage allows"
        return {"until": until, "source": source, "need_kwh": round(need_kwh, 2), "need_amps": need_amps,
                "urgent": urgent, "text": why}

    def apply_charge_plan(self, r: Reading, now: float) -> None:
        plan = self.charge_plan(r, now)
        self._plan = plan
        cn = self.charge_now_priority()                        # ⚡ Charge now: the same hurry pace, nothing more
        was_cn, self._cn_paced = getattr(self, "_cn_paced", False), cn
        wifi = float(getattr(self.cfg, "fast_hold_local_s", 0) or 0) > 0 and self.climb_active() \
            and bool(self.local_values())
        was_wifi, self._wifi_paced = getattr(self, "_wifi_paced", False), wifi
        if (not plan and not cn and not was_cn and not wifi and not was_wifi) or self._precharge \
                or self.cfg.charge_step_amps <= 0:
            return
        urgent = cn or bool(plan and plan["urgent"])
        base = self._step_hold(self.cfg.charge_hold_minutes)
        want = 60.0 if urgent else base                        # one reading per step when the window is short
        fast = float(getattr(self.cfg, "fast_hold_local_s", 0) or 0)
        if wifi:
            # the Wi-Fi feed is live: the step policy's 20 s holds pace the climb, not the ramp's 60-100 s
            # (2026-12-18: every live step came 60-120 s apart)
            want, urgent = min(want, fast), True
        if self.ramp.hold_seconds != want:
            log.info("Charge pace: %s s per 5 A step (%s)", int(want),
                     "charge now" if cn else (plan or {}).get("text", "normal"))
            self.ramp.hold_seconds = want
        if urgent:
            if getattr(self, "_gap_saved", None) is None:
                self._gap_saved = self.ramp.min_gap_seconds
            self.ramp.min_gap_seconds = min(self._gap_saved, max(fast, 0) or 60.0, 60.0)
        elif getattr(self, "_gap_saved", None) is not None:
            self.ramp.min_gap_seconds, self._gap_saved = self._gap_saved, None

    def charging_status(self, r: Reading, v: float, now: float) -> dict | None:
        """Is the battery really charging while the grid is here? Not just commanded: BatteryPower < 0."""
        b = battery_info(r, self.cfg)
        if self.state.grid != "on" or b.soc is None or b.soc >= 98:
            return None
        bp = r.number("BatteryPower")
        charging = bp is not None and bp < -50
        if charging:
            return {"ok": True, "watts": -bp}
        bad = grid_unusable(r)
        uk = self.cfg.lang == "uk"
        if bad == "relay":
            why = (f"інвертор не під'єднався до мережі: напруга {v:.0f} В є, але реле розімкнене "
                   "(ймовірно, напруга поза його межами для підключення)" if uk else
                   f"the inverter has not connected to the grid: {v:.0f} V is there but its relay is open "
                   "(likely outside its reconnect voltage range)")
        elif bad == "frequency":
            why = "частота мережі неправильна" if uk else "the grid frequency is wrong"
        elif r.number("ChargeCurrentLimit") == 0:
            # the battery's own BMS allows 0 A: the inverter cannot charge, whatever Max A Charge / TOU say
            bad = "bms_limit"
            why = (f"BMS батареї зараз дозволяє 0 А заряду (так буває біля повного заряду, {b.soc:.0f}%): "
                   "інвертор і TOU в порядку, заряд продовжиться, коли BMS дозволить" if uk else
                   f"the battery's BMS allows 0 A of charge right now (normal near full, {b.soc:.0f}%): "
                   "inverter and TOU are fine; charging resumes when the BMS allows it")
        elif bp is not None and bp > self.WEAK_DRAIN_W:
            # the grid is on, yet the battery feeds the house (review 2026-12-17: −24% in 3 h at ~190 V)
            gw = r.number(self.cfg.grid_power_key)
            if gw is not None and gw >= self.cfg.grid_limit_kw * 1000 * 0.9:
                bad = "over_limit"
                why = (f"будинок бере більше, ніж ліміт мережі {self.ng(self.cfg.grid_limit_kw)} кВт, і батарея доплачує "
                       f"{bp:.0f} Вт. Вимкніть один потужний прилад, тоді батарея почне заряджатися" if uk else
                       f"the house uses more than the {self.cfg.grid_limit_kw:g} kW grid limit and the battery covers "
                       f"{bp:.0f} W. Switch one big appliance off and the battery starts charging")
            else:
                bad = "weak_grid"
                why = (f"мережа слабка ({v:.0f} В) і не тягне будинок: батарея розряджається ({bp:.0f} Вт). "
                       "Вимкніть потужні прилади (чайник, праску, пральну машину), "
                       "тоді інвертор зможе заряджати" if uk else
                       f"the grid is weak ({v:.0f} V) and can't carry the house: the battery is draining ({bp:.0f} W). "
                       "Switch big appliances off (kettle, iron, washing machine) so the inverter can charge")
        else:
            why = ("інвертор бере мережу, але батарею не заряджає: перевірте режим/TOU на інверторі" if uk else
                   "the inverter is on the grid but not charging: check its mode/TOU")
        if getattr(r, "alarm", False):
            why += " · інвертор у стані аварії" if uk else " · the inverter reports an alarm"
        return {"ok": False, "reason": bad or "not_charging", "text": why, "soc": b.soc}

    async def relay_tick(self, context, r: Reading, v: float, now: float) -> None:
        """After «світло з'явилося» with the relay open: one quiet line when the inverter really connects."""
        at = getattr(self, "_relay_wait", None)
        if not at:
            return
        if self.state.grid != "on":
            self._relay_wait = None
            return
        if grid_unusable(r) is None:
            self._relay_wait = None
            uk = self.cfg.lang == "uk"
            await self.broadcast(context, (f"🔌 Інвертор під'єднався до мережі ({self.fmt_v(v)}), через "
                                           f"{fmt_duration(now - at, self.t)} після появи світла" if uk else
                                           f"🔌 The inverter connected to the grid ({self.fmt_v(v)}), "
                                           f"{fmt_duration(now - at, self.t)} after the power came back"),
                                 kind="grid", silent=True)

    async def check_charging(self, context, r: Reading, v: float, now: float) -> None:
        """Warn the owner once when the grid is back but the battery still isn't charging after a few minutes,
        and say when it finally starts."""
        st = self.charging_status(r, v, now)
        self._charging = st
        since = self.state.since or now
        if st is None:
            self._charge_warned = None
            return
        if st["ok"]:
            if getattr(self, "_charge_warned", None):
                self._charge_warned = None
                await self.notify_owners(context, ("✅ Батарея заряджається: " if self.cfg.lang == "uk" else
                                                   "✅ The battery is charging: ") + f"{self.n(st['watts'] / 1000)} кВт")
            return
        if now - since < self.CHARGE_CHECK_MINUTES * 60 or getattr(self, "_charge_warned", None) == since:
            return
        if st["reason"] == "bms_limit" and (st["soc"] or 0) >= 90:
            return                                       # the BMS resting near full is normal: shown, not sent
        self._charge_warned = since
        log.warning("Grid on %.0f min but the battery is not charging: %s", (now - since) / 60, st["reason"])
        await self.notify_owners(context, ("⚠️ Світло є, але батарея не заряджається ({soc:.0f}%): {why}" if self.cfg.lang == "uk"
                                           else "⚠️ The grid is on but the battery is not charging ({soc:.0f}%): {why}")
                                 .format(soc=st["soc"], why=html.escape(st["text"])), self.action_kb())

    # ---- BMS 0 A block near full: a short battery discharge instead of disconnecting the battery ----
    NUDGE_KW = 0.3            # grid limit while nudging: the house runs on the battery
    NUDGE_MINUTES = 45
    NUDGE_DROP = 3            # percent below where it started
    NUDGE_AFTER_MIN = 60      # blocked this long before an automatic nudge

    def _nudge_file(self):
        return self.cfg.state_file.with_name("bms_nudge.json")

    async def start_nudge(self, context, soc: float, why: str = "manual", now: float | None = None) -> str:
        uk = self.cfg.lang == "uk"
        # retired 2026-12-17: the nudge worked through grid peak shaving, which the bot never turns on again
        return ("Ця дія вимкнена: бот більше не змінює ліміт мережі (peak shaving) на інверторі" if uk else
                "This is turned off: the bot no longer changes the inverter's grid limit (peak shaving)")
        if getattr(self, "_nudge", None):
            return "Вже розряджаю трохи батарею" if uk else "Already nudging"
        if self.state.grid != "on" or self.cfg.charge_mode != "on":
            return ("Зараз не можна: потрібні світло і автоматичне керування" if uk else
                    "Not now: needs the grid on and charge control on")
        if self.hold_reason():
            return ("Зараз не можна: інвертор у захисті (F56), команди зарядки утримую" if uk else
                    "Not now: the inverter is in protection (F56); charging commands are on hold")
        now = now or time.time()
        sn = await self.ensure_sn()
        snap = await self.backup_before_change("bms-nudge")          # user: back up before any change
        await self.deye.set_peak_shaving(sn, int(self.NUDGE_KW * 1000))
        self.record_change("bms-nudge", why, [{"key": "peak_shaving_kw", "old": self.cfg.grid_limit_kw,
                                                "new": self.NUDGE_KW}], snap, revertable=False)
        self._nudge = {"at": now, "until": now + self.NUDGE_MINUTES * 60, "soc": soc, "why": why,
                       "restore_kw": self.cfg.grid_limit_kw}
        safeio.write_json(self._nudge_file(), self._nudge)
        self._limit_applied = True                     # don't put 6.3 kW back until the nudge ends
        log.info("BMS nudge started at %s%% (%s)", soc, why)
        return (f"🔋 Батарея трохи розрядиться (до {self.NUDGE_MINUTES} хв або −{self.NUDGE_DROP}%), щоб BMS знову "
                f"дозволив заряд; потім ліміт {self.ng(self.cfg.grid_limit_kw)} кВт повернеться" if uk else
                f"🔋 Letting the battery run the house briefly (up to {self.NUDGE_MINUTES} min or −{self.NUDGE_DROP}%) "
                f"so the BMS allows charging again; then the {self.cfg.grid_limit_kw:g} kW limit comes back")

    async def backup_before_change(self, what: str) -> None:
        """Snapshot of the inverter's settings (system, battery, TOU) before the bot changes anything new.
        Kept 30 days in inverter_backups/; read-only calls."""
        try:
            sn = await self.ensure_sn()
            snap = {"what": what, "at": time.time(), "sn": sn, "grid_limit_kw": self.cfg.grid_limit_kw}
            for name, fn in (("system", self.deye.read_system), ("battery", self.deye.read_battery),
                             ("tou", self.deye.read_tou)):
                try:
                    snap[name] = await fn(sn)
                except Exception as e:
                    snap[name] = {"error": str(e)[:200]}
            folder = self.cfg.state_file.with_name("inverter_backups")
            folder.mkdir(exist_ok=True)
            name = f"{datetime.now(self.cfg.tz):%Y%m%d-%H%M%S}-{what}.json"
            safeio.write_json(folder / name, snap)
            for old in folder.glob("*.json"):
                if old.stat().st_mtime < time.time() - 30 * 86400:
                    old.unlink(missing_ok=True)
            return name
        except Exception as e:
            log.warning("Backup before %s failed: %s", what, e)
        return None

    # ---- change history with one-tap undo (user 2026-12-13: ask first, back up, quick revert) -----
    CHANGE_KEYS_LABEL = {"peak_shaving_kw": ("Ліміт мережі (тимчасово)", "Grid limit (temporary)"),
                         "restore": ("Початкові налаштування інвертора", "Original inverter settings"),
                         "CHARGE_NOW": ("⚡ Зарядити зараз", "⚡ Charge now"),
                         "CHARGE_RAMP": ("Почати зарядку з 5 А", "Restart charging from 5 A"),
                         "MAX_CHARGE_CURRENT": ("Ліміт заряду, А", "Max A Charge"),
                         "GRID_CHARGE_AMPS": ("Заряд від мережі, А", "Grid charge, A"),
                         "PEAK_SHAVING_W": ("Ліміт мережі, Вт", "Grid limit, W")}

    def _changes_file(self):
        return self.cfg.state_file.with_name("changes.json")

    def changes(self) -> list:
        return safeio.read_json(self._changes_file(), []) or []

    CHANGES_KEEP, ORDERS_KEEP = 100, 150      # settings/control entries and inverter orders are trimmed apart

    def record_change(self, what: str, source: str, changed: list, snap: str | None, revertable: bool = True,
                      kind: str = "setting", extra: dict | None = None) -> dict:
        """One history entry. kind: setting (undo-able settings), control (auto on/off, pause, restore, ramp reset,
        charge now, ...) or order (one inverter order with its Deye order id). Orders never push settings out."""
        items = self.changes()
        nid = int(time.time() * 1000)
        if items:
            try:
                nid = max(nid, int(str(items[-1].get("id", "0")).split("-")[0]) + 1)   # unique even within 1 ms
            except ValueError:
                pass
        e = {"id": str(nid), "at": time.time(), "what": what, "source": source, "kind": kind,
             "changed": changed, "backup": snap, "revertable": revertable and bool(changed) and kind == "setting",
             "reverted_at": None}
        if extra:
            e.update(extra)
        items.append(e)
        orders = [x for x in items if x.get("kind") == "order"][-self.ORDERS_KEEP:]
        rest = [x for x in items if x.get("kind") != "order"][-self.CHANGES_KEEP:]
        keep = {id(x) for x in orders + rest}
        safeio.write_json(self._changes_file(), [x for x in items if id(x) in keep])
        try:
            self.history.add_control_event(e)
        except Exception as ex:                      # the history table is a copy: never block the action
            log.debug("control event to history: %s", ex)
        return e

    def control_action(self, what: str, source: str, changed: list, detail: str = "", **extra) -> dict:
        """A control action (not an inverter order): one log line + one history entry with its source."""
        log.info("Control: %s by %s %s%s", what, source,
                 "; ".join(f"{c.get('key')} {c.get('old')} -> {c.get('new')}" for c in changed),
                 f" ({detail})" if detail else "")
        return self.record_change(what, source, changed, None, revertable=False, kind="control",
                                  extra=dict(extra, detail=detail) if (extra or detail) else None)

    def _order_sink(self, method: str, key: str, value, source: str, oid, status, error) -> None:
        """control_log.OrderLog: every inverter order, sent or failed (held ones are only counted: the hold itself is
        one history entry at its start and one at its end)."""
        if status == "held":
            h = getattr(self, "_hold", None)
            if h is not None:
                h["held_orders"] = h.get("held_orders", 0) + 1
            log.debug("Order %s -> %s by %s held: %s", key, value, source, error)
            return
        last = getattr(self, "_order_values", None)
        if last is None:
            last = self._order_values = {}
        old = last.get(key)
        if error is None:
            last[key] = value
        log.info("Order %s %s -> %s by %s: %s%s", key, old, value, source, status,
                 f" (order {oid})" if oid else (f" ({error})" if error else ""))
        self.record_change("order", source, [{"key": key, "old": old, "new": value}], None, revertable=False,
                           kind="order", extra={"order_id": oid, "status": status, "error": error,
                                                "mode": self.cfg.charge_mode})

    def _change_label(self, k: str) -> str:
        uk = self.cfg.lang == "uk"
        if k in self.CHANGE_KEYS_LABEL:
            return self.CHANGE_KEYS_LABEL[k][0 if uk else 1]
        try:
            return settings._item(k)[4 if uk else 5]
        except Exception:
            return k

    def change_line(self, e: dict) -> str:
        when = datetime.fromtimestamp(e["at"], self.cfg.tz).strftime("%d.%m %H:%M")
        parts = [f"{self._change_label(c['key'])}: {c.get('old')} → {c.get('new')}" for c in e.get("changed", [])]
        tail = (" (повернуто)" if self.cfg.lang == "uk" else " (reverted)") if e.get("reverted_at") else ""
        return f"{when} · " + ("; ".join(parts) or e["what"]) + tail

    def changes_summary(self, n: int = 10) -> list:
        return [{"id": e["id"], "at": e["at"], "what": e["what"], "source": e["source"], "text": self.change_line(e),
                 "revertable": bool(e.get("revertable") and not e.get("reverted_at")), "backup": e.get("backup")}
                for e in reversed([x for x in self.changes() if x.get("kind") != "order"][-n:])]

    def orders_summary(self, n: int = 20) -> list:
        """The last inverter orders (newest first) with their source and Deye order id, for the widget history."""
        out = []
        for e in reversed([x for x in self.changes() if x.get("kind") == "order"][-n:]):
            c = (e.get("changed") or [{}])[0]
            out.append({"id": e["id"], "at": e["at"], "source": e.get("source"), "key": c.get("key"),
                        "old": c.get("old"), "new": c.get("new"), "order_id": e.get("order_id"),
                        "status": e.get("status"), "error": e.get("error")})
        return out

    async def revert_change(self, context, change_id: str) -> tuple[bool, str]:
        uk = self.cfg.lang == "uk"
        items = self.changes()
        e = next((x for x in items if x["id"] == str(change_id)), None)
        if not e:
            return False, ("Такої зміни немає в історії" if uk else "No such change in the history")
        if not e.get("revertable") or e.get("reverted_at"):
            return False, ("Цю зміну вже повернуто або її не треба повертати" if uk else "Already reverted or not revertable")
        back = {c["key"]: c["old"] for c in e["changed"] if c["key"] in {i[0] for i in settings.ITEMS}}
        if not back:
            return False, ("Нема що повертати" if uk else "Nothing to revert")
        res = await self.apply_settings(context, back, source="revert")
        if not res["ok"]:
            return False, ("Не вдалося повернути: " if uk else "Could not revert: ") + str(res.get("error"))
        items = self.changes()
        for x in items:
            if x["id"] == e["id"]:
                x["reverted_at"] = time.time()
        safeio.write_json(self._changes_file(), items)
        self.write_live()
        return True, ("↩️ Повернуто: " if uk else "↩️ Reverted: ") + self.change_line(e)

    def history_kb(self):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        rows = [[InlineKeyboardButton(("↩️ Повернути " if self.cfg.lang == "uk" else "↩️ Undo ") +
                                      datetime.fromtimestamp(c["at"], self.cfg.tz).strftime("%H:%M"),
                                      callback_data="hist:" + c["id"])]
                for c in self.changes_summary(6) if c["revertable"]]
        return InlineKeyboardMarkup(rows) if rows else None

    async def cmd_history(self, update, context) -> None:
        uid = update.effective_user.id if update.effective_user else None
        if uid not in self.state.owners:
            return
        uk = self.cfg.lang == "uk"
        items = self.changes_summary(10)
        if not items:
            return await update.message.reply_html("Змін ще не було" if uk else "No changes yet")
        text = ("🗂 <b>Історія змін</b> (перед кожною — резервна копія налаштувань інвертора)\n" if uk else
                "🗂 <b>Change history</b> (inverter settings backed up before each)\n")
        text += "\n".join("• " + html.escape(c["text"]) for c in items)
        await update.message.reply_html(text, reply_markup=self.history_kb())

    async def on_history(self, update, context) -> None:
        q = update.callback_query
        if q.from_user.id not in self.state.owners:
            return await q.answer()
        await q.answer()
        ok, msg = await self.revert_change(context, q.data.split(":", 1)[1])
        await q.message.reply_html(html.escape(msg))

    async def _h_revert(self, context, text: str):
        try:
            body = json.loads(text)
        except ValueError:
            body = {}
        ok, msg = await self.revert_change(context, str((body or {}).get("change", "")))
        return ("applied" if ok else "failed"), (None if ok else msg)

    async def end_nudge(self, context, reason: str) -> None:
        n = getattr(self, "_nudge", None)
        self._nudge = None
        self._nudge_file().unlink(missing_ok=True)
        try:
            sn = await self.ensure_sn()
            await self.deye.set_peak_shaving(sn, None)  # 2026-12-17: only ever "off"
            self._limit_applied = True
        except Exception as e:
            self._limit_applied = False                # apply_grid_limit tries again next reading
            log.warning("Could not restore the grid limit after the nudge: %s", e)
        self._bms_block_since = None
        log.info("BMS nudge ended (%s), from %s", reason, n)

    async def check_bms_nudge(self, context, r: Reading, now: float) -> None:
        if not self.ramp:
            return
        if getattr(self, "_nudge", None) is None and self._nudge_file().exists():
            self._nudge = safeio.read_json(self._nudge_file(), None)        # survived a restart
        b = battery_info(r, self.cfg)
        lim = r.number("ChargeCurrentLimit")
        n = getattr(self, "_nudge", None)
        if n:
            done = None
            if self.state.grid != "on":
                done = "grid off"
            elif now >= n["until"]:
                done = "time"
            elif b.soc is not None and b.soc <= n["soc"] - self.NUDGE_DROP:
                done = "soc"
            elif lim is not None and lim > 0:
                done = "cleared"                      # the BMS allows charging again: stop at once
            if done:
                await self.end_nudge(context, done)
            return
        blocked = (self.state.grid == "on" and lim == 0 and b.soc is not None and 90 <= b.soc < 100)
        if not blocked:
            self._bms_block_since = None
            return
        since = getattr(self, "_bms_block_since", None) or now
        self._bms_block_since = since
        if now - since < self.NUDGE_AFTER_MIN * 60 or self.cfg.bms_nudge == "off":
            return
        if getattr(self, "_nudge_asked", None) != since:
            self._nudge_asked = since                 # 2026-12-17: tell only; the nudge itself is retired
            uk = self.cfg.lang == "uk"
            await self.notify_owners(context, ("BMS батареї вже годину не дозволяє заряд ({s:.0f}%). Бот нічого не змінює; "
                                               "заряд відновиться, коли BMS дозволить." if uk else
                                               "The battery BMS has blocked charging for an hour ({s:.0f}%). The bot changes "
                                               "nothing; charging resumes when the BMS allows it.").format(s=b.soc),
                                     silent=True, kind=None)
            return
        if False and getattr(self, "_nudge_asked", None) != since:
            self._nudge_asked = since
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup
            uk = self.cfg.lang == "uk"
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔋 Так, розрядити трохи" if uk else "🔋 Yes, nudge it",
                                                             callback_data="nudge:yes"),
                                        InlineKeyboardButton("Ні" if uk else "No", callback_data="nudge:no")]])
            await self.notify_owners(context, ("BMS батареї вже годину не дозволяє заряд ({s:.0f}%). Трохи розрядити "
                                               "батарею, щоб заряд відновився?" if uk else
                                               "The battery BMS has blocked charging for an hour ({s:.0f}%). Let the "
                                               "battery run the house briefly so charging resumes?").format(s=b.soc),
                                     kb, silent=True, kind=None)

    GUARD_BLOCK_MIN = 30      # BMS blocks charging this long below 99 % (no nudge running) -> original settings
    NOT_FULL_AFTER_MIN = 60   # grid on this long, battery under 100 % and not charging -> tell the owner

    async def check_battery_guard(self, context, r: Reading, now: float) -> None:
        """Safeguards the owner approved (2026-12-13): the battery must be full whenever the grid is on."""
        uk = self.cfg.lang == "uk"
        b = battery_info(r, self.cfg)
        lim = r.number("ChargeCurrentLimit")
        grid_on = self.state.grid == "on"
        blocked = grid_on and lim == 0 and b.soc is not None and b.soc < 100
        g = self._guard = getattr(self, "_guard", None) or {"since": None, "restored": False, "told_block": False,
                                                            "nf_told": 0.0}
        if blocked:
            g["since"] = g["since"] or now
        elif g["since"] is not None:
            # the block is over: tell the owner at once (they asked to know)
            if grid_on and lim and lim > 0:
                mins = int((now - g["since"]) / 60)
                await self.notify_owners(context, (f"✅ BMS батареї знову дозволяє заряд: {lim:.0f} А (блок тривав {mins} хв). "
                                                   f"Заряджаю до 100%, біля повного м'якше." if uk else
                                                   f"✅ The battery BMS allows charging again: {lim:.0f} A (blocked {mins} min). "
                                                   f"Charging to 100%, gently near full."), kind=None)
            g.update(since=None, restored=False)
        # watchdog: blocked for long below 99 % and no nudge running -> put the original settings back
        if (blocked and b.soc < 99 and not g["restored"] and not getattr(self, "_nudge", None)
                and now - g["since"] >= self.GUARD_BLOCK_MIN * 60 and self._live_mode and self.cfg.charge_mode == "on"):
            g["restored"] = True        # 2026-12-17: ask, never restore by itself (snapshot + confirm rule)
            log.warning("Battery watchdog: BMS blocked charging %d min at %s%%: asking the owner",
                        int((now - g["since"]) / 60), b.soc)
            await self.notify_owners(context, (f"⚠️ <b>Батарея не приймає заряд</b> вже {int((now - g['since']) / 60)} хв "
                                               f"({b.soc:.0f}%, світло є). Я нічого не змінював. Повернути ваші початкові "
                                               f"налаштування? Кнопка нижче." if uk else
                                               f"⚠️ <b>The battery is not accepting charge</b> for {int((now - g['since']) / 60)} min "
                                               f"({b.soc:.0f}%, grid on). I changed nothing. Put your original settings back? "
                                               f"Button below."), self.restore_kb(), kind=None)
        # grid on for an hour, battery not full and not charging -> tell the owner (every 3 h at most)
        since_on = self.state.since if grid_on else None
        charging = b.power is not None and b.power < -50
        if (grid_on and since_on and now - since_on >= self.NOT_FULL_AFTER_MIN * 60 and b.soc is not None
                and b.soc < 100 and not charging and now - g["nf_told"] >= 3 * 3600):
            g["nf_told"] = now
            gw = r.number(self.cfg.grid_power_key)
            gv = max(grid_voltages(r, self.cfg.voltage_keys).values(), default=None)
            if grid_unusable(r) == "relay":
                # say what was measured (relay open, its own grid-input voltage), not a guessed cause
                vtxt = f"{gv:.0f} В" if gv else "?"
                why = (f"інвертор тримає реле мережі розімкненим: на його вході {vtxt}, з мережі бере 0 Вт" if uk else
                       f"the inverter keeps its grid relay open: {gv:.0f} V at its grid input, 0 W from the grid"
                       if gv else "the inverter keeps its grid relay open: 0 W from the grid")
            elif gw is not None and gw < 100 and (lim is None or lim > 0):
                why = ("інвертор не бере струм з мережі, хоча BMS дозволяє заряд: перевірте зарядку від мережі (TOU)" if uk else
                       "the inverter takes no power from the grid although the BMS allows charging: check grid charge (TOU)")
            else:
                why = (f"BMS дозволяє {lim:.0f} А" if lim is not None else "") if uk else (f"BMS allows {lim:.0f} A" if lim is not None else "")
            await self.notify_owners(context, (f"🔋 Світло є вже {fmt_duration(now - since_on, self.t)}, а батарея {b.soc:.0f}% "
                                               f"і не заряджається ({why}). Перевіряю й тримаю вас в курсі." if uk else
                                               f"🔋 Grid on for {fmt_duration(now - since_on, self.t)}, battery {b.soc:.0f}% "
                                               f"and not charging ({why}). Watching it."), self.action_kb(), kind=None)
        elif b.soc is not None and b.soc >= 100:
            g["nf_told"] = 0.0

    MANUAL_CHECK_SECONDS = 300

    # ---- steady grid limit (user 2026-12-13 20:25: appliances make the 2-min voltage steps go back and forth) ----
    # Max A Charge stays at CHARGE_MAX_AMPS; the inverter's own grid limit (peak shaving) takes appliances in
    # milliseconds, so the total grid draw and the voltage stay steady. The bot moves only that limit, slowly.
    GL_START_KW, GL_MIN_KW, GL_STEP_KW = 4.0, 1.0, 0.5
    GL_DOWN_GAP, GL_UP_HOLD = 240, 900          # at most one step down per 4 min; up only after 15 min of good voltage

    def _gl_state(self) -> dict:
        g = getattr(self, "_gl", None)
        if g is None:
            g = safeio.read_json(self.cfg.state_file.with_name("grid_limit_mode.json"), None) or {}
            g.setdefault("kw", min(self.GL_START_KW, self.cfg.grid_limit_kw or self.GL_START_KW))
            g.setdefault("log", [])
            g["samples"] = []
            g.setdefault("changed_at", 0.0)
            self._gl = g
        return g

    async def grid_limit_step(self, context, v: float, at: float) -> dict | None:
        return None                                    # retired 2026-12-17 with the grid_limit strategy
        if self.state.grid != "on" or not v:
            return None
        cfg, g = self.cfg, self._gl_state()
        top = self.gl_top(at)
        up_v = cfg.grid_up_volts or 170                # climb only with clear room (owner's choice)
        g["samples"] = [(t, x) for t, x in g["samples"] if t > at - self.GL_UP_HOLD - 60] + [(at, v)]
        last5 = [x for t, x in g["samples"] if t > at - 300]
        avg5 = sum(last5) / len(last5)
        old, why = g["kw"], None
        low = cfg.grid_low_volts or 160
        soft = g.get("soft")                           # soft start after the grid came back
        since = self.state.since or at
        dip = cfg.grid_dip_soft and (v < (cfg.charge_hard_volts or 150) or avg5 < low)
        if dip:
            # owner's rule (2026-12-13 20:52): a dip to 150-160 V = soft start: 1 kW, wait, then +0.5 kW every 5 min
            if not (soft and soft.get("dip")) or old > self.GL_MIN_KW:
                g["soft"] = {"target": max(old, (soft or {}).get("target", 0)), "at": at, "dip": True}
                g["kw"], why = self.GL_MIN_KW, f"просідання {v:.0f} V (5 хв ≈ {avg5:.0f} V): м'який старт з {self.ng(self.GL_MIN_KW)} кВт"
            else:
                g["soft"]["at"] = at                   # still low: the wait starts again
        elif v < (cfg.charge_hard_volts or 150):
            g["kw"] = self.GL_MIN_KW if cfg.grid_hard_to_min else max(self.GL_MIN_KW, old - 2 * self.GL_STEP_KW)
            why = f"{v:.0f} V < {cfg.charge_hard_volts:g} V"
        elif avg5 < low and at - g["changed_at"] >= self.GL_DOWN_GAP:
            g["kw"], why = max(self.GL_MIN_KW, old - cfg.grid_low_step_kw), f"5 хв ≈ {avg5:.0f} V < {low:g} V"
        elif soft:
            start = soft["at"] if soft.get("dip") else since
            need = low if soft.get("dip") else 175
            if at - start < cfg.grid_soft_wait_min * 60:
                pass                                   # the street switches on / the dip settles: keep it low
            elif old >= soft["target"]:
                g.pop("soft", None)                    # back to the normal rule
            elif avg5 >= need and at - g["changed_at"] >= 300:
                g["kw"], why = min(soft["target"], top, old + self.GL_STEP_KW), f"м'який старт: 5 хв ≈ {avg5:.0f} V"
                if g["kw"] >= min(soft["target"], top):
                    g.pop("soft", None)
        else:
            boost = self.gl_boost(at)
            hold = 300 if boost else self.GL_UP_HOLD         # before an outage: climb every 5 min, same 195 V rule
            span = [x for t, x in g["samples"] if t > at - hold]
            covered = g["samples"] and g["samples"][0][0] <= at - hold + 150
            if covered and span and min(span) >= up_v and at - g["changed_at"] >= hold and old < top:
                g["kw"] = min(top, old + self.GL_STEP_KW)
                why = (f"перед відключенням: 5 хв ≥ {up_v:g} V" if boost else f"15 хв ≥ {up_v:g} V")
        g["kw"] = round(g["kw"], 1)
        live = cfg.charge_strategy == "grid_limit" and cfg.charge_mode == "on"
        if g["kw"] != old:
            g["changed_at"] = at
            g["log"] = (g["log"] + [{"at": at, "from": old, "to": g["kw"], "v": round(v, 1), "why": why,
                                      "live": live}])[-200:]
            log.info("Grid limit %s: %s -> %s kW (%s)", "live" if live else "dry run", old, g["kw"], why)
        fixed = int(cfg.charge_max_amps)
        hold = g.get("hold")
        if hold and at >= hold.get("until", 0):
            g.pop("hold", None)
            hold = None
            log.info("Grid limit: the 'start from %s A' hold is over, Max A goes back to %s A", self._applied_amps, fixed)
        if hold and live:
            fixed = int(hold["amps"])                  # B3: "start from 5 A" holds for its pause window
        if live and (g["kw"] != old or not g.get("applied") or self._applied_amps != fixed):
            try:
                sn = await self.ensure_sn()
                if not g.get("applied") or self._applied_amps != fixed:     # first time, or after an outage (5 A)
                    if not g.get("applied"):
                        g["backup"] = await self.backup_before_change("grid-limit-mode")
                    await self.deye.set_battery_param(sn, "MAX_CHARGE_CURRENT", fixed)
                    await self.deye.set_grid_charge(sn, fixed)
                    self._applied_amps, self._applied_at = fixed, time.time()
                    self._note_own_write(fixed)
                    self._read_back(context, fixed)
                await self.deye.set_peak_shaving(sn, int(g["kw"] * 1000))
                g["applied"] = True
            except OrderHeld as e:
                log.info("Grid limit order held: %s", e)
                g["applied"] = False
            except Exception as e:
                log.warning("Grid limit order failed: %s", e)
                g["applied"] = False
        safeio.write_json(self.cfg.state_file.with_name("grid_limit_mode.json"),
                          {k: g[k] for k in ("kw", "log", "changed_at", "applied", "backup", "soft", "trips", "hold") if k in g})
        return g

    GL_TRIP_MEMORY = 6 * 3600      # a drop-off teaches a ceiling for the next 6 h (the schedule changes daily)

    def gl_top(self, at: float) -> float:
        """Highest grid limit now: GRID_LIMIT_KW, but 0.5 kW under the lowest draw at a recent drop-off."""
        top = self.cfg.grid_limit_kw or 6.3
        if self.cfg.grid_preset_kw:                    # the owner's preset caps it (never raises it)
            top = min(top, self.cfg.grid_preset_kw)
        trips = [t for t in self._gl_state().get("trips", []) if t["at"] > at - self.GL_TRIP_MEMORY]
        if trips:
            top = min(top, max(self.GL_MIN_KW, min(t["kw"] for t in trips) - self.GL_STEP_KW))
        return round(top, 1)

    def gl_boost(self, at: float) -> bool:
        """A scheduled outage within 2 h and the battery not full: climb faster (still only at >= GRID_UP_VOLTS).
        ⚡ Charge now asks for the same pace (every protection and the voltage rule still apply)."""
        if self.charge_now_priority():
            return True
        out = self.next_outage()
        if not out or not (0 < out[0] - at <= 2 * 3600):
            return False
        r = self._cache[1] if self._cache else None
        soc = battery_info(r, self.cfg).soc if r else None
        return soc is not None and soc < 95

    async def grid_soft_prepare(self, context) -> None:
        return                                         # retired 2026-12-17: it set grid peak shaving (never again)

    async def _grid_soft_prepare_retired(self, context) -> None:
        if self.hold_reason():
            return                                     # F56 hold: no grid-limit command either
        """Soft start: while the grid is off, preset the inverter's grid limit low; it acts the instant the grid
        returns (no cloud delay), the house still gets everything, the excess comes from the battery."""
        cfg = self.cfg
        if (self.state.grid == "on" or not cfg.grid_soft_kw or cfg.charge_strategy != "grid_limit"
                or cfg.charge_mode != "on"):
            return
        g = self._gl_state()
        if g.get("soft"):
            return
        target = max(g["kw"], cfg.grid_soft_kw)
        try:
            await self.deye.set_peak_shaving(await self.ensure_sn(), int(cfg.grid_soft_kw * 1000))
        except Exception as e:
            log.warning("Soft start preset failed: %s", e)
            return
        g["soft"] = {"target": target, "at": time.time()}
        old, g["kw"], g["changed_at"] = g["kw"], cfg.grid_soft_kw, time.time()
        g["log"] = (g["log"] + [{"at": time.time(), "from": old, "to": g["kw"], "v": 0, "why": "м'який старт: світла немає",
                                  "live": True}])[-200:]
        safeio.write_json(self.cfg.state_file.with_name("grid_limit_mode.json"),
                          {k: g[k] for k in ("kw", "log", "changed_at", "applied", "backup", "soft", "trips") if k in g})
        log.info("Soft start: grid limit preset to %s kW during the outage (back to %s kW step by step)",
                 cfg.grid_soft_kw, target)

    # ---- F56 hold (owner's choice 2026-12-17): no charging commands while the inverter is in protection -------
    HOLD_ALARM_RE = re.compile(r"F56|DC_?VoltLow|low.?volt|shut.?down", re.I)
    ALERT_CACHE_S = 60

    def hold_reason(self) -> str | None:
        """While alarm F56 (battery DC voltage low = the low-battery shutdown) is active, the bot sends no charge
        current, grid-charge or peak-shaving command in any mode (control_log gate). The owner's own restore and pause
        still work. It ends as soon as a fresh reading shows the alarm cleared; the normal rules then resume."""
        h = getattr(self, "_hold", None)
        return h["label"] if h else None

    async def _open_alarm(self, r: Reading, now: float) -> str | None:
        """Name of the inverter's active alarm from Deye's alert list (read only, cached 60 s); None if unknown."""
        c = getattr(self, "_alert_cache", None)
        if c and now - c[0] < self.ALERT_CACHE_S:
            return c[1]
        name = None
        try:
            items = await self.deye.alert_list(r.device_sn or await self.ensure_sn(), now - 6 * 3600, now + 60)
            open_ = [a for a in items if not a.get("alertEndTime") or float(a["alertEndTime"]) > now]
            open_.sort(key=lambda a: float(a.get("alertStartTime") or 0), reverse=True)
            name = str(open_[0].get("alertName") or "") or None if open_ else None
        except Exception as e:
            log.debug("alert list: %s", e)
        self._alert_cache = (now, name)
        return name

    async def update_alarm_hold(self, r: Reading, at: float) -> None:
        """Called with every fresh reading. Starts the hold on F56 (or an alarm Deye does not name: the safe side),
        ends it as soon as the alarm is gone. One log line + one history entry at each end."""
        now = time.time()
        h = getattr(self, "_hold", None)
        if getattr(r, "alarm", False):
            name = await self._open_alarm(r, now)
            if name and not self.HOLD_ALARM_RE.search(name):
                hit = None                                   # another alarm (e.g. grid out of range): no hold
            else:
                hit = "F56" if (name and re.search(r"F56|DC_?VoltLow", name, re.I)) else (name or "alarm")
            if hit and not h:
                self._hold = {"reason": "alarm", "label": hit, "alert": name, "since": at, "held_orders": 0}
                self.cancel_read_back(f"hold: {hit}")
                log.warning("Charging commands held: %s (inverter in protection), nothing is sent until it clears", hit)
                self.control_action("hold_start", "bot", [{"key": "HOLD", "old": None, "new": hit}],
                                    f"alarm {name or 'unnamed'}; SOC {r.number('SOC')}%")
                self.charge_now_refresh("hold")
                bp_ = r.number("BatteryPower")
                if (self._applied_amps or 0) > 5 or (bp_ is not None and bp_ < -100):
                    self.drop_start("F56", at, r.number("GridVoltageL1L2"))
                if hit == "F56":
                    self.f56_started(at, r.number("SOC"))
            elif not hit and h:
                self._end_hold(at, f"alarm now {name}")
            return
        if h:
            self._end_hold(at, "alarm cleared")

    def _end_hold(self, at: float, why: str) -> None:
        h, self._hold = self._hold, None
        mins = max(0, int((at - h["since"]) / 60))
        # fast mode part 4 (owner 2026-12-18): F56 alone with the relay closed all along and nothing held: the level
        # on the inverter is still the one we sent, so no repeat order (FAST_F56_KEEP=off: resend as before)
        keep = (getattr(self.cfg, "fast_f56_keep", "on") == "on" and not h.get("trip")
                and not h.get("held_orders") and getattr(self, "_grid_bad", None) != "relay")
        if not keep:
            self._applied_amps = None                        # normal rules resume: the next reading resends its value
        self._limit_applied = False
        g = getattr(self, "_gl", None)
        if g is not None:
            g["applied"] = False
        log.warning("Charging commands resume: %s cleared after %d min (%d orders held)", h["label"], mins,
                    h.get("held_orders", 0))
        self.control_action("hold_end", "bot", [{"key": "HOLD", "old": h["label"], "new": None}],
                            f"{why}; {mins} min; {h.get('held_orders', 0)} orders held")

    def hold_live(self) -> dict | None:
        h = getattr(self, "_hold", None)
        if not h:
            return None
        uk = self.cfg.lang == "uk"
        what = "інвертор у захисті" if uk else "inverter in protection"
        text = (f"⏸ Утримую команди зарядки: {h['label']} ({what}) з {self.clock(h['since'])}" if uk else
                f"⏸ Charging commands held: {h['label']} ({what}) since {self.clock(h['since'])}")
        return {"label": h["label"], "alert": h.get("alert"), "since": h["since"], "held_orders": h.get("held_orders", 0),
                "text": text}

    # ---- Safeguards (owner 2026-12-17, after the evening the inverter kept dropping off the grid) ----------------
    # The +5 A step rule lives in charge_safety.StepPolicy and is applied to every order by control_log.OrderLog.
    # Here: what each reading feeds it, and the checks and alerts around it. Nothing below raises a setting by itself.
    OUTSIDE_CHECK_S = 300          # read the inverter's settings every 5 min: a change the bot didn't make = hands off
    NEAR_SHUTDOWN_MIN = 20         # on battery: tell the owner at the low limit or this many minutes before shutdown
    RESERVE_MINUTES = 60           # the automatic "Charge now" below RESERVE_SOC
    PEAK_SAFE_STABLE_S = 600       # safe peak shaving: only after 10 min on the grid with no reading under 158 V
    PEAK_SAFE_MIN_SOC = 40
    PEAK_SAFE_STANDBY_S = 180      # grid present but the inverter in standby this long: peak off + alert
    PEAK_TEST_MIN = 15

    def retire_grid_limit(self) -> None:
        """The grid peak-shaving modes are retired: grid_limit / grid_dry fall back to the voltage ramp, and the
        widget override is rewritten so unpausing can't bring them back."""
        if self.cfg.charge_strategy in ("grid_limit", "grid_dry"):
            log.warning("CHARGE_STRATEGY=%s is retired (2026-12-17): using the voltage ramp; the bot never turns "
                        "grid peak shaving on", self.cfg.charge_strategy)
            self.cfg.charge_strategy = "voltage"
        # the raw file too: load_overrides skips the retired value (it no longer validates), so cfg never sees it
        # and the file kept "grid_limit" (seen on the server 2026-12-17 18:20); later settings saves copied it along
        try:
            p = settings.override_path(self.cfg)
            ov = safeio.read_json(p, {}) or {}
            if ov.get("CHARGE_STRATEGY") in ("grid_limit", "grid_dry"):
                log.warning("settings_override.json had CHARGE_STRATEGY=%s (retired): rewritten to voltage",
                            ov["CHARGE_STRATEGY"])
                ov["CHARGE_STRATEGY"] = "voltage"
                safeio.write_json(p, ov)
        except Exception as e:
            log.warning("Could not migrate settings_override.json: %s", e)

    def self_check(self) -> dict:
        """One line after each start (2026-12-18): what the charging state came back as, so a restart's effect is
        visible in the log (the step policy, the fast return after a restart, the 5 A hold, the home Wi-Fi feed)."""
        st = self.steps.live() if hasattr(self.steps, "live") else {}
        loc = self.local_values()
        try:
            low_hold = bool(self.presets.load().get("low_soc_hold"))
        except Exception:
            low_hold = None
        return {"mode": self.cfg.charge_mode, "step_a": st.get("step_a"), "last_sent": st.get("amps"),
                "restart_return_to": (getattr(self.steps, "_restart", None) or {}).get("held"),
                "fast_min_v": st.get("fast_min_volts"), "low_soc_hold": low_hold,
                "local_holds": getattr(self.cfg, "local_holds", None),
                "wifi_age_s": round(time.time() - loc[0], 1) if loc else None}

    STUCK_CLIMB_S = 600

    async def stuck_climb_check(self, context, have: int, want: int, why: str) -> None:
        """Watchdog (2026-12-18): the grid is on, the inverter is in the grid, the bot wants more and no step came for
        10 min. Always one log line with the policy's view; the owner gets one note per stuck level only when it is
        not a known reason (the voltage rules, standby, an alarm): no fresh readings counted, i.e. the data stalled."""
        now = time.time()
        st = getattr(self, "_stuck", None)
        if not st or st.get("have") != have:
            self._stuck = {"have": have, "since": now, "logged": False, "told": False}
            return
        if now - st["since"] < self.STUCK_CLIMB_S or not self._connected() or self.hold_reason():
            return
        live = self.steps.live() if hasattr(self.steps, "live") else {}
        fresh = (live.get("fresh_readings") if isinstance(live, dict) else None)
        if not st["logged"]:
            st["logged"] = True
            log.warning("Climb stuck at %s A for %d min (wants %s A): %s; fresh readings %s, stable %s s of %s s",
                        have, (now - st["since"]) // 60, want, why, fresh, live.get("stable_s"), live.get("hold_needed_s"))
        if not st["told"] and fresh is not None and fresh < charge_safety.MIN_FRESH and why.startswith("holding"):
            st["told"] = True
            uk = self.cfg.lang == "uk"
            await self.notify_owners(context, (
                f"⏸ <b>Заряд стоїть на {have} А</b> вже {int((now - st['since']) // 60)} хв\n"
                "Свіжих даних від інвертора немає, тому кроку вгору не буде. Перевірте звʼязок інвертора." if uk else
                f"⏸ <b>Charging stuck at {have} A</b> for {int((now - st['since']) // 60)} min\n"
                "No fresh inverter data, so no step up. Check the inverter's connection."), kind=None)

    def _connected(self) -> bool:
        return self.state.grid == "on" and getattr(self, "_grid_bad", None) is None

    def _low_limits(self) -> tuple[float, float]:
        """(low battery %, shutdown %) as the inverter has them (last read), else the saved originals, else 18/15."""
        k = (safeio.read_json(self.cfg.state_file.with_name("known_config.json"), {}) or {}).get("battery") or {}
        low = k.get("battLowCapacity") or self._backup_value("battery", "battLowCapacity") or 18
        off = k.get("battShutDownCapacity") or self._backup_value("battery", "battShutDownCapacity") or 15
        return float(low), float(off)

    async def safety_tick(self, context, r: Reading, v: float, at: float, now: float) -> None:
        """Every reading: feed the step policy, then the safeguard checks. Never lets an error stop the poll."""
        bad = getattr(self, "_grid_bad", None)
        b = battery_info(r, self.cfg)
        mode = self.cfg.charge_mode
        if mode == "on" and getattr(self, "_safety_mode", mode) != "on" and self.ramp:
            # unpaused (widget, Mini App, Telegram): whatever the inverter has now, start again from 5 A and climb
            self.ramp.level, self._applied_amps = 0, None
            log.info("Charge control on again: starting from 5 A, +5 A after each stable hold")
        self._safety_mode = mode
        self.steps.hold_s = charge_safety.hold_seconds(self.cfg.charge_hold_minutes)   # settings changed live
        self.steps.min_volts = float(self.cfg.hold_min_volts or charge_safety.HOLD_MIN_VOLTS)
        self.steps.fast_hold_s = max(20.0, float(getattr(self.cfg, "hold_fast_seconds", 40) or 40))
        self.steps.fast_min_volts = max(self.steps.min_volts, float(getattr(self.cfg, "hold_fast_min_volts", 175) or 175))
        self.steps.fast_return = getattr(self.cfg, "fast_return", "on") != "off"
        self.steps.step_a = self.charge_now_step()     # +15 A only while Charge now is active, else +5 A
        self.steps.fm_hold_s = float(getattr(self.cfg, "fast_hold_local_s", 20) or 0)
        self.steps.fm_rules_volts = float(getattr(self.cfg, "fast_rules_min_v", 180) or 0)
        self.steps.fm_recover_s = float(getattr(self.cfg, "fast_recover_s", 600) or 0)
        self.steps.high_min_v = float(getattr(self.cfg, "auto_step_high_min_v", 190) or 0)
        self.steps.trip_v = float(getattr(self.cfg, "inverter_trip_v", 185) or 0)
        try:
            self.steps.trip_v = self.trip.line if getattr(self.cfg, "trip_learn", "on") == "on" else self.steps.trip_v
        except Exception as e:
            log.debug("trip line load: %s", e)
        self.steps.fast_return_min_volts = max(self.steps.min_volts,
                                               float(getattr(self.cfg, "fast_return_min_volts", 170) or 170))
        c, ru = self.cfg, self.steps.rules
        self.steps.rules_on = getattr(c, "climb_rules", "on") != "off"
        ru.min_volts = self.steps.min_volts
        ru.sag_margin = max(0.0, float(getattr(c, "sag_margin_volts", 2) or 0))
        ru.relay_margin = max(0.0, float(getattr(c, "relay_floor_margin_volts", 5) or 0))
        ru.max_swing = max(2.0, float(getattr(c, "hold_max_swing_volts", 12) or 12))
        ru.fast_fall = max(3.0, float(getattr(c, "fast_fall_volts", 8) or 8))
        ru.post_down_s = max(0.0, float(getattr(c, "post_down_hold_seconds", 180) or 0))
        try:
            self.verify_local_relay(r)
        except Exception as e:
            log.debug("local relay check: %s", e)
        try:
            self.steps.observe(grid_on=self.state.grid == "on" and v > 100, relay_closed=bad is None, volts=v,
                               hz=r.number("GridFrequency"), alarm=bool(self.hold_reason()),
                               bms_amps=r.number("ChargeCurrentLimit"), at=at,
                               battery_low=(b.soc is not None and b.soc <= self._low_limits()[0] + 2))
        except Exception as e:
            log.warning("Step policy observe: %s", e)
        connected = self._connected()
        if connected:
            self._last_connected_at = at
        for name, fn in (("restore climb", lambda: self.restore_climb_tick(context)),
                         ("peak safe", lambda: self.peak_safe_tick(context, r, b, at, connected)),
                         ("standby", lambda: self.check_standby(context, r, v, at, connected)),
                         ("near shutdown", lambda: self.check_near_shutdown(context, r, b, at, connected)),
                         ("reserve", lambda: self.check_reserve(b, connected)),
                         ("outside change", lambda: self.check_outside_change(context, now)),
                         ("daily drift", lambda: self.check_daily_drift(context, now)),
                         ("f56 cycles", lambda: self.f56_note_tick(context, b)),
                         ("pause reminder", lambda: self.pause_reminder_tick(context, b, self.state.grid == "on")),
                         ("night log", lambda: self.night_tick(context, r, b, v, at))):
            try:
                res = fn()
                if asyncio.iscoroutine(res):
                    await res
            except Exception as e:
                log.warning("Safeguard %s: %s", name, e)

    # -- standby while the grid is there --------------------------------------------------------------------------
    async def check_standby(self, context, r: Reading, v: float, at: float, connected: bool) -> None:
        present = self.state.grid == "on" and v > 100 and getattr(self, "_grid_bad", None) == "relay"
        if not present:
            self._standby_since, self._standby_told = None, False
            return
        self._standby_since = getattr(self, "_standby_since", None) or at
        mins = (at - self._standby_since) / 60
        if mins < float(self.cfg.standby_alert_min or 5) or getattr(self, "_standby_told", False):
            return
        self._standby_told = True
        uk = self.cfg.lang == "uk"
        hz = r.number("GridFrequency")
        last = getattr(self, "_last_connected_at", None)
        ago = (f"{fmt_duration(at - last, self.t)} тому ({self.clock(last)})" if uk else
               f"{fmt_duration(at - last, self.t)} ago ({self.clock(last)})") if last else ("невідомо" if uk else "unknown")
        text = (f"⏸ <b>Інвертор у режимі очікування, хоча мережа є</b> вже {mins:.0f} хв: {v:.0f} В, "
                f"{hz if hz is not None else '?'} Гц, реле мережі розімкнене, з мережі 0 Вт. Востаннє був під'єднаний "
                f"{ago}. Причину інвертор не повідомляє; подивіться екран інвертора." if uk else
                f"⏸ <b>The inverter is in standby although the grid is there</b> for {mins:.0f} min: {v:.0f} V, "
                f"{hz if hz is not None else '?'} Hz, grid relay open, 0 W from the grid. Last connected {ago}. "
                f"The inverter doesn't report why; see its screen.")
        self._standby_alert = {"at": at, "since": self._standby_since, "v": round(v, 1), "hz": hz}
        log.warning("Standby with the grid present for %.0f min (%.0f V, %s Hz)", mins, v, hz)
        await self.notify_owners(context, text, kind=None)

    # -- the house on battery close to shutdown ---------------------------------------------------------------------
    def shutdown_minutes(self, r: Reading, b) -> float | None:
        kwh = battery_kwh(r, self.cfg)
        _, off = self._low_limits()
        if not kwh or b.soc is None or not b.power or b.power <= 50:
            return None
        return kwh * 1000 * max(0.0, b.soc - off) / 100 / b.power * 60

    async def check_near_shutdown(self, context, r: Reading, b, at: float, connected: bool) -> None:
        if connected or b.soc is None:
            self._shutdown_told = False
            return
        low, off = self._low_limits()
        mins = self.shutdown_minutes(r, b)
        near = b.soc <= low or (mins is not None and mins <= self.NEAR_SHUTDOWN_MIN)
        if not near or getattr(self, "_shutdown_told", False) or not b.power or b.power <= 50:
            return
        self._shutdown_told = True
        uk = self.cfg.lang == "uk"
        left = f"≈ {mins:.0f} хв" if (uk and mins is not None) else (f"≈ {mins:.0f} min" if mins is not None else "?")
        text = (f"🪫 <b>Будинок на батареї, батарея майже на межі</b>: {b.soc:.0f}% (межа {low:.0f}%, вимкнення {off:.0f}%), "
                f"споживання {self.n(b.power / 1000, 2)} кВт, до вимкнення {left}. Вимкніть усе, без чого можна обійтися." if uk else
                f"🪫 <b>The house is on the battery, close to its limit</b>: {b.soc:.0f}% (low {low:.0f}%, shutdown {off:.0f}%), "
                f"load {b.power / 1000:.2f} kW, shutdown in {left}. Switch off what you can.")
        self._shutdown_alert = {"at": at, "soc": b.soc, "load_w": b.power, "minutes": round(mins) if mins else None}
        await self.notify_owners(context, text, kind=None)

    # -- low-SOC reserve: an automatic gentle "Charge now" ---------------------------------------------------------
    def check_reserve(self, b, connected: bool) -> None:
        if (not connected or b.soc is None or not self.cfg.reserve_soc or b.soc >= float(self.cfg.reserve_soc)
                or self._cn_paused() or self.hold_reason()):
            return
        cur = self.cn.load()
        if cur is not None and cur.ended is None and cur.status not in ("expired", "cancelled"):
            return
        if time.time() - getattr(self, "_reserve_at", 0) < 30 * 60:
            return
        self._reserve_at = time.time()
        log.info("Low-SOC reserve: %s%% < %s%%, automatic Charge now (gentle +5 A steps)", b.soc, self.cfg.reserve_soc)
        self.charge_now_request(self.RESERVE_MINUTES, "auto")

    # -- the owner's original restore climbs back in checked 5 A steps ---------------------------------------------
    async def restore_climb_tick(self, context) -> None:
        c = getattr(self, "_climb", None)
        if not c:
            return
        left = {}
        for key, target in c["targets"].items():
            have = self.steps.last.get(charge_safety.StepPolicy.norm(key))
            if have is not None and have >= target:
                continue
            left[key] = target
            verdict, new, why = self.steps.decide(key, target)
            if verdict == "hold":
                if (self.steps.unstable_at > c.get("started", 0) and time.time() - c.get("started", 0) > 15 * 60
                        and not c.get("told")):
                    c["told"] = True
                    uk = self.cfg.lang == "uk"
                    await self.notify_owners(context, (f"Повернення налаштувань зупинилось на {have} А (ціль {target} А): "
                                                       f"{why}. Далі піде, коли мережа стабільна." if uk else
                                                       f"The restore stopped at {have} A (target {target} A): {why}. "
                                                       f"It continues once the grid is stable."), kind=None)
                continue
            try:
                sn = await self.ensure_sn()
                with order_source(c.get("source") or "telegram"):
                    if key == "MAX_CHARGE_CURRENT":
                        await self.deye.set_battery_param(sn, "MAX_CHARGE_CURRENT", int(target))
                    else:
                        await self.deye.set_grid_charge(sn, int(target))
            except OrderHeld:
                pass
        if not left:
            self._climb = None
            log.info("Restore climb finished: %s", c["targets"])
            self.control_action("restore", c.get("source") or "telegram",
                                [{"key": k, "old": c["from"].get(k), "new": v} for k, v in c["targets"].items()],
                                "climb finished")
        else:
            safeio.write_json(self.cfg.state_file.with_name("restore_climb.json"), c)

    # -- settings changed outside the bot: hands off, never overwrite ------------------------------------------------
    CONFIG_FIELDS = {"battery": ("maxChargeCurrent", "maxDischargeCurrent", "battLowCapacity", "battShutDownCapacity"),
                     "system": ("systemWorkMode", "energyPattern", "maxSellPower", "zeroExportPower"),
                     "tou": ("touAction", "timeUseSettingItems")}

    async def read_config(self) -> dict:
        sn = await self.ensure_sn()
        out = {}
        for name, fn in (("battery", self.deye.read_battery), ("system", self.deye.read_system), ("tou", self.deye.read_tou)):
            d = await fn(sn)
            out[name] = {k: d.get(k) for k in self.CONFIG_FIELDS[name] if k in d}
        return out

    @staticmethod
    def config_diff(old: dict, new: dict) -> list:
        out = []
        for sec, fields in GridBot.CONFIG_FIELDS.items():
            for k in fields:
                a, b = (old.get(sec) or {}).get(k), (new.get(sec) or {}).get(k)
                if a is not None and b is not None and a != b:
                    out.append({"section": sec, "key": k, "old": a, "new": b})
        return out

    async def check_outside_change(self, context, now: float) -> None:
        if now - getattr(self, "_outside_checked", 0) < self.OUTSIDE_CHECK_S:
            return
        self._outside_checked = now
        f = self.cfg.state_file.with_name("known_config.json")
        cur = await self.read_config()
        known = safeio.read_json(f, None)
        safeio.write_json(f, dict(cur, at=now))
        if not known:
            return
        own_max = self._own_recent_writes() | {self.steps.last.get("MAX_CHARGE_CURRENT")}
        diff = [d for d in self.config_diff(known, cur)
                if not (d["key"] == "maxChargeCurrent" and d["new"] in own_max)]
        if not diff:
            return
        lines = [f"{self._change_label(d['key'])}: {d['old']} → {d['new']}" for d in diff if d["key"] != "timeUseSettingItems"]
        if any(d["key"] == "timeUseSettingItems" for d in diff):
            lines.append("TOU: змінено слоти" if self.cfg.lang == "uk" else "TOU: slots changed")
        if any(d["key"] == "maxChargeCurrent" for d in diff):   # the inverter has what it has now: climb from there
            new_max = next(d["new"] for d in diff if d["key"] == "maxChargeCurrent")
            self.steps.last["MAX_CHARGE_CURRENT"] = int(new_max)
            self.steps._save()
            self._applied_amps = int(new_max)
        uk = self.cfg.lang == "uk"
        gca = self.grid_charge_gap(diff)
        if gca:                                          # 2026-12-18: the owner's 95-110 A did nothing (grid charge 5 A)
            lines.append(f"⚠️ Струм заряду від мережі досі {gca[1]} А (виставив бот), тож батарея бере з мережі "
                         f"не більше ~{gca[1]} А, а не {gca[0]} А. Натисніть ▶, щоб бот піднімав обидва, або змініть "
                         f"і струм заряду від мережі в Deye." if uk else
                         f"⚠️ Grid charge current is still {gca[1]} A (set by the bot), so the battery takes at most "
                         f"~{gca[1]} A from the grid, not {gca[0]} A. Tap ▶ to let the bot raise both, or change the "
                         f"grid charge current in the Deye app too.")
        self._outside_change = {"at": now, "changes": diff}
        log.warning("Inverter settings changed outside the bot: %s", diff)
        self.control_action("outside-change", "inverter", [{"key": d["key"], "old": d["old"], "new": d["new"]} for d in diff],
                            "changed on the inverter or in the Deye app")
        head = ("🛠 <b>Налаштування інвертора змінили не через бота</b> (виявлено о " if uk else
                "🛠 <b>The inverter's settings were changed outside the bot</b> (found at ") + self.clock(now) + "):\n"
        if self.cfg.charge_mode == "on":
            msg = await self.pause_control(context, "outside", "; ".join(lines))
            await self.notify_owners(context, head + html.escape("\n".join(lines)) + "\n" + html.escape(msg), kind=None)
        else:
            await self.notify_owners(context, head + html.escape("\n".join(lines)) + "\n" +
                                     ("Бот і так на паузі; я нічого не змінював." if uk else
                                      "The bot is paused anyway; I changed nothing."), kind=None, silent=True)

    def grid_charge_gap(self, diff: list) -> tuple[int, int] | None:
        """(owner's new Max A, the bot's grid charge A) when an outside Max A change is above the grid charge current
        the bot last sent: that one still caps charging from the grid. Nothing is written for it."""
        new = next((d["new"] for d in diff if d["key"] == "maxChargeCurrent"), None)
        gc = self.steps.last.get("GRID_CHARGE_AMPS")
        try:
            if new is not None and gc is not None and int(new) > int(gc):
                return int(new), int(gc)
        except (TypeError, ValueError):
            pass
        return None

    # -- once a day: compare with the saved originals ----------------------------------------------------------------
    async def check_daily_drift(self, context, now: float) -> None:
        f = self.cfg.state_file.with_name("drift_check.json")
        last = (safeio.read_json(f, {}) or {}).get("at", 0)
        hour = time.localtime(now).tm_hour
        if now - last < 20 * 3600 or hour < 9 or not self._backup_file.exists():
            return
        try:
            orig = json.loads(self._backup_file.read_text())
        except (OSError, ValueError):
            return
        cur = await self.read_config()
        o = {sec: {k: (orig.get(sec) or {}).get(k) for k in fields} for sec, fields in self.CONFIG_FIELDS.items()}
        diff = self.config_diff(o, cur)
        safeio.write_json(f, {"at": now, "drift": diff})
        self._drift = {"at": now, "drift": diff}
        if not diff:
            log.info("Daily settings check: same as the saved originals")
            return
        uk = self.cfg.lang == "uk"
        lines = [f"• {self._change_label(d['key'])}: {d['old']} → {d['new']}" for d in diff if d["key"] != "timeUseSettingItems"]
        if any(d["key"] == "timeUseSettingItems" for d in diff):
            lines.append("• TOU: слоти відрізняються" if uk else "• TOU: slots differ")
        await self.notify_owners(context, ("📋 Щоденна перевірка: відрізняється від ваших початкових налаштувань "
                                           "(було → зараз):\n" if uk else
                                           "📋 Daily check: differs from your original settings (was → now):\n")
                                 + html.escape("\n".join(lines)), self.restore_kb(), kind=None, silent=True)

    # -- optional safe peak shaving (PEAK_SAFE=on, owner 2026-12-17 17:50) -------------------------------------------
    def _peak_file(self):
        return self.cfg.state_file.with_name("peak_safe.json")

    def peak_state(self) -> dict:
        return safeio.read_json(self._peak_file(), {}) or {}

    def _peak_save(self, d: dict) -> None:
        safeio.write_json(self._peak_file(), d)

    def peak_kw(self) -> float:
        return float(getattr(self.cfg, "peak_safe_kw", 0) or self.cfg.grid_preset_kw or self.cfg.grid_limit_kw or 0)

    def peak_safe_reason(self, soc: float | None = None) -> str | None:
        """None when a peak-shaving "on" may go out right now, else why not."""
        if getattr(self.cfg, "peak_safe", "off") != "on":
            return "PEAK_SAFE is off: the bot never turns grid peak shaving on"
        st = self.peak_state()
        test = st.get("test") or {}
        if not st.get("tested") and not (test and not test.get("reported") and self.steps.now() < test.get("until", 0)):
            return "safe peak shaving needs the owner's watched test first"
        if self.cfg.charge_mode != "on":
            return "charge control is paused"
        if not self._connected():
            return "not connected to the grid"
        if self.steps.stable_for("PEAK") < self.PEAK_SAFE_STABLE_S:
            return f"needs {self.PEAK_SAFE_STABLE_S // 60} min on the grid with no reading under {self.steps.min_volts:g} V"
        soc = soc if soc is not None else getattr(self, "_last_soc", None)
        if soc is None or soc <= self.PEAK_SAFE_MIN_SOC:
            return f"battery must be above {self.PEAK_SAFE_MIN_SOC}%"
        if not self.peak_kw():
            return "no grid limit set"
        return None

    async def _peak_send(self, on: bool, source: str = "bot") -> bool:
        sn = await self.ensure_sn()
        snap = await self.backup_before_change("peak-safe-" + ("on" if on else "off"))
        try:
            with order_source(source):
                if on:
                    await self.deye.set_peak_shaving(sn, int(self.peak_kw() * 1000))
                else:
                    with control_log.allow_during_hold():          # "off" may go out during any hold
                        await self.deye.set_peak_shaving(sn, None)
        except OrderHeld as e:
            log.info("Peak shaving %s held: %s", "on" if on else "off", e)
            return False
        st = self.peak_state()
        st.update(on=on, at=time.time())
        self._peak_save(st)
        self.record_change("peak-safe", source, [{"key": "PEAK_SHAVING_W", "old": None,
                                                  "new": int(self.peak_kw() * 1000) if on else "off"}],
                           snap, revertable=False, kind="setting")
        return True

    async def peak_safe_tick(self, context, r: Reading, b, at: float, connected: bool) -> None:
        self._last_soc = b.soc
        if getattr(self.cfg, "peak_safe", "off") != "on":
            return
        st = self.peak_state()
        uk = self.cfg.lang == "uk"
        if not connected:
            # any grid loss, relay open or trip: peak shaving off at once, once per event (reconnect without it)
            if st.get("on") and not st.get("off_sent"):
                if await self._peak_send(False, "bot"):
                    st = self.peak_state()
                    st["off_sent"] = True
                    st["on"] = False
                    self._peak_save(st)
            standby = self.state.grid == "on" and getattr(self, "_grid_bad", None) == "relay"
            since = getattr(self, "_standby_since", None)
            if standby and since and at - since >= self.PEAK_SAFE_STANDBY_S and not st.get("standby_told"):
                st["standby_told"] = True
                self._peak_save(st)
                await self.notify_owners(context, ("Безпечний peak shaving: інвертор 3 хв в очікуванні при наявній мережі, "
                                                   "peak shaving вимкнено." if uk else
                                                   "Safe peak shaving: the inverter has been in standby 3 min with the "
                                                   "grid present; peak shaving is off."), kind=None)
            return
        if st.get("off_sent") or st.get("standby_told"):
            st["off_sent"] = st["standby_told"] = False
            self._peak_save(st)
        test = st.get("test")
        if test and test.get("on_at") and at >= test["on_at"] + self.PEAK_TEST_MIN * 60 and not test.get("reported"):
            test["reported"] = True
            self._peak_save(st)
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Залишити" if uk else "✅ Keep it", callback_data="peak:keep"),
                                        InlineKeyboardButton("⏹ Вимкнути" if uk else "⏹ Turn off", callback_data="peak:off")]])
            p = self.steps.live()
            await self.notify_owners(context, (f"Тест безпечного peak shaving ({self.PEAK_TEST_MIN} хв) завершено: мережа "
                                               f"стабільна {p.get('stable_s')} с, остання проблема: {p.get('last_problem') or 'немає'}. "
                                               f"Залишити увімкненим?" if uk else
                                               f"Safe peak-shaving test ({self.PEAK_TEST_MIN} min) done: grid stable "
                                               f"{p.get('stable_s')} s, last problem: {p.get('last_problem') or 'none'}. Keep it on?"),
                                     kb, kind=None)
            return
        if not st.get("on") and self.peak_safe_reason(b.soc) is None:
            if await self._peak_send(True, "bot"):
                st = self.peak_state()
                if st.get("test") and not st["test"].get("on_at"):
                    st["test"]["on_at"] = at                   # the watched 15 min start when it is really on
                    self._peak_save(st)

    async def peak_test_start(self, source: str = "telegram") -> str:
        uk = self.cfg.lang == "uk"
        if getattr(self.cfg, "peak_safe", "off") != "on":
            return ("Спершу увімкніть PEAK_SAFE у налаштуваннях." if uk else "Turn PEAK_SAFE on in the settings first.")
        st = self.peak_state()
        now = self.steps.now()
        st["test"] = {"started": now, "until": now + 2 * 3600, "source": source}   # waits up to 2 h for the conditions
        self._peak_save(st)
        why = self.peak_safe_reason()
        return ((f"Тест почато: увімкну peak shaving {self.ng(self.peak_kw())} кВт, щойно умови виконані, і стежитиму "
                 f"{self.PEAK_TEST_MIN} хв." if uk else
                 f"Test started: peak shaving {self.peak_kw():g} kW goes on as soon as the conditions hold; I watch "
                 f"{self.PEAK_TEST_MIN} min.") + (f" ({why})" if why else ""))

    async def peak_test_answer(self, keep: bool, source: str = "telegram") -> str:
        st = self.peak_state()
        st["test"] = None
        uk = self.cfg.lang == "uk"
        if keep:
            st["tested"] = True
            self._peak_save(st)
            return "Залишаю: безпечний peak shaving позначено перевіреним." if uk else "Kept: safe peak shaving marked tested."
        self._peak_save(st)
        await self._peak_send(False, source)
        return "Вимкнув peak shaving." if uk else "Peak shaving is off."

    async def on_peak(self, update, context) -> None:
        q = update.callback_query
        uid = update.effective_user.id if update.effective_user else None
        if uid not in self.state.owners:
            return await q.answer()
        await q.answer()
        msg = await self.peak_test_answer(q.data == "peak:keep", "telegram")
        await q.edit_message_text(html.escape(msg), parse_mode="HTML")

    async def cmd_peak_test(self, update, context) -> None:
        uid = update.effective_user.id if update.effective_user else None
        if uid not in self.state.owners and update.effective_chat.id not in self.state.owners:
            return await self.deny(update)
        await update.effective_message.reply_html(html.escape(await self.peak_test_start("telegram")))

    async def _h_peak_test(self, context, text: str):
        await self.notify_owners(context, html.escape(await self.peak_test_start(_req_source(text, "widget"))), kind=None)
        return "applied", None

    def safety_live(self) -> dict:
        low, off = self._low_limits()
        return {"steps": self.steps.live(), "step_wait": getattr(self, "_step_wait", None),
                "standby": getattr(self, "_standby_alert", None) if getattr(self, "_standby_since", None) else None,
                "standby_since": getattr(self, "_standby_since", None),
                "last_connected_at": getattr(self, "_last_connected_at", None),
                "near_shutdown": getattr(self, "_shutdown_alert", None) if getattr(self, "_shutdown_told", False) else None,
                "outside_change": getattr(self, "_outside_change", None),
                "drift": getattr(self, "_drift", None) or (safeio.read_json(
                    self.cfg.state_file.with_name("drift_check.json"), None)),
                "restore_climb": getattr(self, "_climb", None),
                "peak_safe": dict(self.peak_state(), enabled=getattr(self.cfg, "peak_safe", "off") == "on",
                                  why_not=self.peak_safe_reason()),
                "rules": {"step_up_a": charge_safety.STEP_A, "hold_s": int(self.steps.hold_s),
                          "hold_min_volts": self.steps.min_volts, "down_a": int(self.cfg.charge_down_amps or 10),
                          "hard_volts": self.cfg.charge_hard_volts, "start_a": max(5, int(self.cfg.charge_min_amps or 5)),
                          "reserve_soc": self.cfg.reserve_soc, "low_soc": low, "shutdown_soc": off,
                          "standby_alert_min": self.cfg.standby_alert_min}}

    # ---- ⚡ Charge now (a time-limited priority request to the controller; see charge_now.py) -----------------
    @property
    def cn(self) -> "chargenow.ChargeNow":
        c = getattr(self, "_cn", None)
        if c is None:
            c = self._cn = chargenow.ChargeNow(self.cfg.state_file.with_name("charge_now.json"))
        return c

    def _cn_protections(self) -> "chargenow.Protections":
        return chargenow.Protections(hard_volts=float(self.cfg.charge_hard_volts or 150), cold_c=self.COLD_C,
                                     hot_c=self.HOT_C)

    def _cn_paused(self) -> bool:
        return self.cfg.charge_mode != "on" or not getattr(self, "_live_mode", False)

    def charge_now_tick(self, r: Reading | None, grid_now: str | None = None) -> dict:
        """Once a reading: the request's objective and status. Writes nothing to the inverter."""
        tel = chargenow.Telemetry.from_reading(r, grid_on=(grid_now or self.state.grid) == "on"
                                               and getattr(self, "_grid_bad", None) != "frequency")
        obj = self.cn.objective(tel, self._cn_protections(), paused=self._cn_paused())
        self._cn_obj, self._cn_tel = obj, tel
        self._charge_now_events()
        self.preset_target_tick(tel.soc)
        return obj

    def _charge_now_events(self) -> None:
        for e in self.cn.drain():
            what = "charge_now_" + e["kind"]
            new = self.cn_label(e)
            old = getattr(self, "_cn_label", None) or self.cn_label({"kind": "auto"})
            self._cn_label = new
            changed = [{"key": "CHARGE_NOW", "old": old, "new": new}]
            detail = ", ".join(f"{k}={e[k]}" for k in ("minutes", "reason", "why", "by") if e.get(k) is not None)
            self.control_action(what, e.get("by") or e.get("source") or "bot", changed, detail, request_id=e.get("id"))

    def cn_label(self, e: dict) -> str:
        """Round E: the Charge-now log line reads «авто 40 А → зарядити зараз до 95 А», not «None → confirmed»."""
        uk = self.cfg.lang == "uk"
        have = self._applied_amps or self.steps.last.get("MAX_CHARGE_CURRENT")
        top = min(x for x in (self.steps.hard_max_a or 999, self.cfg.charge_max_amps or 999) if x)
        kind, status = e.get("kind"), e.get("status")
        auto = (f"авто {have} А" if have else "авто") if uk else (f"auto {have} A" if have else "auto")
        if kind in ("auto", "cancelled", "expired") or status == "expired":
            return auto + ((" (скасовано)" if uk else " (cancelled)") if kind == "cancelled" else
                           (" (час вийшов)" if uk else " (time up)") if kind == "expired" or status == "expired" else "")
        if kind == "requested":
            m = e.get("minutes")
            return (f"зарядити зараз до {top} А" + (f", {m} хв" if m else "")) if uk else \
                   (f"charge now up to {top} A" + (f", {m} min" if m else ""))
        if status in ("confirmed", "active"):
            return (f"зарядити зараз до {top} А ({'підтверджено' if status == 'confirmed' else 'заряджає'})" if uk else
                    f"charge now up to {top} A ({status})")
        if status == "blocked":
            why = e.get("reason") or ""
            return (f"зарядити зараз: чекає" + (f" ({why})" if why else "")) if uk else \
                   (f"charge now: waiting" + (f" ({why})" if why else ""))
        return (f"зарядити зараз: {status or kind}" if uk else f"charge now: {status or kind}")

    def charge_now_priority(self) -> bool:
        return bool((getattr(self, "_cn_obj", None) or {}).get("priority"))

    def charge_now_refresh(self, why: str = "") -> None:
        """After a pause / restore: show the request as blocked ("bot paused") at once; it keeps its own expiry."""
        r = self._cache[1] if getattr(self, "_cache", None) else None
        try:
            self.charge_now_tick(r)
        except Exception as e:
            log.debug("charge now refresh (%s): %s", why, e)

    def charge_now_request(self, minutes, source: str, rid: str | None = None) -> dict:
        import secrets
        src = source if source in chargenow.SOURCES else "widget"
        req = self.cn.request(rid or secrets.token_hex(6), minutes, src)
        self.charge_now_refresh("request")
        self.write_live()
        return self.charge_now_live(self._cache[1] if self._cache else None) or {"id": req.id, "status": req.status}

    def charge_now_cancel(self, source: str, rid: str | None = None) -> bool:
        ok = self.cn.cancel(rid, source=source if source in chargenow.SOURCES else "widget")
        self._charge_now_events()
        self._cn_obj = {"priority": False, "status": "cancelled"} if ok else getattr(self, "_cn_obj", None)
        self.write_live()
        return ok

    def charge_now_step(self) -> int:
        """The step up: +5 A, or CHARGE_NOW_STEP_AMPS (15) while a Charge-now request is active (requested / active /
        confirmed; not when blocked, ended or paused). The hold, the start at 5 A, the step-downs and every cap stay."""
        try:
            d = self.charge_now_live()
        except Exception:
            d = None
        big = int(getattr(self.cfg, "charge_now_step_amps", 15) or 5)
        # the automatic low-SOC reserve request stays gentle (+5 A, as its log line says): only a person's Charge now
        # climbs +15 A (server log 2026-12-18 10:53: the auto request at 14% went 5 -> 20 -> 30 A, then the trip)
        if (d and d.get("active") and d.get("status") in ("requested", "active", "confirmed")
                and d.get("source") != "auto"
                and not self._cn_paused() and big == charge_safety.CHARGE_NOW_STEP_A):
            return big
        return charge_safety.STEP_A

    def charge_now_live(self, r: Reading | None = None) -> dict | None:
        tel = getattr(self, "_cn_tel", None)
        return self.cn.live(self.cfg.lang, tel)

    def charge_now_text(self) -> str:
        uk = self.cfg.lang == "uk"
        d = self.charge_now_live()
        if not d:
            return ("⚡ <b>Зарядити зараз</b>\nНа скільки?" if uk else "⚡ <b>Charge now</b>\nFor how long?")
        head, dot, tail = d["text"].partition(" · ")
        return "⚡ <b>" + html.escape(head) + "</b>" + (" · " + html.escape(tail) if dot else "")

    def charge_now_kb(self):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        uk = self.cfg.lang == "uk"
        lab = lambda m: ((f"{m} хв" if m < 60 else f"{m // 60} год") if uk else (f"{m} min" if m < 60 else f"{m // 60} h"))
        row = [InlineKeyboardButton(lab(m), callback_data=f"cn:{m}") for m in chargenow.CHOICES]
        rows = [row]
        d = self.charge_now_live()
        if d and d.get("active"):
            rows.append([InlineKeyboardButton("Скасувати" if uk else "Cancel", callback_data="cn:cancel"),
                         InlineKeyboardButton("❓ Як зараз?" if uk else "❓ Now?", callback_data="cp:status")])
        rows.append([InlineKeyboardButton("🎛 Інші пресети" if uk else "🎛 Other presets", callback_data="cp:menu")])
        return InlineKeyboardMarkup(rows)

    async def cmd_charge_now(self, update, context) -> None:
        uid = update.effective_user.id if update.effective_user else None
        if uid not in self.state.owners and update.effective_chat.id not in self.state.owners:
            return await self.deny(update)
        arg = (context.args[0].lower() if getattr(context, "args", None) else "")
        if arg.isdigit():
            self.charge_now_request(int(arg), "telegram")
        elif arg in ("cancel", "off", "стоп"):
            self.charge_now_cancel("telegram")
        await update.effective_message.reply_html(self.charge_now_text(), reply_markup=self.charge_now_kb())

    async def on_charge_now(self, update, context) -> None:
        q = update.callback_query
        uid = update.effective_user.id if update.effective_user else None
        if uid not in self.state.owners:
            return await q.answer(self.t["restore_owner_only"], show_alert=True)
        arg = q.data.split(":", 1)[1]
        if arg == "menu":
            await q.answer()
            return await q.message.reply_html(self.charge_now_text(), reply_markup=self.charge_now_kb())
        if arg == "cancel":
            self.charge_now_cancel("telegram")
        else:
            self.charge_now_request(int(arg), "telegram")
        await q.answer()
        await q.edit_message_text(self.charge_now_text(), parse_mode="HTML", reply_markup=self.charge_now_kb())

    async def _h_charge_now(self, context, text: str):
        try:
            body = json.loads(text) if text.strip() else {}
        except ValueError:
            return "failed", "bad json"
        if not isinstance(body, dict):
            return "failed", "bad json"
        d = self.charge_now_request(body.get("minutes", chargenow.DEFAULT_MINUTES), _req_source(text, "widget"),
                                    str(body.get("id") or "") or None)
        return "applied", (None if d.get("status") != "blocked" else d.get("reason_text"))

    async def _h_charge_now_cancel(self, context, text: str):
        try:
            body = json.loads(text) if text.strip() else {}
        except ValueError:
            body = {}
        rid = str(body.get("request_id") or "") or None if isinstance(body, dict) else None
        ok = self.charge_now_cancel(_req_source(text, "widget"), rid)
        return ("applied", None) if ok else ("ignored", "no active charge-now request")

    # ---- 🎛 Quick charging presets (charge_presets.py; owner 2026-12-18). No inverter writes here: a preset only
    # sets a Charge-now request, a target SOC or a temporary lower cap; the controller and its step rule do the rest.
    @property
    def presets(self) -> "charge_presets.Presets":
        p = getattr(self, "_presets", None)
        if p is None:
            p = self._presets = charge_presets.Presets(self.cfg.state_file.with_name("charge_presets.json"), self.cfg.tz)
        return p

    def preset_cap(self, r: Reading | None) -> int | None:
        try:
            b = battery_info(r, self.cfg) if r else None
            volts = r.number(self.cfg.battery_voltage_key) if r else None
            return self.presets.cap_amps((b.load if b else None) or 0.0, volts or 52.0, soc=b.soc if b else None,
                                         shutdown=self._low_limits()[1])
        except Exception as e:
            log.debug("preset cap: %s", e)
            return None

    def preset_target_tick(self, soc: float | None) -> None:
        """A target SOC ends its Charge-now request once reached; a target without its request is dropped."""
        t = self.presets.load().get("target")
        if not t:
            return
        req = self.cn.load()
        if req is None or req.ended or (t.get("request_id") and req.id != t["request_id"]):
            self.presets.clear("target")
            return
        if self.presets.target_reached(soc):
            self.cn.cancel(req.id, source="auto", why="target")
            self._charge_now_events()
            self.presets.clear("target")
            log.info("Preset target %s%% reached (SOC %s%%): Charge now ended", t["soc"], soc)

    def preset_apply(self, key: str, source: str = "telegram") -> str:
        """Do one preset; returns the confirmation as plain text, "✓ " first when it did something (the Mini App and
        the widget read that flag). Line 1 is "<emoji> <headline> · <detail>"; preset_html() bolds the headline."""
        uk = self.cfg.lang == "uk"
        if key in charge_presets.UP_KEYS:                # 🚀 start N: climb to N (+15 A at >= 190 V), then auto
            c = self.presets.apply_amp_key(key, source)
            self.control_action("preset", source, [{"key": "PRESET", "old": None, "new": key}], f"climb to {key[1:]} A")
            self.write_live()
            n = c["climb_target_a"]
            return "✓ " + (f"🚀 Піднімаю до {n} А · далі авто\n+15 А при мережі від 190 В, інакше +5 А" if uk else
                           f"🚀 Climbing to {n} A · then auto\n+15 A with the grid at 190 V+, else +5 A")
        p = charge_presets.BY_KEY.get(key)
        if p is None:
            return "Невідомий пресет" if uk else "Unknown preset"
        if p.kind == "status":
            return self.preset_status_text()
        self.presets.remember(key)
        if p.kind == "now":
            self.charge_now_request(int(p.value), source)
            end = self.clock(time.time() + int(p.value) * 60)
            msg = (f"⚡ Заряджаю {p.uk} · до {end}" if uk else f"⚡ Charging for {p.en} · until {end}")
        elif p.kind == "outage":
            out = self.next_outage()
            if not out:
                return ("🔌 Відключень за графіком найближчим часом немає. Нічого не змінено." if uk else
                        "🔌 No outage on the schedule soon. Nothing changed.")
            mins = max(chargenow.MIN_MINUTES, min(chargenow.MAX_MINUTES, int((out[0] - time.time()) // 60)))
            self.charge_now_request(mins, source)
            msg = (f"⏱ Заряджаю до відключення · о {self.clock(out[0])}, {mins} хв" if uk else
                   f"⏱ Charging until the outage · at {self.clock(out[0])}, {mins} min")
        elif p.kind == "target":
            d = self.charge_now_request(chargenow.MAX_MINUTES, source)
            self.presets.set_target(p.value, d.get("id"))
            msg = (f"🎯 Заряджаю до {p.value:g}% · не довше 2 год" if uk else f"🎯 Charging to {p.value:g}% · 2 h at most")
        elif charge_presets.manual_key(key):              # 🎚 manual Max A: a cap plus a manual climb target to N
            self.presets.apply_amp_key(key, source)
            c = self.presets.active_cap()
            n, have = int(c["value"]), getattr(self, "_applied_amps", None)
            how = ((("знижую одразу" if have is not None and n < have else "підніму й триматиму") if uk else
                    ("lowering now" if have is not None and n < have else "climbing to it, then holding")))
            msg = (f"✋ Вручну {n} А · {how}\nДо {self.clock(c['ends'])} або до «Авто»" if uk else
                   f"✋ Manual {n} A · {how}\nUntil {self.clock(c['ends'])} or «Auto»")
        elif p.kind == "cap_clear":
            self.presets.apply_amp_key("amax", source)      # the manual cap and any climb target end
            top = min(charge_presets.AMP_MAX, int(self.cfg.charge_max_amps or charge_presets.AMP_MAX))
            msg = (f"🎚 Авто · ручний ліміт знято\nБот сам підніматиме до {top} А кроками +5 А" if uk else
                   f"🎚 Auto · manual limit removed\nThe bot climbs to {top} A in +5 A steps")
        elif p.kind in ("cap_a", "cap_kw", "until"):
            c = self.presets.set_cap(p, self.cfg.grid_limit_kw or None)
            val = ((f"{self.ng(c['value'])} кВт" if uk else f"{c['value']:g} kW") if c["unit"] == "kw" else
                   (f"{int(c['value'])} А" if uk else f"{int(c['value'])} A"))
            what = ((f"з мережі ≤ {val}" if c["unit"] == "kw" else f"заряд ≤ {val}") if uk else
                    (f"grid ≤ {val}" if c["unit"] == "kw" else f"charge ≤ {val}"))
            name = p.uk if uk else p.en
            if p.kind == "cap_kw":
                head = (f"Ліміт з мережі {val}" if uk else f"Grid limit {val}")
            else:
                head = f"{name.split(' ')[0]}: {what}"
            msg = f"{p.icon} {head} · " + (f"до {self.clock(c['ends'])}" if uk else f"until {self.clock(c['ends'])}")
        elif p.kind == "min":
            self.charge_now_cancel(source)
            c = self.presets.set_cap(p)
            msg = (f"⏹ Мінімум 5 А · до {self.clock(c['ends'])}\nЗняти: ♻️ Зняти все" if uk else
                   f"⏹ Minimum 5 A · until {self.clock(c['ends'])}\nClear: ♻️ Clear all")
        elif p.kind == "clear":
            self.presets.clear("all")
            msg = ("♻️ Обмеження знято\nСтрум повернеться кроками по +5 А." if uk else
                   "♻️ Limits cleared\nThe current climbs back in +5 A steps.")
        else:
            return "?"
        self.control_action("preset", source, [{"key": "PRESET", "old": None, "new": key}], p.en)
        self.write_live()
        return "✓ " + msg

    @staticmethod
    def preset_html(text: str) -> str:
        """Plain preset text -> Telegram HTML: everything escaped, the headline of line 1 (after its emoji, up to
        « · ») in bold. Drops the internal "✓ " success flag."""
        if text.startswith("✓ "):
            text = text[2:]
        first, _, rest = text.partition("\n")
        icon, sp, body = first.partition(" ")
        if not sp or not body or icon.isalnum():
            icon, body = "", first
        head, dot, tail = body.partition(" · ")
        line = (html.escape(icon) + " " if icon else "") + f"<b>{html.escape(head)}</b>" + (
            " · " + html.escape(tail) if dot else "")
        return line + ("\n" + html.escape(rest) if rest else "")

    def preset_status_text(self, as_html: bool = False) -> str:
        """«Як зараз?» (design audit 2026-12-18 §3.4): a one-line answer first, in plain Ukrainian, then the facts,
        then a «Деталі» block for the owner. as_html: escaped, with the answer and the finish time in bold."""
        uk = self.cfg.lang == "uk"
        r = self._cache[1] if getattr(self, "_cache", None) else None
        st = self.steps.live() if getattr(self, "steps", None) else {}
        esc = html.escape if as_html else (lambda x: x)
        bold = (lambda x: f"<b>{html.escape(x)}</b>") if as_html else (lambda x: x)
        b = battery_info(r, self.cfg) if r is not None else None
        v = (r.number("GridVoltageL1L2") or r.number("GridVoltage")) if r is not None else None
        rel = (r.values.get("GridRelayStatus") or [""])[0] if r is not None else ""
        charging = bool(b and b.power is not None and b.power <= -30)
        amps = (-b.power / (r.number(self.cfg.battery_voltage_key) or 52.0)) if charging else 0
        hold = self.hold_live() if hasattr(self, "hold_live") else None
        pz = self.pause_live()
        fc = None
        if r is not None:
            try:
                fc = self.charge_forecast(r)
            except Exception:
                fc = None
        # line 1: the answer, by priority
        if hold:
            head = "🛡 " + bold("Захист інвертора: низька напруга батареї" if hold.get("label") == "F56" else
                               f"Захист інвертора: {hold.get('label')}") if uk else \
                "🛡 " + bold("Inverter protection: battery voltage low" if hold.get("label") == "F56" else
                             f"Inverter protection: {hold.get('label')}")
        elif pz or self._cn_paused():
            head = "⏸ " + bold("Авто-зарядка на паузі" if uk else "Auto charging paused")
        elif self.state.grid == "off" or (r is not None and not v):
            head = "🔌 " + bold("Світла немає" if uk else "Power off") + (": заряд з мережі неможливий" if uk else
                                                                          ": no charging from the grid")
        elif b and b.soc is not None and b.soc >= 100:
            head = "✅ " + bold("Батарея повна" if uk else "Battery full")
        elif charging:
            head = "⬆️ " + bold((f"Заряджається {amps:.0f} А · {self.fmt_w(-b.power)}" if uk else
                                f"Charging {amps:.0f} A · {self.fmt_w(-b.power)}"))
        else:
            head = "⏸ " + bold("Не заряджається" if uk else "Not charging")
        lines = [head]
        # facts
        if b and b.soc is not None:
            soc = f"🔋 {b.soc:g}%"
            if fc and fc.get("at") and fc.get("basis") != "reached":
                when = self.clock(fc["at"])
                tgt = int(fc.get("target") or 100)
                soc += ((f" → повна ≈ " if tgt >= 100 else f" → {tgt}% ≈ ") if uk else
                        (" → full ≈ " if tgt >= 100 else f" → {tgt}% ≈ ")) + bold(when)
            lines.append(soc)
        if v:
            where = (("інвертор у мережі" if rel == "Pull-in" else "інвертор не в мережі" if rel == "Break" else "")
                     if uk else ("inverter on the grid" if rel == "Pull-in" else "inverter off the grid" if rel == "Break" else ""))
            lines.append(f"📶 " + (f"Мережа {v:.0f} В" if uk else f"Grid {v:.0f} V") + (f" · {where}" if where else ""))
        if hold:
            lines.append("⏸ " + ("Чекаю, поки скинеться; потім знову з 5 А" if uk else
                                 "Waiting for it to clear, then 5 A again"))
        if pz:
            lines.append(esc(pz["text"]) + (" · ▶ /auto on"))
        wait = getattr(self, "_step_wait", None)
        if wait and wait.get("want") and not hold and not pz:
            step = st.get("step_a", 5)
            lines.append((f"⏸ Наступний крок +{step} А через ~{st.get('next_step_in_s', '?')} с" if uk else
                          f"⏸ Next +{step} A step in ~{st.get('next_step_in_s', '?')} s"))
            why = str(wait.get("why") or "")
            if re.search(r"[А-Яа-яіїєІЇЄ]", why):        # the climb rules explain in Ukrainian; the step policy's
                lines.append("   " + esc(why))           # own log reasons stay in the log
        dw = getattr(self, "_down_why", None)
        if dw:
            lines.append("↘️ " + esc(dw))
        cn = self.charge_now_live()
        if cn and cn.get("active"):
            lines.append("⚡ " + esc(cn["text"]))
            if self.charge_now_step() > charge_safety.STEP_A:
                lines.append((f"⚡ Зарядити зараз: кроки +{self.charge_now_step()} А" if uk else
                              f"⚡ Charge now: +{self.charge_now_step()} A steps"))
        pl = self.presets.live(uk)
        if pl.get("cap") and not pl["cap"].get("manual"):     # a 🎚 manual value is the ✋ line below
            lines.append("🎛 " + esc(charge_presets.fmt_cap(pl["cap"], uk, self.clock)))
        lines.append(("✋ " if self.amps_view(real=True) == "manual" else "🎚 ") + esc(self.amps_pill()))
        if pl.get("target"):
            lines.append((f"🎯 Ціль {pl['target']['soc']:g}%" if uk else f"🎯 Target {pl['target']['soc']:g}%"))
        nl = self.night_live(r)
        # details (owner): the rule and what the bot learned
        det = []
        have = getattr(self, "_applied_amps", None)
        det.append((f"⚙️ Ліміт заряду {have if have is not None else '?'} А" if uk else
                    f"⚙️ Charge limit {have if have is not None else '?'} A"))
        det.append((f"📐 Крок +{st.get('step_a', 5)} А: {int(st.get('fast_hold_s') or 40)} с при ≥ {st.get('fast_min_volts', 175):g} В,\n"
                    f"   інакше {int(st.get('hold_s') or 0)} с; завжди ≥ {st.get('min_volts', 158):g} В,\n"
                    f"   мінімум 2 свіжі заміри"
                    + (" · зараз швидко" if st.get("fast") else "") if uk else
                    f"📐 +{st.get('step_a', 5)} A step: {int(st.get('fast_hold_s') or 40)} s at ≥ {st.get('fast_min_volts', 175):g} V,\n"
                    f"   else {int(st.get('hold_s') or 0)} s; always ≥ {st.get('min_volts', 158):g} V"
                    + (" · fast now" if st.get("fast") else "")))
        if st.get("fast_return_to"):
            det.append((f"↩️ Швидко назад до {st['fast_return_to']} А від {st.get('fast_return_min_volts', 170):g} В"
                        if uk else f"↩️ Fast return to {st['fast_return_to']} A from {st.get('fast_return_min_volts', 170):g} V"))
        ru = st.get("rules") or {}
        if ru:
            det.append((f"📐 Просідання ≈ {self.n(ru['volts_per_amp'] * 5)} В на +5 А" if uk else
                        f"📐 Sag ≈ {self.n(ru['volts_per_amp'] * 5)} V per +5 A"))
            if ru.get("relay_floor"):
                det.append((f"📐 Інвертор відключається ≈ {ru['relay_floor']:.0f} В" if uk else
                            f"📐 Inverter drops off ≈ {ru['relay_floor']:.0f} V"))
            if ru.get("ceiling"):
                det.append((f"📐 Стеля ≈ {ru['ceiling']} А о цій годині" if uk else f"📐 Ceiling ≈ {ru['ceiling']} A this hour"))
            if ru.get("cap"):
                left = max(1, int((ru["cap_until"] - time.time()) // 60) + 1)
                det.append("🛡 " + esc((f"Не вище {ru['cap']} А ще {left} хв: {ru['cap_why']}" if uk else
                                       f"At most {ru['cap']} A for {left} min: {ru['cap_why']}")))
        if nl.get("protection"):
            det.append("🛡 " + esc(nl["protection"]))
        if nl.get("f56_tonight"):
            det.append((f"🔁 Захист інвертора за ніч: {nl['f56_tonight']} раз(и)" if uk else
                        f"🔁 Inverter protection tonight: {nl['f56_tonight']} times"))
        if pl.get("low_soc_hold"):
            det.append("🔒 Тримання 5 А при низькій батареї: увімкнено" if uk else "🔒 5 A hold at low battery: on")
        lines += ["", bold("Деталі" if uk else "Details")] + det
        return "\n".join(lines)

    # ---- after a hard night (2026-12-18): F56 cycles + the morning summary (night_watch.py) -------------------
    @property
    def nightw(self) -> "night_watch.Store":
        s = getattr(self, "_nightw", None)
        if s is None:
            s = self._nightw = night_watch.Store(self.cfg.state_file.with_name("night_watch.json"))
        return s

    def f56_started(self, at: float, soc: float | None) -> None:
        try:
            f, n = self.nightw.load()
            off = self._low_limits()[1]
            if f.start(at, soc, off):
                self._f56_note = {"at": at, "soc": soc, "off": off, "n": len([t for t in f.starts if t > at - 1800])}
            n.f56(datetime.fromtimestamp(at, self.cfg.tz))
            self.nightw.save(f, n)
        except Exception as e:
            log.debug("f56 cycles: %s", e)

    async def f56_note_tick(self, context, b) -> None:
        f, n = self.nightw.load()
        before = f.told_at
        f.soc_back(b.soc, self._low_limits()[1])
        if before != f.told_at:
            self.nightw.save(f, n)
        note = getattr(self, "_f56_note", None)
        if not note:
            return
        self._f56_note = None
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        uk = self.cfg.lang == "uk"
        on = self.presets.load().get("low_soc_hold")
        text = (f"🔁 <b>Захист інвертора F56 вмикається знову і знову</b> ({note['n']} рази за 30 хв). Батарея "
                f"{note['soc']:g}% — нижче за поріг вимкнення інвертора {note['off']:g}%. Це захист самого інвертора "
                f"(низька напруга DC), не бот і не мережа: бот кожного разу чекає й починає знову з 5 А. "
                f"Можна тримати 5 А, поки батарея не підніметься вище {note['off']:g}% — тоді циклів має бути менше."
                if uk else
                f"🔁 <b>The inverter's F56 protection keeps coming back</b> ({note['n']} times in 30 min). The battery is "
                f"{note['soc']:g}%, under the inverter's shutdown level {note['off']:g}%. This is the inverter's own "
                f"protection (DC voltage low), not the bot or the grid: the bot waits and restarts from 5 A each time. "
                f"You can hold 5 A until the battery is above {note['off']:g}%, which should mean fewer cycles.")
        btn = (InlineKeyboardButton("🔓 Вимкнути тримання 5 А" if uk else "🔓 Turn the 5 A hold off", callback_data="cp:lowsoc:off")
               if on else InlineKeyboardButton(f"🔒 Тримати 5 А до {note['off']:g}%" if uk else
                                               f"🔒 Hold 5 A until {note['off']:g}%", callback_data="cp:lowsoc:on"))
        await self.notify_owners(context, text, markup=InlineKeyboardMarkup([[btn]]), kind=None)

    async def night_tick(self, context, r, b, v, at: float) -> None:
        f, n = self.nightw.load()
        last = getattr(self, "_night_at", None)
        self._night_at = at
        dt = (at - last) if last else float(self.cfg.poll_seconds or 60)
        done = n.tick(datetime.fromtimestamp(at, self.cfg.tz), dt, self.state.grid == "on", b.power, b.soc, v)
        self.nightw.save(f, n)
        if done:
            await self.notify_owners(context, night_watch.morning_text(done, self.cfg.lang == "uk"), kind=None,
                                     silent=True)

    def night_live(self, r) -> dict:
        """F56 cycles tonight and, when F56 holds at a battery under the shutdown %, a plain "it's the inverter" line."""
        f, n = self.nightw.load()
        uk = self.cfg.lang == "uk"
        out = {"f56_tonight": f.tonight(time.time()), "protection": None,
               "low_soc_hold": bool(self.presets.load().get("low_soc_hold"))}
        h = getattr(self, "_hold", None)
        soc = battery_info(r, self.cfg).soc if r else None
        off = self._low_limits()[1]
        if h and h.get("label") == "F56" and soc is not None and soc < off:
            out["protection"] = (f"Захист інвертора: батарея {soc:g}% нижче порогу вимкнення {off:g}%. Це інвертор, "
                                 f"не бот: бот чекає й почне знову з 5 А." if uk else
                                 f"Inverter protection F56: battery {soc:g}% under the shutdown level {off:g}%. "
                                 f"That's the inverter, not the bot: the bot waits and restarts at 5 A.")
        return out

    async def _h_preset(self, context, text: str):
        """preset.request from the Mac widget: {"key": "n30", "source": "widget"} -> the same preset_apply as Telegram."""
        try:
            body = json.loads(text) if text.strip() else {}
        except ValueError:
            return "failed", "bad json"
        if isinstance(body, dict) and (body.get("preset") in ("start_a", "fixed_a", "cap_a", "cap_clear")
                                       or charge_presets.is_amp_key(body.get("preset"))):
            src = _req_source(text, "widget")
            st, why = self.presets.apply_request(body, src)
            if st == "applied":
                self.control_action("preset", src, [{"key": "PRESET", "old": None,
                                                     "new": f"{body['preset']}:{body.get('amps', '')}"}])
                self.write_live()
            return st, why
        key = charge_presets.request_key(body)
        if key == "undo":
            self.charge_now_cancel(_req_source(text, "widget"))
            self.presets.clear("all")
            self.write_live()
            return "applied", None
        if key not in charge_presets.BY_KEY:
            return "failed", f"unknown preset {key!r}"
        msg = self.preset_apply(key, _req_source(text, "widget"))
        return ("applied", None) if msg.startswith("✓") or key == "status" else ("ignored", msg)

    def amps_live(self) -> dict:
        """The 🎚 state: charge_presets' live()["amps"] {mode, target, manual, ends, choices, max}."""
        return self.presets.live(self.cfg.lang == "uk").get("amps") or {"mode": "auto"}

    @staticmethod
    def amps_word(text: str) -> str | None:
        """🎚 words: «макс 40» -> u40 (Авто, fast to 40), «вручну 40» -> a40 (Вручну), «макс авто» -> amax.
        «ліміт 40» stays charge_presets.match_words' a40. None when it is not one of these."""
        t = " ".join((text or "").lower().replace("’", "'").split())
        if t in ("макс авто", "max auto"):
            return "amax"
        m = re.fullmatch(r"(макс\.?|max|вручну|manual)\s*(\d{1,2})\s*(?:а|a)?", t)
        if not m:
            return None
        key = ("a" if m.group(1) in ("вручну", "manual") else "u") + str(int(m.group(2)))
        return key if charge_presets.is_amp_key(key) else None

    def amps_view(self, real: bool = False) -> str:
        """"auto" | "manual": the 🎚 submenu's toggle. A tap on it is only a view until a value is confirmed (kept in
        memory, not in charge_presets); real=True or no tap yet: the state that is in force (toggle_state())."""
        v = None if real else getattr(self, "_amode", None)
        return v if v in ("auto", "manual") else self.presets.toggle_state()

    def amps_pill(self) -> str:
        """Plain text: «Вручну · 40 А до 23:10», «Авто · ↑ 25 → 40 А» while climbing, or «Авто · зараз 20 А»."""
        uk = self.cfg.lang == "uk"
        a = self.amps_live()
        have = getattr(self, "_applied_amps", None)
        if a.get("mode") == "manual" and a.get("manual"):
            until = ((f" до {self.clock(a['ends'])}" if uk else f" until {self.clock(a['ends'])}") if a.get("ends") else "")
            return (f"Вручну · {a['manual']} А" if uk else f"Manual · {a['manual']} A") + until
        if a.get("target"):
            return ((f"Авто · ↑ {have if have is not None else '—'} → {a['target']} А") if uk else
                    (f"Auto · ↑ {have if have is not None else '—'} → {a['target']} A"))
        if have is None:
            return "Авто" if uk else "Auto"
        return f"Авто · зараз {have} А" if uk else f"Auto · now {have} A"

    def amps_now_line(self) -> str:
        """HTML: «Зараз <b>20 А</b> · Авто · ↑ 20 → 40 А · мережа 190 В» for the 🎚 screens."""
        uk = self.cfg.lang == "uk"
        have = getattr(self, "_applied_amps", None)
        a = self.amps_live()
        r = self._cache[1] if getattr(self, "_cache", None) else None
        v = (r.number("GridVoltageL1L2") or r.number("GridVoltage")) if r is not None else None
        bits = [(f"Зараз <b>{have} А</b>" if uk else f"Now <b>{have} A</b>") if have is not None else
                ("Зараз —" if uk else "Now —")]
        busy = (a.get("mode") == "manual" and a.get("manual")) or a.get("target")
        bits.append(html.escape(self.amps_pill()) if busy else ("Авто" if uk else "Auto"))
        if v:
            bits.append((f"мережа {v:.0f} В" if uk else f"grid {v:.0f} V"))
        return " · ".join(bits)

    def amps_confirm(self, key: str):
        """The one confirm card before any 🎚 change (owner 2026-12-18: premium, nothing by accident). u{N}: Авто, a fast
        climb to N, then the bot; a{N}: Вручну, N held for 12 h; amax: back to auto. Climb only, never a jump."""
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        uk = self.cfg.lang == "uk"
        have = getattr(self, "_applied_amps", None)
        now = self.amps_now_line()
        if key == "amax":
            top = min(charge_presets.AMP_MAX, int(self.cfg.charge_max_amps or charge_presets.AMP_MAX))
            text = ((f"🎚 <b>Авто</b>\n{now}\n\nЗняти ручне значення: бот сам підніматиме до {top} А, "
                     f"коли напруга дозволяє.") if uk else
                    (f"🎚 <b>Auto</b>\n{now}\n\nRemove the manual value: the bot climbs to {top} A "
                     f"when the voltage allows."))
        else:
            n, manual = charge_presets.amps(key), charge_presets.mode(key) == "manual"
            down = have is not None and n < have
            until = self.clock(time.time() + (12 if manual else 2) * 3600)
            kw = self.cfg.grid_limit_kw
            if manual:
                text = ((f"✋ <b>Вручну {n} А</b>\n{now}\n\n"
                         + (f"Знижу до {n} А одразу і триматиму." if down else f"Підніму до {n} А і триматиму.")
                         + " Свої авто-рішення бот на цей час не застосовує.") if uk else
                        (f"✋ <b>Manual {n} A</b>\n{now}\n\n"
                         + (f"Lowering to {n} A now and holding it." if down else f"Climbing to {n} A and holding it.")
                         + " The bot's own auto decisions are off meanwhile."))
            else:
                text = ((f"🎚 <b>Авто · швидко до {n} А</b>\n{now}\n\n"
                         + (f"Знижу до {n} А одразу." if down else
                            "Підніматиму кроками +15 А з короткою перевіркою напруги; при просіданні — назад.")
                         + " Далі бот сам.") if uk else
                        (f"🎚 <b>Auto · fast to {n} A</b>\n{now}\n\n"
                         + (f"Lowering to {n} A now." if down else
                            "Climbing in +15 A steps with a short voltage check; back down on a sag.")
                         + " Then the bot decides."))
            text += (("\n<i>Захисти працюють: просідання напруги, 5 А після появи світла, F56, BMS"
                      + (f", ліміт {self.ng(kw)} кВт" if kw else "") + f". Діє до {until}.</i>") if uk else
                     ("\n<i>Protections stay on: voltage sag, 5 A after the grid returns, F56, BMS"
                      + (f", {kw:g} kW limit" if kw else "") + f". Until {until}.</i>"))
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("✓ Підтвердити" if uk else "✓ Confirm", callback_data=f"cp:ok:{key}"),
                                    InlineKeyboardButton("← Назад" if uk else "← Back", callback_data="cp:more:amps")]])
        return text, kb

    def amps_rows(self) -> list:
        """The 🎚 submenu: «🎚 Авто | ✋ Вручну», 5 10 15 20 / 30 40 60 80, «⚡ Макс · 95 А», «🎚 Авто», the current
        one marked «● ». Авто shows the u-keys (fast climb, then the bot), Вручну the a-keys (held 12 h)."""
        from telegram import InlineKeyboardButton
        uk = self.cfg.lang == "uk"
        view, a = self.amps_view(), self.amps_live()
        manual_n = a.get("manual") if a.get("mode") == "manual" else None
        cur = (f"a{manual_n}" if manual_n else None) if view == "manual" else \
              (f"u{a['target']}" if a.get("target") and not manual_n else None)
        dot = lambda on: "● " if on else ""
        pre = "a" if view == "manual" else "u"
        val = lambda n: InlineKeyboardButton(dot(f"{pre}{n}" == cur) + (f"{n} А" if uk else f"{n} A"),
                                             callback_data=f"cp:{pre}{n}")
        ch = list(charge_presets.AMP_CHOICES)
        top = charge_presets.AMP_MAX
        idle = not manual_n and not a.get("target")
        return [[InlineKeyboardButton(dot(view == "auto") + ("🎚 Авто" if uk else "🎚 Auto"), callback_data="cp:amode:auto"),
                 InlineKeyboardButton(dot(view == "manual") + ("✋ Вручну" if uk else "✋ Manual"),
                                      callback_data="cp:amode:manual")],
                [val(n) for n in ch[:4]], [val(n) for n in ch[4:8]],
                [InlineKeyboardButton(dot(f"{pre}{top}" == cur) + (f"⚡ Макс · {top} А" if uk else f"⚡ Max · {top} A"),
                                      callback_data=f"cp:{pre}{top}")],
                [InlineKeyboardButton(dot(idle) + (("🎚 Авто (зняти)" if manual_n else "🎚 Авто") if uk else
                                                   ("🎚 Auto (clear)" if manual_n else "🎚 Auto")), callback_data="cp:amax")]]

    def presets_kb(self, mode: str = "menu"):
        """menu: pinned/recent first, the six main presets, three submenus, then clear / status / pin (design audit
        2026-12-18 §3.6). more:<name>: one submenu. pin: every preset, to pin or unpin."""
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        uk = self.cfg.lang == "uk"
        pl = self.presets.live(uk)
        cb = (lambda k: f"cp:pin:{k}") if mode == "pin" else (lambda k: f"cp:{k}")

        def btn(k):
            p = charge_presets.BY_KEY[k]
            mark = "📌 " if mode == "pin" and k in pl["pins"] else ""
            return InlineKeyboardButton(mark + p.label(uk), callback_data=cb(k))

        def grid(keys, n=3):
            return [[btn(k) for k in keys[i:i + n]] for i in range(0, len(keys), n)]
        back = InlineKeyboardButton("← Назад" if uk else "← Back", callback_data="cp:menu")
        rows = []
        if mode == "pin":
            for g in charge_presets.GROUPS:
                rows += grid(list(g))
            rows.append([InlineKeyboardButton("Готово" if uk else "Done", callback_data="cp:menu")])
            return InlineKeyboardMarkup(rows)
        if mode.startswith("more:"):
            for name, _uk, _en, keys in charge_presets.MORE:
                if name == mode[5:]:
                    if name == "amps":                     # toggle, 4 + 4, ⚡ 95, «Авто», the current one marked
                        rows += self.amps_rows()
                        continue
                    rows += grid(list(keys), 4 if name == "targets" and len(keys) == 4 else 3)
            rows.append([back])
            return InlineKeyboardMarkup(rows)
        main = [k for row in charge_presets.MAIN for k in row]
        quick = [k for k in dict.fromkeys(pl["pins"] + pl["recent"]) if k not in main and k in charge_presets.BY_KEY
                 and not charge_presets.manual_key(k) and k != "amax"][:3]       # 🎚 has its own row
        if quick:
            rows += grid(quick)
        for row in charge_presets.MAIN:
            rows.append([btn(k) for k in row])
        rows.append([InlineKeyboardButton(_uk if uk else _en, callback_data=f"cp:more:{name}")
                     for name, _uk, _en, _keys in charge_presets.MORE if name != "amps"])
        a = pl.get("amps") or {}                              # 🎚 its own row: it shows the state when set
        if a.get("mode") == "manual" and a.get("manual"):
            amps = f"✋ Вручну {a['manual']} А" if uk else f"✋ Manual {a['manual']} A"
        elif a.get("target"):
            amps = f"🎚 Авто ↑ {a['target']} А" if uk else f"🎚 Auto ↑ {a['target']} A"
        else:
            amps = "🎚 Макс. струм" if uk else "🎚 Max current"
        rows.append([InlineKeyboardButton(amps, callback_data="cp:more:amps")])
        rows.append([btn(k) for k in charge_presets.TAIL])
        rows.append([InlineKeyboardButton("📌 Закріпити" if uk else "📌 Pin", callback_data="cp:pin")])
        return InlineKeyboardMarkup(rows)

    def preset_done_kb(self):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        uk = self.cfg.lang == "uk"
        rows = [[InlineKeyboardButton("Скасувати" if uk else "Cancel", callback_data="cp:undo"),
                 InlineKeyboardButton("🎛 Пресети" if uk else "🎛 Presets", callback_data="cp:menu"),
                 InlineKeyboardButton("❓ Як зараз?" if uk else "❓ Now?", callback_data="cp:status")]]
        if self.pause_live():                                # ⏸ paused: one tap to resume (owner only)
            rows.insert(0, [InlineKeyboardButton("▶ Відновити авто-зарядку" if uk else "▶ Resume auto charging",
                                                 callback_data="autoresume")])
        return InlineKeyboardMarkup(rows)

    def presets_title(self, more: str | None = None) -> str:
        """HTML: the title, one line of where the charge is now, and the rule in italics."""
        uk = self.cfg.lang == "uk"
        if more:
            for name, _uk, _en, _keys in charge_presets.MORE:
                if name == more:
                    sub = {"targets": ("До якого заряду?", "Charge to what level?"),
                           "kw": ("Не більше стількох кВт з мережі", "At most this many kW from the grid"),
                           "home": ("Тихіше вночі чи під час побутових справ", "Quieter at night or while doing chores"),
                           "amps": ("🎚 Авто: швидкий підйом +15 А до вибраного, далі бот сам. ✋ Вручну: тримає саме "
                                    "стільки до 12 год. Вниз — одразу.",
                                    "🎚 Auto: a fast +15 A climb to the value, then the bot decides. ✋ Manual: holds exactly "
                                    "that for up to 12 h. Down at once.")}[name]
                    head = f"<b>{html.escape(_uk if uk else _en)}</b>\n"
                    if name == "amps":
                        head += self.amps_now_line() + "\n"
                    return head + html.escape(sub[0 if uk else 1])
        lines = ["🎛 <b>" + ("Пресети зарядки" if uk else "Charging presets") + "</b>"]
        r = self._cache[1] if getattr(self, "_cache", None) else None
        if r is not None:
            b = battery_info(r, self.cfg)
            if b.soc is not None:
                bits = [f"🔋 {b.soc:g}%"]
                if b.power is not None and b.power <= -30:
                    a = -b.power / (r.number(self.cfg.battery_voltage_key) or 52.0)
                    bits.append(f"⬆️ {a:.0f} А" if uk else f"⬆️ {a:.0f} A")
                    try:
                        fc = self.charge_forecast(r)
                    except Exception:
                        fc = None
                    if fc and fc.get("at") and fc.get("basis") != "reached":
                        tgt = int(fc.get("target") or 100)
                        bits.append(((f"повна ≈ " if tgt >= 100 else f"{tgt}% ≈ ") if uk else
                                     ("full ≈ " if tgt >= 100 else f"{tgt}% ≈ ")) + self.clock(fc["at"]))
                lines.append(" · ".join(bits))
        big = self.charge_now_step()
        lines.append("<i>" + ((f"Струм росте кроками по +{big} А (Зарядити зараз)" if big > charge_safety.STEP_A else
                               f"Струм росте кроками: +5 А, у «Зарядити зараз» +{charge_safety.CHARGE_NOW_STEP_A} А")
                              if uk else
                              (f"The current climbs in +{big} A steps (Charge now)" if big > charge_safety.STEP_A else
                               f"The current climbs in +5 A steps, +{charge_safety.CHARGE_NOW_STEP_A} A in Charge now"))
                     + "</i>")
        return "\n".join(lines)

    def _preset_reply(self, key: str, source: str = "telegram") -> str:
        """A preset done from Telegram, as HTML: «Як зараз?» in full, any other preset with its headline in bold."""
        if key == "status":
            return self.preset_status_text(as_html=True)
        return self.preset_html(self.preset_apply(key, source))

    def _preset_owner(self, update) -> bool:
        uid = update.effective_user.id if update.effective_user else None
        return uid in self.state.owners

    async def cmd_presets(self, update, context) -> None:
        if not self._preset_owner(update) and update.effective_chat.id not in self.state.owners:
            return await self.deny(update)
        arg = (context.args[0].lower() if getattr(context, "args", None) else "")
        if charge_presets.is_amp_key(arg):                    # 🎚 a{N} / u{N} / amax: one confirm first
            text, kb = self.amps_confirm(arg)
            return await update.effective_message.reply_html(text, reply_markup=kb)
        if arg in charge_presets.BY_KEY:
            return await update.effective_message.reply_html(self._preset_reply(arg, "telegram"),
                                                             reply_markup=self.preset_done_kb())
        await update.effective_message.reply_html(self.presets_title(), reply_markup=self.presets_kb())

    async def cmd_maxa(self, update, context) -> None:
        """/maxa: the 🎚 Max A screen; /maxa 40: the Авто «fast to 40 А» confirm; /maxa вручну 40 (manual 40): the
        Вручну 40 А confirm; /maxa auto: the back-to-auto confirm. Nothing changes without ✓ Підтвердити."""
        if not self._preset_owner(update) and update.effective_chat.id not in self.state.owners:
            return await self.deny(update)
        self._amode = None
        args = " ".join(getattr(context, "args", None) or []).lower()
        key = "amax" if args in ("auto", "авто", "max", "макс") else self.amps_word(
            args if args[:1].isalpha() else f"макс {args}")
        if key:
            text, kb = self.amps_confirm(key)
        else:
            text, kb = self.presets_title("amps"), self.presets_kb("more:amps")
        await update.effective_message.reply_html(text, reply_markup=kb)

    async def cmd_preset_status(self, update, context) -> None:
        if not self._preset_owner(update) and update.effective_chat.id not in self.state.owners:
            return await self.deny(update)
        await update.effective_message.reply_html(self.preset_status_text(as_html=True), reply_markup=self.preset_done_kb())

    async def on_preset(self, update, context) -> None:
        q = update.callback_query
        if not self._preset_owner(update):
            return await q.answer(self.t["restore_owner_only"], show_alert=True)
        arg = q.data.split(":", 1)[1]
        uk = self.cfg.lang == "uk"
        pin_text = ("📌 <b>Закріпити пресети</b>\nТоркніться, щоб закріпити чи відкріпити (до 6)." if uk else
                    "📌 <b>Pin presets</b>\nTap to pin or unpin (up to 6).")
        if arg == "menu":
            self._amode = None
            text, kb = self.presets_title(), self.presets_kb()
        elif arg in ("amode:auto", "amode:manual"):  # 🎚 the Авто / Вручну toggle: only the view until a confirm
            self._amode = arg[6:]
            text, kb = self.presets_title("amps"), self.presets_kb("more:amps")
        elif arg.startswith("more:"):
            text, kb = self.presets_title(arg[5:]), self.presets_kb(arg)
        elif arg == "pin":
            text, kb = pin_text, self.presets_kb("pin")
        elif arg.startswith("pin:"):
            self.presets.toggle_pin(arg[4:])
            text, kb = pin_text, self.presets_kb("pin")
        elif arg in ("lowsoc:on", "lowsoc:off"):  # owner-only option, on by default (owner 2026-12-18 11:21)
            on = arg.endswith("on")
            self.presets.set_low_soc_hold(on)
            self.control_action("low_soc_hold", "telegram", [{"key": "LOW_SOC_HOLD", "old": not on, "new": on}])
            self.write_live()
            off = self._low_limits()[1]
            text = html.escape((f"🔒 Увімкнено: поки батарея ≤ {off:g}%, бот тримає 5 А (потім знову +5 А кроками)" if on else
                                "🔓 Вимкнено: тримання 5 А при низькій батареї") if uk else
                               (f"🔒 On: while the battery is ≤ {off:g}%, the bot holds 5 A (then +5 A steps again)" if on else
                                "🔓 Off: no 5 A hold at low battery"))
            kb = self.preset_done_kb()
        elif charge_presets.is_amp_key(arg):     # 🎚 u{N} / a{N} / amax: one confirm first, never applied on a tap
            text, kb = self.amps_confirm(arg)
        elif arg.startswith("ok:") and charge_presets.is_amp_key(arg[3:]):
            self._amode = None
            text, kb = self._preset_reply(arg[3:], "telegram"), self.preset_done_kb()
        elif arg == "undo":                      # ✖: end what the presets started (request, target, cap)
            self.charge_now_cancel("telegram")
            self.presets.clear("all")
            self.control_action("preset", "telegram", [{"key": "PRESET", "old": None, "new": "undo"}], "cancel")
            self.write_live()
            text, kb = ("✖ <b>Скасовано</b>\n«Зарядити зараз», ціль і обмеження пресетів" if uk else
                        "✖ <b>Cancelled</b>\nCharge now, the target and preset limits"), self.presets_kb()
        else:
            text, kb = self._preset_reply(arg, "telegram"), self.preset_done_kb()
        await q.answer()
        try:
            await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
        except Exception as e:                     # "message is not modified" on a repeat tap
            log.debug("preset edit: %s", e)

    # ---- grid-limit presets ----------------------------------------------------------------------------------
    def grid_preset_live(self) -> dict:
        top = float(self.cfg.grid_limit_kw or 0)
        presets = [x for x in (2, 3, 4.5, 6.3) if not top or x <= top]
        return {"value": self.cfg.grid_preset_kw or 0, "presets": presets, "limit_kw": top or None,
                "effective_kw": min(top or 99, self.cfg.grid_preset_kw or 99) if (top or self.cfg.grid_preset_kw) else None,
                "key": "GRID_PRESET_KW"}

    # ---- measured history (input source, daily kWh) ----------------------------------------------------------
    def record_measured(self, r: Reading, at: float, now: float) -> None:
        try:
            age = max(0.0, now - r.collected_at) if r.collected_at else None
            if self.history.add_input_sample(at, r, age) is not None:
                day = datetime.fromtimestamp(at, self.cfg.tz).strftime("%Y-%m-%d")
                self.history.set_energy_daily(day, r.number("DailyEnergyPurchased"), r.number("DailyChargingEnergy"),
                                              r.number("DailyDischargingEnergy"))
        except Exception as e:
            log.debug("measured history: %s", e)

    def measured_live(self) -> dict:
        now = time.time()
        return {"input_24h_min": self.history.input_summary(now - 86400), "days": self.history.energy_days(7),
                "controls": [{k: e[k] for k in ("ts", "kind", "mode", "actor", "setting", "old", "new", "order_id")}
                             for e in self.history.control_events(now - 86400, 15)]}

    def outage_keeps_max(self, need_preset: bool = False) -> bool:
        """B4 (2026-12-17): in grid-limit mode with a soft-start preset, an outage no longer drops Max A Charge to
        5 A. The inverter's own grid limit is preset low (GRID_SOFT_KW) while the grid is off and acts the instant the
        relay closes, so the short windows after a reconnect (often only a minute between F56 alarms) can charge at
        what the grid limit allows instead of ~3.5 A. Every other protection stays: soft start, dip rule, trips."""
        return False                                   # 2026-12-17: every off-grid event goes back to 5 A
        cfg = self.cfg
        ok = (cfg.charge_strategy == "grid_limit" and cfg.charge_mode == "on" and bool(cfg.grid_soft_kw)
              and cfg.charge_setting == "max")
        if ok and need_preset:                         # the preset must really be in place, else the 5 A rule stays
            ok = bool(self._gl_state().get("soft"))
        return ok

    def grid_limit_summary(self) -> dict | None:
        if self.cfg.charge_strategy not in ("grid_dry", "grid_limit"):
            return None
        g = self._gl_state()
        day = [e for e in g["log"] if e["at"] > time.time() - 86400]
        return {"mode": "live" if self.cfg.charge_strategy == "grid_limit" else "dry", "kw": g["kw"],
                "changes_24h": len(day), "up_volts": self.cfg.grid_up_volts,
                "top_kw": self.gl_top(time.time()), "boost": self.gl_boost(time.time()),
                "trips": [t for t in g.get("trips", []) if t["at"] > time.time() - self.GL_TRIP_MEMORY], "last": g["log"][-1] if g["log"] else None,
                "max_amps": self.cfg.charge_max_amps}

    async def pause_control(self, context, why: str, detail: str = "") -> str:
        """Stop steering at once WITHOUT writing anything to the inverter (the owner's own settings stay)."""
        uk = self.cfg.lang == "uk"
        was = self.cfg.charge_mode
        self.cfg.charge_mode = "test"
        self.cancel_read_back(f"pause ({why})")                # B1: a pause cancels pending resends
        self.charge_now_refresh("pause")                         # a ⚡ request shows "blocked: bot paused"
        safeio.write_json(self._pause_file, {"paused_at": time.time(), "why": why})
        if getattr(self, "_nudge", None):
            self._nudge = None
            self._nudge_file().unlink(missing_ok=True)
        self.record_change("manual" if why == "manual" else "pause", why,
                           [{"key": "AUTO", "old": was == "on", "new": False}], None, revertable=False, kind="control",
                           extra={"detail": detail} if detail else None)
        log.warning("Charge control paused (%s) %s: nothing written to the inverter", why, detail)
        self.write_live()
        return ((f"✋ Я перестав керувати зарядкою{(': ' + detail) if detail else ''}. На інверторі нічого не змінював: "
                 f"працюють ваші налаштування. Увімкнути керування знову: /auto on" if uk else
                 f"✋ Stopped controlling charging{(': ' + detail) if detail else ''}. Nothing written to the inverter: "
                 f"your own settings apply. Turn control back on: /auto on"))

    async def check_manual_override(self, context, now: float) -> None:
        """The owner changed Max A Charge himself (Deye app / inverter screen): stop steering, write nothing."""
        if self.cfg.charge_mode != "on" or self.cfg.charge_setting != "max" or self._applied_amps is None:
            return
        if self.hold_reason():
            return                                     # F56 hold: our orders are held, the reading proves nothing
        if now - getattr(self, "_manual_checked", 0) < self.MANUAL_CHECK_SECONDS:
            return
        if time.time() - (self._applied_at or 0) < 330:      # our own order may still be landing
            return
        self._manual_checked = now
        try:
            sn = await self.ensure_sn()
            cur = (await self.deye.read_battery(sn)).get("maxChargeCurrent")
        except Exception as e:
            log.warning("Manual override check failed: %s", e)
            return
        if cur is None or time.time() - (self._applied_at or 0) < 330:
            return
        mv = getattr(self, "_max_verified", None) or {}
        if mv.get("amps") == self._applied_amps and mv.get("ok") is False:
            return                                     # our own order did not land: verify_max handles it
        if getattr(self, "_verify_pending", None) == self._applied_amps:
            return                                     # the read-back of our own order is still running
        # B3 (Dec 16 20:39): the inverter still showed the bot's own earlier value (5 A) because its newer order (95 A)
        # had not landed. A value the bot itself wrote recently, while the newest one is unconfirmed, is not a manual change.
        confirmed = (mv.get("ok") is True and mv.get("amps") == self._applied_amps
                     and mv.get("at", 0) >= (self._applied_at or 0))
        if not confirmed and int(cur) in self._own_recent_writes():
            log.info("Max A Charge reads %s A, the bot's own earlier value (newest %s A not confirmed yet): not manual",
                     cur, self._applied_amps)
            return
        if abs(int(cur) - int(self._applied_amps)) >= 5:
            uk = self.cfg.lang == "uk"
            msg = await self.pause_control(context, "manual", (f"Ліміт заряду на інверторі змінено вручну: {int(cur)} А "
                                                               f"(я ставив {self._applied_amps} А)" if uk else
                                                               f"Max A Charge was changed by hand: {int(cur)} A "
                                                               f"(I had set {self._applied_amps} A)"))
            await self.notify_owners(context, html.escape(msg), kind=None)

    async def _h_pause(self, context, text: str):
        await self.notify_owners(context, html.escape(await self.pause_control(context, "request")), kind=None)
        return "applied", None

    async def on_nudge(self, update, context) -> None:
        q = update.callback_query
        if q.from_user.id not in self.state.owners:
            return await q.answer()
        await q.answer()
        await q.edit_message_reply_markup(None)
        if q.data == "nudge:yes":
            r = self._cache[1] if self._cache else await self.fetch()
            soc = battery_info(r, self.cfg).soc or 0
            await q.message.reply_html(html.escape(await self.start_nudge(context, soc, "tap")))

    async def cmd_nudge(self, update, context) -> None:
        uid = update.effective_user.id if update.effective_user else None
        if uid not in self.state.owners:
            return await self.deny(update)
        r = await self.fetch(max_cache=60)
        await update.effective_message.reply_html(
            html.escape(await self.start_nudge(context, battery_info(r, self.cfg).soc or 0, "command")))

    def grid_cap_amps(self, r: Reading) -> int | None:
        """Most charge current that keeps grid draw under GRID_LIMIT_KW, given
        what the house takes now. None when no limit is set."""
        if not self.cfg.grid_limit_kw:
            return None
        lim_kw = min(self.cfg.grid_limit_kw, self.cfg.grid_preset_kw or self.cfg.grid_limit_kw)
        b = battery_info(r, self.cfg)
        charging = -b.power if b.power is not None and b.power < 0 else 0.0
        grid = r.number(self.cfg.grid_power_key)
        house = max(b.load or 0.0, (grid - charging) if grid is not None else 0.0)
        volts = r.number(self.cfg.battery_voltage_key) or 52.0
        if not 40 <= volts <= 60:
            volts = 52.0
        spare = lim_kw * 1000 - house
        return max(5, int(spare / volts // 5 * 5))   # never below 5 A, even at the cap

    _climb_manual = False
    _restart_checked = False

    def note_climb(self, amps: int, at: float) -> None:
        """Round E #4: the climb as it really goes (+A and when), for the time-to-full forecast."""
        last = getattr(self, "_climb_last", None)
        st = getattr(self, "_climb_steps", None)
        if st is None:
            st = self._climb_steps = []
        if last is not None and amps > last:
            st.append((at, amps - last))
            del st[:-30]
        self._climb_last = amps

    @property
    def drops(self) -> drop_report.DropWatch:
        d = getattr(self, "_drops", None)
        if d is None:
            d = self._drops = drop_report.DropWatch(
                safeio.read_json(self.cfg.state_file.with_name("drops.json"), None) or {})
        return d

    def drop_start(self, kind: str, at: float, v_now: float | None) -> None:
        """Round E #3: a drop while charging. The Wi-Fi readings give when the relay opened and the voltage on
        both sides; else the cloud reading's."""
        try:
            ro = getattr(self, "_relay_open", None) or {}
            if kind == "relay" and ro and at - ro["at"] <= 180:
                when, vb, va = ro["at"], ro.get("v_before"), ro.get("v_after")
            else:
                win = [v for t, v in self.steps.readings if t < at]
                when, vb, va = at, (win[-1] if win else None), v_now
            k = self.steps.norm("MAX_CHARGE_CURRENT")
            step_at = self.steps.up_at.get(k)
            amps = self._applied_amps
            if kind == "relay" and getattr(self, "_amps_before_trip", None):
                amps = self._amps_before_trip
            self.drops.start(at=when, kind=kind, amps_before=amps, v_before=vb, v_after=va, step_at=step_at,
                             day=drop_report.day_key(when, self.cfg.tz))
            safeio.write_json(self.cfg.state_file.with_name("drops.json"), self.drops.tally)
        except Exception as e:
            log.debug("drop report: %s", e)

    async def drop_check(self, context, now: float) -> None:
        held = bool(self.hold_reason()) or bool(getattr(self, "_grid_bad", None))
        p = self.drops.check(now, None if held else self._applied_amps, self.state.grid == "on")
        if not p:
            return
        line = drop_report.DropWatch.text(p, self.cfg.lang == "uk", self.clock)
        log.info("Drop report: %s", line)
        try:
            await self.notify_owners(context, line, silent=True, kind="charging")
        except Exception as e:
            log.debug("drop report send: %s", e)

    @property
    def trip(self) -> trip_line.TripLine:
        t = getattr(self, "_trip_line", None)
        if t is None:
            st = safeio.read_json(self.cfg.state_file.with_name("trip_line.json"), None) or {}
            if st.get("default") not in (None, float(getattr(self.cfg, "inverter_trip_v", 185) or 0)):
                st = {}                                   # INVERTER_TRIP_V changed: learn again
            t = self._trip_line = trip_line.TripLine(float(getattr(self.cfg, "inverter_trip_v", 185) or 0), st)
            self.steps.trip_v = t.line
        return t

    def learn_trip(self, at: float, vals: dict) -> None:
        """Round E #2: the step guard's trip line follows where the relay really holds or opens (Wi-Fi readings)."""
        if getattr(self.cfg, "trip_learn", "on") != "on" or self.state.grid != "on":
            return
        v = vals.get("GridVoltageL1L2")
        lr = self.local_relay(vals)
        if v is None or lr is None:
            return
        t = self.trip
        if lr is False and getattr(self, "_relay_was", None) is True:
            self._relay_open = {"at": at, "v_after": float(v), "v_before": (t._last_closed or (None, None))[1]}
        self._relay_was = lr
        new = t.observe(at, float(v), lr)
        if new is not None:
            self.steps.trip_v = new
            safeio.write_json(self.cfg.state_file.with_name("trip_line.json"), t.state())

    def climb_active(self) -> bool:
        """A climb or a recovery is under way: grid on and usable, charging steered, below the top. Only then the
        20 s Wi-Fi pace; idle, at the cap, paused or grid off: the 60 s pace (round E, 2026-12-18: CPU 0.44 -> 1.9 %)."""
        if not self.ramp or self.cfg.charge_mode != "on" or self.state.grid != "on" or getattr(self, "_grid_bad", None):
            return False
        if getattr(self, "_native", False) or self.hold_reason():
            return False
        top = min(x for x in (getattr(self.steps, "hard_max_a", 0) or 999, self.cfg.charge_max_amps or 999) if x)
        have = self._applied_amps or 0
        return self.ramp.level < len(self.ramp.bands) and have < top

    LIVE_KEYS = (("GridVoltageL1L2", 1.0), ("GridFrequency", 0.05), ("BatteryPower", 50.0), ("SOC", 1.0),
                 ("BatterySOC", 1.0), ("GridRelayLocal", 1.0), ("TotalGridPower", 50.0), ("LoadPower", 50.0))
    LIVE_MAX_GAP = 30.0

    def live_changed(self, vals: dict, now: float) -> bool:
        """Write live.json on a Wi-Fi tick only when a shown value moved (1 V, 50 W, 1 %), or every 30 s."""
        sig = tuple(None if vals.get(k) is None else round(float(vals[k]) / q) for k, q in self.LIVE_KEYS
                    if isinstance(vals.get(k), (int, float)) or vals.get(k) is None)
        last_sig, last_at = getattr(self, "_live_sig", None), getattr(self, "_live_sig_at", 0.0)
        if sig == last_sig and now - last_at < self.LIVE_MAX_GAP:
            return False
        self._live_sig, self._live_sig_at = sig, now
        return True

    def fast_poll_gap(self) -> float:
        """Seconds between an early poll and the last one: 20 s while the 20 s Wi-Fi holds are on, else 30 s."""
        return 20.0 if float(getattr(self.cfg, "fast_hold_local_s", 0) or 0) > 0 else 30.0

    def restart_keep_level(self, at: float) -> None:
        """Once after a start: if the grid stayed on (the step policy's restart check) and a level held before the
        restart, the ramp continues from that level instead of sending 5 A (2026-12-18: restarts at 13:05, 13:25 and
        13:45 each threw the climb away)."""
        if self._restart_checked or not self.ramp:
            return
        self._restart_checked = True
        if getattr(self.cfg, "restart_keep", "on") != "on" or self.ramp.level > 0:
            return
        back = self.steps.fast_return_to("MAX_CHARGE_CURRENT", at)
        last = self.steps.last.get("MAX_CHARGE_CURRENT")
        amps = min(x for x in (back, last) if x) if (back or last) else None
        if not amps or amps <= self.ramp.amps_for(0) or not self.steps.connected:
            return
        lvl = next((i + 1 for i, (_, a) in enumerate(self.ramp.bands) if a >= amps), None)
        if lvl is None:
            return
        self.ramp.level = lvl if self.ramp.amps_for(lvl) <= amps else max(0, lvl - 1)
        log.info("Restart with the grid on: keeping %s A (ramp level %s) instead of 5 A", self.ramp.amps_for(self.ramp.level),
                 self.ramp.level)

    def climb_want(self, have: int | None, cap: int | None) -> tuple[int, str] | None:
        """The climb-to-N preset: (N within the grid cap, "climb") while it is active, else None. Auto: cleared once the
        applied current reached N, then normal auto takes over. Manual: N until it expires or cap_clear. The steps
        there stay the policy's (+15 A only at >= 190 V, holds, step-downs); BMS and preset caps still apply after."""
        try:
            c = self.presets.climb_target()
        except Exception as e:
            log.debug("climb target: %s", e)
            c = None
        self._climb_manual = bool(c and c.get("climb_mode") == "manual")
        if not c:
            return None
        n = int(c["climb_target_a"])
        if c.get("climb_mode") != "manual" and have is not None and have >= n:
            self.presets.clear_climb()
            log.info("Climb target %s A reached: normal auto charging takes over", n)
            self.control_action("climb_done", "bot", [{"key": "CLIMB_TARGET", "old": n, "new": None}])
            return None
        return (n if cap is None else min(n, cap)), "climb"

    async def steer_charge(self, context, d: Decision | None, r: Reading, v: float, at: float) -> None:
        """Charge current = the voltage band's current, but never more than
        the grid limit leaves after the house load. Lower at once, raise
        only by 10 A or more and not more often than every 5 minutes."""
        self.restart_keep_level(at)                      # d) a restart with the grid on keeps the level
        if d is not None and d.reason == "up" and self.steps.big_step_ok("MAX_CHARGE_CURRENT", at):
            # a) the ramp asks one 5 A band per step; on a strong, steady grid ask for three (+15 A), the step policy
            # still decides (owner card 2026-12-18 13:10: +15 A at 190 V+)
            top = len(self.ramp.bands)
            if self.ramp.level < top:
                self.ramp.level = min(top, self.ramp.level + 2)
        band = self.ramp.amps_for(self.ramp.level)
        cap = self.grid_cap_amps(r)
        want = band if cap is None else min(band, cap)
        have = self._applied_amps
        reason = d.reason if d else None
        if cap is not None and cap < band:
            reason = "limit"
        climb = self.climb_want(have, cap)               # 🎛 climb-to-N preset (charge_presets.py "climb")
        if climb is not None:
            want, reason = climb
        taper = self.taper_cap(r)
        if taper is not None and taper < want and not (climb and self._climb_manual):
            want, reason = taper, "taper"
        pcap = self.preset_cap(r)                        # 🎛 quick preset: a temporary LOWER cap only
        if pcap is not None and pcap < want:
            want, reason = pcap, "preset"
        bms = r.number("ChargeCurrentLimit") if r else None
        if bms is not None and bms > 0 and bms < want:   # the battery's own live limit always wins (user 2026-12-13)
            want, reason = max(5, int(bms)), "bms"
        # owner 2026-12-17: a reading under HOLD_MIN_VOLTS steps down CHARGE_DOWN_AMPS (10 A) per reading, never
        # under 5 A; under CHARGE_HARD_VOLTS the ramp itself goes straight to 5 A
        floor_a = max(5, int(self.cfg.charge_min_amps or 0))
        base = have if have is not None else self.steps.last.get("MAX_CHARGE_CURRENT")
        if self.steps.rules_on:
            # owner's picks 2026-12-18: one reading < 158 V that recovers is a blip (no step down, the hold fails);
            # two in a row: 155-157 V -5 A, < 155 V -10 A; < 150 V straight to 5 A; a fast fall of 8 V+ near the limit
            # -5 A; never below the last level that held 5 min if that is lower (climb_rules.ClimbRules.down)
            self.steps.rules.hard_volts = float(self.cfg.charge_hard_volts or 150)
            sag, why = self.steps.rules.down(at, v, int(base) if base is not None else None, floor_a)
            self._down_why = why or None
            if sag is not None and sag < want:
                want, reason = sag, "sag"
                self._sync_level(sag)
            elif (v is not None and v < float(self.cfg.hold_min_volts or 158) and base is not None
                  and want > int(base)):
                want = int(base)                         # a blip holds the level: never a raise on a low reading
        elif v is not None and v < float(self.cfg.hold_min_volts or 158) and base is not None and base > floor_a:
            sag = max(floor_a, int(base) - int(self.cfg.charge_down_amps or 10))
            if sag < want:
                want, reason = sag, "sag"
                self._sync_level(sag)
        if have is None:              # after a restart we don't know what the inverter has: set it now
            if want > floor_a and self.cfg.charge_mode == "on":   # ...never above the 5 A start: it climbs from there
                want = min(want, int(self.steps.last.get("MAX_CHARGE_CURRENT") or floor_a), floor_a)
            await self.apply_charge(context, Decision(self.ramp.level, want, reason or "sync", v))
            return
        if want == have:
            return
        if want < have:
            return await self.apply_charge(context, Decision(self.ramp.level, want, reason or "limit", v))
        # a raise: +5 A at most, only after a stable hold (charge_safety.StepPolicy decides; no path skips it)
        if self.cfg.charge_mode != "on":               # test mode only reports the ramp; the policy guards real orders
            if d or (want - have >= 10 and at - self._applied_at >= 300):
                await self.apply_charge(context, Decision(self.ramp.level, want, reason or "limit_up", v))
            return
        veto = self.local_grid_veto()
        if veto:                                       # the home Wi-Fi sees something odd on the AC side: hold
            self._step_wait = {"at": time.time(), "why": veto, "want": want, "have": have}
            return
        verdict, new, why = self.steps.decide("MAX_CHARGE_CURRENT", want, at if at > 1e9 else None)
        if verdict == "hold":
            self._step_wait = {"at": time.time(), "why": why, "want": want, "have": have}
            await self.stuck_climb_check(context, have, want, why)
            return
        self._step_wait = None
        self._stuck = None
        await self.apply_charge(context, Decision(self.ramp.level, int(new), reason or "limit_up", v))

    def _seed_climb_rules(self) -> None:
        """Teach the climb rules this line's sag (volts per amp) and relay floor from the history, once."""
        ru = self.steps.rules
        try:
            since = time.time() - 8 * 86400
            if len(ru.vpa_samples) < 5:
                rows = self.history.db.execute("SELECT ts, voltage, amps, grid FROM samples WHERE ts >= ? ORDER BY ts",
                                               (since,)).fetchall()
                ru.seed(rows)
            if not ru.relay_opens:
                rows = self.history.db.execute("SELECT ts, relay, grid_v, alarms, soc FROM input_samples WHERE ts >= ? "
                                               "ORDER BY ts", (since,)).fetchall()
                ru.seed_relay(rows, self._low_limits()[0] + 2)
        except Exception as e:
            log.warning("Climb rules seed: %s", e)

    def _ramp_volts(self, v: float, at: float) -> float:
        """Blip filter for the voltage bands too (owner 2026-12-18): one reading that would make the ramp step down
        is not passed on until the next fresh reading confirms it; under CHARGE_HARD_VOLTS it always is."""
        prev = getattr(self, "_ramp_prev", None)          # (at, low, volts, fed)
        if prev and prev[0] == at:
            return prev[3]
        rp = self.ramp
        if not getattr(self.steps, "rules_on", False) or not rp or not v:
            return v
        low = bool(rp.level > 0 and ((rp.floor_volts and v < rp.floor_volts) or v < rp.threshold(rp.level) - rp.down_margin))
        hard = v < max(float(rp.hard_volts or 0), float(self.cfg.charge_hard_volts or 150))
        fed = prev[2] if (low and not hard and prev and not prev[1] and prev[2]) else v
        self._ramp_prev = (at, low, v, fed)
        return fed

    def _sync_level(self, amps: int) -> None:
        """Keep the ramp's level in line with a current set outside its own steps (a sag step down)."""
        if not self.ramp:
            return
        lvl = 0
        for i in range(len(self.ramp.bands) + 1):
            if self.ramp.amps_for(i) <= amps:
                lvl = i
        if lvl < self.ramp.level:
            self.ramp.level, self.ramp.changed_at = lvl, time.time()
            self.ramp.samples.clear()

    def fmt_amps(self, amps: int) -> str:
        if amps <= 0:
            return self.t["ch_off"]
        return f"{amps} А (~{self.n(amps * 52 / 1000)} {self.t['kw']})" if self.cfg.lang == "uk" else f"{amps} A (~{amps * 52 / 1000:.1f} kW)"

    STATION_WH = {"F3800": 3840, "SOLIX F3800": 3840, "DELTA Pro": 3600, "DELTA Pro 3": 4096, "DELTA 2 Max": 2048,
                  "DELTA 2": 1024, "DELTA 3": 1024, "DELTA 3 Plus": 1024, "River 2 Pro": 768, "River 2 Max": 512}

    def _station_wh(self, u: dict) -> float | None:
        model = f"{u.get('model') or ''} {u.get('name') or ''}"
        for k in sorted(self.STATION_WH, key=len, reverse=True):
            if k.lower() in model.lower():
                return self.STATION_WH[k]
        return None

    def readiness(self, r) -> dict | None:
        """If the grid dropped right now: how long the house battery lasts at the usual load for the
        coming hours (learned profile), plus the charging stations as a separate reserve."""
        if not r:
            return None
        b = battery_info(r, self.cfg)
        kwh = battery_kwh(r, self.cfg)
        if b.soc is None or not kwh:
            return None
        usable = kwh * max(0.0, b.soc - self.cfg.battery_empty) / 100
        now = time.time()
        secs, basis = None, "now"
        try:
            prof = self.get_profile()
            if prof.ready:
                secs, basis = prof.runtime(usable * 1000, now), "profile"
        except Exception:
            pass
        if secs is None:
            load = b.load or 0
            secs = usable * 1000 / (load / 0.95) * 3600 if load > 30 else None
        st_list, st_kwh = [], 0.0
        if self.stations.enabled:
            for u in (self.stations.snapshot().get("units") or []):
                if not u.get("online") or u.get("soc") is None:
                    continue
                wh = self._station_wh(u)
                k = round(wh * u["soc"] / 100 / 1000, 2) if wh else None
                st_kwh += k or 0
                st_list.append({"name": u.get("name"), "soc": u.get("soc"), "kwh": k})
        uk = self.cfg.lang == "uk"
        ho = self.house_off(r)
        on_secs = secs
        if ho and ho.get("seconds"):
            secs, basis = ho["seconds"], "house_off"
        h = secs / 3600 if secs else None
        text = None
        if ho:
            text = ho["text"]
            if on_secs:
                text += (f" · якщо увімкнути будинок: ≈ {fmt_duration(on_secs, self.t)}" if uk else
                         f" · with the house back on: ≈ {fmt_duration(on_secs, self.t)}")
        elif h is not None:
            d = fmt_duration(secs, self.t)
            if self.state.grid == "off":                      # already on battery: say how long is left
                text = f"Батареї вистачить ще на ≈ {d}" if uk else f"Battery lasts ≈ {d} more"
            else:
                if grid_unusable(r) == "relay":           # voltage there, but the house still runs on the battery
                    text = (f"Інвертор не під'єднався до мережі, батарея: ≈ {d}" if uk else
                            f"The inverter is not on the grid, battery lasts ≈ {d}")
                else:
                    text = f"Якщо світло зникне зараз: ≈ {d}" if uk else f"If the grid drops now: ≈ {d}"
        return {"hours": round(h, 1) if h is not None else None, "text": text, "soc": b.soc,
                "usable_kwh": round(usable, 2), "basis": basis, "house_off": ho,
                "if_on_hours": round(on_secs / 3600, 1) if ho and on_secs else None,
                "level": None if h is None else "good" if h >= 8 else "ok" if h >= 4 else "low",
                "stations": st_list, "stations_kwh": round(st_kwh, 2) if st_list else None}

    def charge_live(self, r) -> dict:
        """For the menu bar charge card: voltage now, real charging kW, what the ramp waits for,
        the last hour of voltage vs amps, and a pending band suggestion."""
        out: dict = {}
        v = None
        if r:
            vs = list(grid_voltages(r, self.cfg.voltage_keys).values())
            v = round(max(vs), 1) if vs else None
            b = battery_info(r, self.cfg)
            # Deye has no 'grid charge power' key: while the grid is on, battery power in is the charging
            out["charge_kw"] = round(-b.power / 1000, 2) if (b.power is not None and b.power < 0
                                                              and self.state.grid == "on") else 0.0
            out["voltage"] = v
            out["data_at"] = r.collected_at
        out["status_text"] = self.charge_status_line(v)
        if self.ramp and self.ramp.level < len(self.ramp.bands):
            out["next"] = {"voltage": self.ramp.threshold(self.ramp.level + 1),
                           "amps": self.ramp.amps_for(self.ramp.level + 1)}
        now = time.time()
        if now - getattr(self, "_series_at", 0) > 50:          # one query a minute is plenty
            rows = self.history.charge_series(now - 3600, now)
            self._series = [[int(ts), vv, a, bw] for ts, vv, a, bw, _ in rows]
            if self.cfg.charge_strategy in ("grid_dry", "grid_limit"):     # 5th value: grid limit kW in effect
                g = self._gl_state()
                steps = sorted(g["log"], key=lambda e: e["at"])
                for row in self._series:
                    kw = steps[0]["from"] if steps else g["kw"]
                    for e in steps:
                        if e["at"] <= row[0]:
                            kw = e["to"]
                    row.append(kw)
            self._series_at = now
        out["series_1h"] = getattr(self, "_series", [])         # [ts, volts, amps, battery W(, grid limit kW)]
        out["suggested"] = self.tune_suggestion()
        return out

    # ---- gentle steps: raise, wait, raise ---------------------------------------------
    def _build_ramp(self) -> ChargeRamp:
        """The charge ramp from the current settings (.env + widget overrides)."""
        cfg = self.cfg
        r = ChargeRamp(self._ramp_bands(cfg.charge_bands), cfg.charge_max_amps, min_amps=cfg.charge_min_amps,
                       hold_seconds=self._step_hold(cfg.charge_hold_minutes))
        r.min_gap_seconds = self._step_gap(r.min_gap_seconds)
        if cfg.charge_step_amps > 0:
            r.down_step_amps = cfg.charge_down_amps
        r.sag_to_start = cfg.charge_sag_reset
        if cfg.charge_step_amps > 0:
            r.down_step_amps = 0              # one 5 A step at a time (user, 22:37)
            r.floor_volts = cfg.charge_floor_volts
            r.recover_volts = cfg.charge_recover_volts
            r.hard_volts = cfg.charge_hard_volts
        if cfg.charge_up_volts > 0 and cfg.charge_step_amps > 0:
            # fixed window (user, 22:54): up above CHARGE_UP_VOLTS, hold down to the floor, -5 A below it
            r.up_margin = 0.1
            r.down_margin = max(0.0, cfg.charge_up_volts - (cfg.charge_floor_volts or cfg.charge_up_volts))
            r.deep_sag = 1e9                  # only the hard cut (CHARGE_HARD_VOLTS) goes straight down
            r.recover_volts = 0
        return r

    def _ramp_bands(self, text: str) -> list:
        """The owner's bands, split into CHARGE_STEP_AMPS steps (5 A) so the current never jumps."""
        if self.cfg.charge_up_volts > 0 and self.cfg.charge_step_amps > 0:
            top = max(a for _, a in parse_bands(text))
            step = self.cfg.charge_step_amps
            return [(self.cfg.charge_up_volts, a) for a in range(self.cfg.charge_min_amps + step, top + 1, step)]
        return fine_bands(parse_bands(text), self.cfg.charge_step_amps, self.cfg.charge_min_amps)

    def _step_hold(self, hold_minutes: float) -> float:
        """CHARGE_HOLD_MINUTES is the time per band; a small step waits a third of it (at least one reading)."""
        if self.cfg.charge_step_amps <= 0:
            return hold_minutes * 60
        return max(60.0, hold_minutes * 60 / 3)

    def _step_gap(self, gap: float) -> float:
        return min(gap, self._step_hold(self.cfg.charge_hold_minutes)) if self.cfg.charge_step_amps > 0 else gap

    def _band_amps(self) -> set:
        return {min(a, self.cfg.charge_max_amps) for _, a in parse_bands(self.cfg.charge_bands)}

    # ---- band suggestions (self-tuning), applied only on the owner's confirm ------------
    def _suggestion_file(self) -> Path:
        return self.cfg.state_file.with_name("tuning_suggestion.json")

    def tune_suggestion(self) -> dict | None:
        d = safeio.read_json(self._suggestion_file())
        if not d:
            return None
        if d.get("kind") == "settings":
            return d
        same_hold = not d.get("hold_minutes") or float(d["hold_minutes"]) == float(self.cfg.charge_hold_minutes)
        same_gap = (not d.get("gap_seconds") or not self.ramp
                    or self._step_gap(float(d["gap_seconds"])) == self.ramp.min_gap_seconds)
        if d.get("bands") == self.cfg.charge_bands and same_hold and same_gap:
            return None
        return d

    WAR_HOLD, WAR_GAP = 2, 60

    async def suggest_wartime(self, context) -> None:
        """Wartime ramp (the owner picked it): climb as soon as voltage holds 2 min instead of the usual hold,
        so short grid windows are used. Bands, max current and the 7 kW cap stay. Suggested, applied on 'yes'."""
        if not self.ramp or self.cfg.charge_hold_minutes <= self.WAR_HOLD:
            return
        if safeio.read_json(self.cfg.state_file.with_name("wartime.json")):
            return   # already offered once (answered or not): don't nag
        uk = self.cfg.lang == "uk"
        why = (f"Воєнний режим: світло може зникнути будь-якої миті, тож крок вгору вже після {self.WAR_HOLD} хв "
               f"стабільної напруги (зараз {self.cfg.charge_hold_minutes:g} хв). Ті самі пороги, ліміт "
               f"{self.ng(self.cfg.grid_limit_kw)} кВт лишається, вниз миттєво при просіданні." if uk else
               f"Wartime: the grid can drop any moment, so step up after {self.WAR_HOLD} min of steady voltage "
               f"(now {self.cfg.charge_hold_minutes:g} min). Same steps, the {self.cfg.grid_limit_kw:g} kW cap stays, "
               f"instant step-down on sag.")
        d = {"bands": self.cfg.charge_bands, "hold_minutes": self.WAR_HOLD, "gap_seconds": self.WAR_GAP,
             "current": self.cfg.charge_bands, "current_hold": self.cfg.charge_hold_minutes, "why": why,
             "kind": "wartime", "created_at": time.time()}
        safeio.write_json(self._suggestion_file(), d)
        safeio.write_json(self.cfg.state_file.with_name("wartime.json"), {"offered": time.time()})
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Так, швидше" if uk else "✅ Yes, faster", callback_data="war:yes"),
                                    InlineKeyboardButton("Ні" if uk else "No", callback_data="war:no")]])
        await self.notify_owners(context, "📐 <b>" + ("Швидший підйом зарядки?" if uk else "Faster charge ramp?")
                                 + "</b>\n" + html.escape(why), kb, silent=True, kind=None)

    async def on_wartime(self, update, context) -> None:
        q = update.callback_query
        if q.from_user.id not in self.state.owners:
            return await q.answer()
        await q.answer()
        await q.edit_message_reply_markup(None)
        sug = self.tune_suggestion()
        if q.data != "war:yes" or not sug or sug.get("kind") != "wartime":
            if q.data == "war:no":
                self._suggestion_file().unlink(missing_ok=True)
            return
        self.apply_bands(sug["bands"], sug["hold_minutes"], sug.get("gap_seconds"))
        await q.message.reply_html(self.t["tune_done"])

    def save_suggestion(self, res) -> dict:
        uk = self.cfg.lang == "uk"
        why = (f"За {res.days:.0f} дн: напруга зазвичай {res.p10:.0f}–{res.p90:.0f} В (медіана {res.p50:.0f} В)"
               if uk else f"Over {res.days:.0f} days: voltage usually {res.p10:.0f}–{res.p90:.0f} V (median {res.p50:.0f} V)")
        if res.early_drop:
            why += (f"; одразу після повернення світла просідає на ~{res.early_drop:.0f} В" if uk
                    else f"; it sags ~{res.early_drop:.0f} V right after power returns")
        d = {"bands": res.bands, "hold_minutes": res.hold_minutes, "current": self.cfg.charge_bands,
             "current_hold": self.cfg.charge_hold_minutes, "why": why, "created_at": time.time()}
        safeio.write_json(self._suggestion_file(), d)
        return d

    def apply_bands(self, bands: str, hold: int | None, gap: float | None = None) -> None:
        old_amps = self.ramp.amps_for(self.ramp.level)
        self.cfg.charge_bands = bands
        self.ramp.bands = self._ramp_bands(bands)
        lvl = 0                                      # keep today's current: the highest new step not above it
        for i, (_, a) in enumerate(self.ramp.bands, 1):
            if min(a, self.ramp.max_amps) <= old_amps:
                lvl = i
        self.ramp.level = min(lvl, len(self.ramp.bands))
        if hold:
            self.cfg.charge_hold_minutes = hold
            self.ramp.hold_seconds = self._step_hold(hold)
        if gap:
            self.ramp.min_gap_seconds = self._step_gap(gap)
        safeio.write_json(self._tuning_file, {"bands": bands, "hold": hold or self.cfg.charge_hold_minutes,
                                              "gap": gap or self.ramp.min_gap_seconds, "at": time.time()}, durable=True)
        self._suggestion_file().unlink(missing_ok=True)

    async def check_bands_request(self, context) -> None:
        """The menu bar app applies or dismisses a suggestion with charge_bands.request / charge_bands.dismiss."""
        await self.inbox_one(context, "charge_bands.dismiss")
        await self.inbox_one(context, "charge_bands.request")

    async def _h_bands_dismiss(self, context, text: str):
        sug = self.tune_suggestion()
        if not sug:
            return "ignored", "no suggestion"
        self._suggestion_file().unlink(missing_ok=True)
        self._dismissed_bands = sug["bands"]
        return "applied", None

    async def _h_bands(self, context, text: str):
        if not self.ramp:
            return "ignored", "charge control is off"
        want = text.strip()
        j = None
        try:
            j = json.loads(want) if want.startswith("{") else None
            if isinstance(j, dict):
                want = str(j.get("bands", "")).strip()
        except ValueError:
            pass
        if isinstance(j, dict) and j.get("manual") is True:
            # «Змінити вручну» in the Mac widget, confirmed there by the owner (user 2026-12-14)
            try:
                pairs = parse_bands(want)
                if not pairs:
                    raise ValueError("empty")
                if any(not 100 <= v <= 260 for v, _ in pairs):
                    raise ValueError("voltages must be 100-260 V")
            except Exception as e:
                return "failed", f"bad bands: {e}"
            cap = self.cfg.charge_max_amps
            want = ",".join(f"{v:g}:{min(max(int(a), 5), cap)}" for v, a in pairs)     # never 0 A
            hold = j.get("hold_minutes")
            try:
                hold = int(hold) if hold not in (None, "") else None
                if hold is not None and not 1 <= hold <= 120:
                    raise ValueError(hold)
            except (TypeError, ValueError):
                return "failed", "hold_minutes must be 1-120"
            old = {"CHARGE_BANDS": self.cfg.charge_bands, "CHARGE_HOLD_MINUTES": self.cfg.charge_hold_minutes}
            self.apply_bands(want, hold)
            self.record_change("bands", "widget", [{"key": "CHARGE_BANDS", "old": old["CHARGE_BANDS"], "new": want}]
                               + ([{"key": "CHARGE_HOLD_MINUTES", "old": old["CHARGE_HOLD_MINUTES"], "new": hold}] if hold else []),
                               None, revertable=False)
            log.info("Charge bands set by hand in the widget: %s (hold %s)", want, hold)
            await self.notify_owners(context, self.t["tune_done"] + "\n<code>" + html.escape(want) + "</code>", silent=True)
            return "applied", None
        sug = self.tune_suggestion()
        if not sug or want != sug["bands"]:      # only the exact suggestion the owner saw and confirmed
            log.warning("Ignored charge_bands.request %r: it is not the current suggestion", want[:80])
            return "ignored", "not the current suggestion"
        try:
            parse_bands(want)
        except Exception as e:
            return "failed", f"bad bands: {e}"
        self.apply_bands(want, sug.get("hold_minutes"), sug.get("gap_seconds"))
        log.info("Charge bands set from the menu bar: %s", want)
        await self.notify_owners(context, self.t["tune_done"] + "\n<code>" + html.escape(want) + "</code>")
        return "applied", None

    def explain_step(self, d: Decision) -> str:
        """One plain line on why charging changed, with the numbers (Ukrainian; English if LANG=en)."""
        uk = self.cfg.lang == "uk"
        r, v, a = self.ramp, d.voltage, d.amps
        hold = round(r.hold_seconds / 60) if r else 0
        if d.reason == "up" and r and d.level >= 1:
            thr = r.threshold(d.level)
            return (f"Напруга {v:.0f} В трималась ≥ {thr:.0f} В {hold} хв → піднімаю до {a} А" if uk else
                    f"Voltage {v:.0f} V held ≥ {thr:.0f} V for {hold} min → raising to {a} A")
        if d.reason == "sync":
            return (f"Встановлюю поточний крок: {a} А" if uk else f"Setting the current step: {a} A")
        if d.reason == "reset":
            return (f"Ви натиснули «почати спочатку» → {a} А, далі по 5 А з паузами" if uk else
                    f"You asked to start over → {a} A, then 5 A steps with pauses")
        if d.reason == "down" and r and r.floor_volts and v < r.floor_volts:
            tgt = f"{r.recover_target:.0f}" if r.recover_target else f"{v + r.recover_volts:.0f}"
            if r.hard_volts and v < r.hard_volts:
                return (f"Напруга різко впала до {v:.0f} В → одразу {a} А; далі вгору, коли буде ≥ {tgt} В" if uk else
                        f"Voltage fell sharply to {v:.0f} V → straight to {a} A; climbing again at ≥ {tgt} V")
            return (f"Під навантаженням напруга {v:.0f} В < {r.floor_volts:.0f} В → −5 А, до {a} А; "
                    f"чекаю, поки підніметься до {tgt} В" if uk else
                    f"Under load the voltage is {v:.0f} V < {r.floor_volts:.0f} V → −5 A to {a} A; "
                    f"waiting until it is back to {tgt} V")
        if d.reason == "down" and r:
            floor = r.threshold(d.level + 1) - r.down_margin if d.level + 1 <= len(r.bands) else v
            line = (f"Напруга впала до {v:.0f} В (нижче {floor:.0f} В) → знижую до {a} А" if uk else
                    f"Voltage fell to {v:.0f} V (below {floor:.0f} V) → lowering to {a} A")
            cap = r.capped()
            if cap is not None and cap >= d.level:
                hm = time.strftime("%H:%M", time.localtime(r.cap_until))
                line += (f"; це після мого кроку вгору, тож вище {r.amps_for(cap)} А не пробую до {hm}" if uk else
                         f"; my own step up caused it, so no more than {r.amps_for(cap)} A until {hm}")
            return line
        lim = f"{self.cfg.grid_limit_kw:g}"
        if d.reason == "limit":
            return (f"Будинок бере з мережі понад {lim} кВт → знижую до {a} А" if uk else
                    f"The house takes over {lim} kW from the grid → lowering to {a} A")
        if d.reason == "limit_up":
            return (f"Споживання впало, в межах {lim} кВт → повертаю {a} А" if uk else
                    f"Load dropped, within {lim} kW → back to {a} A")
        if d.reason == "bms":
            return (f"BMS батареї зараз дозволяє {a} А → не прошу більше" if uk else
                    f"The battery BMS allows {a} A now → not asking for more")
        if d.reason == "taper":
            soc = getattr(self, "_taper_soc", None)
            return (f"Батарея {soc or 90:.0f}%: біля повного заряджаю м'якше, до {a} А, щоб BMS не блокувала заряд" if uk else
                    f"Battery {soc or 90:.0f}%: gentler near full, up to {a} A, so the BMS doesn't block charging")
        if d.reason == "full":
            return (f"Батарея 100% → {a} А; знову підніматиму, коли заряд опуститься до {self.FULL_RESUME_SOC}%" if uk else
                    f"Battery at 100% → {a} A; climbing again once it is down to {self.FULL_RESUME_SOC}%")
        if d.reason == "trip":
            return (f"Інвертор сам від'єднався від мережі (напруга {v:.0f} В є) → {a} А, на два кроки нижче" if uk else
                    f"The inverter cut itself off the grid ({v:.0f} V present) → {a} A, two steps lower")
        if getattr(self, "_grid_bad", None) == "relay":
            return (f"Інвертор не під'єднаний до мережі → {a} А, щоб після підключення почати з малого" if uk else
                    f"The inverter is not connected to the grid → {a} A, to start low once it connects")
        return (f"Світла немає → {a} А, щоб після повернення почати повільно" if uk else
                f"Grid is off → {a} A, to start gently when it returns")

    def charge_status_line(self, v: float | None) -> str | None:
        """What the ramp is waiting for right now, e.g. 'Чекаю: ≥ 165 В ще 3 хв → 55 А'."""
        r = self.ramp
        hl = self.hold_live()
        if hl:
            return hl["text"]                          # F56 hold: nothing is sent until the alarm clears
        if not r or v is None or self.state.grid != "on":
            return None
        uk = self.cfg.lang == "uk"
        cur = r.amps_for(r.level)
        if getattr(self, "_full", False):
            return (f"Батарея повна: {cur} А, підніматиму з {self.FULL_RESUME_SOC}%" if uk else
                    f"Battery full: {cur} A, climbing again from {self.FULL_RESUME_SOC}%")
        if r.level >= len(r.bands):
            return f"Максимум: {cur} А" if uk else f"At the top step: {cur} A"
        if r.recover_target is not None and v < r.recover_target:
            return (f"Напруга просіла: тримаю {cur} А, поки не підніметься до {r.recover_target:.0f} В (зараз {v:.0f} В)"
                    if uk else f"Voltage dipped: holding {cur} A until it is back to {r.recover_target:.0f} V (now {v:.0f} V)")
        cap = r.capped()
        if cap is not None and r.level >= cap:
            hm = time.strftime("%H:%M", time.localtime(r.cap_until))
            return (f"Пауза до {hm}: тримаю {cur} А, бо більший струм просаджував напругу" if uk else
                    f"Paused until {hm}: holding {cur} A, a higher current pulled the voltage down")
        nxt, amps = r.threshold(r.level + 1), r.amps_for(r.level + 1)
        if v < nxt + r.up_margin:
            return (f"Напруга {v:.0f} В < {nxt:.0f} В: тримаю {cur} А" if uk else
                    f"Voltage {v:.0f} V < {nxt:.0f} V: holding {cur} A")
        now = time.time()
        held_from = now
        for ts, sv in reversed(r.samples):
            if sv < nxt + r.up_margin or ts < r.changed_at:
                break
            held_from = ts
        left = max(0, r.hold_seconds - (now - held_from), r.min_gap_seconds - (now - r.changed_at))
        mins = max(1, round(left / 60))
        return (f"Чекаю: напруга ≥ {nxt + r.up_margin:.0f} В ще {mins} хв → {amps} А" if uk else
                f"Waiting: voltage ≥ {nxt + r.up_margin:.0f} V for {mins} more min → {amps} A")

    async def apply_charge(self, context, d: Decision) -> None:
        t = self.t
        why = {"up": t["ch_up"], "down": t["ch_down"], "limit": t["ch_limit_down"],
               "limit_up": t["ch_limit_up"], "reset": t["ch_up"], "sync": t["ch_up"],
               "trip": "інвертор сам від'єднався від мережі" if self.cfg.lang == "uk" else "the inverter cut itself off the grid",
               "full": "батарея повна" if self.cfg.lang == "uk" else "battery full",
               "taper": "біля повного заряду м'якше" if self.cfg.lang == "uk" else "gentler near full",
               "bms": "так дозволяє BMS батареї" if self.cfg.lang == "uk" else "the battery BMS allows that",
               }.get(d.reason, t["ch_outage"])
        if d.reason in ("limit", "limit_up"):
            why = why.format(kw=f"{self.cfg.grid_limit_kw:g}")
        floor = max(5, int(self.cfg.charge_min_amps or 0))
        if d.amps < floor:                                  # never 0 A (user, 2026-12-13): 5 A is the lowest
            d = Decision(d.level, floor, d.reason, d.voltage)
        explain = self.explain_step(d)
        self._applied_amps, self._applied_at = d.amps, time.time()
        a = self.fmt_amps(d.amps)
        log.info("Charge ramp -> level %s, %s A (%s, %.1f V) [%s]", d.level, d.amps, d.reason, d.voltage, self.cfg.charge_mode)
        self._last_decision = {"at": time.time(), "amps": d.amps, "level": d.level, "reason": d.reason,
                               "voltage": d.voltage, "mode": self.cfg.charge_mode, "text": explain}
        # small in-between steps go quietly (live view + log); a band reached, a limit or an outage is told
        tell = not (self.cfg.charge_step_amps > 0 and d.reason in ("up", "down") and d.amps not in self._band_amps()
                    and not (d.reason == "down" and d.level == 0))      # back to the start is always told
        if not self.cfg.charge_step_notices:
            tell = False          # steps show in the Mini App / menu bar / log; Telegram only for problems
        if self.cfg.charge_mode != "on":
            if not tell:
                return
            return await self.notify_owners(context, t["ch_test"].format(a=a, v=self.fmt_v(d.voltage), why=why)
                                            + f"\n<i>{html.escape(explain)}</i>", routine=True)
        try:
            sn = await self.ensure_sn()
            await self.backup_settings()
            if self.cfg.charge_setting == "max":
                # the owner's choice (22:47): the ramp sets the battery's Max A Charge, the limit the inverter obeys
                # a read-back of the previous value still running must stop now, not after this order (~6 s): it
                # would read the new value and "resend" the old one (server log 2026-12-18 10:42: 10 A sent, then
                # reverted to 5 A by the read-back of the earlier 5 A order)
                self._verify_seq = getattr(self, "_verify_seq", 0) + 1
                res = await self.deye.set_battery_param(sn, "MAX_CHARGE_CURRENT", int(d.amps))
                try:                      # keep the grid charge current in step, so it never caps lower
                    await self.deye.set_grid_charge(sn, d.amps)
                except Exception as e2:
                    log.warning("Grid charge current alongside max: %s", e2)
            else:
                res = await self.deye.set_grid_charge(sn, d.amps)
        except OrderHeld as e:
            # not sent: F56 hold, standby or the step hold. Keep what the inverter really has (the policy knows
            # the last value sent); unknown -> the next reading syncs again
            self._applied_amps = self.steps.last.get("MAX_CHARGE_CURRENT") if self.cfg.charge_setting == "max" else None
            log.info("Charge current %s A not sent: %s", d.amps, e)
            return
        except Exception as e:
            log.warning("Set charge current failed: %s", e)
            self.ramp.level = max(0, d.level - 1) if d.reason == "up" else d.level
            self._applied_amps = None          # unknown now: the next reading sends the current again
            self._set_fails = getattr(self, "_set_fails", 0) + 1
            # tell once, then every 10th failure; a Deye Cloud outage only from the 10th (it's theirs, it passes)
            if (self._set_fails == 1 and not isinstance(e, DeyeUpstreamError)) or self._set_fails % 10 == 0:
                await self.notify_owners(context, t["ch_fail"].format(a=a, e=html.escape(str(e))))
            return
        self._set_fails = 0
        sent = res.get("sent_value") if isinstance(res, dict) else None
        if sent is not None and int(sent) != int(d.amps):   # the step policy lowered it (+5 A per step)
            d = Decision(d.level, int(sent), d.reason, d.voltage)
            self._applied_amps = int(sent)
            self._sync_level(int(sent))
            if self._last_decision:
                self._last_decision["amps"] = int(sent)
        self._note_own_write(int(d.amps))
        self.note_climb(int(d.amps), time.time())
        log.info("Set %s %s A -> %s", "Max A Charge" if self.cfg.charge_setting == "max" else "grid charge", d.amps, res)
        if self.cfg.charge_setting == "max" and getattr(context, "application", None):
            self._verify_seq = getattr(self, "_verify_seq", 0) + 1
            context.application.create_task(self.verify_max(context, int(d.amps), self._verify_seq))
        if not tell:
            if not self._confirmed_once and self.cfg.charge_setting != "max":
                context.application.create_task(self.confirm_order(context, res, a))
            return
        await self.notify_owners(context, t["ch_live"].format(a=a, v=self.fmt_v(d.voltage), why=why)
                                 + f"\n<i>{html.escape(explain)}</i>", self.restore_kb(),
                                 routine=self._confirmed_once)
        if not self._confirmed_once:
            context.application.create_task(self.confirm_order(context, res, a))

    VERIFY_DELAYS = (60, 60, 120)         # seconds: Deye's read-back lags 20-60 s, so don't resend sooner

    OWN_WRITE_MEMORY = 1800

    def _note_own_write(self, amps: int) -> None:
        w = getattr(self, "_own_writes", None) or []
        now = time.time()
        self._own_writes = [x for x in w if now - x[0] < self.OWN_WRITE_MEMORY][-30:] + [(now, int(amps))]

    def _own_recent_writes(self) -> set:
        now = time.time()
        return {a for t, a in (getattr(self, "_own_writes", None) or []) if now - t < self.OWN_WRITE_MEMORY}

    def cancel_read_back(self, why: str) -> None:
        """B1 (2026-12-17): a pause or a restore drops any pending Max A read-back, so it can't resend the bot's
        value over the owner's settings (seen 19:38:52 and 20:44:18 on Dec 16)."""
        pending = getattr(self, "_verify_pending", None)
        self._verify_seq = getattr(self, "_verify_seq", 0) + 1
        self._verify_pending = None
        if pending is not None:
            log.info("Max A read-back of %s A dropped: %s", pending, why)

    def _read_back(self, context, amps: int) -> None:
        """Every Max A Charge we send is read back from the inverter (and resent if it did not land), so a lost
        order can't look like the owner's manual change later."""
        if getattr(context, "application", None) is None:
            return
        self._verify_seq = getattr(self, "_verify_seq", 0) + 1
        context.application.create_task(self.verify_max(context, int(amps), self._verify_seq))

    def _verify_alive(self, seq: int) -> bool:
        """The read-back still matters: no newer order, no pause/restore since, the bot still steers, no F56 hold."""
        return seq == getattr(self, "_verify_seq", 0) and self.cfg.charge_mode == "on" and not self.hold_reason()

    async def verify_max(self, context, amps: int, seq: int) -> None:
        """Read Max A Charge back from the inverter; send it again if it did not land; tell the owner if it never does.
        Never resends once the bot is paused or the owner's settings were restored (B1)."""
        with order_source("readback"):
            await self._verify_max(context, amps, seq)

    async def _verify_max(self, context, amps: int, seq: int) -> None:
        sn = None
        self._verify_pending = amps
        for i, delay in enumerate(self.VERIFY_DELAYS):
            await asyncio.sleep(delay * self._verify_scale)
            if not self._verify_alive(seq):
                if self.cfg.charge_mode != "on" and seq == getattr(self, "_verify_seq", 0):
                    log.info("Max A read-back of %s A dropped: charge control is %s", amps, self.cfg.charge_mode)
                    self._verify_pending = None
                return                                  # a newer change is on its way, or the bot stopped steering
            try:
                sn = sn or await self.ensure_sn()
                cur = (await self.deye.read_battery(sn)).get("maxChargeCurrent")
            except Exception as e:
                log.warning("Max A Charge read-back failed: %s", e)
                continue
            if not self._verify_alive(seq):
                return                                  # the ramp moved on meanwhile, or a pause/restore came in
            if cur is not None and int(cur) == amps:
                log.info("Max A Charge verified: %s A on the inverter", cur)
                self._max_verified = {"amps": amps, "at": time.time(), "ok": True}
                self._verify_pending = None
                return
            log.warning("Max A Charge is %s A, expected %s A: sending again (%d)", cur, amps, i + 1)
            if not self._verify_alive(seq):
                return
            try:
                await self.deye.set_battery_param(sn, "MAX_CHARGE_CURRENT", amps)
            except Exception as e:
                log.warning("Resend Max A Charge failed: %s", e)
        if not self._verify_alive(seq):
            return
        self._verify_pending = None
        self._max_verified = {"amps": amps, "at": time.time(), "ok": False}
        self._applied_amps = None                       # the next reading tries again
        await self.notify_owners(context, ("⚠️ Інвертор не прийняв ліміт заряду {a} А (перевірив 3 рази). Спробую ще." if
                                           self.cfg.lang == "uk" else
                                           "⚠️ The inverter did not take Max A Charge = {a} A (checked 3 times). Will retry.")
                                 .format(a=amps))

    async def confirm_order(self, context, res: dict, what: str) -> None:
        """Check with Deye that a control command really reached the inverter."""
        data = res.get("data") if isinstance(res.get("data"), dict) else {}
        oid = res.get("orderId") or data.get("orderId")
        if not oid:
            return await self.notify_owners(context, self.t["ch_sent_noid"].format(a=what))
        status = None
        for _ in range(12):
            await asyncio.sleep(self._order_wait)
            try:
                st = await self.deye.order_status(oid)
            except Exception as e:
                log.warning("Order %s status failed: %s", oid, e)
                continue
            status = st.get("status")
            log.info("Order %s status %s", oid, st)
            if status == ORDER_DONE or status in ORDER_FAILED:
                break
        if status == ORDER_DONE:
            self._confirmed_once = True
            await self.notify_owners(context, self.t["ch_confirmed"].format(a=what))
        else:
            await self.notify_owners(context, self.t["ch_unconfirmed"].format(a=what, s=status))

    async def backup_settings(self) -> None:
        """Save the inverter's own charge settings once, before the first real change."""
        if self._backup_file.exists():
            return
        sn = await self.ensure_sn()
        snap = {"saved_at": time.time(), "device_sn": sn}
        for name, fn in (("battery", self.deye.read_battery), ("system", self.deye.read_system), ("tou", self.deye.read_tou)):
            try:
                snap[name] = await fn(sn)
            except Exception as e:
                snap[name] = {"error": str(e)}
        safeio.write_json(self._backup_file, snap, durable=True, indent=1)
        log.info("Saved inverter charge settings to %s", self._backup_file)

    def _backup_value(self, section: str, key: str):
        try:
            return json.loads(self._backup_file.read_text()).get(section, {}).get(key)
        except (OSError, ValueError, AttributeError):
            return None

    async def ensure_max_current(self, context) -> None:
        """The battery's max charge current must allow the top band (the owner approved raising it)."""
        self._max_checked = True
        if self.cfg.charge_setting == "max":
            return                        # the ramp itself drives Max A Charge
        try:
            sn = await self.ensure_sn()
            cur = (await self.deye.read_battery(sn)).get("maxChargeCurrent")
            want = int(self.cfg.charge_max_amps)
            if cur is None or int(cur) >= want:
                return
            # 2026-12-17: an owner-visible setting is never raised by the bot itself: tell, change nothing
            log.info("Max charge current %s A is under the top band %s A: told the owner, nothing written", cur, want)
            uk = self.cfg.lang == "uk"
            await self.notify_owners(context, (f"Ліміт заряду на інверторі {cur} А, нижче за верхній крок бота {want} А. "
                                               f"Я нічого не змінював." if uk else
                                               f"Max A Charge on the inverter is {cur} A, under the bot's top step {want} A. "
                                               f"I changed nothing."), kind=None)
        except Exception as e:
            log.warning("Could not raise max charge current: %s", e)
            await self.notify_owners(context, self.t["ch_fail"].format(a=f"max {self.cfg.charge_max_amps} A", e=html.escape(str(e))))

    def _backup_grid_amps(self) -> tuple[bool | None, int | None]:
        """(grid charge on?, grid charge amps) from the saved settings, where Deye reported them."""
        try:
            snap = json.loads(self._backup_file.read_text())
        except (OSError, ValueError):
            return None, None
        on, amps = None, None
        def walk(o):
            nonlocal on, amps
            if isinstance(o, dict):
                for k, v in o.items():
                    kl = k.lower()
                    if "gridcharge" in kl.replace("_", "") and ("amp" in kl or "current" in kl) and isinstance(v, (int, float)):
                        amps = int(v)
                    elif kl.replace("_", "") in ("gridcharge", "gridchargeaction", "gridchargeenable") and v is not None:
                        on = str(v).lower() in ("1", "true", "on", "enable", "enabled")
                    else:
                        walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(snap)
        if amps is None and os.getenv("CHARGE_RESTORE_AMPS", "").strip().isdigit():
            amps = int(os.getenv("CHARGE_RESTORE_AMPS").strip())  # Deye does not report it on every model
        return on, amps

    # ---- the pause, made visible (owner 2026-12-18: restore was pressed 4 times in 25 min and auto stayed paused) ---
    PAUSE_REMIND_S = 30 * 60

    def restore_question(self) -> str:
        """The confirmation for «Повернути мої налаштування», with what it will actually write."""
        uk = self.cfg.lang == "uk"
        amps = self._backup_value("battery", "maxChargeCurrent")
        on, gc = self._backup_grid_amps()
        bits = []
        if amps is not None:
            bits.append(f"{int(amps)} А" if uk else f"{int(amps)} A")
        if gc is not None:
            bits.append((f"мережу {int(gc)} А" if uk else f"grid {int(gc)} A"))
        what = " / ".join(bits) if bits else ("збережені налаштування" if uk else "the saved settings")
        return (f"Це призупинить авто-зарядку і поверне {what}. Продовжити?" if uk else
                f"This pauses automatic charging and puts back {what}. Continue?")

    def pause_live(self) -> dict | None:
        """Auto charging paused: since when, why, and the one-tap resume (owner only). None when not paused."""
        if not getattr(self, "_live_mode", False) or self.cfg.charge_mode == "on":
            return None
        p = safeio.read_json(self._pause_file, None) or {}
        uk = self.cfg.lang == "uk"
        why = p.get("why") or "manual"
        label = {"restore": ("відновлення налаштувань" if uk else "settings restored"),
                 "pause1h": ("пауза на 1 год" if uk else "1 h pause")}.get(why, "ручна пауза" if uk else "manual pause")
        since = p.get("paused_at")
        when = self.clock(since) if since else "?"
        text = (f"⏸ Авто-зарядка на паузі з {when} ({label})" if uk else f"⏸ Auto charging paused since {when} ({label})")
        if p.get("resume_at"):
            text += (f", сама відновиться о {self.clock(p['resume_at'])}" if uk else f", resumes at {self.clock(p['resume_at'])}")
        return {"paused": True, "since": since, "why": why, "source": p.get("source"), "resume_at": p.get("resume_at"),
                "text": text}

    def resume_kb(self):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        uk = self.cfg.lang == "uk"
        return InlineKeyboardMarkup([[InlineKeyboardButton("▶ Відновити авто-зарядку" if uk else "▶ Resume auto charging",
                                                           callback_data="autoresume")]])

    def resume_auto(self, source: str) -> str:
        """Owner's one-tap resume: auto on again through the normal safe path (the next reading starts at 5 A and
        climbs +5 A after each stable hold: safety_tick resets the ramp on the off -> on edge)."""
        if not self._live_mode:
            return self.t["auto_not_live"]
        was = self.cfg.charge_mode
        self._pause_file.unlink(missing_ok=True)
        self.cfg.charge_mode = "on"
        self._limit_applied = False
        if was != "on":
            self.control_action("auto_on", source, [{"key": "AUTO", "old": False, "new": True}])
        self._pause_reminded = None
        self.write_live()
        return self.t["auto_on"] + (" Почну з 5 А, далі +5 А після стабільної паузи." if self.cfg.lang == "uk"
                                    else " Starting at 5 A, then +5 A after each stable hold.")

    async def on_autoresume(self, update, context) -> None:
        q = update.callback_query
        uid = update.effective_user.id if update.effective_user else None
        if uid not in self.state.owners:
            return await q.answer(self.t["restore_owner_only"], show_alert=True)
        await q.answer()
        await q.edit_message_text(html.escape(self.resume_auto("telegram")), parse_mode="HTML")

    async def pause_reminder_tick(self, context, b, grid_on: bool) -> None:
        """Auto paused 30 min while the grid is on and the battery is under 90 %: one note per pause, with ▶."""
        pl = self.pause_live()
        if not pl or pl.get("resume_at") or not grid_on or b.soc is None or b.soc >= 90:
            return
        since = pl.get("since")
        if not since or time.time() - since < self.PAUSE_REMIND_S or getattr(self, "_pause_reminded", None) == since:
            return
        self._pause_reminded = since
        uk = self.cfg.lang == "uk"
        text = pl["text"] + (f". Мережа є, батарея {b.soc:.0f} %: бот не заряджає сам, поки пауза." if uk else
                             f". The grid is on, battery {b.soc:.0f}%: the bot isn't steering while paused.")
        await self.notify_owners(context, html.escape(text), kind=None, markup=self.resume_kb())

    async def restore_settings(self, source: str = "telegram") -> str:
        """Stop real changes and put back the settings saved before the first one. source: who asked (widget,
        miniapp, telegram, hub, watchdog): logged with every order (B2)."""
        with order_source(source):
            if source in REQUEST_SOURCES:              # the owner's own restore still works during the F56 hold
                with control_log.allow_during_hold():
                    return await self._restore_settings(source)
            return await self._restore_settings(source)

    async def _restore_settings(self, source: str) -> str:
        t = self.t
        was = self.cfg.charge_mode
        self.cfg.charge_mode = "test"
        self.cancel_read_back(f"restore by {source}")          # B1: nothing may resend over the restore
        self._restored_at = time.time()
        safeio.write_json(self._pause_file, {"paused_at": time.time(), "why": "restore", "source": source})
        self.charge_now_refresh("restore")
        sn = await self.ensure_sn()
        on, amps = self._backup_grid_amps()
        done = []
        old_max = self._backup_value("battery", "maxChargeCurrent")
        self.control_action("restore", source, [{"key": "AUTO", "old": was == "on", "new": False},
                                                {"key": "MAX_CHARGE_CURRENT", "old": self._applied_amps,
                                                 "new": int(old_max) if old_max is not None else None}])
        snap = await self.backup_before_change("restore")       # snapshot before the owner's restore (2026-12-17)
        uk = self.cfg.lang == "uk"
        climb, frm = {}, {}

        async def amps_order(key: str, target: int, send) -> str:
            """Owner 2026-12-17: never jump. A lower value goes out at once; a higher one climbs from the 5 A start
            in checked +5 A steps (restore_climb_tick), and the bot stays paused."""
            frm[key] = self.steps.last.get(charge_safety.StepPolicy.norm(key))
            try:
                res = await send(target)
            except OrderHeld as e:
                climb[key] = target
                return (f"{key}: {target} А поступово, кроками по 5 А ({e})" if uk else
                        f"{key}: {target} A step by step, 5 A at a time ({e})")
            got = res.get("sent_value") if isinstance(res, dict) else None
            if got is not None and int(got) < int(target):
                climb[key] = target
                return (f"{key}: зараз {got} А, далі до {target} А кроками по 5 А зі стабільною паузою" if uk else
                        f"{key}: {got} A now, then up to {target} A in checked 5 A steps")
            return ""

        try:
            if old_max is not None:                    # the ramp drives Max A Charge: always put the original back
                note = await amps_order("MAX_CHARGE_CURRENT", int(old_max),
                                        lambda a: self.deye.set_battery_param(sn, "MAX_CHARGE_CURRENT", int(a)))
                done.append(note or t["auto_max"].format(a=int(old_max)))
            await self.deye.set_peak_shaving(sn, None)  # always "off" (the bot never turns it on by itself)
            done.append(t["auto_peak_off"])
            if on is False:
                await self.deye.set_grid_charge(sn, 0, allow_off=True)   # only the owner's own saved "off"
                done.append(t["auto_gc_off"])
            elif amps:
                note = await amps_order("GRID_CHARGE_AMPS", int(amps), lambda a: self.deye.set_grid_charge(sn, int(a)))
                done.append(note or t["auto_gc_amps"].format(a=amps))
            else:
                done.append(t["auto_gc_unknown"])
        except Exception as e:
            done.append(t["ch_fail"].format(a="restore", e=html.escape(str(e))))
        if climb:
            self._climb = {"targets": climb, "from": frm, "source": source, "started": time.time(), "snap": snap}
        try:                                           # read back and record what the inverter has now
            self._restore_readback = {"at": time.time(), "battery": (await self.read_config()).get("battery")}
        except Exception as e:
            log.info("Restore read-back: %s", e)
        log.info("Restored settings, auto charge paused: %s", done)
        return t["auto_off"] + "\n" + "\n".join(done) + "\n" + t["auto_resume_hint"]

    def restore_kb(self):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(self.ramp_reset_label(), callback_data="ramp_reset")],
            [InlineKeyboardButton("⚡ Зарядити зараз…" if self.cfg.lang == "uk" else "⚡ Charge now…", callback_data="cn:menu"),
             InlineKeyboardButton("🎛 Пресети…" if self.cfg.lang == "uk" else "🎛 Presets…", callback_data="cp:menu")],
            [InlineKeyboardButton(self.t["restore_btn"], callback_data="restore?")]])

    def ramp_reset_label(self) -> str:
        a = self.ramp.amps_for(0) if self.ramp else self.cfg.charge_min_amps
        return f"🔁 Почати зарядку з {a} А" if self.cfg.lang == "uk" else f"🔁 Restart charging from {a} A"

    async def reset_ramp(self, context, source: str = "telegram") -> str:
        """Owner's button: forget the climb and start again from CHARGE_MIN_AMPS, 5 A steps up from there."""
        with order_source(source):
            return await self._reset_ramp(context, source)

    RESET_DEDUP_S = 90        # repeated taps within this time send no new order (Dec 16: five 5 A orders in a minute)

    async def _reset_ramp(self, context, source: str) -> str:
        uk = self.cfg.lang == "uk"
        if not self.ramp:
            return "Автокерування зарядкою вимкнене" if uk else "Charge control is off"
        now = time.time()
        a0 = self.ramp.amps_for(0)
        last = getattr(self, "_ramp_reset_at", 0.0)
        repeat = now - last < self.RESET_DEDUP_S and self._applied_amps == a0
        self._ramp_reset_at = now
        gl = self.cfg.charge_strategy == "grid_limit" and self.cfg.charge_mode == "on"
        hold_s = max(5.0, float(self.cfg.charge_hold_minutes or 5)) * 60
        if gl:
            # B3: in grid-limit mode the fixed Max A rule must not undo this on the next tick: hold the start value
            # for one pause window, then the grid limit (it guards the grid draw in this mode) takes over again
            g = self._gl_state()
            g["hold"] = {"amps": a0, "until": now + hold_s, "source": source}
        self.control_action("ramp_reset", source, [{"key": "CHARGE_RAMP", "old": self._applied_amps, "new": a0}],
                            ("repeat tap: no new order; " if repeat else "")
                            + (f"grid-limit hold {int(hold_s / 60)} min" if gl else ""))
        r = self.ramp
        r.level, r.changed_at = 0, time.time()
        r.samples.clear()
        r._probe = None
        r.recover_target = None
        r.cap_level, r.cap_until = None, 0.0           # a fresh start: no pause from earlier dips
        r.dirty = True
        safeio.write_json(self._ramp_mem_file, r.state())
        a = r.amps_for(0)
        log.info("Charge ramp reset by the owner -> %s A", a)
        if self.state.grid != "on":
            return (f"Добре. Світла зараз немає: коли з'явиться, почну з {a} А і піднімусь по 5 А" if uk else
                    f"OK. The grid is off now: when it is back I start at {a} A and climb 5 A at a time")
        v = 0.0
        if self._cache:
            vs = grid_voltages(self._cache[1], self.cfg.voltage_keys)
            v = max(vs.values()) if vs else 0.0
        if repeat:                                     # Dec 16: five taps = five 5 A orders; one is enough
            return (f"Вже почав з {a} А {int(now - last)} с тому: нову команду не надсилаю" if uk else
                    f"Already started from {a} A {int(now - last)} s ago: no new order sent")
        await self.apply_charge(context, Decision(0, a, "reset", v))
        if gl:
            mins = int(hold_s / 60)
            return (f"Почав спочатку: {a} А на {mins} хв, далі зарядку знову веде ліміт мережі "
                    f"({self.ng(self._gl_state()['kw'])} кВт)" if uk else
                    f"Started over: {a} A for {mins} min, then the grid limit leads again ({self._gl_state()['kw']:g} kW)")
        return (f"Почав спочатку: {a} А, далі по 5 А з паузами" if uk else
                f"Started over: {a} A, then 5 A steps with pauses")

    async def on_ramp_reset(self, update, context) -> None:
        q = update.callback_query
        uid = update.effective_user.id if update.effective_user else None
        if uid not in self.state.owners:
            return await q.answer(self.t["restore_owner_only"], show_alert=True)
        await q.answer()
        msg = await self.reset_ramp(context, "telegram")
        await update.effective_message.reply_html(html.escape(msg))

    async def cmd_ramp_reset(self, update, context) -> None:
        uid = update.effective_user.id if update.effective_user else None
        if uid not in self.state.owners and update.effective_chat.id not in self.state.owners:
            return await self.deny(update)
        await update.effective_message.reply_html(html.escape(await self.reset_ramp(context, "telegram")))

    # ---- widget settings (settings.json schema + settings.request) ----------------------
    def write_settings_json(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - getattr(self, "_settings_written", 0) < 60:
            return
        self._settings_written = now
        try:
            d = settings.schema(self)
            d["last_result"] = getattr(self, "_settings_result", None)
            safeio.write_json(self.cfg.state_file.with_name("settings.json"), d)
        except Exception as e:
            log.warning("settings.json not written: %s", e)

    def rebuild_ramp(self) -> None:
        """New charge rules, same learning and (as near as possible) the same current."""
        old = self.ramp
        if not old:
            return
        amps = old.amps_for(old.level)
        r = self._build_ramp()
        r.load_state(old.state())
        r.level = max([i for i in range(len(r.bands) + 1) if r.amps_for(i) <= amps] or [0])
        r.changed_at, r.samples = old.changed_at, old.samples
        self.ramp = r
        self._precharge = None
        safeio.write_json(self._ramp_mem_file, r.state())

    RAMP_KEYS = {"CHARGE_UP_VOLTS", "CHARGE_FLOOR_VOLTS", "CHARGE_HARD_VOLTS", "CHARGE_MIN_AMPS", "CHARGE_STEP_AMPS",
                 "CHARGE_MAX_AMPS", "CHARGE_HOLD_MINUTES"}

    async def check_settings_request(self, context) -> None:
        """The Mac widget writes settings.request {"id", "changes": {key: value}}; owner-only by nature (a file
        on the owner's Mac or server). Validate all, apply all or nothing, save, report silently."""
        await self.inbox_one(context, "settings.request")
        self.write_settings_json()

    async def _h_settings(self, context, text: str):
        try:
            body = json.loads(text)
        except ValueError:
            body = None
        changes = body.get("changes") if isinstance(body, dict) else None
        res = await self.apply_settings(context, changes, source=_req_source(text, "widget"))
        return ("applied" if res["ok"] else "failed"), res.get("error")

    async def apply_settings(self, context, changes, source: str = "widget") -> dict:
        uk = self.cfg.lang == "uk"
        res = {"ok": False, "error": None, "at": time.time(), "changed": []}
        try:
            if not isinstance(changes, dict) or not changes:
                raise ValueError("no changes")
            clean, notify = {}, {}
            for k, v in changes.items():
                if k.startswith("notify."):
                    notify[k[7:]] = bool(v)
                    continue
                try:
                    clean[k] = settings.validate(k, v)
                except ValueError as e:
                    raise ValueError(f"{k}: {e}")
            merged = {k: settings.current(self, k) for k in self.RAMP_KEYS}
            merged.update({k: v for k, v in clean.items() if k in self.RAMP_KEYS})
            settings.check_combo(merged)
            if clean.get("GRID_PRESET_KW"):
                top = float(clean.get("GRID_LIMIT_KW", self.cfg.grid_limit_kw) or 0)
                if top and clean["GRID_PRESET_KW"] > top:
                    raise ValueError(f"GRID_PRESET_KW: must not be above the grid draw limit ({top:g} kW)")
            snap = None
            if any(k in self.RAMP_KEYS or k in ("GRID_LIMIT_KW", "AUTO", "BMS_NUDGE")
                   or settings._item(k)[6].get("affects_inverter") for k in clean):
                snap = await self.backup_before_change("settings")   # user: back up before any change
            owner = next(iter(sorted(c for c in self.state.owners if c > 0)), None)
            lines, restart = [], False
            for k, v in clean.items():
                old = settings.current(self, k)
                if old == v:
                    continue
                if k == "AUTO":
                    if not self._live_mode:
                        raise ValueError("AUTO: real charge control was never switched on")
                    if v:
                        self._pause_file.unlink(missing_ok=True)
                        self.cfg.charge_mode, self._limit_applied = "on", False
                        self.control_action("auto_on", source, [{"key": "AUTO", "old": False, "new": True}])
                    else:
                        await self.pause_control(context, source if source in REQUEST_SOURCES else "owner")
                else:
                    settings.set_cfg(self.cfg, k, v)
                    restart = restart or bool(settings._item(k)[6].get("restart"))
                if k in ("GRID_LIMIT_KW", "GRID_PRESET_KW"):
                    self._limit_applied = False
                res["changed"].append({"key": k, "old": old, "new": v})
                lines.append(f"• {settings._item(k)[4 if uk else 5]}: {old} → {v}")
            for kind, on in notify.items():
                if owner is not None and self.wants(owner, kind) != on:
                    self.set_notify(owner, kind, on)
                    res["changed"].append({"key": "notify." + kind, "old": not on, "new": on})
                    lines.append(f"• {kind}: {'увімк' if on else 'вимк'}" if uk else f"• {kind}: {'on' if on else 'off'}")
            saved = safeio.read_json(settings.override_path(self.cfg), {}) or {}
            saved.update({c["key"]: c["new"] for c in res["changed"] if not c["key"].startswith("notify.") and c["key"] != "AUTO"})
            safeio.write_json(settings.override_path(self.cfg), saved)
            if any(c["key"] in self.RAMP_KEYS for c in res["changed"]):
                self.rebuild_ramp()
                self._applied_amps = None          # the next reading sends the (possibly capped) current again
            res["ok"] = True
            log.info("Settings changed from the %s: %s", source, res["changed"])
            hist = [c for c in res["changed"] if not c["key"].startswith("notify.")]
            self.clear_settings_suggestion({c["key"]: c["new"] for c in res["changed"]} | dict(clean))
            if hist:
                self.record_change("settings", source, hist, snap, revertable=source != "revert")
            if lines:
                await self.notify_owners(context, ("⚙️ Налаштування змінено:\n" if uk else "⚙️ Settings changed:\n")
                                         + html.escape("\n".join(lines))
                                         + (("\n<i>Перезапускаюсь, щоб застосувати.</i>" if uk else "\n<i>Restarting to apply.</i>")
                                            if restart else ""), silent=True, kind=None)
            self._settings_result = res
            self.write_settings_json(force=True)
            self.write_live()
            if restart and getattr(context, "application", None) is not None:
                log.info("Restarting to apply time settings")
                context.application.stop_running()
            return res
        except ValueError as e:
            res["error"] = str(e)
            log.warning("Settings request refused: %s", e)
        self._settings_result = res
        self.write_settings_json(force=True)
        return res

    async def check_ramp_reset_request(self, context) -> None:
        """The menu bar app restarts the climb by creating charge_ramp_reset.request next to state.json."""
        await self.inbox_one(context, "charge_ramp_reset.request")

    async def _h_nudge(self, context, text: str):
        r = self._cache[1] if self._cache else await self.fetch()
        msg = await self.start_nudge(context, battery_info(r, self.cfg).soc or 0, "request")
        if not getattr(self, "_nudge", None):
            return "ignored", msg
        await self.notify_owners(context, html.escape(msg), silent=True)
        return "applied", None

    async def _h_ramp_reset(self, context, text: str):
        await self.notify_owners(context, "🔁 " + html.escape(await self.reset_ramp(context, _req_source(text, "widget"))),
                                 silent=True, kind=None)
        return "applied", None

    # ---- request inbox: ids, no duplicates, survives restarts, one at a time -------------
    INBOX = ("charge_restore.request", "charge_bands.dismiss", "charge_bands.request",
             "charge_ramp_reset.request", "settings.request", "bms_nudge.request", "settings_revert.request", "charge_pause.request",
             "charge_now.request", "charge_now_cancel.request", "peak_test.request", "preset.request")

    async def inbox_one(self, context, name: str) -> None:
        if not hasattr(self, "inbox"):
            self.inbox = Inbox(self.cfg.state_file.parent)
        got = self.inbox.take(name)
        if not got:
            return
        rid, text = got
        handler = {"charge_restore.request": self._h_restore, "charge_bands.dismiss": self._h_bands_dismiss,
                   "charge_bands.request": self._h_bands, "charge_ramp_reset.request": self._h_ramp_reset,
                   "settings.request": self._h_settings, "bms_nudge.request": self._h_nudge,
                   "settings_revert.request": self._h_revert,
                   "charge_pause.request": self._h_pause,
                   "charge_now.request": self._h_charge_now, "charge_now_cancel.request": self._h_charge_now_cancel,
                   "peak_test.request": self._h_peak_test, "preset.request": self._h_preset}[name]
        try:
            status, err = await handler(context, text)
        except Exception as e:
            log.exception("Request %s (%s) failed", name, rid)
            status, err = "failed", str(e)
        self.inbox.done(rid, name, status, err)
        log.info("Request %s %s: %s%s", name, rid, status, f" ({err})" if err else "")

    async def run_inbox(self, context) -> None:
        for name in self.INBOX:
            await self.inbox_one(context, name)

    async def on_restore(self, update, context) -> None:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        q = update.callback_query
        uid = update.effective_user.id if update.effective_user else None
        if uid not in self.state.owners:
            return await q.answer(self.t["restore_owner_only"], show_alert=True)
        await q.answer()
        t = self.t
        if q.data == "restore?":
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(t["restore_yes"], callback_data="restore!"),
                                        InlineKeyboardButton(t["restore_no"], callback_data="restore_no")]])
            return await q.message.reply_html(html.escape(self.restore_question()), reply_markup=kb)
        if q.data == "restore_no":
            return await q.edit_message_text(t["restore_cancel"])
        if not self._live_mode or self.cfg.charge_mode != "on":
            return await q.edit_message_text(t["auto_state_off"], parse_mode="HTML")
        await q.edit_message_text(await self.restore_settings("telegram"), parse_mode="HTML")

    # ---- one-tap actions under alerts (user 2026-12-14) --------------------------------------------
    def action_kb(self):
        """Buttons under a charging alert: put my settings back / stop steering for an hour."""
        if not (self._live_mode and self.cfg.charge_mode == "on"):
            return None
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        uk = self.cfg.lang == "uk"
        return InlineKeyboardMarkup([[InlineKeyboardButton(self.t["restore_btn"], callback_data="restore?")],
                                     [InlineKeyboardButton("⏸ Пауза 1 год" if uk else "⏸ Pause 1 h", callback_data="pause1h")]])

    async def on_pause1h(self, update, context) -> None:
        q = update.callback_query
        uid = update.effective_user.id if update.effective_user else None
        if uid not in self.state.owners:
            return await q.answer(self.t["restore_owner_only"], show_alert=True)
        await q.answer()
        uk = self.cfg.lang == "uk"
        if not (self._live_mode and self.cfg.charge_mode == "on"):
            return await q.message.reply_html(self.t["auto_state_off"])
        text = await self.pause_control(context, "pause1h", "на 1 годину" if uk else "for 1 hour")
        p = safeio.read_json(self._pause_file, {}) or {}
        p["resume_at"] = time.time() + 3600
        safeio.write_json(self._pause_file, p)
        until = self.clock(p["resume_at"])
        await q.message.reply_html(html.escape(text) + ("\n" + (f"▶️ Сам увімкнусь о {until}." if uk else f"▶️ I'll resume at {until}.")))

    async def check_pause_end(self, context) -> None:
        """A timed pause («Пауза 1 год») ends by itself."""
        if self.cfg.charge_mode == "on" or not self._live_mode:
            return
        p = safeio.read_json(self._pause_file, None)
        if not p or not p.get("resume_at") or time.time() < p["resume_at"]:
            return
        self._pause_file.unlink(missing_ok=True)
        self.cfg.charge_mode = "on"
        self._limit_applied = False
        self.record_change("resume", "pause ended", [{"key": "AUTO", "old": False, "new": True}], None, revertable=False,
                           kind="control")
        log.info("Timed pause over: charge control is back on")
        self.write_live()
        await self.notify_owners(context, "▶️ " + ("Пауза скінчилась: я знову керую зарядкою." if self.cfg.lang == "uk"
                                                  else "Pause over: I'm controlling charging again."), silent=True, kind=None)

    async def check_restore_request(self, context) -> None:
        """The menu bar app asks for a restore by creating charge_restore.request next to state.json."""
        await self.inbox_one(context, "charge_restore.request")

    async def _h_restore(self, context, text: str):
        if not (self._live_mode and self.cfg.charge_mode == "on"):
            return "ignored", "charge control is not on"
        await self.notify_owners(context, await self.restore_settings(_req_source(text, "widget")), kind=None)
        return "applied", None

    async def cmd_auto(self, update, context) -> None:
        """/auto off: stop real changes and put the saved charge settings back. /auto on: resume."""
        uid = update.effective_user.id if update.effective_user else None
        if uid not in self.state.owners and update.effective_chat.id not in self.state.owners:
            return await self.deny(update)
        t = self.t
        arg = (context.args[0].lower() if context.args else "")
        if not self._live_mode:
            return await update.effective_message.reply_html(t["auto_not_live"])
        if arg == "on":
            return await update.effective_message.reply_html(html.escape(self.resume_auto("telegram")))
        if arg != "off":
            state = t["auto_state_on"] if self.cfg.charge_mode == "on" else t["auto_state_off"]
            return await update.effective_message.reply_html(state)
        # manual = stop at once, write nothing (user 2026-12-13 19:53); "restore original" stays a separate button
        await update.effective_message.reply_html(html.escape(await self.pause_control(context, "owner")))

    async def apply_grid_limit(self, context) -> None:
        """Retired (owner 2026-12-17): the bot never turns grid peak shaving on. The grid-draw cap is kept with the
        charge current only (grid_cap_amps)."""
        self._limit_applied = True
        return
        if self._limit_applied or not self.cfg.grid_limit_kw or self.cfg.charge_mode != "on" or self.hold_reason():
            return
        if getattr(self, "_nudge", None) or self._nudge_file().exists():
            return                                     # a BMS nudge holds the limit low; it restores it itself
        self._limit_applied = True
        try:
            kw = min(self.cfg.grid_limit_kw, self.cfg.grid_preset_kw or self.cfg.grid_limit_kw)
            await self.deye.set_peak_shaving(await self.ensure_sn(), int(kw * 1000))
            log.info("Grid peak shaving set to %s kW", kw)
        except Exception as e:
            log.warning("Grid peak shaving failed: %s", e)
            await self.notify_owners(context, self.t["ch_fail"].format(a=f"{self.cfg.grid_limit_kw} kW limit", e=e))

    async def notify_owners(self, context, text: str, markup=None, routine: bool = False, silent: bool = False,
                            kind: str | None = "charging") -> None:
        """Charge-control messages go only to the owners' private chats, not groups.
        Routine ones (charge steps) are skipped at night: the pinned panel shows them."""
        quiet = self.quiet_now()
        if routine and quiet:
            return
        targets = [c for c in self.state.chats if c > 0 and (c in self.state.owners or c in self.cfg.allowed_chats)
                   and self.wants(c, kind)]
        if quiet and kind in self.NIGHT_HOLD and markup is None:
            self.hold_for_morning(text, kind, set(targets))
            return
        for chat in targets:
            try:
                await context.bot.send_message(chat, text, parse_mode="HTML", reply_markup=markup,
                                               disable_notification=quiet or silent)
            except Exception as e:
                log.warning("Could not message %s: %s", chat, e)

    async def cmd_charge(self, update, context) -> None:
        if not self.allowed(update.effective_chat.id, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        t, cfg = self.t, self.cfg
        mode = t["ch_mode"].get(cfg.charge_mode, cfg.charge_mode)
        if not self.ramp:
            return await update.effective_message.reply_html(t["ch_status"].split("\n")[0].format(mode=mode))
        bands = ", ".join(f"{v:.0f}+ В→{min(a, cfg.charge_max_amps)} А" if cfg.lang == "uk" else f"{v:.0f}+ V→{min(a, cfg.charge_max_amps)} A"
                          for v, a in parse_bands(cfg.charge_bands))
        text = t["ch_status"].format(mode=mode, a=self.fmt_amps(self.ramp.amps_for(self.ramp.level)),
                                     lvl=self.ramp.level, n=len(self.ramp.bands), bands=bands,
                                     max=cfg.charge_max_amps, hold=f"{cfg.charge_hold_minutes:g}")
        if cfg.grid_limit_kw:
            text += "\n" + t["ch_limit"].format(kw=f"{cfg.grid_limit_kw:g}", note="" if cfg.charge_mode == "on" else t["ch_limit_test"])
            if self._applied_amps is not None:
                text += "\n" + t["ch_applied"].format(a=self.fmt_amps(self._applied_amps))
        live = self._live_mode and cfg.charge_mode == "on"
        if self.hold_live():
            text = html.escape(self.hold_live()["text"]) + "\n" + text
        await update.effective_message.reply_html(text, reply_markup=self.restore_kb() if live else None)

    async def check_battery(self, context, b: Battery, now: float) -> None:
        if b.soc is None:
            return
        verdict = self.battery_vs_schedule(b)
        if verdict and verdict.startswith("⚠️") and "short" not in self.state.battery_alerted:
            self.state.battery_alerted.append("short")
            self.state.save()
            await self.broadcast(context, verdict, kind="battery")
        due = [x for x in self.cfg.low_battery_alerts if b.soc <= x and x not in self.state.battery_alerted]
        if not due:
            return
        self.state.battery_alerted += due
        self.state.save()
        msg = self.t["low_batt"].format(soc=f"{b.soc:.0f}", d=fmt_duration(now - (self.state.since or now), self.t))
        if b.hours_left is not None:
            msg += "\n" + self.t["left"].format(d=fmt_duration(b.hours_left * 3600, self.t))
        if self.economy_due(b):
            msg += "\n" + ("🪫 Як дотягнути до світла: /economy" if self.cfg.lang == "uk" else "🪫 How to last: /economy")
        await self.broadcast(context, msg, kind="battery")

    async def check_voltage(self, context, v: float) -> None:
        """Low/high voltage alerts while the grid is on; two uploads in a row must agree."""
        st = self.state
        new = voltage_alert_state(v, st.volt_alert, self.cfg.low_voltage_alert, self.cfg.high_voltage_alert)
        if new == st.volt_alert:
            st.volt_pending, st.volt_pending_count = None, 0
            return
        if new != st.volt_pending:
            st.volt_pending, st.volt_pending_count = new, 1
        else:
            st.volt_pending_count += 1
        if st.volt_pending_count < 2:
            return
        st.volt_alert, st.volt_pending, st.volt_pending_count = new, None, 0
        st.save()
        key = {"low": "volt_low", "high": "volt_high"}.get(new or "", "volt_ok")
        await self.broadcast(context, self.t[key].format(v=self.fmt_v(v)), kind="voltage")

    def stats_text(self, title: str | None = None, today_only: bool = False) -> str:
        t, tz = self.t, self.cfg.tz
        now = time.time()
        rows = [(t["today"], day_start(tz), now), (t["yesterday"], day_start(tz, 1), day_start(tz)),
                (t["week"], day_start(tz, 6), now)]
        if today_only:
            rows = rows[:1]
        out = [title or t["stats_title"]]
        for name, a, b in rows:
            p = self.history.period(a, b)
            if p.covered <= 0:
                out.append(t["stats_nodata"].format(name=name))
                continue
            if p.off_seconds < 60:
                out.append(t["stats_none"].format(name=name))
            else:
                line = t["stats_line"].format(name=name, d=fmt_duration(p.off_seconds, t))
                if p.outages:
                    line += t["stats_count"].format(n=p.outages, l=fmt_duration(p.longest, t))
                out.append(line)
            if p.v_avg is not None:
                out.append(t["stats_volt"].format(a=self.fmt_v(p.v_min), b=self.fmt_v(p.v_avg), c=self.fmt_v(p.v_max)))
        return "\n".join(out)

    def digest_extra(self, now: float | None = None) -> list[str]:
        """Evening digest additions: energy used today and tomorrow's planned outages."""
        uk = self.cfg.lang == "uk"
        now = now or time.time()
        out = []
        try:
            e = smart.period_energy(self.history, day_start(self.cfg.tz), now)
        except Exception as ex:
            log.warning("Digest energy: %s", ex)
            e = {}
        parts = []
        if e.get("house"):
            parts.append((f"будинок {self.n(e['house'])} кВт·год" if uk else f"house {e['house']:.1f} kWh"))
        if e.get("grid"):
            parts.append((f"з мережі {self.n(e['grid'])}" if uk else f"from the grid {e['grid']:.1f}"))
        if e.get("charged"):
            parts.append((f"у батарею {self.n(e['charged'])}" if uk else f"into the battery {e['charged']:.1f}"))
        if parts:
            out.append("↘️ " + ("Енергія сьогодні: " if uk else "Energy today: ") + ", ".join(parts))
        if self.sched:
            _, _, tomorrow = self._now_min()
            if tomorrow in self.sched.days:
                ranges = self.sched.days.get(tomorrow) or []
                if ranges:
                    hrs = sum(min(b, 1440) - a for a, b in ranges) / 60
                    out.append("🗓 " + ("Завтра відключення: " if uk else "Tomorrow's outages: ")
                               + ", ".join(fmt_range(r) for r in ranges)
                               + (f" (≈ {hrs:.0f} год)" if uk else f" (≈ {hrs:.0f} h)"))
                else:
                    out.append("🗓 " + ("Завтра відключень за графіком немає" if uk else "No outages planned tomorrow"))
            else:
                out.append("🗓 " + ("Графіка на завтра ще немає" if uk else "Tomorrow's schedule isn't out yet"))
        return out

    async def daily_summary(self, context) -> None:
        text = self.stats_text(title=self.t["summary"], today_only=True)
        extra = self.digest_extra()
        if extra:
            text += "\n" + "\n".join(extra)
        try:
            r = await self.fetch(max_cache=120)
            text += "\n" + "\n".join(self.battery_lines(r, with_left=self.state.grid == "off"))
        except Exception as e:
            log.warning("Summary: no live data: %s", e)
        wx = await self.weather_risk_text(day=1)
        if wx:
            text += "\n\n" + wx
        await self.broadcast(context, text.strip(), kind="summary", silent=True)

    async def cmd_stats(self, update, context) -> None:
        if update.callback_query:
            await update.callback_query.answer()
        if not self.allowed(update.effective_chat.id, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        await update.effective_message.reply_html(self.stats_text(), reply_markup=self.keyboard(update.effective_chat.id))

    async def cmd_chart(self, update, context) -> None:
        if update.callback_query:
            await update.callback_query.answer()
        if not self.allowed(update.effective_chat.id, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        key = (int(time.time() // 60), self.state.last_collected)
        cached = getattr(self, "_chart_cache", None)
        if cached and cached[0] == key:
            png = cached[1]                                   # same minute, same data: don't draw again (0.8 s)
        else:
            png = await asyncio.to_thread(chart_png, self.history, self.cfg.tz, 24, self.sched.days if self.sched else {},
                                          self.cfg.on_voltage, self.cfg.off_voltage, self.cfg.lang)
            self._chart_cache = (key, png)
        if not png:
            return await update.effective_message.reply_html(self.t["no_chart"])
        await update.effective_message.reply_photo(png, reply_markup=self.keyboard(update.effective_chat.id))

    # ---- outage schedule ----------------------------------------------------
    def _now_min(self) -> tuple[str, int, str]:
        n = datetime.now(self.cfg.tz)
        return n.date().isoformat(), n.hour * 60 + n.minute, (n.date() + timedelta(days=1)).isoformat()

    def schedule_power_back(self) -> float | None:
        """Epoch time when the schedule says power returns, if we're inside a planned outage."""
        if not self.sched:
            return None
        today, now_m, tomorrow = self._now_min()
        days = self.sched.days
        for a, b in days.get(today, []):
            if a <= now_m < b:
                end_day, end = today, b
                if b >= 1440 and days.get(tomorrow) and days[tomorrow][0][0] == 0:
                    end_day, end = tomorrow, days[tomorrow][0][1]
                d = datetime.fromisoformat(end_day).replace(tzinfo=self.cfg.tz)
                return (d + timedelta(minutes=end)).timestamp()
        return None

    def battery_vs_schedule(self, b: Battery) -> str | None:
        """Warn when the battery runs out before scheduled power returns."""
        back = self.schedule_power_back()
        if back is None or b.hours_left is None:
            return None
        empty_at = time.time() + b.hours_left * 3600
        if empty_at >= back - 600:
            return self.t["batt_ok_till"].format(t=self.clock(back))
        return self.t["batt_short"].format(t=self.clock(back), e=self.clock(empty_at))

    def emergency_banner(self) -> str | None:
        if not self.sched:
            return None
        em = self.sched.emergency_active(self.cfg.schedule_city)
        if not em:
            return None
        since = self.clock(em["since"]) if em.get("since") else "?"
        return self.t["sch_em_banner"].format(c=self._em_city(em.get("city", "")), t=since)

    @staticmethod
    def _em_city(city: str) -> str:
        return f" · м. {html.escape(city.title())}" if city else ""

    def schedule_next(self) -> str | None:
        if not self.sched:
            return None
        t = self.t
        banner = self.emergency_banner()
        if banner:
            return banner
        today, now_m, tomorrow = self._now_min()
        hm = lambda m: f"{m // 60:02d}:{m % 60:02d}"
        days = self.sched.days
        uk = self.cfg.lang == "uk"
        if today in days:
            for a, b in days[today]:
                if a <= now_m < b:
                    end = b
                    if b >= 1440 and tomorrow in days and days[tomorrow] and days[tomorrow][0][0] == 0:
                        end = days[tomorrow][0][1]
                    line = t["sch_now_off"].format(t=hm(end % 1440))
                    if self.state.grid == "on":
                        line += ", але світло є" if uk else ", but the power is on"
                    return line + self.schedule_odds(today, a)
            for a, b in days[today]:
                if a > now_m:
                    return t["sch_next_off"].format(t=hm(a), day="") + self.schedule_odds(today, a)
        if tomorrow in days and days[tomorrow]:
            a = days[tomorrow][0][0]
            return t["sch_next_off"].format(t=hm(a), day=t["sch_tomorrow"]) + self.schedule_odds(tomorrow, a)
        return None

    def schedule_odds(self, day: str, minute: int) -> str:
        """« · справджується ~16%»: how often planned cuts really happened lately (user 2026-12-15: the
        schedule held only ~13-19%). Empty until there are 5+ past planned cuts to judge by."""
        try:
            p = self.outage_prediction()
        except Exception:
            return ""
        if not p or (p.get("history") or 0) < 5:
            return ""
        start = (datetime.fromisoformat(day).replace(tzinfo=self.cfg.tz) + timedelta(minutes=minute)).timestamp()
        conf = next((c.get("confidence") for c in p.get("cuts") or [] if abs(c["start"] - start) < 120), None)
        if conf is None:
            conf = p.get("base_pct")
        if conf is None:
            return ""
        return (f" · справджується ~{conf}%" if self.cfg.lang == "uk" else f" · holds ~{conf}% of the time")

    def schedule_text(self) -> str:
        t, cfg = self.t, self.cfg
        today, _, tomorrow = self._now_min()
        out = [t["sch_title"].format(q=cfg.schedule_queue)]
        stale = self.sched.stale_text(cfg.tz, cfg.lang)
        if stale:                                   # the last read looked wrong or empty: the saved plan is shown
            out.append(f"⚠️ <i>{html.escape(stale)}</i>")
        banner = self.emergency_banner()
        if banner:
            out.append(banner)
        shown = False
        for day in (today, tomorrow):
            if day not in self.sched.days:
                continue
            shown = True
            out.append(self.day_text(day))
        if not shown:
            out.append(t["sch_unknown"])
        nxt = self.schedule_next()
        if nxt and nxt != banner:
            out.append(nxt)
        pred = self.prediction_text()
        if pred:
            out.append(pred)
        out.append(t["sch_src"].format(c=cfg.schedule_channel))
        return "\n".join(out)

    def day_text(self, day: str) -> str:
        t = self.t
        ranges = self.sched.days.get(day, [])
        lines = [t["sch_day"].format(d=day_label(day, self.cfg.lang))]
        if not ranges:
            lines.append(t["sch_none_day"])
        else:
            lines.append(t["sch_off"].format(r=", ".join(fmt_range(r) for r in ranges)))
            on = invert(ranges)
            if on:
                lines.append(t["sch_on"].format(r=", ".join(fmt_range(r) for r in on)))
        return "\n".join(lines)

    async def check_schedule(self, context) -> None:
        if not self.sched:
            return
        try:
            # first run reads ~60 past posts so current emergency status is known
            posts = await fetch_posts(self.cfg.schedule_channel, pages=3 if self.sched.last_post == 0 else 1)
        except Exception as e:
            log.warning("Schedule fetch failed: %s", e)
            return
        res = parse_posts(posts, self.cfg.schedule_queue, self.cfg.tz, self.cfg.schedule_city)
        new, changed, notices, em = self.sched.merge(res)
        log.info("Schedule checked: %d days known, new %s, changed %s, notices %d, emergency %s",
                 len(self.sched.days), new, changed, len(notices), self.sched.emergency)
        for e in em:
            if not self._em_relevant(e.city):
                continue
            key = "sch_em_on" if e.active else "sch_em_off"
            await self.broadcast(context, self.t[key].format(c=self._em_city(e.city)), important=True, kind="schedule")
        today = self._now_min()[0]
        t, q = self.t, self.cfg.schedule_queue
        for day in new + changed:
            if day < today:
                continue
            head = t["sch_new" if day in new else "sch_changed"].format(d=day_label(day, self.cfg.lang), q=q)
            body = self.day_text(day).split("\n", 1)[1]
            await self.broadcast(context, head + "\n" + body, kind="schedule")
        for n in notices:
            await self.broadcast(context, t["sch_notice"].format(t=html.escape(n.text[:1500])), kind="schedule")

    def _em_relevant(self, city: str) -> bool:
        from schedule import city_matches
        return city_matches(city, self.cfg.schedule_city)

    async def check_grid_news(self, context) -> None:
        """Ukrenergo (and GRID_NEWS_CHANNELS): emergency cuts for our region, said early, once per post."""
        import gridnews
        chans = [c.strip().lstrip("@") for c in os.getenv("GRID_NEWS_CHANNELS", "Ukrenergo").split(",") if c.strip()]
        path = self.cfg.state_file.with_name("grid_news.json")
        seen = safeio.read_json(path, {}) or {}
        first_run = not seen
        uk = self.cfg.lang == "uk"
        changed = False
        for ch in chans:
            try:
                posts = await fetch_posts(ch)
            except Exception as e:
                log.info("Grid news %s: %s", ch, e)
                continue
            last = int(seen.get(ch, 0))
            for p in posts:
                if p.id <= last:
                    continue
                seen[ch] = max(int(seen.get(ch, 0)), p.id)
                changed = True
                if first_run:
                    continue                          # don't replay old news on the first start
                c = gridnews.classify(p.text, os.getenv("GRID_NEWS_REGION", "дніпропетровська"))
                if not c:
                    continue
                if p.posted and (datetime.now(self.cfg.tz) - p.posted).total_seconds() > 6 * 3600:
                    continue
                head = {"emergency": ("🚨 <b>Аварійні відключення</b>" if uk else "🚨 <b>Emergency outages</b>"),
                        "emergency_end": ("✅ <b>Аварійні відключення скасовано</b>" if uk else "✅ <b>Emergency outages lifted</b>"),
                        "plan": ("🗓 <b>Графіки на завтра</b>" if uk else "🗓 <b>Schedules</b>")}[c["kind"]]
                where = (" · Дніпропетровщина" if c["scope"] == "region" else " · по всій країні") if uk else ""
                text = f"{head}{where}\n{html.escape(c['summary'])}\n<i>{html.escape(ch)} · t.me/{html.escape(ch)}/{p.id}</i>"
                if c["kind"] == "emergency" and self.state.grid == "on" and self._cache:
                    soc = battery_info(self._cache[1], self.cfg).soc
                    if soc is not None and soc < 95:
                        text += "\n" + (f"🔋 Зараз {soc:.0f}%, світло є: заряджається." if uk else f"🔋 Now {soc:.0f}%, grid on: charging.")
                important = c["kind"] == "emergency" and c["scope"] == "region"
                await self.broadcast(context, text, important=important, kind="schedule" if c["kind"] != "emergency" else "grid",
                                     silent=not important)
                log.info("Grid news from %s/%s: %s", ch, p.id, c["kind"])
        if changed:
            safeio.write_json(path, seen)

    async def check_schedule_reminder(self, context) -> None:
        if not self.sched or self.cfg.schedule_reminder <= 0 or self.state.grid == "off":
            return
        today, now_m, _ = self._now_min()
        for a, b in self.sched.days.get(today, []):
            key = f"{today}:{a}"
            if 0 < a - now_m <= self.cfg.schedule_reminder and key not in self.sched.reminded:
                self.sched.reminded.append(key)
                self.sched.save()
                hm = lambda m: f"{m // 60:02d}:{m % 60:02d}"
                await self.broadcast(context, self.t["sch_remind"].format(t=hm(a), e=hm(b % 1440 if b < 1440 else 0) if b < 1440 else "24:00"), kind="schedule")

    async def cmd_schedule(self, update, context) -> None:
        if update.callback_query:
            await update.callback_query.answer()
        if not self.allowed(update.effective_chat.id, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        if not self.sched:
            return await update.effective_message.reply_html("SCHEDULE_CHANNEL is not set in .env")
        if not self.sched.days:
            await self.check_schedule(context)
        text = self.schedule_text()
        kb = self.keyboard(update.effective_chat.id)
        png = None
        try:
            today, _, tomorrow = self._now_min()
            days = {d: self.sched.days[d] for d in (today, tomorrow) if d in self.sched.days}
            if days:
                png = await asyncio.to_thread(schedule_png, days, self.cfg.tz, self.cfg.lang, self.cfg.schedule_queue)
        except Exception as e:
            log.warning("Schedule picture failed: %s", e)
        if png and len(text) <= 1000:
            return await update.effective_message.reply_photo(png, caption=text, parse_mode="HTML", reply_markup=kb)
        await update.effective_message.reply_html(text, reply_markup=kb)

    # ---- access requests ----------------------------------------------------
    @staticmethod
    def _name(user) -> str:
        name = " ".join(x for x in (getattr(user, "first_name", None), getattr(user, "last_name", None)) if x) or "?"
        if getattr(user, "username", None):
            name += f" @{user.username}"
        return html.escape(name)

    async def request_access(self, update, context) -> None:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        user = update.effective_user
        t = self.t
        await update.effective_message.reply_html(t["req_sent"])
        if user.id in self._requests:
            return
        self._requests.add(user.id)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(t["req_ok_btn"], callback_data=f"approve:{user.id}"),
                                    InlineKeyboardButton(t["req_no_btn"], callback_data=f"deny:{user.id}")]])
        text = t["req_owner"].format(name=self._name(user), id=user.id)
        log.info("Access request from %s (%s)", user.id, self._name(user))
        for owner in self.state.owners:
            try:
                await context.bot.send_message(owner, text, parse_mode="HTML", reply_markup=kb)
            except Exception as e:
                log.warning("Could not ask owner %s: %s", owner, e)

    async def on_access_answer(self, update, context) -> None:
        q = update.callback_query
        if q.from_user.id not in self.state.owners:
            return await q.answer()
        action, uid = q.data.split(":")
        uid = int(uid)
        await q.answer()
        self._requests.discard(uid)
        name = "?"
        try:
            chat = await context.bot.get_chat(uid)
            name = self._name(chat)
        except Exception:
            pass
        t = self.t
        if action == "approve":
            self.state.approved[str(uid)] = name
            self.state.chats.add(uid)
            self.state.save()
            await q.edit_message_text(t["req_approved"].format(name=name), parse_mode="HTML")
            try:
                await context.bot.send_message(uid, t["req_you_ok"] + "\n\n" + t["start"], parse_mode="HTML",
                                               reply_markup=self.keyboard(uid))
            except Exception as e:
                log.warning("Could not message %s: %s", uid, e)
        else:
            await q.edit_message_text(t["req_denied"].format(name=name), parse_mode="HTML")
            try:
                await context.bot.send_message(uid, t["req_you_no"])
            except Exception:
                pass

    async def cmd_users(self, update, context) -> None:
        if update.effective_user.id not in self.state.owners:
            return
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        u = "\n".join(f"• {v}" for v in self.state.approved.values()) or "—"
        rows = [[InlineKeyboardButton(f"✕ {html.unescape(v)[:28]}", callback_data=f"revoke:{k}")]
                for k, v in self.state.approved.items()]
        rows.append([InlineKeyboardButton(self.t["btn_invite"], callback_data="invite")])
        await update.effective_message.reply_html(self.t["users"].format(u=u), reply_markup=InlineKeyboardMarkup(rows))

    def revoke(self, uid: str) -> None:
        self.state.approved.pop(uid, None)
        try:
            self.state.chats.discard(int(uid))
        except ValueError:
            pass
        self.state.save()

    async def on_revoke(self, update, context) -> None:
        q = update.callback_query
        if q.from_user.id not in self.state.owners:
            return await q.answer()
        uid = q.data.split(":", 1)[1]
        name = self.state.approved.get(uid, uid)
        self.revoke(uid)
        await q.answer(html.unescape(self.t["revoked"].format(id=name))[:190])
        await q.edit_message_reply_markup(None)

    async def cmd_revoke(self, update, context) -> None:
        if update.effective_user.id not in self.state.owners or not context.args:
            return
        uid = context.args[0].strip()
        self.revoke(uid)
        await update.effective_message.reply_html(self.t["revoked"].format(id=html.escape(uid)))

    async def cmd_health(self, update, context) -> None:
        if not self.allowed(update.effective_chat.id, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        t, now = self.t, time.time()
        ok = self._last_ok_poll
        try:
            rel = (Path(__file__).parent / "VERSION").read_text().strip()
        except OSError:
            rel = ""
        lines = ["🩺 <b>Bot health</b>",
                 f"Version: {rel}",
                 f"Up: {fmt_duration(now - self._started, t)}",
                 f"Last good Deye read: {fmt_duration(now - ok, t) + ' ago' if ok else '—'}",
                 f"Failed reads in a row: {self._fails}" + (f" (pausing until {self.clock(self._skip_until)})" if self._skip_until > now else ""),
                 f"Grid: {self.state.grid or '?'} · chats: {len(self.state.chats)}",
                 f"Charge control: {self.cfg.charge_mode}" + (f" · last {self._applied_amps} A" if self._applied_amps is not None else "")]
        if self.sched:
            lines.append(f"Schedule days known: {len(self.sched.days)}")
        if self._poll_error:
            lines.append(f"Last error: <code>{html.escape(self._poll_error)}</code>")
        await update.effective_message.reply_html("\n".join(lines))

    def home_link(self) -> bool | None:
        """Is the Mac at home connected to this server right now (its mirror stream runs over SSH)?
        None when that can't be told (no mirror set up, or this is the Mac standby itself)."""
        if FAILOVER or not (Path(__file__).parent / "cloud" / "snapshot.py").exists() or sys.platform == "darwin":
            return None
        try:
            import subprocess
            out = subprocess.run(["pgrep", "-f", "snapshot.py --stream"], capture_output=True, timeout=5)
            seen = out.returncode == 0
        except Exception:
            return None
        if seen:
            self._home_seen = time.time()
        if getattr(self, "_home_seen", None) is None:
            return None                       # never seen the Mac since start: no basis to judge
        return seen

    async def check_stale(self, context, now: float) -> None:
        gap = now - max(self.state.last_ok, self._awake_since)
        if gap >= self.cfg.stale_alert_seconds and not self.state.stale_alerted:
            self.state.stale_alerted = True
            self.state.save()
            uk = self.cfg.lang == "uk"
            link = self.home_link()
            d = fmt_duration(gap, self.t)
            soc = None
            if self._cache:
                soc = battery_info(self._cache[1], self.cfg).soc
            if link is False:
                # inverter AND the Mac are both silent: the house is offline, not (necessarily) without power
                text = ((f"📡 <b>Схоже, вдома немає інтернету</b>: ні інвертор, ні Mac не на зв'язку вже {d}. "
                         f"Світло при цьому може бути. Якщо його немає, батарея тримає дім"
                         + (f" (було {soc:.0f}%)" if soc is not None else "") + ". Напишу, щойно зв'язок повернеться.") if uk else
                        (f"📡 <b>Looks like the home internet is down</b>: neither the inverter nor the Mac has been in touch for {d}. "
                         f"There may still be power. If not, the battery is running the house"
                         + (f" (it was {soc:.0f}%)" if soc is not None else "") + ". I'll tell you when the link is back."))
                self._offline_kind = "home"
            elif link is True and getattr(self, "_upstream_fails", 0):
                text = ((f"⚠️ Deye Cloud недоступний вже {d} (збій на їхньому боці, не вдома). "
                         f"Сповіщення про світло можуть затримуватись; напишу, щойно він повернеться.") if uk else
                        (f"⚠️ Deye Cloud has been unavailable for {d} (their outage, not the house). "
                         f"Grid alerts may be delayed; I'll say when it's back."))
                self._offline_kind = "deye_cloud"
            elif link is True:
                text = ((f"⚠️ Інвертор не оновлює дані вже {d}, але домашній інтернет працює (Mac на зв'язку). "
                         f"Ймовірно, збій логера або Deye Cloud. Сповіщення про світло можуть затримуватись.") if uk else
                        (f"⚠️ The inverter hasn't updated for {d}, but the home internet works (the Mac is online). "
                         f"Probably the logger or Deye Cloud. Grid alerts may be delayed."))
                self._offline_kind = "logger"
            else:
                text = self.t["stale_alert"].format(d=d)
                self._offline_kind = None
            await self.broadcast(context, text, kind="data", important=link is False)

    # ---- watchdog -------------------------------------------------------------------------
    def proc_stats(self) -> dict:
        """Own CPU and memory, for the log and live.json (no extra packages)."""
        import resource, subprocess, threading
        ru = resource.getrusage(resource.RUSAGE_SELF)
        cpu = ru.ru_utime + ru.ru_stime
        peak = ru.ru_maxrss / (1 << 20 if sys.platform == "darwin" else 1 << 10)
        rss = None
        try:
            out = subprocess.run(["ps", "-o", "rss=", "-p", str(os.getpid())], capture_output=True, text=True, timeout=5)
            rss = int(out.stdout.strip()) / 1024
        except Exception:
            pass
        now = time.time()
        prev = getattr(self, "_proc_prev", None)
        pct = (cpu - prev[1]) / (now - prev[0]) * 100 if prev and now > prev[0] else None
        self._proc_prev = (now, cpu)
        try:
            fds = len(os.listdir("/dev/fd"))
        except OSError:
            fds = None
        try:
            tasks = len(asyncio.all_tasks())
        except RuntimeError:
            tasks = None
        return {"rss_mb": round(rss, 1) if rss else None, "peak_mb": round(peak, 1), "cpu_s": round(cpu, 1),
                "cpu_pct": round(pct, 2) if pct is not None else None, "threads": threading.active_count(),
                "fds": fds, "tasks": tasks, "up_s": round(now - self._started_at)}

    # ---- battery health -------------------------------------------------------------------
    def health_text(self, h: smart.Health) -> str:
        uk = self.cfg.lang == "uk"
        if not h.ready:
            return (f"Мало даних: потрібно ще кілька відключень з помітним розрядом (є {h.runs} з 3)" if uk
                    else f"Not enough data yet: need a few outages that drain the battery ({h.runs} of 3)")
        parts = [f"Реальна ємність ≈ {self.n(h.capacity_kwh)} кВт·год" if uk else f"Real capacity ≈ {h.capacity_kwh:.1f} kWh"]
        if h.pct_of_rated is not None:
            parts[-1] += f" ({h.pct_of_rated}% від паспортної)" if uk else f" ({h.pct_of_rated}% of rated)"
        if h.trend_pct is not None:
            parts.append((f"за місяць {h.trend_pct:+.1f}%" if uk else f"{h.trend_pct:+.1f}% vs last month"))
        if h.efficiency_pct is not None:
            parts.append((f"ККД заряд/розряд {h.efficiency_pct}%" if uk else f"round-trip efficiency {h.efficiency_pct}%"))
        fade = getattr(self, "_fade", None)
        if fade is not None:
            parts.append((f"старіння {fade:+.1f}% за рік" if uk else f"ageing {fade:+.1f}%/year"))
        return " · ".join(parts)

    # ---- battery care (user 2026-12-14): long-term capacity trend and charging temperature ----------------
    FADE_WATCH = -8.0          # %/year: LiFePO4 normally loses a few % a year
    COLD_C, HOT_C = 3.0, 45.0  # Deye SE-F: charge 0-55 °C; warn with a margin

    def record_health_point(self, h, now: float | None = None) -> float | None:
        now = now or time.time()
        path = self.cfg.state_file.with_name("health_history.json")
        pts = safeio.read_json(path, []) or []
        if h.ready and h.capacity_kwh and (not pts or now - pts[-1]["at"] >= 6 * 86400):
            pts.append({"at": now, "kwh": h.capacity_kwh, "pct": h.pct_of_rated})
            safeio.write_json(path, pts[-260:])
        self._fade = smart.capacity_fade(pts)
        return self._fade

    async def check_battery_temp(self, context, r: Reading, now: float) -> None:
        """Charging a LiFePO4 battery near freezing or very hot wears it: tell the owner once every 6 h."""
        try:
            self.track_battery_temp(r, now)
        except Exception as e:
            log.debug("battery temps: %s", e)
        temp = None
        for k in ("BMSTemperature", "Temperature- Battery"):
            temp = r.number(k)
            if temp is not None and -40 < temp < 90:
                break
            temp = None
        b = battery_info(r, self.cfg)
        if temp is None or b.power is None or b.power > -200:
            return
        if not (temp < self.COLD_C or temp > self.HOT_C):
            return
        if now - getattr(self, "_temp_told", 0) < 6 * 3600:
            return
        self._temp_told = now
        uk = self.cfg.lang == "uk"
        cold = temp < self.COLD_C
        text = ((f"🥶 Батарея заряджається при {temp:.0f} °C. Нижче 0 °C заряд шкодить LiFePO4; BMS зазвичай сам обмежує струм. "
                 f"Якщо батарея в холодному місці, краще утеплити." if cold else
                 f"🔥 Батарея {temp:.0f} °C під час заряду. Вище 55 °C заряд заборонений; перевірте вентиляцію.") if uk else
                (f"🥶 The battery is charging at {temp:.0f} °C. Below 0 °C charging wears LiFePO4; the BMS usually limits it. "
                 f"If it sits somewhere cold, insulate it." if cold else
                 f"🔥 The battery is {temp:.0f} °C while charging. Above 55 °C charging is not allowed; check ventilation."))
        await self.notify_owners(context, text, silent=True, kind=None)

    async def check_health(self, context=None) -> None:
        r = self._cache[1] if self._cache else None
        rated = battery_kwh(r, self.cfg) if r else None
        h = await asyncio.to_thread(smart.battery_health, self.history.db, rated)
        fade = self.record_health_point(h)
        if fade is not None and fade <= self.FADE_WATCH and h.status == "ok":
            h.status = "watch"
        icon = {"ok": "💚", "watch": "🟡", "low": "🟠"}.get(h.status, "⚪️")
        self._health = dict(h.as_dict(), text=self.health_text(h), icon=icon, checked=time.time(), fade_pct_year=fade)
        path = self.cfg.state_file.with_name("health.json")
        told = (safeio.read_json(path, {}) or {}).get("status")
        if h.ready and h.status in ("watch", "low") and h.status != told and context is not None:
            uk = self.cfg.lang == "uk"
            head = ("🔋 <b>Здоров'я батареї</b>: варто придивитися" if uk else "🔋 <b>Battery health</b>: worth a look") \
                if h.status == "watch" else ("🔋 <b>Здоров'я батареї</b>: ємність помітно знизилась" if uk
                                             else "🔋 <b>Battery health</b>: capacity has dropped noticeably")
            tip = ("Нічого термінового. Перевірте прошивку BMS і температуру; продовжу стежити." if uk
                   else "Nothing urgent. Check BMS firmware and temperature; I'll keep watching.")
            await self.notify_owners(context, f"{head}\n{html.escape(self._health['text'])}\n<i>{tip}</i>", silent=True, kind="insights")
        if h.ready:
            safeio.write_json(path, {"status": h.status, "at": time.time(), "capacity_kwh": h.capacity_kwh})

    async def nightly_backup(self, context=None) -> None:
        import backup
        try:
            dest = await asyncio.to_thread(backup.backup, Path(__file__).parent, None,
                                           os.getenv("BACKUP_MIRROR") or None)
            log.info("Backup done: %s", dest)
            self._backup_ok = time.time()
        except Exception as e:
            log.warning("Backup failed: %s", e)
            if context is not None:
                await self.notify_owners(context, ("⚠️ Нічна резервна копія не вдалась: " if self.cfg.lang == "uk"
                                                   else "⚠️ Nightly backup failed: ") + html.escape(str(e)[:200]),
                                         silent=True, kind=None)

    async def log_proc(self, context=None) -> None:
        self._proc = self.proc_stats()
        log.info("Resources: %s", " ".join(f"{k}={v}" for k, v in self._proc.items()))

    async def ping_watchdog(self, context) -> None:
        """Ping healthchecks.io (or any URL like it) every minute. If the Mac sleeps, loses internet
        or the bot dies, the pings stop and healthchecks.io messages you. If Deye has not answered
        for 10 minutes, it pings /fail so you hear about that too."""
        url = self.cfg.healthcheck_url.rstrip("/")
        ok = self._last_ok_poll and time.time() - self._last_ok_poll < 600
        try:
            await self.http.post(url if ok else url + "/fail", timeout=10,
                                 content=(self._poll_error or "Deye not answering")[:500] if not ok else "ok")
        except Exception as e:
            log.debug("Watchdog ping failed: %s", e)

    # ---- weather --------------------------------------------------------------------------
    async def refresh_weather(self, context=None) -> None:
        try:
            await self.weather.fetch()
            self.record_temps()
            self.write_live()
        except Exception as e:
            self.weather.error = str(e)[:200]
            log.info("Weather fetch failed: %s", e)

    def _wx_day_name(self, i: int) -> str:
        return self.t[("wx_today", "wx_tomorrow", "wx_after")[min(i, 2)]]

    def weather_text(self) -> str:
        t, lang = self.t, self.cfg.lang
        f = self.weather.forecast if self.weather else None
        if not f:
            return t["wx_none"]
        lines = [t["wx_title"].format(p=html.escape(self.cfg.air_place or "Дніпро"))]
        if f.now_temp is not None:
            lines.append(t["wx_now"].format(i=weather.icon(f.now_code), t=f"{f.now_temp:.0f}",
                                            d=weather.describe(f.now_code, lang)))
        for i, d in enumerate(f.days[:3]):
            g = t["wx_gust"].format(g=f"{d.gust:.0f}") if d.gust and d.gust >= 40 else ""
            lines.append(t["wx_day"].format(n=self._wx_day_name(i), i=weather.icon(d.code),
                                            lo=f"{d.tmin:.0f}" if d.tmin is not None else "?",
                                            hi=f"{d.tmax:.0f}" if d.tmax is not None else "?",
                                            d=weather.describe(d.code, lang), g=g))
        risk = self._risk_line(f, 0) or self._risk_line(f, 1)
        if risk:
            lines += ["", risk]
        return "\n".join(lines)

    def _risk_line(self, f, i: int) -> str | None:
        if len(f.days) <= i:
            return None
        d, t = f.days[i], self.t
        parts = []
        for r in d.risks():
            if r == "frost":
                parts.append(t["wx_risk_frost"].format(t=f"{d.tmin:.0f}"))
            elif r == "wind":
                parts.append(t["wx_risk_wind"].format(g=f"{d.gust:.0f}"))
            else:
                parts.append(t["wx_risk_storm"].format(d=weather.describe(d.code, self.cfg.lang)))
        return t["wx_risk"].format(n=self._wx_day_name(i), r=", ".join(parts)) if parts else None

    async def weather_risk_text(self, day: int = 1) -> str | None:
        if not self.weather:
            return None
        f = await self.weather.get()
        return self._risk_line(f, day) if f else None

    async def cmd_weather(self, update, context) -> None:
        if update.callback_query:
            await update.callback_query.answer()
        uid = update.effective_user.id if update.effective_user else None
        if not self.allowed(update.effective_chat.id, uid):
            return await self.deny(update)
        if self.weather:
            await self.weather.get()
        await update.effective_message.reply_html(self.weather_text())

    # ---- per-chat notification settings ------------------------------------------------
    # (key, uk label, en label, owners only). Each chat switches kinds off for itself in ⚙️ Сповіщення;
    # everything is on by default except air alerts, which keep their own opt-in (air_prefs.json).
    NOTIFY_KINDS = [
        ("grid", "💡 Світло є / зникло", "💡 Grid on / off", False),
        ("battery", "🔋 Низький заряд батареї", "🔋 Low battery", False),
        ("voltage", "📉 Напруга низька / висока", "📉 Low / high voltage", False),
        ("schedule", "🗓 Графік і нагадування", "🗓 Schedule and reminders", False),
        ("air", "🚨 Повітряні тривоги", "🚨 Air-raid alerts", False),
        ("summary", "📊 Підсумок дня і тижня", "📊 Daily and weekly summary", False),
        ("brief", "☀️ Ранковий огляд 07:00", "☀️ Morning brief 07:00", False),
        ("stations", "🔋 Зарядні станції", "🔋 Power stations", False),
        ("data", "📡 Немає даних з інвертора", "📡 Inverter data missing", False),
        ("news", "✨ Що нового в боті", "✨ What's new", False),
        ("charging", "🔋⚙️ Зарядка: проблеми і зміни", "🔋⚙️ Charging: problems and changes", True),
        ("insights", "💡 Поради, аномалії, здоров'я батареї", "💡 Tips, anomalies, battery health", True),
        ("review", "🌙 Нічний огляд зарядки", "🌙 Nightly charging review", True),
    ]

    def _notify_prefs(self) -> dict:
        if getattr(self, "_notify_p", None) is None:
            d = safeio.read_json(self.cfg.state_file.with_name("notify_prefs.json"), {}) or {}
            self._notify_p = {str(k): set(v) for k, v in d.items() if isinstance(v, list)}
        return self._notify_p

    def wants(self, chat: int, kind: str | None) -> bool:
        if not kind:
            return True
        if kind == "air":
            return self.air_wants(chat)
        return kind not in self._notify_prefs().get(str(chat), set())

    def set_notify(self, chat: int, kind: str, on: bool) -> None:
        if kind == "air":
            return self.set_air_pref(chat, on)
        if kind not in {k for k, *_ in self.NOTIFY_KINDS}:
            return
        p = self._notify_prefs()
        off = p.setdefault(str(chat), set())
        (off.discard if on else off.add)(kind)
        if not off:
            p.pop(str(chat), None)
        safeio.write_json(self.cfg.state_file.with_name("notify_prefs.json"), {k: sorted(v) for k, v in p.items()})
        if chat not in self.state.chats:
            self.state.chats.add(chat)
            self.state.save()

    def notify_kinds_for(self, chat: int, uid) -> list:
        """The kinds this chat can switch, with their state: [(key, label, on)]."""
        owner = chat > 0 and (uid in self.state.owners or chat in self.state.owners)
        out = []
        for key, uk, en, own in self.NOTIFY_KINDS:
            if own and not owner:
                continue
            if key == "air" and not self.air:
                continue
            if key == "schedule" and not self.sched:
                continue
            if key == "stations" and not self.stations.enabled:
                continue
            if key == "charging" and not self.ramp:
                continue
            out.append((key, uk if self.cfg.lang == "uk" else en, self.wants(chat, key)))
        return out

    def notify_kb(self, chat: int, uid):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        rows = [[InlineKeyboardButton(("✅ " if on else "▫️ ") + label, callback_data=f"ns:{key}")]
                for key, label, on in self.notify_kinds_for(chat, uid)]
        rows.append([InlineKeyboardButton("✅ Усе" if self.cfg.lang == "uk" else "✅ All", callback_data="ns:*on"),
                     InlineKeyboardButton("🔕 Лише важливе" if self.cfg.lang == "uk" else "🔕 Essentials only",
                                          callback_data="ns:*min")])
        return InlineKeyboardMarkup(rows)

    def notify_text(self, chat: int) -> str:
        uk = self.cfg.lang == "uk"
        head = ("⚙️ <b>Сповіщення для " + ("цієї групи" if chat < 0 else "вас") + "</b>\n"
                "Натисніть, щоб увімкнути ✅ чи вимкнути ▫️. Кнопки, панель і застосунок працюють як і раніше.") if uk else \
               ("⚙️ <b>Notifications for " + ("this group" if chat < 0 else "you") + "</b>\n"
                "Tap to switch on ✅ or off ▫️. Buttons, the panel and the app keep working.")
        q = self.cfg.quiet_hours.replace("-", "–")
        if q:
            head += ("\n<i>Тиха нічна година " + q + ": без звуку.</i>") if uk else ("\n<i>Quiet hours " + q + ": no sound.</i>")
        return head

    ESSENTIAL_KINDS = {"grid", "battery", "charging"}

    async def cmd_notify(self, update, context) -> None:
        """/settings: which notifications this chat gets."""
        if update.callback_query:
            await update.callback_query.answer()
        chat = update.effective_chat.id
        uid = update.effective_user.id if update.effective_user else None
        if not self.allowed(chat, uid):
            return await self.deny(update)
        await update.effective_message.reply_html(self.notify_text(chat), reply_markup=self.notify_kb(chat, uid))

    async def on_notify_toggle(self, update, context) -> None:
        q = update.callback_query
        chat = update.effective_chat.id
        uid = update.effective_user.id if update.effective_user else None
        if not self.allowed(chat, uid):
            return await self.deny(update)
        if chat < 0 and uid not in self.state.owners:
            return await q.answer(self.t["air_group_owner"], show_alert=True)
        key = q.data.split(":", 1)[1]
        kinds = [k for k, _, _ in self.notify_kinds_for(chat, uid)]
        if key in ("*on", "*min"):
            for k in kinds:
                self.set_notify(chat, k, key == "*on" or k in self.ESSENTIAL_KINDS)
            await q.answer("✅" if key == "*on" else "🔕")
        elif key in kinds:
            on = not self.wants(chat, key)
            self.set_notify(chat, key, on)
            await q.answer(("Увімкнено" if on else "Вимкнено") if self.cfg.lang == "uk" else ("On" if on else "Off"))
        else:
            return await q.answer()
        try:
            await q.edit_message_reply_markup(self.notify_kb(chat, uid))
        except Exception:
            pass

    # ---- air-raid alerts --------------------------------------------------------------
    # each chat can switch air-raid alerts off for itself; everyone gets them by default
    # Telegram air-raid messages are opt-in (AIR_ALERT_DEFAULT=off): a chat gets them only after
    # turning them on. The alert data itself still feeds the Mini App, menu bar app and Hub.
    def _air_prefs(self) -> dict:
        if getattr(self, "_air_p", None) is None:
            d = safeio.read_json(self.cfg.state_file.with_name("air_prefs.json"), {}) or {}
            self._air_p = {"on": set(d.get("on", [])), "off": set(d.get("off", []))}
        return self._air_p

    def air_subscribers(self) -> set[int]:
        return {c for c in self.state.chats if self.air_wants(c)}

    def set_air_pref(self, chat: int, on: bool) -> None:
        p = self._air_prefs()
        (p["on"].add if on else p["on"].discard)(chat)
        (p["off"].discard if on else p["off"].add)(chat)
        safeio.write_json(self.cfg.state_file.with_name("air_prefs.json"),
                          {"on": sorted(p["on"]), "off": sorted(p["off"])})

    def air_wants(self, chat: int) -> bool:
        p = self._air_prefs()
        if self.cfg.air_default_on:
            return chat not in p["off"]
        return chat in p["on"]

    async def on_air_toggle(self, update, context) -> None:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        q = update.callback_query
        chat = update.effective_chat.id
        uid = update.effective_user.id if update.effective_user else None
        if not self.allowed(chat, uid):
            return await self.deny(update)
        if chat < 0 and uid not in self.state.owners:
            return await q.answer(self.t["air_group_owner"], show_alert=True)
        on = not self.air_wants(chat)
        if chat not in self.state.chats:
            self.state.chats.add(chat)
            self.state.save()
        self.set_air_pref(chat, on)
        await q.answer(self.t["air_pref_on" if on else "air_pref_off"], show_alert=True)
        try:
            await self.cmd_menu_edit(q, chat, uid)
        except Exception:
            pass

    def air_btn(self, chat: int):
        from telegram import InlineKeyboardButton
        return InlineKeyboardButton(self.t["btn_air_on" if self.air_wants(chat) else "btn_air_off"], callback_data="air_toggle")

    async def cmd_alerts(self, update, context) -> None:
        """/alerts on|off for this chat."""
        chat = update.effective_chat.id
        uid = update.effective_user.id if update.effective_user else None
        if not self.allowed(chat, uid):
            return await self.deny(update)
        arg = (context.args[0].lower() if context.args else "")
        if arg in ("on", "off") and not (chat < 0 and uid not in self.state.owners):
            self.set_air_pref(chat, arg == "on")
        t = self.t
        key = "air_pref_on" if self.air_wants(chat) else "air_pref_off"
        extra = ""
        if self.air:
            now_line = self.air_line()
            hist = airalert.history_text(self.air.state.history, self.cfg.lang)
            extra = "".join("\n\n" + x for x in (now_line, html.escape(hist) if hist else None) if x)
        await update.effective_message.reply_html(t[key] + (extra if self.air else "\n" + t["air_not_set"]))

    async def cmd_menu_edit(self, q, chat, uid) -> None:
        await q.edit_message_reply_markup(self.menu_kb(chat, uid))

    def air_card_text(self) -> str | None:
        if not self.air or not self.air.state.active:
            return None
        st = self.air.state
        names = airalert.THREATS_UK if self.cfg.lang == "uk" else airalert.THREATS_EN
        x = ", ".join(names.get(k, k) for k in st.threats)
        return airalert.kind_text(st.kinds, self.cfg.lang) + (f": {x}" if x else "") + f" · {st.place}"

    def air_line(self) -> str | None:
        """One line for status texts while an alert is on; the calmer yellow level when only that is on."""
        if not self.air:
            return None
        if not self.air.state.active:
            w = airalert.warn_text(self.air.state.warn, self.cfg.lang)
            return html.escape(w) if w else None
        st, t = self.air.state, self.t
        line = t["air_now"].format(k=airalert.kind_text(st.kinds, self.cfg.lang), p=html.escape(st.place),
                                   s=self.clock(st.since) if st.since else "?")
        if st.threats:
            line += "\n" + airalert.threat_text(st.threats, self.cfg.lang)
        return line

    async def check_air(self, context) -> None:
        if not self.air:
            return
        old = self.air.state
        try:
            new = await self.air.fetch(time.time())
            self._air_fails = 0
        except Exception as e:
            self._air_fails += 1
            if self._air_fails in (5, 60):
                log.warning("Air alerts check failing: %s", e)
            old.error = airalert.NEUTRAL_FAIL_UK       # screens show no source names; the reason is in the log
            return
        if self.neptun:   # the reason: what is flying, from NEPTUN (never turns an alert on or off)
            v = await self.neptun.fetch(time.time())
            new.nearby, new.tracks, new.inbound = v.nearby, v.tracks, v.inbound
            if new.active and not new.threats and v.types:
                new.threats, new.threat_source = list(v.types), "neptun"
        self.air.state = new
        said = getattr(self, "_air_said", old.active)     # what Telegram was last told: on or off
        # the main source, or a backup that took over because the main one is suspect (airalert.AirSuspect)
        trusted = new.source == (self.air.sources or [new.source])[0] or bool(new.error)
        if old.source and new.source != old.source:
            # a backup source took over (or the main one is back): sources differ in detail, so a difference
            # alone is not news. Announce only a real change from what Telegram was told, from a trusted source.
            log.info("Air alerts now from %s (was %s)", new.source, old.source)
            if not trusted or new.active == said:
                if new.active != old.active:
                    self.write_live()
                return
        if trusted and old.active != said:
            # a backup's silent view sits in between: announce against what Telegram was told, so an alert that
            # was never announced gets no all-clear, and an announced one gets its all-clear with its own start
            old = (getattr(self, "_air_said_state", None) or dc_replace(old, active=True)) if said \
                else dc_replace(old, active=False, level=None, warn=None)
        t, lang = self.t, self.cfg.lang
        silent = self.cfg.air_silent
        if new.active and not old.active:
            text = t["air_on"].format(k=airalert.kind_text(new.kinds, lang), p=html.escape(new.place))
            if new.threats:
                text += "\n" + t["air_threat"].format(x=airalert.threat_text(new.threats, lang))
            ib = airalert.inbound_text(new.inbound, lang)   # the nearest track heading at the city, with its ETA
            if ib:
                text += "\n" + html.escape(ib)
            # No NEPTUN credit in alerts: the owner put it in Settings → About only (2026-12-18), knowing its terms
            if new.notes:
                text += "\n<i>" + html.escape(new.notes) + "</i>"
            await self.broadcast(context, text, important=not silent, silent=silent, only=self.air_subscribers())
        elif new.active and old.active:
            added = [x for x in new.threats if x not in old.threats]
            if new.threat_source == "neptun":
                # tracks come and go every few seconds: announce only serious new kinds, at most every 10 min
                added = [x for x in added if x not in ("recon_drones", "unknown")
                         and x not in getattr(self, "_air_told", set())]
                if added and time.time() - getattr(self, "_air_more_at", 0) < 600:
                    added = []
                if added:
                    self._air_more_at = time.time()
                    self._air_told = getattr(self, "_air_told", set()) | set(added)
            if added:
                await self.broadcast(context, t["air_more"].format(x=airalert.threat_text(added, lang)), important=not silent,
                                     silent=silent, only=self.air_subscribers())
        elif not new.active and not old.active and new.warn and not old.warn:
            # yellow level: a possible threat, silent, at most once in 20 min (it can blink on and off)
            if time.time() - getattr(self, "_yellow_at", 0) > 1200:
                self._yellow_at = time.time()
                self._yellow_told = True
                await self.broadcast(context, html.escape(airalert.warn_text(new.warn, lang)) + "\n<i>" +
                                     ("Це ще не тривога. Якщо оголосять, напишу одразу." if lang == "uk" else
                                      "Not an alert yet. If one is declared, I'll tell you at once.") + "</i>",
                                     silent=True, only=self.air_subscribers())
        elif not new.active and not old.active and old.warn and not new.warn:
            down = getattr(self, "_air_down", None)
            self._air_down = None
            if down:
                # the red alert went yellow and now ended for real: this is the all-clear
                await self.broadcast(context, t["air_off"].format(p=html.escape(down["place"]),
                                                                  d=fmt_duration(time.time() - down["since"], t)),
                                     important=not silent, silent=silent, only=self.air_subscribers())
            elif getattr(self, "_yellow_told", False):
                await self.broadcast(context, "⚪️ " + ("Жовтий рівень знято" if lang == "uk" else "Yellow level lifted"),
                                     silent=True, only=self.air_subscribers())
            self._yellow_told = False
        if new.active:
            self._air_down, self._yellow_told = None, False
        if old.active and not new.active and old.checked:
            self._air_told = set()
            end = new.ended or time.time()                # the real end, not the end of the flicker grace
            if old.since:
                path = self.cfg.state_file.with_name("air_log.json")
                lg = safeio.read_json(path, []) or []
                lg.append({"start": old.since, "end": end, "threats": list(old.threats), "kinds": list(old.kinds)})
                safeio.write_json(path, lg[-400:])
            dur = fmt_duration(end - old.since, t) if old.since else ""
            if new.warn:
                # red went down to yellow: not an all-clear (that comes only when the alert really ends)
                self._air_down = {"since": old.since or time.time(), "place": old.place}
                self._yellow_told = True
                off = ("🟡 <b>Червоний рівень знято</b> · {p}\nДіє жовтий рівень: можлива загроза. Відбою ще немає."
                       if lang == "uk" else
                       "🟡 <b>Red level lifted</b> · {p}\nThe yellow level is on: a possible threat. Not all clear yet."
                       ).format(p=html.escape(new.warn.get("place") or old.place))
                await self.broadcast(context, off, silent=True, only=self.air_subscribers())
            else:
                off = t["air_off"].format(p=html.escape(old.place), d=dur)
                await self.broadcast(context, off, important=not silent, silent=silent, only=self.air_subscribers())
        if trusted or new.active != old.active:           # a backup's quiet view is not what Telegram was told
            self._air_said = new.active
            self._air_said_state = new if new.active else None
        if new.active != old.active or bool(new.warn) != bool(old.warn):
            self.write_live()
            await self.update_dashboards(context, force=True)

    # ---- smart features --------------------------------------------------------------
    def get_profile(self) -> smart.LoadProfile:
        if self.profile is None or time.time() - self._profile_at > 3600:
            self.profile = smart.LoadProfile(self.history.db, self.cfg.tz)
            self._profile_at = time.time()
        return self.profile

    def planned_off(self, start: float, end: float) -> list[tuple[float, float]]:
        """Scheduled outages overlapping [start, end] as epoch intervals."""
        if not self.sched:
            return []
        out = []
        d0 = datetime.fromtimestamp(start, self.cfg.tz).date()
        for k in range(3):
            day = d0 + timedelta(days=k)
            base = datetime(day.year, day.month, day.day, tzinfo=self.cfg.tz).timestamp()
            for a, b in self.sched.days.get(day.isoformat(), []) or []:
                a_, b_ = base + a * 60, base + b * 60
                if b_ > start and a_ < end:
                    out.append((a_, b_))
        return out

    def soc_forecast(self, hours: float = 24, step: int = 900) -> dict | None:
        """Expected battery % for the next hours: drains at the usual load during planned outages
        (or while the grid stays off), charges at the usual speed when the grid is on."""
        cached = getattr(self, "_fc", None)
        if cached and time.time() - cached[0] < 120:
            return cached[1]
        if not self._cache:
            return None
        r = self._cache[1]
        b, kwh = battery_info(r, self.cfg), battery_kwh(r, self.cfg)
        if b.soc is None or not kwh:
            return None
        prof = self.get_profile()
        now = time.time()
        end = now + hours * 3600
        off = self.planned_off(now, end)
        assume_off_until = None
        if self.state.grid == "off":
            back = self.schedule_power_back()
            assume_off_until = back or end            # no schedule: worst case, it stays off
        kw_cap = (self._gl_state().get("kw") if self.cfg.charge_strategy == "grid_limit" else None) or self.cfg.grid_limit_kw or 4
        ho = self.house_off(r)                      # house switched off: this outage drains only the inverter's idle
        soc, pts, empty_at, full_at = b.soc, [], None, None
        t = now
        while t <= end:
            grid_off = (assume_off_until and t < assume_off_until) or any(a <= t < b_ for a, b_ in off)
            pts.append([round(t), round(soc, 1), 0 if grid_off else 1])
            load = (prof.watts(t, outage=bool(grid_off)) if prof.ready else None) or b.load or 500
            if ho and assume_off_until and t < assume_off_until:
                load = ho["idle_w"] * 0.95
            dt_h = step / 3600
            if grid_off:
                soc -= load / 0.95 * dt_h / (kwh * 1000) * 100
                if soc <= self.cfg.battery_empty and empty_at is None:
                    empty_at = t
                soc = max(self.cfg.battery_empty, soc)
            else:
                w = max(300.0, min(kw_cap * 1000 - load, (self.cfg.charge_max_amps or 70) * 53))
                if soc >= 90:
                    w = min(w, 70 * 53 * (0.5 if soc >= 95 else 0.8))
                soc = min(100.0, soc + w * 0.95 * dt_h / (kwh * 1000) * 100)
                if soc >= 99.9 and full_at is None and b.soc < 99.9:
                    full_at = t
            t += step
        res = {"points": pts, "empty_at": empty_at, "full_at": full_at,
               "assumed_off": bool(assume_off_until and not self.schedule_power_back()),
               "min": min(p[1] for p in pts)}
        self._fc = (time.time(), res)
        return res

    def next_outage(self) -> tuple[float, float] | None:
        """The next scheduled outage (start, end) as epoch times, joining one that runs past midnight."""
        if not self.sched:
            return None
        today, now_m, tomorrow = self._now_min()
        base = lambda day: datetime.fromisoformat(day).replace(tzinfo=self.cfg.tz)
        spans = []
        for day in (today, tomorrow):
            for a, b in self.sched.days.get(day, []):
                spans.append([(base(day) + timedelta(minutes=a)).timestamp(), (base(day) + timedelta(minutes=b)).timestamp()])
        spans.sort()
        merged = []
        for a, b in spans:
            if merged and a <= merged[-1][1] + 60:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        now = time.time()
        for a, b in merged:
            if a > now:
                return a, b
        return None

    def usable_wh(self, r: Reading) -> float | None:
        b, kwh = battery_info(r, self.cfg), battery_kwh(r, self.cfg)
        if b.soc is None or not kwh:
            return None
        return kwh * 1000 * max(0.0, b.soc - self.cfg.battery_empty) / 100

    async def smart_tick(self, context) -> None:
        if not self._cache:
            return
        r = self._cache[1]
        now = time.time()
        try:
            if (self.cfg.downtime_notices and self._prev_live and now - self._prev_live > 900
                    and not getattr(self, "_gap_told", False)):
                self._gap_told = True
                await self.notify_owners(context, self.t["gap"].format(a=self.clock(self._prev_live), b=self.clock(now),
                                                                       d=fmt_duration(now - self._prev_live, self.t)), kind="insights")
            prof = self.get_profile()
            b = battery_info(r, self.cfg)
            top = smart.unusual_load(prof, b.load, r.collected_at or now)
            if top and now - self._anomaly_at.get("load", 0) > 3 * 3600:
                self._anomaly_at["load"] = now
                await self.notify_owners(context, self.t["anom_load"].format(p=self.fmt_w(b.load), u=self.fmt_w(top)), kind="insights")
            await self.check_precharge(context, r, prof)
            await self.check_appliance_hint(context, r)
        except Exception as e:
            log.warning("Smart checks failed: %s", e)

    # ---- morning brief --------------------------------------------------------------------
    def church_lines(self, now: float) -> list[str]:
        """Today's church items from church.json (written by the Nest Hub service)."""
        d = safeio.read_json(self.cfg.state_file.with_name("church.json"), {}) or {}
        end_of_day = day_start(self.cfg.tz, -1)
        out = []
        for it in d.get("items") or []:
            try:
                st = float(it.get("start"))
            except (TypeError, ValueError):
                continue
            if now - 3600 <= st < end_of_day:
                place = f" · {it['place']}" if it.get("place") else ""
                out.append(f"⛪️ {self.clock(st)} {html.escape(str(it.get('title') or ''))}{html.escape(place)}")
        return out[:3]

    def morning_brief(self) -> dict:
        uk = self.cfg.lang == "uk"
        now = time.time()
        today = datetime.now(self.cfg.tz)
        days_uk = ["понеділок", "вівторок", "середа", "четвер", "пʼятниця", "субота", "неділя"]
        head = (f"☀️ <b>Доброго ранку!</b> {days_uk[today.weekday()].capitalize()}, {today:%d.%m}" if uk
                else f"☀️ <b>Good morning!</b> {today:%A, %d %b}")
        lines = []
        if self.sched:
            tday, _, _ = self._now_min()
            lines.append(self.day_text(tday) if tday in self.sched.days else
                         ("🗓 Графік на сьогодні ще не опубліковано" if uk else "🗓 Today's schedule isn't out yet"))
            banner = self.emergency_banner()
            if banner:
                lines.append(banner)
        r = self._cache[1] if self._cache else None
        if r:
            b = battery_info(r, self.cfg)
            grid = ("💡 Світло є" if self.state.grid == "on" else "🔌 Світла немає") if uk else \
                   ("💡 Grid on" if self.state.grid == "on" else "🔌 Grid off")
            batt = f" · 🔋 {b.soc:.0f}%" if b.soc is not None else ""
            lines.append(grid + batt)
            rd = self.readiness(r)
            if rd and rd.get("text"):
                lines.append("⏱ " + rd["text"])
        f = self.weather.forecast if self.weather else None
        if f and f.days:
            d0 = f.days[0]
            lines.append(f"{weather.icon(d0.code)} {d0.tmin:.0f}…{d0.tmax:.0f}°, {weather.describe(d0.code, self.cfg.lang)}")
            risk = self._risk_line(f, 0)
            if risk:
                lines.append(risk)
        try:
            yday = drop_report.day_key(now - 86400, self.cfg.tz)
            dl = self.drops.day_line(yday, uk)
            if dl:
                lines.append(dl)
        except Exception as e:
            log.debug("drops line: %s", e)
        lines += self.church_lines(now)
        if self.air and self.air.state.active:
            lines.append(self.air_line() or "")
        lines = [x for x in lines if x]
        return {"text": head + "\n\n" + "\n".join(lines), "lines": [re.sub(r"<[^>]+>", "", x) for x in lines],
                "title": re.sub(r"<[^>]+>", "", head), "at": now}

    async def send_morning_brief(self, context) -> None:
        if self.weather:
            await self.weather.get()
        brief = self.morning_brief()
        self._brief = brief
        self.write_live()
        await self.broadcast(context, brief["text"], silent=True, kind="brief")

    # ---- schedule accuracy ----------------------------------------------------------------
    def schedule_accuracy(self, days: int = 7) -> dict | None:
        if not self.sched:
            return None
        from history import _off_spans, _planned_spans
        now = time.time()
        start = day_start(self.cfg.tz, days)
        planned = [x for x in _planned_spans(self.sched.days, self.cfg.tz, start, now) if x[1] <= now]
        actual = _off_spans(self.history, start, now)
        acc = smart.schedule_accuracy(planned, actual, days)
        d = acc.as_dict()
        uk = self.cfg.lang == "uk"
        if acc.ready and acc.match_pct is not None:
            txt = (f"Графік справдився на {acc.match_pct}%" if uk else f"The schedule held {acc.match_pct}% of the time")
            if acc.start_delay_min is not None and abs(acc.start_delay_min) >= 3:
                late = acc.start_delay_min > 0
                txt += ((f"; вимикають у середньому на {abs(acc.start_delay_min):.0f} хв {'пізніше' if late else 'раніше'}")
                        if uk else (f"; cuts come {abs(acc.start_delay_min):.0f} min {'late' if late else 'early'} on average"))
            if acc.extra_h >= 0.5:
                txt += (f"; поза графіком {self.n(acc.extra_h)} год" if uk else f"; {acc.extra_h:.1f} h off outside the plan")
            d["text"] = txt
        return d

    def outage_prediction(self, days: int = 14) -> dict | None:
        """Planned cuts for the next 36 h with a learned confidence and the usual delay (cached 5 min)."""
        if not self.sched:
            return None
        c = getattr(self, "_opred", None)
        if c and time.time() - c[0] < 300:
            return c[1]
        from history import _off_spans, _planned_spans
        now = time.time()
        start = day_start(self.cfg.tz, days)
        try:
            planned = [x for x in _planned_spans(self.sched.days, self.cfg.tz, start, now) if x[1] <= now]
            actual = _off_spans(self.history, start, now)
            up = [x for x in self.planned_off(now, now + 36 * 3600) if x[1] > now]
            res = smart.outage_forecast(planned, actual, up, now, self.cfg.tz, days)
        except Exception as e:
            log.warning("Outage prediction failed: %s", e)
            return None
        self._opred = (now, res)
        return res

    def attack_insight(self) -> dict | None:
        c = getattr(self, "_atk", None)
        if c and time.time() - c[0] < 1800:
            return c[1]
        alerts = safeio.read_json(self.cfg.state_file.with_name("air_log.json"), []) or []
        if not alerts:
            return None
        from history import _off_spans
        now = time.time()
        try:
            res = smart.attack_pattern(alerts, _off_spans(self.history, now - 60 * 86400, now), self.cfg.tz, now)
        except Exception as e:
            log.warning("Attack pattern: %s", e)
            return None
        self._atk = (now, res)
        return res

    def attack_line(self) -> str | None:
        a = self.attack_insight()
        if not a or not a["ready"] or a["pct"] is None:
            return None
        uk = self.cfg.lang == "uk"
        lag = f", зазвичай через {a['lag_h'][0]:g}–{a['lag_h'][1]:g} год" if uk and a["lag_h"] else \
              (f", usually {a['lag_h'][0]:g}-{a['lag_h'][1]:g} h later" if a["lag_h"] else "")
        base = (f" (звичайно {a['baseline_pct']}%)" if uk else f" (usually {a['baseline_pct']}%)") if a["baseline_pct"] is not None else ""
        return ((f"• після довгих нічних тривог світло зникало в {a['followed']} з {a['nights']} випадків{lag}{base}") if uk else
                (f"• after long night alerts the power went out {a['followed']} of {a['nights']} times{lag}{base}"))

    def prediction_text(self, limit: int = 3) -> str | None:
        p = self.outage_prediction()
        atk = self.attack_line()
        wx = None
        if self.weather and self.weather.forecast:
            f = self.weather.forecast
            low = f.min_temp(time.time(), time.time() + 36 * 3600)
            if low is not None and low <= -10:
                wx = (f"• мороз до {low:.0f} °C: більше навантаження на мережу і дім" if self.cfg.lang == "uk"
                      else f"• frost down to {low:.0f} °C: more load on the grid and the house")
        if (not p or (not p["cuts"] and not p["unplanned"])) and not atk and not wx:
            return None
        p = p or {"cuts": [], "unplanned": [], "history": 0}
        uk = self.cfg.lang == "uk"
        lines = []
        for c in p["cuts"][:limit]:
            shift = ""
            if p["history"] >= 3 and abs(p.get("start_delay_min") or 0) >= 5:
                shift = (f", зазвичай о {self.clock(c['pred_start'])}" if uk else f", usually at {self.clock(c['pred_start'])}")
            lines.append(f"• {self.clock(c['start'])}–{self.clock(c['end'])}: " +
                         (f"ймовірність {c['confidence']}%{shift}" if uk else f"{c['confidence']}% likely{shift}"))
        for x in p["unplanned"][:2]:
            lines.append(("• поза графіком близько " if uk else "• outside the plan around ")
                         + f"{x['hour']:02d}:00: {x['risk']}%")
        lines += [x for x in (atk, wx) if x]
        head = "🔮 <b>Прогноз відключень</b>" if uk else "🔮 <b>Outage forecast</b>"
        note = ((f"\n<i>з {p['history']} відключень за графіком за 2 тижні</i>" if uk else
                 f"\n<i>from {p['history']} planned cuts in 2 weeks</i>") if p["history"] else
                ("\n<i>ще вчуся: мало історії</i>" if uk else "\n<i>still learning: little history</i>"))
        return head + "\n" + "\n".join(lines) + note

    # ---- evening outlook, economy advice, weekly battery and monthly reports (user 2026-12-15) ----------------
    ECO_SOC = 40               # economy advice offered at or below this charge while the grid is off

    def _uk(self) -> bool:
        return self.cfg.lang == "uk"

    @staticmethod
    def _soc_near(pts: list, ts: float) -> float | None:
        best = min(pts, key=lambda p: abs(p[0] - ts)) if pts else None
        return best[1] if best and abs(best[0] - ts) <= 1800 else None

    def evening_window(self, now: float | None = None) -> tuple[float, float, bool]:
        """(start, end, night_only): 17:00 to 07:00 tomorrow; after midnight and before 07:00, now to 07:00."""
        now = now or time.time()
        dt = datetime.fromtimestamp(now, self.cfg.tz)
        day0 = dt.replace(hour=0, minute=0, second=0, microsecond=0)
        if dt.hour < 7:
            return now, (day0 + timedelta(hours=7)).timestamp(), True
        return max(now, (day0 + timedelta(hours=17)).timestamp()), (day0 + timedelta(days=1, hours=7)).timestamp(), False

    def evening_text(self, now: float | None = None) -> str:
        """«Що буде ввечері?»: planned cuts tonight with how often the schedule really holds, the expected
        battery charge through the night, and whether it lasts. Forecast only."""
        now = now or time.time()
        uk = self._uk()
        start, end, night = self.evening_window(now)
        hm = lambda ts: datetime.fromtimestamp(ts, self.cfg.tz).strftime("%H:%M")
        head = (("🌙 <b>До ранку</b>" if night else "🌆 <b>Вечір і ніч</b>") if uk else
                ("🌙 <b>Until morning</b>" if night else "🌆 <b>Tonight</b>")) + f" ({hm(start)}–{hm(end)})"
        lines = [head]
        b = battery_info(self._cache[1], self.cfg) if self._cache else None
        st = self.state
        now_line = (("💡 Зараз світло є" if uk else "💡 Power is on now") if st.grid == "on" else
                    ("🔌 Зараз світла немає" if uk else "🔌 Power is off now") if st.grid == "off" else "❔")
        if b and b.soc is not None:
            now_line += f" · 🔋 {b.soc:.0f}%"
        lines.append(now_line)
        if self.air and getattr(self.air.state, "active", False):
            lines.append("🚨 Зараз повітряна тривога" if uk else "🚨 Air alert right now")
        elif self.air and getattr(self.air.state, "warn", None):
            lines.append("🟡 Жовтий рівень: можлива загроза" if uk else "🟡 Yellow level: possible threat")
        banner = self.emergency_banner()
        if banner:
            lines.append(banner)
        # planned cuts in the window, with the learned odds
        cuts = []
        p = self.outage_prediction()
        if p and p.get("cuts"):
            cuts = [(c["start"], c["end"], c.get("confidence")) for c in p["cuts"] if c["end"] > start and c["start"] < end]
        elif self.sched:
            cuts = [(a, b_, None) for a, b_ in self.planned_off(start, end)]
        if cuts:
            for a, b_, conf in cuts[:4]:
                odds = (f" · справджується ~{conf}%" if uk else f" · holds ~{conf}% of the time") if conf is not None else ""
                lines.append(f"🔌 {('зараз' if uk else 'now') if a < now else hm(a)}–{hm(b_)} " + ("за графіком" if uk else "planned") + odds)
        elif self.sched:
            lines.append("🔌 Відключень за графіком немає" if uk else "🔌 No planned cuts")
        # battery through the night (assumes the planned cuts happen: the careful view)
        fc = self.soc_forecast()
        pts = [x for x in (fc or {}).get("points") or [] if start - 900 <= x[0] <= end + 900]
        if pts:
            s0, s1 = self._soc_near(pts, start), self._soc_near(pts, end)
            low = min(pts, key=lambda x: x[1])
            parts = []
            if s0 is not None and start > now + 900:
                parts.append(f"{hm(start)} ≈ {s0:.0f}%")
            if s1 is not None:
                parts.append(f"{hm(end)} ≈ {s1:.0f}%")
            text = "🔋 " + " → ".join(parts) if parts else "🔋"
            if s1 is not None and low[1] < min(s0 if s0 is not None else 101, s1) - 2:
                text += (f", найнижче {low[1]:.0f}% о {hm(low[0])}" if uk else f", lowest {low[1]:.0f}% at {hm(low[0])}")
            lines.append(text)
            if st.grid == "on" and cuts and cuts[0][0] > now + 900:
                at = self._soc_near((fc or {}).get("points") or [], cuts[0][0])
                if at is not None:
                    lines.append((f"До відключення о {hm(cuts[0][0])} батарея буде ≈ {at:.0f}%" if uk else
                                  f"By the {hm(cuts[0][0])} cut the battery will be ≈ {at:.0f}%"))
            empty = (fc or {}).get("empty_at")
            if empty and start - 900 <= empty <= end:
                lines.append((f"⚠️ Якщо графік справдиться, батарея може сісти близько {hm(empty)}. "
                              f"Поради, як дотягнути: /economy" if uk else
                              f"⚠️ If the schedule holds, the battery may run out around {hm(empty)}. Tips: /economy"))
            elif cuts or st.grid == "off":
                lines.append("✅ Батареї вистачить на всю ніч" if uk else "✅ The battery lasts the whole night")
        atk = self.attack_line()
        if atk and not night:
            lines.append(atk.replace("• ", "🛰 ", 1))
        if self.weather and self.weather.forecast:
            low_t = self.weather.forecast.min_temp(start, end)
            if low_t is not None:
                lines.append((f"🌡 Уночі до {low_t:.0f} °C" if uk else f"🌡 Down to {low_t:.0f} °C overnight")
                             + ((": холод, будинок споживає більше" if uk else ": cold, the house uses more") if low_t <= -10 else ""))
        lines.append("<i>" + ("Прогноз, а не обіцянка: графік часто не справджується." if uk else
                              "A forecast, not a promise: the schedule often doesn't hold.") + "</i>")
        return "\n".join(lines)

    async def cmd_evening(self, update, context) -> None:
        if update.callback_query:
            await update.callback_query.answer()
        if not self.allowed(update.effective_chat.id, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        if not self._cache:
            try:
                await self.fetch(max_cache=120)
            except Exception as e:
                log.info("Evening: no live data: %s", e)
        await update.effective_message.reply_html(self.evening_text(), reply_markup=self.keyboard(update.effective_chat.id))

    # «Режим економії»: advice only, nothing on the inverter changes
    ECO_TIPS_UK = ("чайник і праска беруть ~2 кВт: вмикати по одному й коротко",
                   "пральну машину відкласти до світла",
                   "холодильник лишити: він бере мало й нечасто",
                   "роутер, телефони, лампи: майже не впливають")
    ECO_TIPS_EN = ("kettle and iron take ~2 kW: one at a time and briefly",
                   "washing machine: wait for the grid",
                   "keep the fridge on: it uses little",
                   "router, phones, lamps: barely matter")

    def economy_due(self, b) -> bool:
        if self.state.grid != "off" or b is None or b.soc is None or b.soc > self.ECO_SOC:
            return False
        back = self.schedule_power_back()
        r = self._cache[1] if self._cache else None
        lasts = self.learned_runtime(r) if r else None
        if lasts is None and b.hours_left is not None:
            lasts = b.hours_left * 3600
        return back is None or lasts is None or time.time() + lasts < back

    def economy_text(self) -> str:
        uk = self._uk()
        r = self._cache[1] if self._cache else None
        if not r:
            return "Немає свіжих даних." if uk else "No fresh data."
        b = battery_info(r, self.cfg)
        now = time.time()
        lines = ["🪫 <b>Режим економії</b>" if uk else "🪫 <b>Saving mode</b>"]
        wh = self.usable_wh(r)
        if self.state.grid == "on":
            lines.append(("Зараз світло є, економити не треба. Порада стане корисною, коли світла не буде й заряду мало."
                          if uk else "The grid is on: no need to save now. This helps when the power is out and the battery is low."))
            return "\n".join(lines)
        soc = f"{b.soc:.0f}%" if b.soc is not None else "?"
        load = f"{b.load:.0f} Вт" if uk and b.load else (f"{b.load:.0f} W" if b.load else "?")
        lines.append((f"🔋 {soc}, дім зараз бере {load}" if uk else f"🔋 {soc}, the house uses {load} now"))
        back = self.schedule_power_back()
        if back and wh:
            need = wh / max(0.25, (back - now) / 3600) * 0.95
            lines.append((f"Щоб дотягнути до світла за графіком ({self.clock(back)}), тримайте в середньому "
                          f"<b>до {need:.0f} Вт</b>" if uk else
                          f"To last until the scheduled return ({self.clock(back)}), keep the average "
                          f"<b>under {need:.0f} W</b>"))
            if b.load and b.load > need:
                lines.append((f"Це на {b.load - need:.0f} Вт менше, ніж зараз." if uk else
                              f"That is {b.load - need:.0f} W less than now."))
            elif b.load:
                lines.append("Зараз ви вкладаєтесь, так тримати." if uk else "You're within that now, keep it up.")
        elif wh:
            for w in (300, 500):
                lines.append((f"При {w} Вт вистачить на ≈ {fmt_duration(wh * 0.95 / w * 3600, self.t)}" if uk else
                              f"At {w} W it lasts ≈ {fmt_duration(wh * 0.95 / w * 3600, self.t)}"))
        if b.load and wh:
            lines.append((f"Як зараз: ≈ {fmt_duration(wh * 0.95 / b.load * 3600, self.t)}" if uk else
                          f"As now: ≈ {fmt_duration(wh * 0.95 / b.load * 3600, self.t)}"))
        lines.append("")
        lines += ["• " + x for x in (self.ECO_TIPS_UK if uk else self.ECO_TIPS_EN)]
        lines.append("<i>" + ("Це лише поради: налаштування інвертора не змінюються." if uk else
                              "Advice only: no inverter settings change.") + "</i>")
        return "\n".join(lines)

    def economy_kb(self):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        return InlineKeyboardMarkup([[InlineKeyboardButton("🪫 Режим економії" if self._uk() else "🪫 Saving mode",
                                                           callback_data="economy")]])

    async def cmd_economy(self, update, context) -> None:
        if update.callback_query:
            await update.callback_query.answer()
        if not self.allowed(update.effective_chat.id, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        await update.effective_message.reply_html(self.economy_text())

    # weekly battery report: health + how hard it worked; battery_week.json and live.json for the Mac widget
    def track_battery_temp(self, r: Reading, now: float) -> None:
        temp = None
        for k in ("BMSTemperature", "Temperature- Battery"):
            temp = r.number(k)
            if temp is not None and -40 < temp < 90:
                break
            temp = None
        if temp is None:
            return
        day = datetime.fromtimestamp(now, self.cfg.tz).strftime("%Y-%m-%d")
        d = getattr(self, "_btemps", None)
        if d is None:
            d = self._btemps = safeio.read_json(self.cfg.state_file.with_name("battery_temps.json"), {}) or {}
        lo, hi = d.get(day, [temp, temp])
        if temp < lo or temp > hi or day not in d:
            d[day] = [min(lo, temp), max(hi, temp)]
            for k in sorted(d)[:-21]:
                d.pop(k, None)
            safeio.write_json(self.cfg.state_file.with_name("battery_temps.json"), d)

    def battery_week_data(self, now: float | None = None) -> dict:
        now = now or time.time()
        r = self._cache[1] if self._cache else None
        h = getattr(self, "_health", None) or {}
        cap = h.get("capacity_kwh") or (battery_kwh(r, self.cfg) if r else None)
        wk = smart.battery_week(self.history.db, now - 7 * 86400, now, cap)
        prev = smart.battery_week(self.history.db, now - 14 * 86400, now - 7 * 86400, cap)
        temps = safeio.read_json(self.cfg.state_file.with_name("battery_temps.json"), {}) or {}
        days = [datetime.fromtimestamp(now - k * 86400, self.cfg.tz).strftime("%Y-%m-%d") for k in range(7)]
        tv = [temps[d] for d in days if d in temps]
        wk["temp_min"] = min(x[0] for x in tv) if tv else None
        wk["temp_max"] = max(x[1] for x in tv) if tv else None
        tips, status = [], h.get("status") or "unknown"
        if wk["deep"] >= 3:
            tips.append("deep")
        if wk["temp_min"] is not None and wk["temp_min"] < self.COLD_C:
            tips.append("cold")
        if wk["temp_max"] is not None and wk["temp_max"] > self.HOT_C:
            tips.append("hot")
        if status in ("watch", "low"):
            tips.append("capacity")
        return {"at": now, "week": wk, "prev": {k: prev[k] for k in ("out_kwh", "in_kwh", "cycles", "min_soc", "deep")},
                "health": {k: h.get(k) for k in ("status", "icon", "capacity_kwh", "pct_of_rated", "fade_pct_year",
                                                  "efficiency_pct", "text")},
                "tips": tips, "verdict": "ok" if not tips else "watch"}

    def battery_week_text(self, d: dict) -> str:
        uk = self._uk()
        w, p, h = d["week"], d["prev"], d["health"]
        lines = ["🔋 <b>Батарея за тиждень</b>" if uk else "🔋 <b>Battery this week</b>"]
        icon = h.get("icon") or "⚪️"
        if h.get("text"):
            lines.append(f"{icon} {html.escape(h['text'])}")
        if w["out_kwh"] is not None:
            cyc = f" ≈ {self.n(w['cycles'])} " + ("повних циклів" if uk else "full cycles") if w.get("cycles") is not None else ""
            trend = ""
            if p.get("out_kwh"):
                trend = f" ({'тиждень тому' if uk else 'a week before'} {p['out_kwh']:.0f})"
            lines.append((f"⬇️ Віддала дому {w['out_kwh']:.0f} кВт·год{cyc}{trend}" if uk else
                          f"⬇️ Gave the house {w['out_kwh']:.0f} kWh{cyc}{trend}"))
        if w["min_soc"] is not None:
            when = datetime.fromtimestamp(w["min_soc_at"], self.cfg.tz).strftime("%d.%m %H:%M") if w["min_soc_at"] else ""
            lines.append((f"📉 Найнижчий заряд {w['min_soc']:.0f}% ({when})" if uk else
                          f"📉 Lowest charge {w['min_soc']:.0f}% ({when})")
                         + ((f", нижче 20%: {w['low_hours']:.0f} год" if uk else f", below 20%: {w['low_hours']:.0f} h")
                            if w["low_hours"] >= 0.5 else ""))
        if w["full_hours"]:
            lines.append((f"🔝 Повна (100%) {w['full_hours']:.0f} год" if uk else f"🔝 Full (100%) for {w['full_hours']:.0f} h"))
        if w.get("temp_min") is not None:
            lines.append(f"🌡 {w['temp_min']:.0f}…{w['temp_max']:.0f} °C")
        tip_text = {"deep": ("Часто розряджалась нижче 20%: це нормально під час відключень, але глибокі розряди старять швидше."
                             if uk else "Often below 20%: normal in outages, but deep discharges age it faster."),
                    "cold": ("Було холодно: заряд нижче 0 °C шкодить, BMS обмежує струм." if uk
                             else "It got cold: charging below 0 °C wears it; the BMS limits current."),
                    "hot": ("Було гаряче: перевірте вентиляцію." if uk else "It got hot: check ventilation."),
                    "capacity": ("Ємність знизилась помітніше, ніж зазвичай: варто глянути прошивку BMS." if uk
                                 else "Capacity dropped more than usual: worth checking the BMS firmware.")}
        if d["tips"]:
            lines += ["💡 " + tip_text[t] for t in d["tips"] if t in tip_text]
        else:
            lines.append("💚 " + ("Усе в нормі." if uk else "All good."))
        return "\n".join(lines)

    async def refresh_battery_week(self, context=None) -> dict | None:
        try:
            d = await asyncio.to_thread(self.battery_week_data)
        except Exception as e:
            log.warning("Battery week: %s", e)
            return None
        d["text"] = _plain_html(self.battery_week_text(d))
        self._bweek = d
        safeio.write_json(self.cfg.state_file.with_name("battery_week.json"), d)
        return d

    async def battery_week_report(self, context) -> None:
        d = await self.refresh_battery_week(context)
        if d:
            await self.notify_owners(context, self.battery_week_text(d), silent=True, kind="insights")

    async def cmd_battery_week(self, update, context) -> None:
        if update.callback_query:
            await update.callback_query.answer()
        if not self.allowed(update.effective_chat.id, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        d = await self.refresh_battery_week(context)
        await update.effective_message.reply_html(self.battery_week_text(d) if d else "—")

    # monthly report: hours without power, kWh, hryvnias
    def month_bounds(self, year: int, month: int) -> tuple[float, float]:
        a = datetime(year, month, 1, tzinfo=self.cfg.tz)
        b = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=self.cfg.tz)
        return a.timestamp(), b.timestamp()

    def month_data(self, year: int, month: int) -> dict:
        a, b = self.month_bounds(year, month)
        b = min(b, time.time())
        p = self.history.period(a, b)
        e = smart.month_energy(self.history.db, a, b)
        tariff = float(os.getenv("TARIFF_UAH", "4.32") or 4.32)
        gen = float(os.getenv("GEN_UAH_KWH", "25") or 25)
        return {"year": year, "month": month, "from": a, "to": b, "covered_h": round(p.covered / 3600, 1),
                "off_h": round(p.off_seconds / 3600, 1), "outages": p.outages, "longest_h": round(p.longest / 3600, 1),
                "house_kwh": e["house"], "grid_kwh": e["grid"], "battery_off_kwh": e["battery_off"] or 0.0,
                "tariff": tariff, "gen_uah_kwh": gen,
                "grid_uah": round((e["grid"] or 0) * tariff), "battery_value_uah": round((e["battery_off"] or 0) * gen)}

    MONTHS_UK = ("січень", "лютий", "березень", "квітень", "травень", "червень", "липень", "серпень",
                 "вересень", "жовтень", "листопад", "грудень")

    def month_text(self, d: dict) -> str:
        uk = self._uk()
        name = self.MONTHS_UK[d["month"] - 1] if uk else datetime(d["year"], d["month"], 1).strftime("%B")
        days = (d["to"] - d["from"]) / 86400
        lines = [f"📅 <b>{'Підсумок місяця' if uk else 'Month in review'}: {name} {d['year']}</b>"]
        if d["covered_h"] < days * 24 * 0.8:
            lines.append(("<i>Дані не за весь місяць.</i>" if uk else "<i>Data covers part of the month.</i>"))
        lines.append((f"🔌 Без світла {d['off_h']:.0f} год за {days:.0f} дн. ({self.n(d['off_h'] / max(days, 1))} год на день), "
                      f"відключень {d['outages']}, найдовше {self.n(d['longest_h'])} год" if uk else
                      f"🔌 Without power {d['off_h']:.0f} h in {days:.0f} days ({d['off_h'] / max(days, 1):.1f} h a day), "
                      f"{d['outages']} outages, longest {d['longest_h']:.1f} h"))
        if d["house_kwh"] is not None:
            lines.append((f"🏠 Дім спожив {d['house_kwh']:.0f} кВт·год" if uk else f"🏠 The house used {d['house_kwh']:.0f} kWh"))
        if d["grid_kwh"] is not None:
            lines.append((f"↘️ З мережі {d['grid_kwh']:.0f} кВт·год ≈ {d['grid_uah']:,} грн за тарифом {self.ng(d['tariff'])} грн"
                          if uk else f"↘️ From the grid {d['grid_kwh']:.0f} kWh ≈ {d['grid_uah']:,} UAH at {d['tariff']:g} UAH/kWh").replace(",", " "))
        if d["battery_off_kwh"]:
            lines.append((f"🔋 Батарея тримала дім без світла: {d['battery_off_kwh']:.0f} кВт·год. Генератор за це взяв би "
                          f"≈ {d['battery_value_uah']:,} грн пального (≈{self.ng(d['gen_uah_kwh'])} грн/кВт·год)" if uk else
                          f"🔋 The battery ran the house in outages: {d['battery_off_kwh']:.0f} kWh. A generator would have burned "
                          f"≈ {d['battery_value_uah']:,} UAH of fuel (≈{d['gen_uah_kwh']:g} UAH/kWh)").replace(",", " "))
        return "\n".join(lines)

    async def monthly_report(self, context) -> None:
        """On the 1st: last month's report to everyone (silent)."""
        now = datetime.now(self.cfg.tz)
        if now.day != 1:
            return
        y, m = (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
        try:
            d = await asyncio.to_thread(self.month_data, y, m)
        except Exception as e:
            log.warning("Monthly report: %s", e)
            return
        safeio.write_json(self.cfg.state_file.with_name("month_report.json"), d)
        await self.broadcast(context, self.month_text(d), kind="summary", silent=True)

    async def cmd_month(self, update, context) -> None:
        if update.callback_query:
            await update.callback_query.answer()
        if not self.allowed(update.effective_chat.id, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        now = datetime.now(self.cfg.tz)
        args = getattr(context, "args", None) or []
        y, m = now.year, now.month
        if args and args[0] in ("prev", "минулий", "last"):
            y, m = (y - 1, 12) if m == 1 else (y, m - 1)
        d = await asyncio.to_thread(self.month_data, y, m)
        await update.effective_message.reply_html(self.month_text(d), reply_markup=self.keyboard(update.effective_chat.id))

    # ---- appliance hints ----------------------------------------------------------------
    def appliance_hint(self, r) -> dict | None:
        """'go': strong grid, full battery, no outage soon: a good time for the washing machine or the iron.
        'wait': an outage is near, the grid is weak, or the house runs on battery."""
        if not r:
            return None
        uk = self.cfg.lang == "uk"
        b = battery_info(r, self.cfg)
        vs = list(grid_voltages(r, self.cfg.voltage_keys).values())
        v = max(vs) if vs else None
        now = time.time()
        out = self.next_outage()
        soon = out and out[0] - now <= 90 * 60
        strong_v = max(200.0, self.ramp.bands[-1][0] if self.ramp and self.ramp.bands else 200.0)
        weak_v = self.cfg.low_voltage_alert or 165
        if self.state.grid == "off":
            return {"kind": "wait", "reason": "battery",
                    "text": "Працюємо від батареї: пральку і праску краще відкласти" if uk
                    else "Running on battery: better hold off the washing machine and the iron"}
        if soon:
            return {"kind": "wait", "reason": "outage", "at": out[0],
                    "text": (f"Відключення о {self.clock(out[0])}: пральку і праску краще відкласти" if uk
                             else f"Outage at {self.clock(out[0])}: better hold off the washing machine and the iron")}
        if v is not None and v < weak_v:
            return {"kind": "wait", "reason": "weak",
                    "text": (f"Мережа слабка ({v:.0f} В): пральку і праску краще відкласти" if uk
                             else f"Weak grid ({v:.0f} V): better hold off the washing machine and the iron")}
        if v is not None and v >= strong_v and (b.soc or 0) >= 95:
            return {"kind": "go", "reason": "strong",
                    "text": (f"Зараз добре вмикати пральку чи праску: мережа {v:.0f} В, батарея {b.soc:.0f}%" if uk
                             else f"Good time for the washing machine or the iron: grid {v:.0f} V, battery {b.soc:.0f}%")}
        return {"kind": "neutral", "reason": None, "text": None}

    async def check_appliance_hint(self, context, r) -> None:
        h = self.appliance_hint(r)
        self._hint = h
        if not h or not self.cfg.appliance_hints or self.quiet_now():
            return
        key = (h["kind"], h["reason"], round((h.get("at") or 0) / 300))   # same outage = same key
        if h["kind"] == "neutral" or key == getattr(self, "_hint_told", None):
            return
        last = getattr(self, "_hint_at", 0)
        if h["kind"] == "go" and time.time() - last < 3 * 3600:     # at most every 3 h for 'go'
            return
        if h["kind"] == "wait" and h["reason"] != "outage":          # weak grid / battery: the panel shows it
            return
        self._hint_told, self._hint_at = key, time.time()
        await self.notify_owners(context, ("🧺 " if h["kind"] == "go" else "⏳ ") + html.escape(h["text"]), silent=True, kind="insights")

    async def check_precharge(self, context, r: Reading, prof) -> None:
        if self.cfg.precharge == "off" or not self.ramp or self.state.grid != "on":
            return
        now = time.time()
        if self._precharge and now >= self._precharge["until"]:
            self.end_precharge()
        out = self.next_outage()
        b = battery_info(r, self.cfg)
        cold = self.weather.forecast.min_temp(*out) if (out and self.weather and self.weather.forecast) else None
        extra = weather.cold_margin(cold)
        adv = smart.precharge_advice(prof, b.soc, battery_kwh(r, self.cfg), self.cfg.battery_empty, out,
                                     margin=1.15 * extra)
        if not adv or adv.start in self._precharge_offered or self._precharge:
            return
        self._precharge_offered = {x for x in self._precharge_offered if x > now - 86400}  # stays small
        self._precharge_offered.add(adv.start)
        t = self.t
        text = t["pc_offer"].format(s=self.clock(adv.start), e=self.clock(adv.end), need=self.n(adv.need_kwh),
                                    have=self.n(adv.have_kwh), soc=f"{adv.target_soc:.0f}", h=fmt_duration(adv.hours_to_start * 3600, t))
        if extra > 1:
            text += "\n" + t["wx_cold"].format(t=f"{cold:.0f}", m=f"{(extra - 1) * 100:.0f}")
        if self.cfg.charge_mode == "on":
            # the bot drives charging itself (user, 2026-12-12): no advice message, just act if allowed
            if self.cfg.precharge == "auto":
                self.start_precharge(adv.start, adv.target_soc)
            log.info("Pre-charge advice not sent: charge control is on (%s)", adv.target_soc)
            return
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(t["pc_yes"], callback_data=f"pc:{int(adv.start)}:{int(adv.target_soc)}"),
                                    InlineKeyboardButton(t["pc_no"], callback_data="pc_no")]])
        await self.notify_owners(context, text, kb, kind="insights")   # manual charging: the advice is useful

    def start_precharge(self, until: float, target: float) -> None:
        self._precharge = {"until": until, "target": target, "hold": self.ramp.hold_seconds, "gap": self.ramp.min_gap_seconds}
        self.ramp.hold_seconds, self.ramp.min_gap_seconds = 0, 60   # climb every reading, voltage steps still apply
        log.info("Pre-charge on until %s, target %s%%", self.clock(until), target)

    def end_precharge(self) -> None:
        if self._precharge:
            self.ramp.hold_seconds, self.ramp.min_gap_seconds = self._precharge["hold"], self._precharge["gap"]
            self._precharge = None

    async def on_precharge(self, update, context) -> None:
        q = update.callback_query
        if q.from_user.id not in self.state.owners:
            return await q.answer()
        await q.answer()
        if q.data == "pc_no":
            return await q.edit_message_reply_markup(None)
        _, until, target = q.data.split(":")
        if self.cfg.charge_mode != "on":
            return await q.message.reply_html(self.t["auto_not_live"])
        self.start_precharge(float(until), float(target))
        await q.edit_message_reply_markup(None)
        await q.message.reply_html(self.t["pc_started"])

    async def suggest_tuning(self, context, manual_update=None) -> None:
        if not self.ramp or self.cfg.tune == "off":
            return
        first = self.ramp.bands[0][0] if self.ramp.bands else 150   # never start lower than you chose
        res = smart.tune_bands(self.history.db, self.cfg.charge_max_amps, max(self.cfg.on_voltage, first))
        t = self.t
        if not res.ready:
            if manual_update:
                await manual_update.effective_message.reply_html(t["tune_wait"].format(d=self.n(res.days)))
            return
        same = res.bands == self.cfg.charge_bands and res.hold_minutes == int(self.cfg.charge_hold_minutes)
        text = t["tune_text"].format(p10=f"{res.p10:.0f}", p50=f"{res.p50:.0f}", p90=f"{res.p90:.0f}",
                                     now=self.cfg.charge_bands.replace(",", " · ").replace(":", "→"),
                                     new=res.bands.replace(",", " · ").replace(":", "→"),
                                     hold=res.hold_minutes,
                                     drop=(t["tune_drop"].format(v=f"{res.early_drop:.0f}") if res.early_drop else ""))
        if same:
            if manual_update:
                await manual_update.effective_message.reply_html(text + "\n" + t["tune_same"])
            return
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        self._tune_pending = res
        if not manual_update and res.bands == getattr(self, "_dismissed_bands", None):
            return
        self.save_suggestion(res)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(t["tune_yes"], callback_data="tune:yes"),
                                    InlineKeyboardButton(t["tune_no"], callback_data="tune:no")]])
        if manual_update:
            await manual_update.effective_message.reply_html(text, reply_markup=kb)
        else:
            await self.notify_owners(context, text, kb, kind=None)

    async def cmd_tune(self, update, context) -> None:
        if update.callback_query:
            await update.callback_query.answer()
        if update.effective_user.id not in self.state.owners:
            return await self.deny(update)
        await self.suggest_tuning(context, manual_update=update)

    async def on_tune(self, update, context) -> None:
        q = update.callback_query
        if q.from_user.id not in self.state.owners:
            return await q.answer()
        await q.answer()
        res = getattr(self, "_tune_pending", None)
        await q.edit_message_reply_markup(None)
        if q.data != "tune:yes" or not res:
            return
        self.apply_bands(res.bands, res.hold_minutes)
        await q.message.reply_html(self.t["tune_done"])

    def week_text(self) -> str:
        t = self.t
        w = smart.week_insights(self.history, self.cfg.tz, self.cfg.grid_limit_kw, self.cfg.low_voltage_alert or 160)
        lines = [t["wk_title"]]
        trend = ""
        if w.prev_off_hours is not None:
            diff = w.off_hours - w.prev_off_hours
            trend = t["wk_more" if diff > 0.5 else "wk_less" if diff < -0.5 else "wk_same"].format(d=self.n(abs(diff)))
        lines.append(t["wk_out"].format(n=w.outages, h=self.n(w.off_hours), tr=trend))
        if w.house_kwh is not None:
            lines.append(t["wk_house"].format(k=f"{w.house_kwh:.0f}", d=self.n(w.house_kwh / 7)))
        if w.grid_kwh is not None:
            lines.append(t["wk_grid"].format(k=f"{w.grid_kwh:.0f}"))
        if w.charged_kwh is not None:
            lines.append(t["wk_charged"].format(k=f"{w.charged_kwh:.0f}"))
        if w.peak_grid_kw is not None and self.cfg.grid_limit_kw:
            key = "wk_peak_ok" if w.over_limit_minutes < 5 else "wk_peak_over"
            lines.append(t[key].format(p=self.n(w.peak_grid_kw), l=self.ng(self.cfg.grid_limit_kw), m=f"{w.over_limit_minutes:.0f}"))
        if w.v_avg is not None:
            lines.append(t["wk_volt"].format(v=f"{w.v_avg:.0f}", h=self.n(w.low_v_hours)))
        if w.best_day and w.worst_day and w.best_day != w.worst_day:
            lines.append(t["wk_days"].format(b=day_label(w.best_day, self.cfg.lang), w=day_label(w.worst_day, self.cfg.lang)))
        acc = self.schedule_accuracy()
        if acc and acc.get("text"):
            lines.append("🗓 " + html.escape(acc["text"]))
        caps = smart.battery_capacity_estimates(self.history.db)
        if len(caps) >= 3:
            est = statistics.median(caps)
            rated = (self._cache and battery_kwh(self._cache[1], self.cfg)) or None
            if rated:
                pct = est / rated * 100
                lines.append(t["wk_batt"].format(k=self.n(est), p=f"{pct:.0f}") + (" " + t["wk_batt_low"] if pct < 80 else ""))
        prof = self.get_profile()
        if prof.ready and prof.hour_any:
            peak_h = max(prof.hour_any, key=prof.hour_any.get)
            lines.append(t["wk_peak_hour"].format(h=f"{peak_h:02d}", p=self.fmt_w(prof.hour_any[peak_h])))
        return "\n".join(lines)

    async def weekly_report(self, context) -> None:
        if datetime.now(self.cfg.tz).strftime("%a") != (self.cfg.weekly_report.split() or ["Sun"])[0][:3]:
            return
        png = None
        try:
            days = await asyncio.to_thread(smart.week_days, self.history, self.cfg.tz)
            png = await asyncio.to_thread(week_png, days, self.cfg.lang)
        except Exception as e:
            log.warning("Weekly chart failed: %s", e)
        text = self.week_text()
        if png and len(text) > 1000:          # a photo caption holds 1024 characters: picture first, then the text
            await self.broadcast(context, self.t["wk_title"], card=png, kind="summary", silent=True)
            png = None
        await self.broadcast(context, text, card=png, kind="summary", silent=True)
        try:
            await self.battery_week_report(context)
        except Exception as e:
            log.warning("Battery week report: %s", e)

    async def cmd_week(self, update, context) -> None:
        if update.callback_query:
            await update.callback_query.answer()
        if not self.allowed(update.effective_chat.id, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        try:
            days = await asyncio.to_thread(smart.week_days, self.history, self.cfg.tz)
            png = await asyncio.to_thread(week_png, days, self.cfg.lang)
            if png:
                await update.effective_message.reply_photo(png)
        except Exception as e:
            log.warning("Weekly chart failed: %s", e)
        await update.effective_message.reply_html(self.week_text(), reply_markup=self.keyboard(update.effective_chat.id))

    # ---- questions in plain language (DeepSeek) -----------------------------------------
    def ask_context(self) -> dict:
        d = {k: v for k, v in self.live_dict().items() if k != "values"}
        now = time.time()
        d["now_local"] = datetime.now(self.cfg.tz).strftime("%Y-%m-%d %H:%M %a")
        if self.sched:
            today, _, tomorrow = self._now_min()
            d["schedule_off_minutes"] = {k: self.sched.days.get(k) for k in (today, tomorrow)}
            d["emergency"] = self.emergency_banner()
            nxt = self.next_outage()
            d["next_outage"] = [self.clock(nxt[0]), self.clock(nxt[1])] if nxt else None
            back = self.schedule_power_back()
            d["power_back_by_schedule"] = self.clock(back) if back else None
        prof = self.get_profile()
        if self._cache:
            wh = self.usable_wh(self._cache[1])
            d["usable_battery_kwh"] = round(wh / 1000, 2) if wh else None
            rt = prof.runtime(wh, now) if wh else None
            d["battery_lasts_usual_load"] = fmt_duration(rt, self.t) if rt else None
            d["battery_empty_at_usual_load"] = self.clock(now + rt) if rt else None
        d["usual_load_by_hour_w"] = {h: round(w) for h, w in sorted(prof.hour_any.items())}
        p = self.history.period(now - 7 * 86400, now)
        d["week"] = {"outages": p.outages, "off_hours": round(p.off_seconds / 3600, 1)}
        return d

    QUICK = (
        ("economy", ("економ", "заощад", "saving mode", "save power")),
        ("evening", ("ввечері", "вечор", "на ніч", "уночі", "вночі", "tonight", "this evening")),
        ("last", ("протрима", "вистач", "на скільки", "скільки ще", "скільки батаре", "how long", "last")),
        ("light", ("коли світло", "коли дадуть", "коли увімкн", "коли включ", "коли буде світло", "коли поверн",
                   "світло є", "є світло", "чи є світло", "свет", "when power", "power back", "is there power")),
        ("full", ("зарядит", "до 100", "коли повн", "when full", "time to full")),
        ("soc", ("заряд", "відсот", "батаре", "battery", "soc")),
        ("sched", ("графік", "відключен", "schedule", "outage")),
    )

    def house_off(self, r: Reading | None, now: float | None = None) -> dict | None:
        """On battery, the house draws ~0 W while the inverter output is still on: someone switched the house off
        to save the battery (seen 2026-12-16 at 16% and 2026-12-17 at 23%). Then the battery only feeds the
        inverter itself, so it lasts days, not hours. Read-only: nothing is switched by the bot."""
        now = now or time.time()
        if r is None or self.state.grid != "off":
            self._house_off_at = None
            return None
        b = battery_info(r, self.cfg)
        outv = r.number("LoadVoltageL1L2") or r.number("LoadVoltage")
        if b.load is None or b.load >= self.HOUSE_OFF_W or not outv or outv < 180:
            self._house_off_at = None
            return None
        if not getattr(self, "_house_off_at", None):
            self._house_off_at = now
        if now - self._house_off_at < self.HOUSE_OFF_MIN * 60:
            return None
        kwh = battery_kwh(r, self.cfg)
        idle = b.power if b.power is not None and 20 < b.power < 400 else self.IDLE_W
        secs = (kwh * 1000 * max(0.0, (b.soc or 0) - self.cfg.battery_empty) / 100 / idle * 3600) if kwh and b.soc is not None else None
        uk = self.cfg.lang == "uk"
        text = (f"Будинок вимкнено з {self.clock(self._house_off_at)}: батарея живить лише інвертор (~{idle:.0f} Вт)"
                if uk else f"House switched off since {self.clock(self._house_off_at)}: the battery only runs the inverter "
                f"(~{idle:.0f} W)")
        if secs:
            text += (f", вистачить ≈ {fmt_duration(secs, self.t)}" if uk else f", lasts ≈ {fmt_duration(secs, self.t)}")
        return {"since": self._house_off_at, "idle_w": round(idle), "seconds": round(secs) if secs else None,
                "text": text}

    def learned_runtime(self, r: Reading) -> float | None:
        """Seconds the battery lasts from now at the learned load for each coming hour (outage-time load)."""
        b, kwh = battery_info(r, self.cfg), battery_kwh(r, self.cfg)
        if b.soc is None or not kwh:
            return None
        ho = self.house_off(r)
        if ho and ho.get("seconds"):
            return float(ho["seconds"])               # the house is off: only the inverter's idle draw
        try:
            prof = self.get_profile()
            if not prof.ready:
                return None
            usable = kwh * 1000 * max(0.0, b.soc - self.cfg.battery_empty) / 100
            return prof.runtime(usable / self.temp_factor(), time.time())
        except Exception as e:
            log.warning("Learned runtime failed: %s", e)
            return None

    def record_temps(self) -> None:
        """Past hourly temperatures from the weather forecast, kept 90 days, to learn the cold's cost."""
        f = self.weather.forecast if self.weather else None
        if not f or not f.hours:
            return
        path = self.cfg.state_file.with_name("temps.json")
        d = safeio.read_json(path, {}) or {}
        now = time.time()
        for ts, temp in f.hours:
            if ts <= now and temp is not None:
                d[str(int(ts))] = temp
        cut = now - 90 * 86400
        d = {k: v for k, v in d.items() if float(k) >= cut}
        safeio.write_json(path, d)

    def temp_factor(self) -> float:
        """Energy multiplier for the next 12 h vs. an average day: learned (temps.json + daily house kWh),
        or 1.0 until there is enough data. Cached 1 h."""
        c = getattr(self, "_tf", None)
        if c and time.time() - c[0] < 3600:
            return c[1]
        fac = 1.0
        try:
            f = self.weather.forecast if self.weather else None
            temps = safeio.read_json(self.cfg.state_file.with_name("temps.json"), {}) or {}
            if f and temps:
                by_day: dict[str, list[float]] = {}
                for k, v in temps.items():
                    by_day.setdefault(datetime.fromtimestamp(float(k), self.cfg.tz).strftime("%Y-%m-%d"), []).append(v)
                days = []
                for w in smart.week_days(self.history, self.cfg.tz, days=30):
                    t = by_day.get(w["day"])
                    if t and len(t) >= 18 and w.get("covered", 0) > 20 * 3600:
                        days.append((sum(t) / len(t), w.get("house_kwh")))
                slope = smart.temp_slope(days)
                ahead = [x for ts, x in f.hours if time.time() <= ts <= time.time() + 12 * 3600 and x is not None]
                if slope and ahead and days:
                    mean_t = sum(t for t, _ in days) / len(days)
                    fac = max(0.85, min(1.4, 1 + slope * (mean_t - sum(ahead) / len(ahead))))
                    self._tf_info = {"slope_pct_per_c": round(slope * 100, 1), "factor": round(fac, 2), "days": len(days)}
        except Exception as e:
            log.warning("Temperature factor: %s", e)
        self._tf = (time.time(), fac)
        return fac

    def quick_answer(self, q: str) -> str | None:
        """Common questions answered at once from live data, no AI needed (user 2026-12-14)."""
        low = (q or "").lower().strip()
        if not low or len(low) > 120 or not self._cache:
            return None
        topic = next((k for k, words in self.QUICK if any(w in low for w in words)), None)
        if not topic:
            return None
        if topic == "evening":
            return self.evening_text()
        if topic == "economy":
            return self.economy_text()
        r = self._cache[1]
        uk = self.cfg.lang == "uk"
        b = battery_info(r, self.cfg)
        st = self.state
        since = f" з {self.clock(st.since)}" if uk and st.since else (f" since {self.clock(st.since)}" if st.since else "")
        grid = (("💡 Світло є" if uk else "💡 Power is on") if st.grid == "on" else
                ("🔌 Світла немає" if uk else "🔌 Power is off") if st.grid == "off" else "❔") + since
        soc = f"{b.soc:.0f}%" if b.soc is not None else "?"
        if topic == "last":
            learned = self.learned_runtime(r)
            if learned:
                end_at = time.time() + learned
                text = (f"🔋 {soc}: за вашим звичним споживанням (з урахуванням дня тижня й години) протримаємось "
                        f"до <b>{self.clock(end_at)}</b> (≈ {fmt_duration(learned, self.t)})." if uk else
                        f"🔋 {soc}: at your usual use for this day and hour it lasts until <b>{self.clock(end_at)}</b> "
                        f"(≈ {fmt_duration(learned, self.t)}).")
                if b.hours_left is not None and b.load:
                    text += ("\n" + (f"Якщо як зараз ({self.fmt_w(b.load)}): ≈ {fmt_duration(b.hours_left * 3600, self.t)}." if uk else
                                     f"At the current {self.fmt_w(b.load)}: ≈ {fmt_duration(b.hours_left * 3600, self.t)}."))
                if st.grid == "off":
                    back = self.schedule_power_back()
                    if back:
                        text += "\n" + (("✅ Вистачить до світла за графіком (" if uk else "✅ Enough until power returns by the schedule (")
                                        + self.clock(back) + ")" if end_at >= back - 600 else
                                        ("⚠️ Світло за графіком о " if uk else "⚠️ Power returns by the schedule at ") + self.clock(back))
                else:
                    text += "\n" + grid
                return text
            if b.hours_left is None:
                return f"🔋 {soc}. " + ("Не можу порахувати: немає даних про навантаження." if uk else "Can't tell: no load data.")
            d = fmt_duration(b.hours_left * 3600, self.t)
            load = self.fmt_w(b.load) if b.load else "?"
            text = (f"🔋 {soc}: при теперішньому навантаженні ({load}) вистачить на ≈ <b>{d}</b>"
                    f" (до {self.clock(time.time() + b.hours_left * 3600)})." if uk else
                    f"🔋 {soc}: at the current load ({load}) it lasts ≈ <b>{d}</b> (until {self.clock(time.time() + b.hours_left * 3600)}).")
            if st.grid == "off":
                vs = self.battery_vs_schedule(b)
                if vs:
                    text += "\n" + vs
            else:
                text += "\n" + grid
            return text
        if topic == "light":
            lines = [f"<b>{grid}</b>"]
            if st.grid == "off":
                back = self.schedule_power_back()
                if back:
                    lines.append(("За графіком світло має бути о " if uk else "By the schedule power returns at ") + self.clock(back))
                elif self.emergency_banner():
                    lines.append(self.emergency_banner())
                else:
                    lines.append("Графік не каже, коли повернуть." if uk else "The schedule doesn't say when it returns.")
            else:
                nxt = self.schedule_next()
                if nxt:
                    lines.append(nxt)
            return "\n".join(lines)
        if topic == "full":
            if b.soc is not None and b.soc >= 99.5:
                return "🔋 " + ("Батарея вже повна (100%)." if uk else "The battery is already full (100%).")
            eta = self.charge_eta(r)
            if eta:
                return f"🔋 {soc} → 100% ≈ <b>{html.escape(eta['short'])}</b>" + (f" ({self.clock(eta['at'])})" if eta.get("at") else "")
            return f"🔋 {soc}. " + ("Зараз не заряджається." if uk else "Not charging right now.") + "\n" + grid
        if topic == "soc":
            return "\n".join([grid] + self.battery_lines(r, with_left=True))
        if topic == "sched" and self.sched:
            return self.schedule_text()
        return None

    async def on_question(self, update, context) -> None:
        chat = update.effective_chat.id
        uid = update.effective_user.id if update.effective_user else None
        if chat < 0:
            return
        if not self.allowed(chat, uid):
            return await self.deny(update)
        t = self.t
        typed = (update.effective_message.text or "").strip()
        if typed in {v for lang in TEXTS.values() for k, v in lang.items() if k.startswith("btn") and isinstance(v, str)} \
                or typed in LEGACY_VOLTAGE_BTNS or typed == "📈 Графік":
            return                                  # a keyboard button: its own handler already answered
        if uid in self.state.owners:                   # 🎛 quick words: «тихо», «чайник», «стоп зарядку», «до 80»…
            key = self.amps_word(typed) or charge_presets.match_words(typed)
            if key == "menu":
                return await update.effective_message.reply_html(self.presets_title(),
                                                                 reply_markup=self.presets_kb())
            if key and charge_presets.is_amp_key(key):     # «макс 40» / «вручну 40» / «макс авто»: the confirm card
                text, kb = self.amps_confirm(key)
                return await update.effective_message.reply_html(text, reply_markup=kb)
            if key:
                return await update.effective_message.reply_html(self._preset_reply(key, "telegram"),
                                                                 reply_markup=self.preset_done_kb())
        quick = self.quick_answer(typed)
        if quick:
            return await update.effective_message.reply_html(quick, reply_markup=self.keyboard(chat))
        if not self.cfg.deepseek_key:
            return await update.effective_message.reply_html(t["ask_nokey"], reply_markup=self.keyboard(chat))
        try:
            await context.bot.send_chat_action(chat, "typing")
        except Exception:
            pass
        q = (update.effective_message.text or "")[:500]
        try:
            ans = await self.ask_llm(q)
        except Exception as e:
            log.warning("Question failed: %s", e)
            ans = t["ask_fail"]
        await update.effective_message.reply_html(ans, reply_markup=self.keyboard(chat))

    # ---- nightly charging review (an occasional "agent" run; suggestions apply only on the owner's tap) ----
    REVIEW_KEYS = ("GRID_LIMIT_KW", "CHARGE_UP_VOLTS", "CHARGE_FLOOR_VOLTS", "CHARGE_HARD_VOLTS",
                   "CHARGE_MAX_AMPS", "CHARGE_HOLD_MINUTES", "CHARGE_MIN_AMPS")

    def review_facts(self, hours: float = 24) -> dict:
        now = time.time()
        start = now - hours * 3600
        rows = self.history.charge_series(start, now)          # ts, voltage, amps, battery W, grid W
        on = [x for x in rows if x[1] and x[1] >= self.cfg.on_voltage]
        volts = sorted(x[1] for x in on)
        amps = [x[2] for x in on if x[2]]
        charging = [-x[3] for x in on if x[3] is not None and x[3] < -30]
        lim = self.cfg.grid_limit_kw * 1000
        socs = [x[2] for x in self.history.samples(start, now) if x[2] is not None]
        ev = [e for e in self.history.events(start, now) if e[0] >= start]
        trips = [x for x in (safeio.read_json(self.cfg.state_file.with_name("trips.json"), []) or [])
                 if isinstance(x, dict) and x.get("at", 0) >= start]
        sags = [x for x in (self.ramp.sags if self.ramp else []) if x and x[0] >= start]
        pct = lambda p: round(volts[min(len(volts) - 1, int(len(volts) * p))], 1) if volts else None
        return {
            "hours": hours, "readings_on_grid": len(on),
            "grid_on_hours": round(sum(min(b_[0] - a_[0], 600) for a_, b_ in zip(on, on[1:])) / 3600, 1),
            "outages": sum(1 for e in ev if e[1] == "off"),
            "voltage_on_grid": {"min": volts[0] if volts else None, "p10": pct(0.1), "median": pct(0.5), "max": volts[-1] if volts else None},
            "charge_amps": {"max": max(amps) if amps else None, "median": sorted(amps)[len(amps) // 2] if amps else None},
            "charge_kw_avg": round(sum(charging) / len(charging) / 1000, 2) if charging else None,
            "soc": {"start": socs[0] if socs else None, "end": socs[-1] if socs else None,
                    "min": min(socs) if socs else None, "max": max(socs) if socs else None},
            "grid_cap_hits": sum(1 for x in on if lim and x[4] and x[4] >= lim * 0.97),
            "inverter_trips": [{"at": self.clock(x["at"]), "v": x.get("v"), "amps_before": x.get("amps_before")} for x in trips],
            "voltage_sags_after_our_step": len(sags),
            "volts_per_amp_learned": round(self.ramp.volts_per_amp, 3) if self.ramp else None,
            "settings": {k: settings.current(self, k) for k in self.REVIEW_KEYS},
            "rules": "climb +5 A above CHARGE_UP_VOLTS; hold to CHARGE_FLOOR_VOLTS; -5 A per reading below it; "
                     "straight to minimum below CHARGE_HARD_VOLTS; inverter self-trip restarts two steps lower; "
                     "grid draw capped at GRID_LIMIT_KW; outage resets to CHARGE_MIN_AMPS",
        }

    def review_local_text(self, f: dict) -> str:
        uk = self.cfg.lang == "uk"
        v, a, s = f["voltage_on_grid"], f["charge_amps"], f["soc"]
        parts = []
        if uk:
            parts.append(f"Світло було ≈ {f['grid_on_hours']} год, відключень: {f['outages']}.")
            if v["median"]:
                parts.append(f"Напруга під час зарядки: зазвичай {v['median']:.0f} В (мін {v['min']:.0f}).")
            if a["max"]:
                parts.append(f"Струм до {a['max']} А, в середньому {f['charge_kw_avg'] or 0} кВт.")
            if s["start"] is not None:
                parts.append(f"Батарея: {s['start']:.0f}% → {s['end']:.0f}% (мін {s['min']:.0f}%).")
            if f["inverter_trips"]:
                parts.append(f"Інвертор сам від'єднувався: {len(f['inverter_trips'])} раз(и).")
            if f["grid_cap_hits"]:
                parts.append(f"Ліміт {self.ng(self.cfg.grid_limit_kw)} кВт обмежував зарядку {f['grid_cap_hits']} раз(и).")
        else:
            parts.append(f"Grid was on ≈ {f['grid_on_hours']} h, outages: {f['outages']}.")
            if a["max"]:
                parts.append(f"Current up to {a['max']} A, average {f['charge_kw_avg'] or 0} kW.")
            if f["inverter_trips"]:
                parts.append(f"Inverter self-trips: {len(f['inverter_trips'])}.")
        return " ".join(parts)

    async def review_llm(self, facts: dict) -> dict | None:
        lang = "Ukrainian" if self.cfg.lang == "uk" else "English"
        system = ("You review one day of grid charging for a home battery (Deye hybrid inverter, weak Ukrainian grid, "
                  "wartime outages). Use ONLY the JSON facts. Reply as JSON: {\"summary\": string (2-4 short plain "
                  "sentences in " + lang + ", with numbers), \"suggestions\": [ {\"key\": one of " +
                  json.dumps(list(self.REVIEW_KEYS)) + ", \"value\": number, \"why\": short " + lang + " sentence} ]}. "
                  "At most 2 suggestions, only when the facts clearly support them (e.g. repeated inverter trips or "
                  "sags => gentler; long holds with healthy voltage => a bit faster). Small changes only. Safety first: "
                  "never raise CHARGE_MAX_AMPS above its current value; keep FLOOR <= UP and HARD < FLOOR. "
                  "Empty list when nothing should change.")
        body = {"model": self.cfg.deepseek_model, "temperature": 0.2, "max_tokens": 500, "stream": False,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": json.dumps(facts, ensure_ascii=False, default=str)}]}
        r = await self.http.post("https://api.deepseek.com/chat/completions", json=body, timeout=60,
                                 headers={"Authorization": f"Bearer {self.cfg.deepseek_key}"})
        r.raise_for_status()
        out = json.loads(r.json()["choices"][0]["message"]["content"])
        return out if isinstance(out, dict) else None

    def clean_suggestions(self, raw, keys=None) -> list:
        keys = keys or self.REVIEW_KEYS
        good = []
        for x in (raw or [])[:2]:
            try:
                k = x["key"]
                if k not in keys:
                    continue
                v = settings.validate(k, x["value"])
                if k in ("CHARGE_MAX_AMPS", "GRID_LIMIT_KW") and v > settings.current(self, k):
                    continue                     # never above the owner's cap (battery spec, grid contract)
                if k == "GRID_UP_VOLTS" and not 180 <= v <= 215:
                    continue
                if v == settings.current(self, k):
                    continue
                merged = {kk: settings.current(self, kk) for kk in self.RAMP_KEYS}
                merged[k] = v
                settings.check_combo(merged)
                good.append({"key": k, "value": v, "why": str(x.get("why", ""))[:200],
                             "old": settings.current(self, k)})
            except (KeyError, TypeError, ValueError):
                continue
        return good

    # ---- weekly tuning (user 2026-12-14): suggestions go to the Mac widget: approve, decline or edit ----
    WEEKLY_KEYS_GRID = ("GRID_UP_VOLTS", "GRID_LOW_VOLTS", "GRID_LIMIT_KW", "GRID_SOFT_KW", "CHARGE_MAX_AMPS")

    async def weekly_tuning(self, context=None, force: bool = False) -> dict | None:
        """Once a week: the week's facts -> at most 2 small, validated changes -> tuning_suggestion.json
        {"kind": "settings", "id", "changes", "items", "why"}. Nothing changes until the owner approves in the
        widget (settings.request with these changes) or here; charge_bands.dismiss declines."""
        if not force and datetime.now(self.cfg.tz).strftime("%a") != "Sun":
            return None
        grid = self.cfg.charge_strategy in ("grid_limit", "grid_dry")
        keys = self.WEEKLY_KEYS_GRID if grid else self.REVIEW_KEYS
        facts = self.review_facts(hours=168)
        facts["mode"] = "steady grid limit (inverter peak shaving moves slowly)" if grid else "voltage steps"
        facts["settings"] = {k: settings.current(self, k) for k in keys}
        gl = self._gl_state() if grid else {}
        facts["grid_limit"] = {"kw_now": gl.get("kw"), "changes": len(gl.get("log") or []),
                               "trips_kw": [x.get("kw") for x in (gl.get("trips") or [])][-10:]}
        if not self.cfg.deepseek_key:
            return None
        saved = self.REVIEW_KEYS
        try:
            self.REVIEW_KEYS = keys                   # the prompt lists only the keys that steer charging now
            out = await self.review_llm(facts)
        except Exception as e:
            log.warning("Weekly tuning failed: %s", e)
            return None
        finally:
            self.REVIEW_KEYS = saved
        items = self.clean_suggestions((out or {}).get("suggestions"), keys)
        if not items:
            log.info("Weekly tuning: nothing to change")
            return None
        d = {"kind": "settings", "id": "wk" + str(int(time.time())), "created_at": time.time(),
             "changes": {x["key"]: x["value"] for x in items}, "items": items,
             "why": str((out or {}).get("summary") or "")[:600],
             "bands": None, "current": self.cfg.charge_bands}
        safeio.write_json(self._suggestion_file(), d)
        log.info("Weekly tuning suggestion for the widget: %s", d["changes"])
        if context is not None:
            uk = self.cfg.lang == "uk"
            await self.notify_owners(context, ("🧪 Тижнева пропозиція налаштувань чекає у віджеті на Mac: " if uk else
                                               "🧪 This week's settings suggestion is waiting in the Mac widget: ")
                                     + html.escape(", ".join(f"{x['key']} {x['old']} → {x['value']}" for x in items)),
                                     silent=True, kind=None)
        return d

    def clear_settings_suggestion(self, applied: dict) -> None:
        d = safeio.read_json(self._suggestion_file(), None)
        if d and d.get("kind") == "settings" and all(k in applied for k in (d.get("changes") or {})):
            self._suggestion_file().unlink(missing_ok=True)

    async def nightly_review(self, context, chat: int | None = None) -> dict:
        facts = self.review_facts()
        summary, sugg, src = self.review_local_text(facts), [], "local"
        if self.cfg.deepseek_key:
            try:
                try:
                    out = await self.review_llm(facts)
                except ValueError as e:            # JSON mode now and then answers empty (log 2026-12-18 06:50)
                    log.info("Nightly review LLM answered no JSON (%s): asking once more", e)
                    await asyncio.sleep(getattr(self, "_review_retry_s", 10))
                    out = await self.review_llm(facts)
                if out and out.get("summary"):
                    summary, src = str(out["summary"])[:900], "deepseek"
                sugg = self.clean_suggestions((out or {}).get("suggestions"))
            except Exception as e:
                log.warning("Nightly review LLM failed, sending local summary: %s", e)
        uk = self.cfg.lang == "uk"
        review = {"at": time.time(), "summary": summary, "suggestions": sugg, "source": src, "facts": facts}
        safeio.write_json(self.cfg.state_file.with_name("review.json"), review)
        self._review = review
        text = ("🌙 <b>Огляд зарядки за добу</b>\n" if uk else "🌙 <b>Charging review, last 24 h</b>\n") + html.escape(summary)
        kb = None
        if sugg:
            from telegram import InlineKeyboardButton, InlineKeyboardMarkup
            names = {it[0]: it[4 if uk else 5] for it in settings.ITEMS}
            text += "\n\n" + ("Пропоную:" if uk else "Suggestions:")
            rows = []
            for i, x in enumerate(sugg):
                text += f"\n{i + 1}. {html.escape(names.get(x['key'], x['key']))}: {x['old']} → <b>{x['value']}</b> — {html.escape(x['why'])}"
                rows.append([InlineKeyboardButton((f"✅ Застосувати {i + 1}" if uk else f"✅ Apply {i + 1}"), callback_data=f"rv:{i}")])
            rows.append([InlineKeyboardButton("Не треба" if uk else "No, thanks", callback_data="rv:no")])
            kb = InlineKeyboardMarkup(rows)
        if src == "local" and not self.cfg.deepseek_key:
            text += "\n<i>" + ("Поради з’являться, коли буде ключ DeepSeek." if uk else "Suggestions need a DeepSeek key.") + "</i>"
        if chat is not None:
            await context.bot.send_message(chat, text, parse_mode="HTML", reply_markup=kb)
        else:
            targets = [c for c in self.state.chats if c > 0 and c in self.state.owners and self.wants(c, "review")]
            for c in targets:
                try:
                    await context.bot.send_message(c, text, parse_mode="HTML", reply_markup=kb, disable_notification=True)
                except Exception as e:
                    log.warning("Review to %s failed: %s", c, e)
        log.info("Nightly review sent (%s, %d suggestions)", src, len(sugg))
        return review

    async def cmd_review(self, update, context) -> None:
        uid = update.effective_user.id if update.effective_user else None
        if uid not in self.state.owners:
            return await self.deny(update)
        await self.nightly_review(context, chat=update.effective_chat.id)

    async def on_review(self, update, context) -> None:
        q = update.callback_query
        if q.from_user.id not in self.state.owners:
            return await q.answer()
        rv = getattr(self, "_review", None) or safeio.read_json(self.cfg.state_file.with_name("review.json"), {}) or {}
        which = q.data.split(":", 1)[1]
        uk = self.cfg.lang == "uk"
        if which == "no" or time.time() - float(rv.get("at") or 0) > 3 * 86400:
            await q.answer("Добре" if uk else "OK")
            return await q.edit_message_reply_markup(None)
        i = int(which)
        sugg = rv.get("suggestions") or []
        if i >= len(sugg) or sugg[i].get("applied"):
            return await q.answer()
        res = await self.apply_settings(context, {sugg[i]["key"]: sugg[i]["value"]}, source="review")
        await q.answer(("Застосовано" if uk else "Applied") if res["ok"] else (res.get("error") or "")[:190], show_alert=not res["ok"])
        if res["ok"]:
            sugg[i]["applied"] = time.time()
            safeio.write_json(self.cfg.state_file.with_name("review.json"), rv)

    async def ask_llm(self, question: str) -> str:
        import httpx
        lang = "українською" if self.cfg.lang == "uk" else "in English"
        system = ("You are the assistant inside a home-energy Telegram bot (Deye hybrid inverter, battery, grid outages "
                  "in Ukraine). Answer " + lang + " in 1-4 short sentences, plainly, using ONLY the JSON data given. "
                  "Times are local. Battery power: negative = charging. Loads are in W. If the data cannot answer, say so. "
                  "Never invent numbers. Plain text only, no markdown.")
        body = {"model": self.cfg.deepseek_model, "temperature": 0.2, "max_tokens": 300, "stream": False,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": "DATA:\n" + json.dumps(self.ask_context(), ensure_ascii=False, default=str)
                              + "\n\nQUESTION: " + question}]}
        r = await self.http.post("https://api.deepseek.com/chat/completions", json=body, timeout=40,
                                 headers={"Authorization": f"Bearer {self.cfg.deepseek_key}"})
        r.raise_for_status()
        text = r.json()["choices"][0]["message"]["content"].strip()
        return "🤖 " + html.escape(text)

    def _code_mtime(self) -> float:
        here = Path(__file__).parent
        return max((p.stat().st_mtime for p in here.glob("*.py")), default=0.0)

    def check_code_update(self, context) -> None:
        """When new code lands in the folder, stop cleanly; launchd (KeepAlive) starts the new version."""
        if self._code_seen is None:
            self._code_seen = self._code_mtime()
            return
        m = self._code_mtime()
        if m > self._code_seen and time.time() - m > 20:  # let a copy of several files finish
            log.info("New code in the folder, restarting to load it")
            self._code_seen = m
            app = getattr(context, "application", None)
            if app is not None and hasattr(app, "stop_running"):
                app.stop_running()

    def quiet_now(self) -> bool:
        """Night hours: messages arrive without a sound, charge steps are not sent at all."""
        try:
            a, b = self.cfg.quiet_hours.split("-")
            to_m = lambda x: int(x.split(":")[0]) * 60 + int(x.split(":")[1])
            a, b = to_m(a), to_m(b)
        except (ValueError, IndexError):
            return False
        now = datetime.now(self.cfg.tz)
        m = now.hour * 60 + now.minute
        return (a <= m < b) if a < b else (m >= a or m < b)

    async def send(self, context, chat: int, text: str, important: bool = False, **kw) -> None:
        """send_message with retries for flood limits and network blips."""
        if not important and self.quiet_now():
            kw.setdefault("disable_notification", True)
        for attempt in range(4):
            try:
                return await context.bot.send_message(chat, text, parse_mode="HTML", **kw)
            except Exception as e:
                retry_after = getattr(e, "retry_after", None)
                name = type(e).__name__
                if retry_after is None and name not in ("NetworkError", "TimedOut"):
                    raise
                if attempt == 3:
                    raise
                delay = retry_after.total_seconds() if hasattr(retry_after, "total_seconds") else (retry_after or 2 ** attempt * 3)
                await asyncio.sleep(min(float(delay), 60))

    async def broadcast(self, context, text: str, important: bool = False, card: bytes | None = None,
                        only: set | None = None, silent: bool = False, kind: str | None = None) -> None:
        if kind in self.NIGHT_HOLD and not important and self.quiet_now():
            self.hold_for_morning(text, kind, only)
            return {}
        extra = {"disable_notification": True} if silent else {}
        photo = card              # bytes for the first chat, then Telegram's file_id
        sent = {}                 # chat -> (message_id, is_photo), so a flicker can edit it in place
        for chat in list(self.state.chats):
            if only is not None and chat not in only:
                continue
            if not self.wants(chat, kind):
                continue
            try:
                if card and len(text) <= 1000:
                    try:
                        m = await context.bot.send_photo(chat, photo, caption=text, parse_mode="HTML",
                                                         reply_markup=self.keyboard(chat),
                                                         disable_notification=silent or (not important and self.quiet_now()))
                        photo = _photo_id(m) or photo
                        if getattr(m, "message_id", None):
                            sent[chat] = (m.message_id, True)
                        continue
                    except Exception as e:
                        if getattr(e, "new_chat_id", None) or type(e).__name__ == "Forbidden":
                            raise
                        log.warning("Card to %s failed, sending text: %s", chat, e)
                m = await self.send(context, chat, text, important=important, reply_markup=self.keyboard(chat), **extra)
                if getattr(m, "message_id", None):
                    sent[chat] = (m.message_id, False)
            except Exception as e:
                new_id = getattr(e, "new_chat_id", None)  # group upgraded to supergroup
                if new_id:
                    self.state.chats.discard(chat)
                    self.state.chats.add(new_id)
                    self.state.save()
                    await self.send(context, new_id, text, important=important, reply_markup=self.keyboard(new_id), **extra)
                elif type(e).__name__ == "Forbidden":  # user blocked the bot or it was removed from the group
                    log.info("Chat %s blocked the bot, removing it", chat)
                    self.state.chats.discard(chat)
                    self.state.save()
                else:
                    log.warning("Could not message %s: %s", chat, e)
        return sent

    # ---- quiet hours: minor news waits for the morning, as one message (user 2026-12-14) ----------------
    NIGHT_HOLD = {"voltage", "stations", "data", "news", "insights"}

    def _night_file(self):
        return self.cfg.state_file.with_name("night_queue.json")

    def hold_for_morning(self, text: str, kind: str | None, only) -> None:
        q = safeio.read_json(self._night_file(), []) or []
        if any(x.get("text") == text for x in q):
            return
        q.append({"at": time.time(), "text": text, "kind": kind, "only": sorted(only) if only is not None else None})
        safeio.write_json(self._night_file(), q[-30:])

    async def release_night(self, context) -> None:
        """After quiet hours: everything held overnight goes out as one silent message per chat."""
        if self.quiet_now():
            return
        q = safeio.read_json(self._night_file(), []) or []
        if not q:
            return
        safeio.write_json(self._night_file(), [])
        uk = self.cfg.lang == "uk"
        head = "🌙 <b>Поки ви спали</b>" if uk else "🌙 <b>While you were asleep</b>"
        for chat in list(self.state.chats):
            items = [x for x in q if (x.get("only") is None or chat in x["only"]) and self.wants(chat, x.get("kind"))]
            if not items:
                continue
            body = "\n\n".join(f"<i>{self.clock(x['at'])}</i> · {x['text']}" for x in items[-10:])
            try:
                await self.send(context, chat, (head + "\n\n" + body)[:4000], reply_markup=self.keyboard(chat),
                                disable_notification=True)
            except Exception as e:
                log.warning("Night digest to %s failed: %s", chat, e)

    # ---- flicker grouping (user 2026-12-14: the unstable grid floods the chat) ----------------------
    FLICKER_WINDOW = 600      # another on/off within 10 min edits the last message instead of a new one

    async def grid_message(self, context, changed: str, at: float, msg: str, card) -> None:
        """Grid on/off: a new message, or, when the grid flickers, the last one edited in place
        («3 перебої за 8 хв · зараз світло є»). At night it arrives without sound."""
        f = getattr(self, "_flicker", None)
        uk = self.cfg.lang == "uk"
        night = self.quiet_now()
        if f and at - f["last"] < self.FLICKER_WINDOW and f.get("sent"):
            f["count"] += 1
            f["last"], f["state"] = at, changed
            mins = max(1, round((at - f["first"]) / 60))
            head = ((f"🔌 Світло блимає: {f['count']} рази за {mins} хв · зараз {'світло є' if changed == 'on' else 'світла немає'}")
                    if uk else
                    f"🔌 Power flickers: {f['count']} times in {mins} min · now {'power on' if changed == 'on' else 'power off'}")
            text = head + "\n" + msg
            for chat, (mid, is_photo) in list(f["sent"].items()):
                try:
                    if is_photo:
                        await context.bot.edit_message_caption(chat, mid, caption=text[:1000], parse_mode="HTML",
                                                               reply_markup=self.keyboard(chat) if chat < 0 else None)
                    else:
                        await context.bot.edit_message_text(text, chat, mid, parse_mode="HTML")
                except Exception as e:
                    log.info("Flicker edit for %s failed (%s): sending anew", chat, e)
                    f["sent"].pop(chat, None)
            if f["sent"]:
                log.info("Grid flicker #%s grouped into the last message", f["count"])
                return
        sent = await self.broadcast(context, msg, important=not night, card=card, kind="grid", silent=night)
        self._flicker = {"first": at, "last": at, "count": 1, "state": changed, "notified": changed,
                         "sent": sent or {}}

    async def flicker_settle(self, context, now: float) -> None:
        """After a grouped flicker: if it ended in a different state than the one that rang, ring once more."""
        f = getattr(self, "_flicker", None)
        if not f or f["count"] < 2 or now - f["last"] < self.FLICKER_WINDOW or f.get("settled"):
            return
        f["settled"] = True
        if self.state.grid != f["notified"] and self.state.grid in ("on", "off"):
            uk = self.cfg.lang == "uk"
            since = self.clock(self.state.since) if self.state.since else ""
            text = (("💡 Після перебоїв світло є" if self.state.grid == "on" else "🔌 Після перебоїв світла немає")
                    + (f" з {since}" if since else "")) if uk else \
                   (("💡 After the flickers: power is on" if self.state.grid == "on" else "🔌 After the flickers: power is off")
                    + (f" since {since}" if since else ""))
            await self.broadcast(context, text, important=not self.quiet_now(), kind="grid", silent=self.quiet_now())

    # ---- telegram handlers --------------------------------------------------
    def keyboard(self, chat_id: int):
        """Private chats get a reply-keyboard button. Groups get an inline
        button, because Telegram does not pass plain group messages to bots."""
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup
        t = self.t
        if chat_id > 0:
            family = self.state.owners and chat_id not in self.state.owners   # simple view: no charts or tech
            row2 = ([KeyboardButton(t["btn_sched"])] if self.sched else []) + \
                   ([] if family else [KeyboardButton(t["btn_chart"])]) + [KeyboardButton(t["btn_more"])]
            return ReplyKeyboardMarkup([[KeyboardButton(t["btn"]), KeyboardButton(t["btn_batt"])], row2,
                                        [KeyboardButton(t["btn_evening"])]],
                                       resize_keyboard=True, is_persistent=True,
                                       input_field_placeholder=t["placeholder"])
        row = [InlineKeyboardButton(t["btn"], callback_data="voltage"),
               InlineKeyboardButton(t["btn_batt"], callback_data="battery"),
               InlineKeyboardButton(t["btn_stats"], callback_data="stats")]
        row2 = [InlineKeyboardButton(t["btn_chart"], callback_data="chart")]
        if self.sched:
            row2.append(InlineKeyboardButton(t["btn_sched"], callback_data="schedule"))
        row2.append(InlineKeyboardButton(t["btn_evening"], callback_data="evening"))
        return InlineKeyboardMarkup([row, row2])

    def allowed(self, chat_id: int, user_id: int | None = None) -> bool:
        if user_id is not None and str(user_id) in self.state.approved:
            return True
        if self.cfg.allowed_chats:
            return (chat_id in self.cfg.allowed_chats or chat_id in self.state.chats
                    or (user_id is not None and user_id in self.cfg.allowed_chats))
        # No list set: the first person who sends /start becomes the owner,
        # and the owner can add the bot to group chats with /start there.
        if not self.state.owner_claimed:
            return True
        return chat_id in self.state.chats or (user_id is not None and user_id in self.state.owners)

    async def deny(self, update) -> None:
        """Strangers: in a private chat the owner gets an Allow/Deny request right away;
        in a group, the owner has to send /start there first."""
        chat = update.effective_chat.id
        user = update.effective_user
        if update.callback_query:
            try:
                await update.callback_query.answer()
            except Exception:
                pass
        if chat > 0 and user is not None and self.state.owners and self._tg_bot is not None:
            return await self.request_access(update, Obj_ctx(self._tg_bot))
        log.info("Refused chat %s user %s", chat, getattr(user, "id", None))
        key = "denied_group" if chat < 0 else "denied"
        await update.effective_message.reply_html(self.t[key].format(id=chat))

    def _invites(self) -> dict:
        try:
            return json.loads(self.cfg.state_file.with_name("invites.json").read_text())
        except (OSError, ValueError):
            return {}

    def _save_invites(self, inv: dict) -> None:
        safeio.write_json(self.cfg.state_file.with_name("invites.json"), inv)

    async def cmd_invite(self, update, context) -> None:
        """Owner only: a one-time link; whoever opens it gets access straight away."""
        import secrets
        uid = update.effective_user.id if update.effective_user else None
        if uid not in self.state.owners:
            return await self.deny(update)
        link = self.new_invite(context.bot.username)
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        from urllib.parse import quote
        share = "https://t.me/share/url?url=" + quote(link) + "&text=" + quote(self.t["invite_share"])
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(self.t["btn_share"], url=share)]])
        await update.effective_message.reply_html(self.t["invite"].format(link=link), reply_markup=kb)

    # ---- read-only family links ------------------------------------------------------------
    def _family(self) -> dict:
        return (safeio.read_json(self.cfg.state_file.with_name("family.json"), {}) or {}).get("links", {})

    def family_name(self, token: str) -> str | None:
        if not token or len(token) > 64:
            return None
        for k, v in self._family().items():
            if hmac.compare_digest(k, token):
                return v.get("name") or "family"
        return None

    def family_url(self, token: str) -> str | None:
        return f"{self.miniapp.url}?family={token}" if self.miniapp and self.miniapp.url else None

    async def cmd_family(self, update, context) -> None:
        """/family [name]: a read-only link to the app (no controls, no Telegram needed). /family off: revoke all."""
        if update.callback_query:
            await update.callback_query.answer()
        uid = update.effective_user.id if update.effective_user else None
        if uid not in self.state.owners:
            return await self.deny(update)
        uk = self.cfg.lang == "uk"
        args = getattr(context, "args", None) or []
        links = self._family()
        if args and args[0].lower() in ("off", "stop", "вимк"):
            safeio.write_json(self.cfg.state_file.with_name("family.json"), {"links": {}})
            return await update.effective_message.reply_html("👪 Усі сімейні посилання вимкнено." if uk
                                                             else "👪 All family links are off.")
        name = " ".join(args)[:40] or ("Сім'я" if uk else "Family")
        import secrets
        token = secrets.token_urlsafe(18)
        links[token] = {"name": name, "created": time.time()}
        safeio.write_json(self.cfg.state_file.with_name("family.json"), {"links": links})
        url = self.family_url(token)
        if not url:
            return await update.effective_message.reply_html("Mini App ще не запущено." if uk else "The Mini App isn't up yet.")
        await update.effective_message.reply_html(
            (f"👪 <b>Посилання для {html.escape(name)}</b> (лише перегляд, без керування, відкривається в браузері):\n"
             f"{html.escape(url)}\n\n<i>Адреса змінюється, коли Mac перезапускає тунель; я пришлю нову. "
             f"Вимкнути всі: /family off</i>") if uk else
            (f"👪 <b>Link for {html.escape(name)}</b> (view only, no controls, opens in a browser):\n{html.escape(url)}\n\n"
             f"<i>The address changes when the Mac restarts the tunnel; I'll send the new one. Revoke all: /family off</i>"),
            disable_web_page_preview=True)

    async def family_links_moved(self, tg_bot) -> None:
        links = self._family()
        if not links:
            return
        uk = self.cfg.lang == "uk"
        text = ("👪 Нова адреса сімейних посилань (стара більше не працює):\n" if uk
                else "👪 New address for the family links (the old one stopped working):\n")
        text += "\n".join(f"{html.escape(v.get('name', ''))}: {html.escape(self.family_url(k) or '')}" for k, v in links.items())
        await self.notify_owners(Obj_ctx(tg_bot), text, silent=True, kind=None)

    def new_invite(self, bot_username: str) -> str:
        import secrets
        inv = {k: v for k, v in self._invites().items() if v > time.time()}
        code = "inv" + secrets.token_urlsafe(9).replace("-", "").replace("_", "")
        inv[code] = time.time() + 7 * 86400
        self._save_invites(inv)
        return f"https://t.me/{bot_username}?start={code}"

    async def cmd_start(self, update, context) -> None:
        chat = update.effective_chat.id
        user = update.effective_user.id if update.effective_user else None
        code = context.args[0] if getattr(context, "args", None) else ""
        if code.startswith("inv") and user is not None and chat > 0:
            inv = self._invites()
            if inv.get(code, 0) > time.time():
                del inv[code]
                self._save_invites(inv)
                name = self._name(update.effective_user)
                self.state.approved[str(user)] = name
                self.state.save()
                await self.notify_owners(context, self.t["invite_used"].format(name=name), kind=None)
        if not self.allowed(chat, user):
            if chat > 0 and user is not None and self.state.owners:
                return await self.request_access(update, context)
            return await self.deny(update)
        self.state.chats.add(chat)
        if user is not None and not self.state.owner_claimed:
            self.state.owners.add(user)
        self.state.owner_claimed = True
        self.state.save()
        await update.effective_message.reply_html(self.t["start"], reply_markup=self.keyboard(chat))
        await self.cmd_voltage(update, context)

    async def cmd_stop(self, update, context) -> None:
        if update.effective_chat.id not in self.state.chats:
            return
        self.state.chats.discard(update.effective_chat.id)
        self.state.save()
        await update.effective_message.reply_html(self.t["stop"])

    async def cmd_voltage(self, update, context) -> None:
        if update.callback_query:
            await update.callback_query.answer()
        if not self.allowed(update.effective_chat.id, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        kb = self.keyboard(update.effective_chat.id)
        try:
            r = await self.fetch(max_cache=30)
            text = self.voltage_report(r)
        except Exception as e:
            log.warning("Voltage request failed: %s", e)
            return await update.effective_message.reply_html(self.t["error"].format(e=e), reply_markup=kb)
        png = await self.render_card(r) if len(text) <= 1000 else None
        if png:
            return await update.effective_message.reply_photo(png, caption=text, parse_mode="HTML", reply_markup=kb)
        await update.effective_message.reply_html(text, reply_markup=kb)

    def battery_forecast(self, r: Reading) -> str:
        """How long the battery lasts: at the current load, at the last 3 h
        average, and against the outage schedule; or time to full when charging."""
        t, cfg, now = self.t, self.cfg, time.time()
        b, kwh = battery_info(r, cfg), battery_kwh(r, cfg)
        if b.soc is None or not kwh:
            return t["bf_unknown"]
        usable = kwh * max(0.0, b.soc - cfg.battery_empty) / 100
        out = [t["bf_title"].format(soc=f"{b.soc:.0f}", kwh=self.n(usable), tot=self.n(kwh), e=self.ng(cfg.battery_empty))]
        if self.state.grid == "on":               # the runtime lines below are a what-if while the grid is on
            out.append("<i>" + ("Якщо світло зникне:" if cfg.lang == "uk" else "If the power goes:") + "</i>")
        # the learned hour-by-hour estimate (with the weather) is the best one: first
        rt = self.learned_runtime(r)
        if rt:
            out.append(t["bf_usual"].format(d=fmt_duration(rt, t), at=self.clock(now + rt)))
        def line(key, watts):
            if not watts or watts < 30:
                return
            h = usable * 1000 / watts
            out.append(t[key].format(p=self.fmt_w(watts), d=fmt_duration(h * 3600, t), at=self.clock(now + h * 3600)))
        if b.load:
            line("bf_now", b.load / 0.95)
        loads = [row[3] for row in self.history.samples(now - 3 * 3600, now) if row[3]]
        if len(loads) >= 3:
            line("bf_avg", sum(loads) / len(loads) / 0.95)
        if loads:
            line("bf_peak", max(loads) / 0.95)
        eta = self.charge_eta(r)
        if eta:
            out.insert(1, eta["text"])
        verdict = self.battery_vs_schedule(b) if self.state.grid == "off" else None
        if verdict:
            out.append(verdict)
        elif self.sched:
            nxt = self.schedule_next()
            if nxt:
                out.append(nxt)
        out.append(self.data_time(r.collected_at, r.age() or 0) if r.collected_at else "")
        return "\n".join(x for x in out if x)

    async def stations_tick(self, context) -> None:
        """EcoFlow / Anker power stations: refresh, then alert on low charge or a lost connection."""
        if not self.stations.enabled or not self.stations.due():
            return
        try:
            await self.stations.refresh()
            for text, important in self.stations.check_alerts():
                await self.broadcast(context, text, important=important, kind="stations")
        except Exception as e:  # never let the stations break the inverter alerts
            log.warning("Stations update failed: %s", e)

    async def cmd_stations(self, update, context) -> None:
        if update.callback_query:
            await update.callback_query.answer()
        if not self.allowed(update.effective_chat.id, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        if self.stations.enabled:
            import anker_wanted                    # someone looks: the Anker reader at home streams for ~90 s
            anker_wanted.mark(self.stations.dir, "telegram")
        if self.stations.enabled and time.time() - (self.stations.updated or 0) > 30:
            try:
                await self.stations.refresh()
            except Exception as e:
                log.warning("Stations refresh failed: %s", e)
        await update.effective_message.reply_html(self.stations.text(),
                                                  reply_markup=self.keyboard(update.effective_chat.id))

    async def cmd_battery(self, update, context) -> None:
        if update.callback_query:
            await update.callback_query.answer()
        if not self.allowed(update.effective_chat.id, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        try:
            text = self.battery_forecast(await self.fetch(max_cache=30))
        except Exception as e:
            log.warning("Battery request failed: %s", e)
            text = self.t["error"].format(e=e)
        await update.effective_message.reply_html(text, reply_markup=self.keyboard(update.effective_chat.id))

    SLOW_REPLY_S = 2.0

    @staticmethod
    def update_label(update) -> str:
        """What was tapped or typed, for the timing log (never the text of a question)."""
        q = getattr(update, "callback_query", None)
        if q is not None:
            return "button " + str(q.data or "")[:24]
        m = getattr(update, "effective_message", None)
        t = (getattr(m, "text", None) or "") if m is not None else ""
        if t.startswith("/"):
            return t.split()[0][:24]
        labels = {v for lang in TEXTS.values() for k, v in lang.items() if k.startswith("btn") and isinstance(v, str)}
        return "menu " + t if t in labels else "message"

    async def _timing_start(self, update, context) -> None:
        self._t_upd = getattr(self, "_t_upd", {})
        uid = getattr(update, "update_id", None)
        if uid is not None:
            self._t_upd[uid] = time.monotonic()
            if len(self._t_upd) > 500:
                self._t_upd.clear()

    async def _timing_end(self, update, context) -> None:
        t0 = getattr(self, "_t_upd", {}).pop(getattr(update, "update_id", None), None)
        if t0 is None:
            return
        ms = (time.monotonic() - t0) * 1000
        times = self._reply_ms = (getattr(self, "_reply_ms", []) + [ms])[-200:]
        if ms >= self.SLOW_REPLY_S * 1000:
            log.info("Slow reply: %s took %.1f s", self.update_label(update), ms / 1000)
        if len(times) % 50 == 0:
            srt = sorted(times)
            log.info("Reply times (last %d): median %.0f ms, 90%% %.0f ms, max %.0f ms", len(srt),
                     srt[len(srt) // 2], srt[int(len(srt) * 0.9)], srt[-1])

    def error_reply(self, err) -> tuple[str, str | None]:
        """(log level, reply or None) for an error in a handler. Telegram's own hiccups (Bad Gateway, timeouts) are
        one log line and a plain "tap again", a repeat tap ("message is not modified") is nothing; a real bug is
        logged in full and the person gets a plain apology, never the raw English error (server log 2026-12-18:
        «❗ Bad Gateway» was sent to the chat)."""
        uk = self.cfg.lang == "uk"
        name = type(err).__name__
        msg = str(err).lower()
        if name == "BadRequest" and ("not modified" in msg or "query is too old" in msg or "query id is invalid" in msg):
            return "debug", None
        if name in ("RetryAfter", "Forbidden"):
            return "warning", None
        if name in ("NetworkError", "TimedOut", "BadGateway") or "bad gateway" in msg or "timed out" in msg:
            return "warning", ("⚠️ Telegram не відповів вчасно. Натисніть ще раз." if uk else
                               "⚠️ Telegram did not answer in time. Please tap again.")
        return "error", ("❗ Щось пішло не так, я записав помилку. Спробуйте ще раз за хвилину." if uk else
                         "❗ Something went wrong; it is logged. Please try again in a minute.")

    @staticmethod
    def _cb(fn):
        async def run(update, context):
            await update.callback_query.answer()
            context.args = []
            await fn(update, context)
        return run

    WHATSNEW = "2026-12-12-premium"

    async def announce_upgrade(self, context) -> None:
        """Once per release: show every chat what's new, with the new card and keyboard."""
        path = self.cfg.state_file.with_name("whatsnew.json")
        try:
            if json.loads(path.read_text()).get("v") == self.WHATSNEW:
                return
        except (OSError, ValueError):
            pass
        safeio.write_json(path, {"v": self.WHATSNEW, "at": time.time()})
        if not self.state.chats or not self._cache:
            return
        png = await self.render_card(self._cache[1])
        await self.broadcast(context, self.t["whatsnew"], card=png, kind="news")

    def menu_kb(self, chat: int, uid):
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup
        t = self.t
        rows = [[InlineKeyboardButton(t["btn_dash"], callback_data="dash_new"),
                 InlineKeyboardButton(t["btn_stats"], callback_data="stats")]]
        if self.miniapp and self.miniapp.url and chat > 0:
            from telegram import WebAppInfo
            rows.insert(0, [InlineKeyboardButton(t["btn_app"], web_app=WebAppInfo(url=self.miniapp.url))])
        rows.append([InlineKeyboardButton("🔔 Сповіщення" if self.cfg.lang == "uk" else "🔔 Notifications",
                                          callback_data="notify")] + ([self.air_btn(chat)] if self.air else []))
        rows.append([InlineKeyboardButton("📊 Місяць" if self.cfg.lang == "uk" else "📊 Month", callback_data="month")]
                    + ([InlineKeyboardButton("🔋 Здоров'я батареї" if self.cfg.lang == "uk" else "🔋 Battery health",
                                             callback_data="bweek")] if uid in self.state.owners else []))
        rows.append([InlineKeyboardButton(t["btn_week"], callback_data="week")]
                    + ([InlineKeyboardButton(t["btn_weather"], callback_data="weather")] if self.weather else [])
                    + ([InlineKeyboardButton(self.stations.t["btn"], callback_data="stations")]
                       if self.stations.enabled else []))
        if len(rows[-1]) > 2:
            rows.append([rows[-1].pop()])
        if self.ramp and uid in self.state.owners:      # family members get the simple menu
            rows.append([InlineKeyboardButton(t["btn_charge"], callback_data="charge")]
                        + ([InlineKeyboardButton(t["btn_tune"], callback_data="tune")] if uid in self.state.owners else []))
        if uid in self.state.owners:                   # 🎛 quick presets: first thing for the owner (2026-12-18)
            rows.insert(0, [InlineKeyboardButton("🎛 Пресети зарядки" if self.cfg.lang == "uk" else "🎛 Charging presets",
                                                 callback_data="cp:menu"),
                            InlineKeyboardButton("❓ Як зараз?" if self.cfg.lang == "uk" else "❓ How is it now?",
                                                 callback_data="cp:status")])
        if uid in self.state.owners:
            rows.append([InlineKeyboardButton(t["btn_invite"], callback_data="invite"),
                         InlineKeyboardButton(t["btn_users"], callback_data="users")])
            if self.miniapp and self.miniapp.url:
                rows.append([InlineKeyboardButton("👪 Сімейне посилання" if self.cfg.lang == "uk" else "👪 Family link",
                                                  callback_data="family")])
        return InlineKeyboardMarkup(rows)

    async def cmd_menu(self, update, context) -> None:
        """⋯ More: everything that is not on the main keyboard."""
        if update.callback_query:
            await update.callback_query.answer()
        uid = update.effective_user.id if update.effective_user else None
        if not self.allowed(update.effective_chat.id, uid):
            return await self.deny(update)
        await update.effective_message.reply_html(self.t["menu"].format(q=self.cfg.quiet_hours.replace("-", "–")),
                                                  reply_markup=self.menu_kb(update.effective_chat.id, uid))

    async def cmd_keys(self, update, context) -> None:
        if not self.allowed(update.effective_chat.id, update.effective_user.id if update.effective_user else None):
            return await self.deny(update)
        try:
            r = await self.fetch(max_cache=30)
        except Exception as e:
            return await update.effective_message.reply_html(self.t["error"].format(e=e))
        keys = [f"{k} = {v} {u}".strip() for k, (v, u) in sorted(r.values.items())
                if any(s in k.lower() for s in ("grid", "volt", "freq"))]
        used = ", ".join(self.cfg.voltage_keys or r.grid_voltage_keys()) or "—"
        text = self.t["keys"].format(sn=r.device_sn, k="\n".join(keys) or "—", used=used)
        await update.effective_message.reply_text(text[:4000])

    def run(self) -> None:
        from telegram import BotCommand, Update
        from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, TypeHandler, filters

        async def post_init(app):
            self._tg_bot = app.bot
            await app.bot.set_my_commands([
                BotCommand("now", "Зараз: світло, напруга, батарея / Now"),
                BotCommand("battery", "На скільки вистачить батареї / Battery time left"),
                BotCommand("schedule", "Графік відключень / Outage schedule"),
                BotCommand("panel", "Жива панель, закріплена в чаті / Live pinned panel"),
                BotCommand("presets", "🎛 Пресети зарядки / Charging presets"),
                BotCommand("maxa", "🎚 Макс. струм заряду / Max charge current"),
                *([BotCommand("stations", "Зарядні станції EcoFlow / Anker")] if self.stations.enabled else []),
                *([BotCommand("weather", "Погода і ризики для мережі / Weather")] if self.weather else []),
                *([BotCommand("alerts", "Тривоги: on / off для цього чату")] if self.air else []),
                BotCommand("settings", "Які сповіщення надсилати / Notifications"),
                BotCommand("menu", "Усе інше / Everything else"),
            ])
            if FAILOVER:
                log.warning("Failover standby: alerts only, no inverter writes")
                asyncio.get_running_loop().create_task(failover_hello(self, app.bot))
            import gc
            gc.collect()
            gc.freeze()   # startup objects live forever: keep them out of every later GC pass
            if self.air:
                log.info("Air alerts from: %s (silent=%s)", ", ".join(self.air.sources), self.cfg.air_silent)
            if self.cfg.healthcheck_url:
                log.info("Watchdog pings on")
            if self.cfg.deepseek_key:
                log.info("DeepSeek key set (no test call on start: every restart would cost a paid request)")

            async def _warm_charts():
                await asyncio.sleep(15)                       # after the first poll, off the event loop
                try:
                    def _imp():
                        import matplotlib
                        matplotlib.use("Agg")
                        import matplotlib.pyplot  # noqa: F401
                    t0 = time.monotonic()
                    await asyncio.to_thread(_imp)
                    log.info("Charts warmed in %.1f s", time.monotonic() - t0)
                except Exception as e:
                    log.warning("Chart warm-up failed: %s", e)
            asyncio.get_running_loop().create_task(_warm_charts())
            if self.cfg.miniapp:
                try:
                    from webapp import MiniApp
                    self.miniapp = MiniApp(self, self.cfg.miniapp_port)
                    await self.miniapp.start(app)
                except Exception as e:
                    log.warning("Mini App not started: %s", e)
                    self.miniapp = None

        async def post_shutdown(app):
            if self.miniapp:
                await self.miniapp.stop()
            await self.deye.close()
            await self.http.aclose()
            await self.stations.close()
            self.history.close()

        app = (Application.builder().bot(tg_bot_class()(self.cfg.telegram_token))
               .post_init(post_init).post_shutdown(post_shutdown).build())
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("stop", self.cmd_stop))
        app.add_handler(CommandHandler(["voltage", "v", "status", "now"], self.cmd_voltage))
        app.add_handler(CommandHandler("keys", self.cmd_keys))
        app.add_handler(CommandHandler("stats", self.cmd_stats))
        app.add_handler(CommandHandler("chart", self.cmd_chart))
        app.add_handler(CommandHandler("charge", self.cmd_charge))
        app.add_handler(CommandHandler("auto", self.cmd_auto))
        app.add_handler(CommandHandler("chargenow", self.cmd_charge_now))
        app.add_handler(CommandHandler("presets", self.cmd_presets))
        app.add_handler(CommandHandler("maxa", self.cmd_maxa))
        app.add_handler(CommandHandler("howcharge", self.cmd_preset_status))
        app.add_handler(CommandHandler("peaktest", self.cmd_peak_test))
        app.add_handler(CommandHandler("restart_charge", self.cmd_ramp_reset))
        app.add_handler(CallbackQueryHandler(self.on_ramp_reset, pattern="^ramp_reset$"))
        app.add_handler(CommandHandler(["invite", "add"], self.cmd_invite))
        app.add_handler(CommandHandler(["panel", "dashboard"], self.cmd_dashboard))
        app.add_handler(CommandHandler("menu", self.cmd_menu))
        app.add_handler(CommandHandler("week", self.cmd_week))
        app.add_handler(CommandHandler(["evening", "tonight"], self.cmd_evening))
        app.add_handler(CommandHandler(["economy", "eco"], self.cmd_economy))
        app.add_handler(CommandHandler(["battery_week", "bweek"], self.cmd_battery_week))
        app.add_handler(CommandHandler("month", self.cmd_month))
        app.add_handler(CallbackQueryHandler(self.cmd_evening, pattern="^evening$"))
        app.add_handler(CallbackQueryHandler(self.cmd_economy, pattern="^economy$"))
        app.add_handler(CallbackQueryHandler(self.cmd_battery_week, pattern="^bweek$"))
        app.add_handler(CallbackQueryHandler(self.cmd_month, pattern="^month$"))
        app.add_handler(MessageHandler(filters.Text([TEXTS["uk"]["btn_evening"], TEXTS["en"]["btn_evening"]]), self.cmd_evening))
        app.add_handler(CommandHandler(["stations", "st"], self.cmd_stations))
        app.add_handler(CallbackQueryHandler(self.cmd_stations, pattern="^stations$"))
        app.add_handler(CommandHandler("tune", self.cmd_tune))
        app.add_handler(CallbackQueryHandler(self.cmd_week, pattern="^week$"))
        app.add_handler(CallbackQueryHandler(self.on_air_toggle, pattern="^air_toggle$"))
        app.add_handler(CallbackQueryHandler(self.cmd_notify, pattern="^notify$"))
        app.add_handler(CallbackQueryHandler(self.on_review, pattern=r"^rv:(\d+|no)$"))
        app.add_handler(CallbackQueryHandler(self.on_nudge, pattern=r"^nudge:(yes|no)$"))
        app.add_handler(CommandHandler("nudge", self.cmd_nudge))
        app.add_handler(CommandHandler("history", self.cmd_history))
        app.add_handler(CallbackQueryHandler(self.on_history, pattern=r"^hist:\d+$"))
        app.add_handler(CommandHandler("review", self.cmd_review))
        app.add_handler(CallbackQueryHandler(self.on_notify_toggle, pattern=r"^ns:\*?\w+$"))
        app.add_handler(CommandHandler(["settings", "notify"], self.cmd_notify))
        app.add_handler(CommandHandler("alerts", self.cmd_alerts))
        app.add_handler(CommandHandler("weather", self.cmd_weather))
        app.add_handler(CommandHandler("family", self.cmd_family))
        app.add_handler(CallbackQueryHandler(self.on_wartime, pattern="^war:(yes|no)$"))
        app.add_handler(CallbackQueryHandler(self.cmd_family, pattern="^family$"))
        app.add_handler(CallbackQueryHandler(self.cmd_weather, pattern="^weather$"))
        app.add_handler(CallbackQueryHandler(self.cmd_tune, pattern="^tune$"))
        app.add_handler(CallbackQueryHandler(self.on_tune, pattern="^tune:(yes|no)$"))
        app.add_handler(CallbackQueryHandler(self.on_precharge, pattern=r"^pc(:\d+:\d+|_no)$"))
        app.add_handler(CallbackQueryHandler(self.cmd_dashboard, pattern="^dash_new$"))
        app.add_handler(CallbackQueryHandler(self.on_dash_refresh, pattern="^dash_refresh$"))
        app.add_handler(CallbackQueryHandler(self._cb(self.cmd_charge), pattern="^charge$"))
        app.add_handler(CallbackQueryHandler(self._cb(self.cmd_invite), pattern="^invite$"))
        app.add_handler(CallbackQueryHandler(self._cb(self.cmd_users), pattern="^users$"))
        app.add_handler(CallbackQueryHandler(self.on_revoke, pattern=r"^revoke:-?\d+$"))
        app.add_handler(MessageHandler(filters.Text([TEXTS["uk"]["btn_more"], TEXTS["en"]["btn_more"]]), self.cmd_menu))
        app.add_handler(CallbackQueryHandler(self.on_restore, pattern=r"^restore"))
        app.add_handler(CallbackQueryHandler(self.on_autoresume, pattern=r"^autoresume$"))
        app.add_handler(CallbackQueryHandler(self.on_pause1h, pattern=r"^pause1h$"))
        app.add_handler(CallbackQueryHandler(self.on_charge_now, pattern=r"^cn:(\d{1,3}|cancel|menu)$"))
        app.add_handler(CallbackQueryHandler(self.on_preset, pattern=r"^cp:[a-z0-9:]{1,24}$"))
        app.add_handler(CallbackQueryHandler(self.on_peak, pattern=r"^peak:(keep|off)$"))
        app.add_handler(CommandHandler(["schedule", "grafik"], self.cmd_schedule))
        app.add_handler(CommandHandler("users", self.cmd_users))
        app.add_handler(CommandHandler("health", self.cmd_health))
        app.add_handler(CommandHandler("revoke", self.cmd_revoke))
        app.add_handler(CallbackQueryHandler(self.cmd_schedule, pattern="^schedule$"))
        app.add_handler(CallbackQueryHandler(self.on_access_answer, pattern=r"^(approve|deny):\d+$"))
        app.add_handler(MessageHandler(filters.Text([TEXTS["uk"]["btn_sched"], TEXTS["en"]["btn_sched"]]), self.cmd_schedule))
        if self.sched:
            app.job_queue.run_repeating(self.check_schedule, interval=self.cfg.schedule_check_minutes * 60, first=15)
        app.add_handler(CallbackQueryHandler(self.cmd_voltage, pattern="^voltage$"))
        app.add_handler(CallbackQueryHandler(self.cmd_battery, pattern="^battery$"))
        app.add_handler(CommandHandler(["battery", "b"], self.cmd_battery))
        app.add_handler(MessageHandler(filters.Text([TEXTS["uk"]["btn_batt"], TEXTS["en"]["btn_batt"]]), self.cmd_battery))
        app.add_handler(CallbackQueryHandler(self.cmd_stats, pattern="^stats$"))
        app.add_handler(CallbackQueryHandler(self.cmd_chart, pattern="^chart$"))
        app.add_handler(MessageHandler(filters.Text([TEXTS["uk"]["btn_stats"], TEXTS["en"]["btn_stats"]]), self.cmd_stats))
        app.add_handler(MessageHandler(filters.Text([TEXTS["uk"]["btn_chart"], TEXTS["en"]["btn_chart"], "📈 Графік"]),
                                       self.cmd_chart))
        if self.cfg.daily_summary:
            hh, mm = (int(x) for x in self.cfg.daily_summary.split(":"))
            app.job_queue.run_daily(self.daily_summary, time=dtime(hh, mm, tzinfo=self.cfg.tz))
        app.add_handler(MessageHandler(filters.Text([TEXTS["uk"]["btn"], TEXTS["en"]["btn"], *LEGACY_VOLTAGE_BTNS]),
                                       self.cmd_voltage))
        async def on_error(update, context):
            if FAILOVER and type(context.error).__name__ == "Conflict":
                # another bot polls the same token: the server is back. Standby steps aside at once.
                hits = [x for x in getattr(self, "_conflicts", []) if time.time() - x < 120] + [time.time()]
                self._conflicts = hits
                if len(hits) >= 2:
                    log.warning("Failover: the server bot is polling again, standing down")
                    safeio.write_json(self.cfg.state_file.with_name("failover_yield.json"), {"at": time.time()})
                    context.application.stop_running()
                return
            level, text = self.error_reply(context.error)
            if level == "error":
                log.error("Handler error: %s", context.error, exc_info=context.error)
            elif level == "warning":
                log.warning("Telegram: %s: %s", type(context.error).__name__, context.error)
            else:
                log.debug("Telegram: %s", context.error)
            try:
                if text and update is not None and getattr(update, "effective_message", None):
                    await update.effective_message.reply_text(text)
            except Exception:
                pass

        app.add_error_handler(on_error)
        try:   # the Nest doorbell card (door_card.py, fed by the Orange Pi); DOOR_CARDS=off turns it off
            import door_card
            self.door = door_card.install(self, app)
        except Exception:
            log.exception("door_card off")
        # every update is timed from the first handler group to the last: slow replies are logged with what was
        # tapped, and every 50 updates a median / 90% / max line (2026-12-18: there was no timing at all)
        from telegram import Update as _Upd
        app.add_handler(TypeHandler(_Upd, self._timing_start), group=-100)
        app.add_handler(TypeHandler(_Upd, self._timing_end), group=100)
        # anything else typed in a private chat is a question
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, self.on_question), group=1)
        if self.ramp and self.cfg.tune != "off":
            app.job_queue.run_daily(lambda c: self.suggest_tuning(c), time=dtime(9, 0, tzinfo=self.cfg.tz))
        if self.cfg.weekly_report:
            try:
                hh, mm = (int(x) for x in self.cfg.weekly_report.split()[-1].split(":"))
                app.job_queue.run_daily(self.weekly_report, time=dtime(hh, mm, tzinfo=self.cfg.tz))
            except ValueError:
                log.warning("Bad WEEKLY_REPORT %r", self.cfg.weekly_report)
        app.job_queue.run_repeating(self.poll, interval=self.cfg.poll_seconds, first=1)   # fresh data right after a restart
        if self.air:
            app.job_queue.run_repeating(self.check_air, interval=max(15, self.cfg.air_check_seconds), first=8)
        app.job_queue.run_repeating(self.log_proc, interval=600, first=60)
        app.job_queue.run_repeating(self.check_health, interval=6 * 3600, first=120)
        app.job_queue.run_repeating(self.refresh_battery_week, interval=6 * 3600, first=180)
        app.job_queue.run_daily(self.monthly_report, time=dtime(10, 0, tzinfo=self.cfg.tz))
        app.job_queue.run_once(lambda c: self.suggest_wartime(c), when=150)
        app.job_queue.run_once(self.ensure_owner_panels, when=90)
        app.job_queue.run_repeating(self.local_tick, interval=10, first=20)
        if not FAILOVER:
            app.job_queue.run_repeating(self.check_grid_news, interval=300, first=45)
        if not FAILOVER:
            app.job_queue.run_daily(lambda c: self.weekly_tuning(c), time=dtime(10, 30, tzinfo=self.cfg.tz))
        if self.cfg.backup_time:
            hh, mm = (int(x) for x in self.cfg.backup_time.split(":"))
            app.job_queue.run_daily(self.nightly_backup, time=dtime(hh, mm, tzinfo=self.cfg.tz))
        if self.cfg.morning_brief:
            hh, mm = (int(x) for x in self.cfg.morning_brief.split(":"))
            app.job_queue.run_daily(self.send_morning_brief, time=dtime(hh, mm, tzinfo=self.cfg.tz))
        if self.cfg.review_time and self.ramp:
            hh, mm = (int(x) for x in self.cfg.review_time.split(":"))
            app.job_queue.run_daily(self.nightly_review, time=dtime(hh, mm, tzinfo=self.cfg.tz))
        if self.weather:
            app.job_queue.run_repeating(self.refresh_weather, interval=3 * 3600, first=20)
        if self.cfg.healthcheck_url:
            app.job_queue.run_repeating(self.ping_watchdog, interval=60, first=30)
        log.info("Bot started, polling Deye every %ss", self.cfg.poll_seconds)
        try:
            log.info("Self-check: %s", self.self_check())
        except Exception as e:
            log.warning("Self-check failed: %s", e)
        app.run_polling(allowed_updates=Update.ALL_TYPES, bootstrap_retries=-1, drop_pending_updates=False)


async def check(cfg: Config) -> None:
    """--check: verify Deye credentials and print what the bot will use."""
    deye = DeyeClient(cfg.app_id, cfg.app_secret, cfg.login, cfg.password, cfg.base_url)
    try:
        await deye.authenticate()
        print("✓ Deye login OK")
        inverters = await deye.find_inverters()
        for inv in inverters:
            print(f"  inverter {inv['sn']}  station: {inv['station']}")
        sn = cfg.device_sn or (inverters[0]["sn"] if inverters else "")
        if not sn:
            print("✗ No inverter found. Set DEYE_DEVICE_SN in .env.")
            return
        r = await deye.latest(sn)
        print(f"✓ Inverter {sn}: online={r.online}, data age={fmt_duration(r.age() or 0, TEXTS['en'])}")
        for k, (v, u) in sorted(r.values.items()):
            print(f"    {k} = {v} {u}")
        b = battery_info(r, cfg)
        print(f"→ battery: SOC={b.soc} %, power={b.power} W (negative = charging), load={b.load} W, "
              f"hours left at this load={b.hours_left and round(b.hours_left, 1)}")
        keys = cfg.voltage_keys or r.grid_voltage_keys()
        print(f"→ grid voltage keys used: {keys or 'NONE (set GRID_VOLTAGE_KEYS)'}")
        volts = grid_voltages(r, cfg.voltage_keys)
        if volts:
            v = max(volts.values())
            state = classify(v, None, cfg.on_voltage, cfg.off_voltage) or "in between thresholds"
            print(f"→ grid now: {v} V = {state}")
    finally:
        await deye.close()


async def failover_hello(bot: "GridBot", tg_bot) -> None:
    uk = bot.cfg.lang == "uk"
    await bot.notify_owners(Obj_ctx(tg_bot), ("🛟 Сервер не відповідає, тому я тимчасово працюю з Mac: сповіщення про світло й батарею "
                                             "йдуть як завжди, але інвертор я не чіпаю. Коли сервер повернеться, він сам перейме роботу."
                                             if uk else
                                             "🛟 The server is not answering, so I'm running from the Mac for now: power and battery alerts "
                                             "work as usual, but I don't touch the inverter. The server takes over again when it's back."),
                            silent=True, kind=None)


def main() -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    log_file = os.getenv("LOG_FILE", "").strip()
    if log_file:
        from logging.handlers import RotatingFileHandler
        handlers = [RotatingFileHandler(log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8")]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    for noisy in ("httpx", "apscheduler", "matplotlib", "telegram.ext.Application"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if "--check" in sys.argv:
        asyncio.run(check(Config.from_env(need_telegram=False)))
        return
    GridBot(Config.from_env()).run()


if __name__ == "__main__":
    main()
