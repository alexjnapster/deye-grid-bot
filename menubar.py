"""Deye menu bar app for macOS.

Shows the grid voltage and battery % in the status bar. Click it for live data,
outage stats, a 24 h chart, the charge-control status (test / real mode) and
the inverter settings.

Live data comes from live.json, which the Telegram bot writes on every poll, so
the app adds no Deye Cloud calls of its own while the bot runs. If the bot is
stopped, the app asks Deye itself once a minute.

Safety: nothing on the inverter changes unless you pick a change in the menu
AND press "Change" in the confirmation window that shows the old and new value.

Run: .venv/bin/python menubar.py   (menubar-setup.sh makes it start at login)
"""
from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.chdir(HERE)  # .env, state.json, history.db live here
sys.path.insert(0, str(HERE))

import rumps  # noqa: E402

from bot import TEXTS, Config, battery_info, fmt_duration, grid_voltages  # noqa: E402
from deye_client import (ENERGY_PATTERNS, ORDER_DONE, ORDER_FAILED, WORK_MODES,  # noqa: E402
                         DeyeClient)
from history import History, chart_png, day_start  # noqa: E402

BOT_LABEL = "com.deye-grid-bot"
APP_LABEL = "com.deye-menubar"
LOGIN_PLIST = Path.home() / "Library/LaunchAgents" / f"{APP_LABEL}.plist"

UI = {
    "uk": {
        "v": "В", "kw": "кВт", "w": "Вт", "hz": "Гц",
        "grid_on": "Світло є", "grid_off": "Світла немає", "grid_unknown": "Стан мережі невідомий",
        "since": "з {t} ({d})", "phases": "Фази: {p}", "freq": "Частота: {f} Гц",
        "batt": "Батарея: {soc}", "charging": "заряджається {p}", "discharging": "розряджається {p}",
        "idle": "не працює", "left": "Вистачить приблизно на {d}",
        "load": "Будинок споживає: {p}", "pv": "Сонце: {p}", "gridp": "З мережі: {p}", "gridp_out": "В мережу: {p}",
        "data": "Дані о {t} ({d} тому)", "stale": "⚠️ Дані застарілі", "offline": "⚠️ Інвертор не на зв'язку",
        "nodata": "Чекаю на дані…", "error": "⚠️ Помилка Deye: {e}", "src_bot": "Джерело: бот (без зайвих запитів)",
        "src_app": "Джерело: напряму з Deye (бот не працює)",
        "stats": "📊 Статистика відключень", "chart": "📈 Графік за 24 год",
        "chart_open": "Відкрити великий графік", "chart_none": "Ще немає даних для графіка",
        "all": "🔢 Всі показники інвертора",
        "charge": "⚙️ Керування зарядкою", "ch_mode": "Режим: {m}",
        "ch_modes": {"off": "вимкнено", "test": "🧪 тест (налаштування не змінюються)", "on": "✅ реальний (змінює інвертор)"},
        "ch_now": "Зараз: {a} (рівень {l} з {n})", "ch_bands": "Смуги: {b}", "ch_max": "Макс: {m} А, крок вгору після {h} хв",
        "ch_limit": "Ліміт з мережі: {kw} кВт{note}", "ch_limit_test": " (лише в реальному режимі)",
        "ch_last": "Останнє рішення: {a} при {v} о {t}{test}", "ch_last_test": " (тест)",
        "ch_set_test": "Тестовий режим", "ch_set_on": "Реальний режим…", "ch_set_off": "Вимкнути керування",
        "ch_confirm_on": ("Увімкнути РЕАЛЬНЕ керування зарядкою?\n\nБот сам змінюватиме струм заряду від мережі на "
                          "інверторі {sn} за смугами {b} (макс {m} А) і поставить ліміт споживання з мережі {kw} кВт.\n\n"
                          "Бот буде перезапущено."),
        "ch_confirm": "Перевести керування зарядкою в режим «{m}»? Бот буде перезапущено.",
        "settings": "🔧 Налаштування інвертора", "s_read": "Прочитати з інвертора", "s_reading": "Читаю…",
        "s_read_at": "Прочитано о {t}", "s_read_fail": "Не вдалося прочитати: {e}",
        "work_mode": "Режим роботи: {v}", "energy": "Пріоритет енергії: {v}",
        "max_charge": "Макс. струм заряду: {v}", "max_discharge": "Макс. струм розряду: {v}",
        "grid_amps": "Струм заряду від мережі…", "grid_charge": "Заряд від мережі",
        "batt_low": "Мін. заряд батареї (Low Batt): {v}", "solar_sell": "Продаж сонячної енергії",
        "peak": "Ліміт споживання з мережі (peak shaving)…", "tou": "Розклад (Time of use): {v}",
        "turn_on": "Увімкнути…", "turn_off": "Вимкнути…",
        "s_note": "Кожна зміна просить підтвердження",
        "modes": {"SELLING_FIRST": "Selling first (продаж)", "ZERO_EXPORT_TO_LOAD": "Zero export to load",
                  "ZERO_EXPORT_TO_CT": "Zero export to CT"},
        "patterns": {"BATTERY_FIRST": "Спочатку батарея", "LOAD_FIRST": "Спочатку навантаження"},
        "ask_title": "{name}", "ask_msg": "Нове значення ({unit}, від {lo} до {hi}). Зараз: {cur}",
        "bad_value": "Потрібне число від {lo} до {hi}.",
        "confirm_title": "Змінити налаштування інвертора?",
        "confirm_msg": "{name}\n\nЗараз: {old}\nНове: {new}\n\nІнвертор {sn}. Це змінить налаштування справжнього інвертора.{extra}",
        "confirm_ramp": "\n\n⚠️ Керування зарядкою в реальному режимі теж змінює струм заряду від мережі і може перезаписати це значення.",
        "ok_change": "Змінити", "cancel": "Скасувати", "ok": "OK",
        "sending": "Надсилаю на інвертор…", "done_title": "Готово", "done": "{name}: {new}. Інвертор підтвердив зміну.",
        "pending": "{name}: команду надіслано (статус {s}). Інвертор ще не підтвердив; перевірте за хвилину.",
        "fail_title": "Не вдалося", "fail": "{name}: {e}",
        "refresh": "Оновити зараз", "log": "Відкрити журнал бота", "login": "Запускати при вході в систему",
        "quit": "Вийти", "unknown": "—",
        "sched": "📅 Графік відключень (черга 1.1)", "sched_off_now": "📅 За графіком світла немає до {t} (ще {d})",
        "sched_next": "📅 Наступне відключення: {a}–{b} (через {d})", "sched_none": "📅 Відключень за графіком не заплановано",
        "sched_nodata": "Графіка ще немає", "sched_day": "{day}:", "sched_free": "   без відключень",
        "sched_today": "Сьогодні", "sched_tomorrow": "Завтра",
        "c_house": "Будинок", "c_batt_in": "Заряд", "c_batt_out": "Розряд", "c_batt": "Батарея", "c_pv": "Сонце",
        "c_grid": "З мережі", "c_grid_out": "В мережу", "c_battery": "Батарея",
        "c_sched_off": "За графіком світла немає до {t} · ще {d}", "c_sched_next": "Наступне відключення {a}–{b} · через {d}",
        "c_sched_none": "Відключень за графіком не заплановано", "c_data": "Дані о {t} · {d} тому",
        "src_bot_s": "через бот", "src_app_s": "напряму з Deye",
        "bot_down": "Бот не працює: дані беру напряму з Deye", "bot_stale": "Бот не оновлював дані {d}",
        "restart_bot": "Перезапустити бота", "bot_restarting": "Перезапускаю бота…",
    },
    "en": {
        "v": "V", "kw": "kW", "w": "W", "hz": "Hz",
        "grid_on": "Grid is on", "grid_off": "Grid is off", "grid_unknown": "Grid state unknown",
        "since": "since {t} ({d})", "phases": "Phases: {p}", "freq": "Frequency: {f} Hz",
        "batt": "Battery: {soc}", "charging": "charging {p}", "discharging": "discharging {p}",
        "idle": "idle", "left": "Lasts about {d}",
        "load": "House load: {p}", "pv": "Solar: {p}", "gridp": "From grid: {p}", "gridp_out": "To grid: {p}",
        "data": "Data at {t} ({d} ago)", "stale": "⚠️ Data is stale", "offline": "⚠️ Inverter offline",
        "nodata": "Waiting for data…", "error": "⚠️ Deye error: {e}", "src_bot": "Source: the bot (no extra calls)",
        "src_app": "Source: Deye directly (bot not running)",
        "stats": "📊 Outage stats", "chart": "📈 24 h chart",
        "chart_open": "Open the large chart", "chart_none": "No data for a chart yet",
        "all": "🔢 All inverter values",
        "charge": "⚙️ Charge control", "ch_mode": "Mode: {m}",
        "ch_modes": {"off": "off", "test": "🧪 test (no settings change)", "on": "✅ real (changes the inverter)"},
        "ch_now": "Now: {a} (level {l} of {n})", "ch_bands": "Bands: {b}", "ch_max": "Max: {m} A, step up after {h} min",
        "ch_limit": "Grid draw limit: {kw} kW{note}", "ch_limit_test": " (real mode only)",
        "ch_last": "Last decision: {a} at {v}, {t}{test}", "ch_last_test": " (test)",
        "ch_set_test": "Test mode", "ch_set_on": "Real mode…", "ch_set_off": "Turn charge control off",
        "ch_confirm_on": ("Turn on REAL charge control?\n\nThe bot will change the grid charge current on inverter {sn} "
                          "by the bands {b} (max {m} A) and set a {kw} kW grid draw limit.\n\nThe bot will restart."),
        "ch_confirm": "Switch charge control to \"{m}\"? The bot will restart.",
        "settings": "🔧 Inverter settings", "s_read": "Read from inverter", "s_reading": "Reading…",
        "s_read_at": "Read at {t}", "s_read_fail": "Could not read: {e}",
        "work_mode": "Work mode: {v}", "energy": "Energy pattern: {v}",
        "max_charge": "Max charge current: {v}", "max_discharge": "Max discharge current: {v}",
        "grid_amps": "Grid charge current…", "grid_charge": "Grid charging",
        "batt_low": "Low battery (Low Batt): {v}", "solar_sell": "Solar sell",
        "peak": "Grid draw limit (peak shaving)…", "tou": "Time of use: {v}",
        "turn_on": "Turn on…", "turn_off": "Turn off…",
        "s_note": "Every change asks you to confirm",
        "modes": {"SELLING_FIRST": "Selling first", "ZERO_EXPORT_TO_LOAD": "Zero export to load",
                  "ZERO_EXPORT_TO_CT": "Zero export to CT"},
        "patterns": {"BATTERY_FIRST": "Battery first", "LOAD_FIRST": "Load first"},
        "ask_title": "{name}", "ask_msg": "New value ({unit}, {lo} to {hi}). Now: {cur}",
        "bad_value": "Enter a number from {lo} to {hi}.",
        "confirm_title": "Change an inverter setting?",
        "confirm_msg": "{name}\n\nNow: {old}\nNew: {new}\n\nInverter {sn}. This changes a setting on the real inverter.{extra}",
        "confirm_ramp": "\n\n⚠️ Charge control in real mode also sets the grid charge current and may overwrite this.",
        "ok_change": "Change", "cancel": "Cancel", "ok": "OK",
        "sending": "Sending to the inverter…", "done_title": "Done", "done": "{name}: {new}. The inverter confirmed it.",
        "pending": "{name}: command sent (status {s}). Not confirmed yet; check again in a minute.",
        "fail_title": "Failed", "fail": "{name}: {e}",
        "refresh": "Refresh now", "log": "Open the bot log", "login": "Start at login",
        "quit": "Quit", "unknown": "—",
        "sched": "📅 Outage schedule (queue 1.1)", "sched_off_now": "📅 Scheduled off until {t} ({d} left)",
        "sched_next": "📅 Next scheduled outage: {a}–{b} (in {d})", "sched_none": "📅 No scheduled outages ahead",
        "sched_nodata": "No schedule yet", "sched_day": "{day}:", "sched_free": "   no outages",
        "sched_today": "Today", "sched_tomorrow": "Tomorrow",
        "c_house": "House", "c_batt_in": "Charging", "c_batt_out": "Discharging", "c_batt": "Battery", "c_pv": "Solar",
        "c_grid": "From grid", "c_grid_out": "To grid", "c_battery": "Battery",
        "c_sched_off": "Scheduled off until {t} · {d} left", "c_sched_next": "Next outage {a}–{b} · in {d}",
        "c_sched_none": "No scheduled outages", "c_data": "Data at {t} · {d} ago",
        "src_bot_s": "via the bot", "src_app_s": "directly from Deye",
        "bot_down": "The bot is not running: reading Deye directly", "bot_stale": "The bot has not updated for {d}",
        "restart_bot": "Restart the bot", "bot_restarting": "Restarting the bot…",
    },
}

CHART_PATH = Path(tempfile.gettempdir()) / "deye-menubar-chart.png"


def schedule_intervals(sched: dict, tz) -> list[tuple[float, float]]:
    """schedule.json days {"YYYY-MM-DD": [[start_min, end_min], ...]} (planned OFF, local time)
    -> merged [(start_ts, end_ts)] sorted."""
    out = []
    for day, ranges in (sched.get("days") or {}).items():
        try:
            midnight = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tz)
        except ValueError:
            continue
        for a, b in ranges or []:
            start = midnight + timedelta(minutes=a)
            end = midnight + timedelta(minutes=b)
            out.append((start.timestamp(), end.timestamp()))
    out.sort()
    merged: list[list[float]] = []
    for a, b in out:
        if merged and a <= merged[-1][1] + 60:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged]


def schedule_now(intervals, now: float):
    """('off', end) while a planned outage is on; ('next', (start, end)) for the next one; (None, None)."""
    for a, b in intervals:
        if a <= now < b:
            return "off", b
        if a > now:
            return "next", (a, b)
    return None, None


def strip_html(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s)


# ----------------------------------------------------------------------------
# Deye calls run on one background thread with its own event loop
# ----------------------------------------------------------------------------
class Worker:
    def __init__(self, cfg: Config):
        self.loop = asyncio.new_event_loop()
        self.done: queue.Queue = queue.Queue()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.deye = self.call(lambda: _make_client(cfg))

    def call(self, fn):
        """Run fn() on the worker loop and wait (only for quick setup)."""
        async def wrap():
            return fn()
        return asyncio.run_coroutine_threadsafe(wrap(), self.loop).result()

    def submit(self, coro_fn, on_done, timeout: float = 90) -> None:
        """Run coro_fn() in the background; on_done(result, error) runs later on the main thread."""
        async def run():
            try:
                res, err = await asyncio.wait_for(coro_fn(), timeout), None
            except asyncio.TimeoutError:
                res, err = None, RuntimeError("Deye did not answer in time")
            except Exception as e:  # shown to the user, never contains secrets
                res, err = None, e
            self.done.put((on_done, res, err))
        asyncio.run_coroutine_threadsafe(run(), self.loop)


def _make_client(cfg: Config) -> DeyeClient:
    return DeyeClient(cfg.app_id, cfg.app_secret, cfg.login, cfg.password, cfg.base_url)


def noop(_):
    pass


def guarded(fn):
    """Timers and callbacks must never take the app down: log and carry on."""
    import functools
    import traceback

    @functools.wraps(fn)
    def wrap(*a, **k):
        try:
            return fn(*a, **k)
        except Exception:
            print(time.strftime("%Y-%m-%d %H:%M:%S"), "error in", fn.__name__, flush=True)
            traceback.print_exc()
    return wrap


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# ----------------------------------------------------------------------------
# The app
# ----------------------------------------------------------------------------
class DeyeMenuBar(rumps.App):
    def __init__(self):
        super().__init__("Deye", title="⚡ …", quit_button=None)
        self.cfg = Config.from_env(need_telegram=False)
        self.t = UI[self.cfg.lang]
        self.live_path = self.cfg.state_file.with_name("live.json")
        self.worker = Worker(self.cfg)
        self.live: dict = {}
        self.source = "bot"
        self.sn = self.cfg.device_sn
        self.settings: dict = {}
        self.settings_at: float | None = None
        self.settings_err: str | None = None
        self.fetching = False
        self.last_direct = 0.0
        self.chart_busy = False
        self.chart_at = 0.0
        self.bot_loaded: bool | None = None
        self.bot_checked = 0.0
        self.card = None
        self.build_menu()
        self._timers = [rumps.Timer(guarded(self.drain), 0.4), rumps.Timer(guarded(self.tick), 5),
                        rumps.Timer(guarded(self.slow_tick), 300), rumps.Timer(guarded(self.hourly), 3600)]
        for tm in self._timers:
            tm.start()
        guarded(self.tick)(None)
        guarded(self.slow_tick)(None)
        guarded(self.read_settings)(None)
        try:
            rumps.events.on_wake.register(guarded(self.on_wake))
        except Exception:
            pass

    def on_wake(self, *_):
        """After sleep: fresh data at once, settings a bit later (Wi-Fi needs a moment)."""
        log("woke up")
        self.last_direct = 0
        self.tick(None)
        self.slow_tick(None)
        rumps.Timer(lambda tm: (tm.stop(), guarded(self.read_settings)(None)), 20).start()

    def hourly(self, _):
        self.read_settings(None)

    # ---- menu skeleton -------------------------------------------------------
    def build_menu(self):
        t = self.t
        self.info = [rumps.MenuItem("", callback=noop) for _ in range(10)]
        self.card_item = rumps.MenuItem("")
        try:
            from menubar_ui import Card
            self.card = Card()
            self.card_item._menuitem.setView_(self.card.view)
        except Exception as e:  # plain text lines instead
            log("native card unavailable:", e)
            self.card = None
        self.restart_item = rumps.MenuItem(t["restart_bot"], callback=self.restart_bot)
        self.stats_menu = rumps.MenuItem(t["stats"])
        self.chart_menu = rumps.MenuItem(t["chart"])
        self.chart_item = rumps.MenuItem(t["chart_none"], callback=self.open_chart)
        self.chart_menu.add(self.chart_item)
        self.chart_menu.add(rumps.MenuItem(t["chart_open"], callback=self.open_chart))
        self.all_menu = rumps.MenuItem(t["all"])
        self.sched_menu = rumps.MenuItem(t["sched"])
        self.sched_line = rumps.MenuItem("", callback=noop)
        self.charge_menu = rumps.MenuItem(t["charge"])
        self.settings_menu = rumps.MenuItem(t["settings"])
        self.login_item = rumps.MenuItem(t["login"], callback=self.toggle_login)
        self.login_item.state = LOGIN_PLIST.exists()
        top = [self.card_item] if self.card else [*self.info, self.sched_line]
        self.menu = [*top, None, self.sched_menu, self.stats_menu, self.chart_menu, self.all_menu, None,
                     self.charge_menu, self.settings_menu, None,
                     rumps.MenuItem(t["refresh"], callback=self.refresh_now),
                     self.restart_item,
                     rumps.MenuItem(t["log"], callback=self.open_log),
                     self.login_item,
                     rumps.MenuItem(t["quit"], callback=lambda _: rumps.quit_application())]
        self.fill_charge()
        self.fill_settings()

    @staticmethod
    def set_submenu(parent: rumps.MenuItem, items: list) -> None:
        if parent._menu is not None:
            parent.clear()
        for it in items:
            if it is None:
                parent.add(rumps.separator)
            elif isinstance(it, str):
                parent.add(rumps.MenuItem(it, callback=noop))
            else:
                parent.add(it)

    def drain(self, _):
        while True:
            try:
                fn, res, err = self.worker.done.get_nowait()
            except queue.Empty:
                return
            try:
                fn(res, err)
            except Exception as e:
                print("UI callback failed:", e, flush=True)

    # ---- formatting ----------------------------------------------------------
    def fv(self, v):
        return self.t["unknown"] if v is None else f"{v:.0f} {self.t['v']}"

    def fw(self, w):
        if w is None:
            return self.t["unknown"]
        w = abs(w)
        return f"{w / 1000:.1f} {self.t['kw']}" if w >= 1000 else f"{w:.0f} {self.t['w']}"

    def clock(self, ts):
        dt = datetime.fromtimestamp(ts, self.cfg.tz)
        return dt.strftime("%H:%M") if dt.date() == datetime.now(self.cfg.tz).date() else dt.strftime("%d.%m %H:%M")

    def hm(self, ts):
        return datetime.fromtimestamp(ts, self.cfg.tz).strftime("%H:%M")

    def dur(self, s):
        return fmt_duration(s, TEXTS[self.cfg.lang])

    # ---- live data -----------------------------------------------------------
    def tick(self, _):
        """Every 5 s: read live.json from the bot; if the bot is not running, ask Deye once a minute."""
        now = time.time()
        d = None
        try:
            d = json.loads(self.live_path.read_text())
        except (OSError, ValueError):
            pass
        poll = (d or {}).get("poll_seconds") or self.cfg.poll_seconds
        if d and now - d.get("written", 0) < max(180, poll * 3):
            self.live, self.source = d, "bot"
            self.sn = d.get("sn") or self.sn
        elif not self.fetching and now - self.last_direct >= 60:
            self.fetch_direct()
        self.render()

    def fetch_direct(self):
        self.fetching, self.last_direct = True, time.time()

        async def go():
            deye = self.worker.deye
            if not self.sn:
                inv = await deye.find_inverters()
                if not inv:
                    raise RuntimeError("no inverter on this Deye account")
                self.sn = inv[0]["sn"]
            return await deye.latest(self.sn)

        def done(r, err):
            self.fetching = False
            prev = self.live if self.source == "app" else {}
            if err:
                self.live, self.source = {**prev, "error": str(err)[:200], "written": time.time()}, "app"
            else:
                b = battery_info(r, self.cfg)
                volts = grid_voltages(r, self.cfg.voltage_keys)
                v = max(volts.values()) if volts else None
                grid = None if v is None else "on" if v >= self.cfg.on_voltage else "off" if v < self.cfg.off_voltage else prev.get("grid")
                since = prev.get("since") if prev.get("grid") == grid else None
                try:
                    st = json.loads(self.cfg.state_file.read_text())
                    if st.get("grid") == grid:
                        since = st.get("since")
                except (OSError, ValueError):
                    pass
                self.live = {"written": time.time(), "error": None, "grid": grid, "since": since,
                             "sn": r.device_sn, "online": r.online, "collected_at": r.collected_at,
                             "voltages": volts, "frequency": r.grid_frequency(), "soc": b.soc,
                             "battery_power": b.power, "load": b.load, "hours_left": b.hours_left,
                             "values": {k: list(x) for k, x in r.values.items()}}
                self.source = "app"
            self.render()

        self.worker.submit(go, done)

    @guarded
    def refresh_now(self, _):
        self.last_direct = 0
        self.fetch_direct()
        self.slow_tick(None)

    def value(self, *keys):
        vals = self.live.get("values") or {}
        for k in keys:
            if k in vals:
                try:
                    return float(vals[k][0])
                except (TypeError, ValueError):
                    pass
        return None

    def pv_power(self):
        p = self.value("TotalSolarPower", "TotalDCInputPower")
        if p is not None:
            return p
        vals = self.live.get("values") or {}
        parts = [float(v[0]) for k, v in vals.items() if re.fullmatch(r"(DCPowerPV|PV)\d+(Power)?", k)
                 and re.sub(r"[^\d.\-]", "", str(v[0]))]
        return sum(parts) if parts else None

    def bot_state(self):
        """Is the bot's launchd job loaded? Checked once a minute."""
        now = time.time()
        if now - self.bot_checked >= 60:
            self.bot_checked = now
            try:
                r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{BOT_LABEL}"],
                                   capture_output=True, text=True, timeout=5)
                self.bot_loaded = r.returncode == 0 and "state = running" in r.stdout
            except Exception:
                self.bot_loaded = None
        return self.bot_loaded

    @guarded
    def restart_bot(self, _):
        log("restarting the bot")
        uid = os.getuid()
        r = subprocess.run(["launchctl", "kickstart", "-k", f"gui/{uid}/{BOT_LABEL}"], capture_output=True, timeout=15)
        if r.returncode != 0:  # not loaded at all: load it from its plist
            plist = Path.home() / "Library/LaunchAgents" / f"{BOT_LABEL}.plist"
            if plist.exists():
                subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)], capture_output=True, timeout=15)
        self.bot_checked = 0
        self.restart_item.title = self.t["bot_restarting"]
        rumps.Timer(lambda tm: (tm.stop(), setattr(self.restart_item, "title", self.t["restart_bot"])), 20).start()

    def model(self) -> dict:
        """Everything the card and the title show, as plain strings."""
        t, d, now = self.t, self.live, time.time()
        volts = d.get("voltages") or {}
        v = max(volts.values()) if volts else None
        soc = d.get("soc")
        age = now - d["collected_at"] if d.get("collected_at") else None
        grid = d.get("grid") if d else None
        m = {"grid": grid, "v": v, "soc": soc, "voltage": self.fv(v) if v is not None else "—"}
        m["status"] = {"on": t["grid_on"], "off": t["grid_off"]}.get(grid or "", t["nodata"] if not d else t["grid_unknown"])
        if d.get("since"):
            m["since"] = f"{self.clock(d['since'])} · {self.dur(now - d['since'])}"
        if d.get("frequency"):
            m["freq"] = f"{d['frequency']:.2f} {t['hz']}"
        if len(volts) > 1:
            m["phases"] = "  ".join(f"{k.replace('GridVoltage', '')} {x:.0f}" for k, x in volts.items())
        bp = d.get("battery_power")
        m["batt_title"] = t["c_battery"]
        if grid == "off" and d.get("hours_left"):
            m["batt_left"] = t["left"].format(d=self.dur(d["hours_left"] * 3600))
        cols = [(t["c_house"], self.fw(d.get("load")) if d.get("load") is not None else "—")]
        if bp is not None:
            cols.append((t["c_batt_in"] if bp < -30 else t["c_batt_out"] if bp > 30 else t["c_batt"],
                         (("+" if bp < -30 else "−" if bp > 30 else "") + self.fw(bp)) if abs(bp) >= 30 else "0"))
        pv = self.pv_power()
        gp = self.value("TotalGridPower", "GridPower")
        if pv:
            cols.append((t["c_pv"], self.fw(pv)))
        elif gp is not None:
            cols.append((t["c_grid"] if gp >= 0 else t["c_grid_out"], self.fw(gp)))
        m["cols"] = cols
        foot = []
        if d.get("collected_at"):
            foot.append(t["c_data"].format(t=self.clock(d["collected_at"]), d=self.dur(age)))
        foot.append(t["src_bot_s" if self.source == "bot" else "src_app_s"])
        m["footer"] = " · ".join(foot)
        warn = []
        if self.source == "app":
            warn.append(t["bot_down"])
        if d.get("online") is False:
            warn.append(t["offline"].replace("⚠️ ", ""))
        elif age is not None and age > self.cfg.max_data_age:
            warn.append(t["stale"].replace("⚠️ ", "") + f" ({self.dur(age)})")
        if d.get("error"):
            warn.append(t["error"].format(e=d["error"]).replace("⚠️ ", ""))
        m["warn"] = ("⚠️ " + "; ".join(warn))[:70] if warn else ""
        m["stale"] = bool(warn) and (self.source == "app" or d.get("online") is False
                                     or (age is not None and age > self.cfg.max_data_age))
        sched = self.schedule_summary()
        if sched:
            m["sched"] = sched
        return m

    def render(self):
        t, m = self.t, self.model()
        # status bar
        v, soc = m["v"], m["soc"]
        text = ("…" if v is None else f"{v:.0f} {t['v']}") + (f"  {soc:.0f}%" if soc is not None else "")
        icon = ("exclamationmark.triangle" if m["stale"] else "bolt.slash.fill" if m["grid"] == "off"
                else "bolt.fill" if m["grid"] == "on" else "bolt")
        button = None
        try:
            button = self._nsapp.nsstatusitem.button()
        except AttributeError:
            pass
        if button is not None:
            try:
                from menubar_ui import set_status
                set_status(button, icon, text)
            except Exception as e:
                log("native title failed:", e)
                button = None
        if button is None:
            emoji = "⚠︎" if m["stale"] else "🔴" if m["grid"] == "off" else "⚡"
            self.title = f"{emoji} {text}"
        # card or plain lines
        if self.card:
            self.card.update(m)
        else:
            lines = [f"{'⚡' if m['grid'] == 'on' else '🔴' if m['grid'] == 'off' else '❔'} {m['status']}: {m['voltage']}"
                     + (f", {m['since']}" if m.get("since") else "")]
            for key in ("freq", "phases"):
                if m.get(key):
                    lines.append(m[key])
            if soc is not None:
                lines.append(f"🔋 {soc:.0f}% · {m['batt_title']}")
            if m.get("batt_left"):
                lines.append("⏳ " + m["batt_left"])
            lines += [f"{a}: {b}" for a, b in m["cols"]]
            for key in ("sched", "footer", "warn"):
                if m.get(key):
                    lines.append(m[key])
            for item, line in zip(self.info, lines + [""] * len(self.info)):
                item.title = line
                item._menuitem.setHidden_(not line)
        down = self.source == "app" or self.bot_state() is False
        self.restart_item._menuitem.setHidden_(not down)
        self.fill_all()
        self.fill_charge()
        self.fill_schedule()

    # ---- outage schedule (the bot scrapes it into schedule.json) -------------
    def schedule_summary(self) -> str:
        sched = getattr(self, "_sched", None)
        if not sched:
            return ""
        t, now = self.t, time.time()
        kind, val = schedule_now(schedule_intervals(sched, self.cfg.tz), now)
        if kind == "off":
            return t["c_sched_off"].format(t=self.clock(val), d=self.dur(val - now))
        if kind == "next":
            return t["c_sched_next"].format(a=self.clock(val[0]), b=self.hm(val[1]), d=self.dur(val[0] - now))
        return t["c_sched_none"]

    def fill_schedule(self):
        t, tz, now = self.t, self.cfg.tz, time.time()
        path = Path(os.getenv("SCHEDULE_FILE", "") or self.cfg.state_file.with_name("schedule.json"))
        try:
            mtime = path.stat().st_mtime
            if getattr(self, "_sched_mtime", None) != mtime:
                self._sched, self._sched_mtime = json.loads(path.read_text()), mtime
        except (OSError, ValueError):
            self._sched = None
        sched = getattr(self, "_sched", None)
        if not sched:
            self.sched_line._menuitem.setHidden_(True)
            self.set_submenu(self.sched_menu, [t["sched_nodata"]])
            return
        iv = schedule_intervals(sched, tz)
        kind, val = schedule_now(iv, now)
        if kind == "off":
            line = t["sched_off_now"].format(t=self.clock(val), d=self.dur(val - now))
        elif kind == "next":
            line = t["sched_next"].format(a=self.clock(val[0]), b=self.hm(val[1]), d=self.dur(val[0] - now))
        else:
            line = t["sched_none"]
        self.sched_line.title = line
        self.sched_line._menuitem.setHidden_(bool(self.card))
        sig = (getattr(self, "_sched_mtime", None), datetime.now(tz).date())
        if getattr(self, "_sched_sig", None) == sig:
            return
        self._sched_sig = sig
        items = []
        today = datetime.now(tz).date()
        for day in sorted((sched.get("days") or {}))[-3:]:
            try:
                dd = datetime.strptime(day, "%Y-%m-%d").date()
            except ValueError:
                continue
            if dd < today:
                continue
            name = t["sched_today"] if dd == today else t["sched_tomorrow"] if (dd - today).days == 1 else dd.strftime("%d.%m")
            items.append(t["sched_day"].format(day=name))
            ranges = sched["days"][day] or []
            items += [f"   🔴 {a // 60:02d}:{a % 60:02d}–{b // 60:02d}:{b % 60:02d}" for a, b in ranges] or [t["sched_free"]]
        self.set_submenu(self.sched_menu, items or [t["sched_nodata"]])

    def fill_all(self):
        vals = self.live.get("values") or {}
        sig = tuple(sorted(vals.items()))
        if getattr(self, "_all_sig", None) == sig:
            return
        self._all_sig = sig
        self.set_submenu(self.all_menu, [f"{k} = {v[0]} {v[1]}".strip() for k, v in sorted(vals.items())] or [self.t["nodata"]])

    # ---- stats and chart -------------------------------------------------------
    def slow_tick(self, _):
        self.fill_stats()
        if not self.chart_busy:
            self.render_chart()

    def fill_stats(self):
        tt, tz, now = TEXTS[self.cfg.lang], self.cfg.tz, time.time()
        lines = []
        try:
            h = History(self.cfg.history_file)
            try:
                for name, a, b in [(tt["today"], day_start(tz), now), (tt["yesterday"], day_start(tz, 1), day_start(tz)),
                                   (tt["week"], day_start(tz, 6), now)]:
                    p = h.period(a, b)
                    if p.covered <= 0:
                        lines.append(tt["stats_nodata"].format(name=name))
                        continue
                    if p.off_seconds < 60:
                        lines.append(tt["stats_none"].format(name=name))
                    else:
                        line = tt["stats_line"].format(name=name, d=self.dur(p.off_seconds))
                        if p.outages:
                            line += tt["stats_count"].format(n=p.outages, l=self.dur(p.longest))
                        lines.append(line)
                    if p.v_avg is not None:
                        lines.append(tt["stats_volt"].format(a=self.fv(p.v_min), b=self.fv(p.v_avg), c=self.fv(p.v_max)))
            finally:
                h.close()
        except Exception as e:
            lines = [f"⚠️ {e}"]
        self.set_submenu(self.stats_menu, [strip_html(x).strip() for x in lines])

    def render_chart(self):
        self.chart_busy = True
        cfg = self.cfg

        def work():
            png = None
            try:
                h = History(cfg.history_file)
                try:
                    png = chart_png(h, cfg.tz, 24, cfg.on_voltage, cfg.off_voltage, cfg.lang)
                finally:
                    h.close()
                if png:
                    CHART_PATH.write_bytes(png)
            except Exception as e:
                print("Chart failed:", e, flush=True)
            self.worker.done.put((self.chart_ready, bool(png), None))

        threading.Thread(target=work, daemon=True).start()

    def chart_ready(self, ok, _err):
        self.chart_busy = False
        if ok:
            self.chart_item.title = ""
            self.chart_item.set_icon(str(CHART_PATH), dimensions=[560, 235], template=False)
            self.chart_at = time.time()

    @guarded
    def open_chart(self, _):
        if CHART_PATH.exists():
            subprocess.Popen(["open", str(CHART_PATH)])

    # ---- charge control ------------------------------------------------------
    def fill_charge(self):
        t = self.t
        ch = self.live.get("charge") or {"mode": self.cfg.charge_mode, "max_amps": self.cfg.charge_max_amps,
                                         "grid_limit_kw": self.cfg.grid_limit_kw,
                                         "hold_minutes": self.cfg.charge_hold_minutes, "bands": self.cfg.charge_bands}
        mode = ch.get("mode", "off")
        sig = json.dumps(ch, sort_keys=True)
        if getattr(self, "_ch_sig", None) == sig:
            return
        self._ch_sig = sig
        items = [t["ch_mode"].format(m=t["ch_modes"].get(mode, mode))]
        if "level" in ch:
            a = ch.get("amps") or 0
            items.append(t["ch_now"].format(a=f"{a} A" if a else t["ch_modes"]["off"], l=ch["level"], n=ch.get("levels")))
        bands = ", ".join(f"{p.split(':')[0]}+ {t['v']}→{p.split(':')[1]} A" for p in str(ch.get("bands", "")).split(",") if ":" in p)
        items.append(t["ch_bands"].format(b=bands))
        items.append(t["ch_max"].format(m=ch.get("max_amps"), h=f"{ch.get('hold_minutes', 10):g}"))
        if ch.get("grid_limit_kw"):
            items.append(t["ch_limit"].format(kw=f"{ch['grid_limit_kw']:g}", note="" if mode == "on" else t["ch_limit_test"]))
        last = ch.get("last")
        if last:
            items.append(t["ch_last"].format(a=f"{last['amps']} A", v=self.fv(last["voltage"]), t=self.clock(last["at"]),
                                             test=t["ch_last_test"] if last.get("mode") != "on" else ""))
        test_item = rumps.MenuItem(t["ch_set_test"], callback=lambda _: self.set_charge_mode("test"))
        on_item = rumps.MenuItem(t["ch_set_on"], callback=lambda _: self.set_charge_mode("on"))
        off_item = rumps.MenuItem(t["ch_set_off"], callback=lambda _: self.set_charge_mode("off"))
        test_item.state, on_item.state, off_item.state = mode == "test", mode == "on", mode == "off"
        self.set_submenu(self.charge_menu, items + [None, test_item, on_item, off_item])

    @guarded
    def set_charge_mode(self, mode: str):
        t, cfg = self.t, self.cfg
        cur = (self.live.get("charge") or {}).get("mode", cfg.charge_mode)
        if mode == cur:
            return
        if mode == "on":
            msg = t["ch_confirm_on"].format(sn=self.sn or "?", b=cfg.charge_bands, m=cfg.charge_max_amps, kw=f"{cfg.grid_limit_kw:g}")
        else:
            msg = t["ch_confirm"].format(m=t["ch_modes"][mode])
        if rumps.alert(title=t["charge"], message=msg, ok=t["ok_change"], cancel=t["cancel"]) != 1:
            return
        env = HERE / ".env"
        text = env.read_text()
        if re.search(r"(?m)^CHARGE_CONTROL=.*$", text):
            text = re.sub(r"(?m)^CHARGE_CONTROL=.*$", f"CHARGE_CONTROL={mode}", text)
        else:
            text += f"\nCHARGE_CONTROL={mode}\n"
        env.write_text(text)
        cfg.charge_mode = mode
        subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{BOT_LABEL}"], check=False)
        self._ch_sig = None
        self.live.setdefault("charge", {})["mode"] = mode
        self.fill_charge()

    # ---- inverter settings ---------------------------------------------------
    @guarded
    def read_settings(self, _):
        if not self.sn and not self.live.get("sn"):
            # wait for the first reading to learn the serial number
            rumps.Timer(lambda tm: (tm.stop(), self.read_settings(None)), 15).start()
            return
        sn = self.sn or self.live["sn"]
        self.settings_err, self.settings_at = None, None
        self.fill_settings(reading=True)

        async def go():
            deye, out = self.worker.deye, {}
            for name, fn in (("system", deye.read_system), ("battery", deye.read_battery), ("tou", deye.read_tou)):
                try:
                    out[name] = await fn(sn)
                except Exception as e:
                    out[name + "_error"] = str(e)[:150]
            return out

        def done(res, err):
            self.settings = res or {}
            self.settings_err = str(err) if err else next((v for k, v in self.settings.items() if k.endswith("_error")), None)
            self.settings_at = time.time()
            self.fill_settings()
            if self.settings_err:  # try again in 5 minutes
                rumps.Timer(lambda tm: (tm.stop(), guarded(self.read_settings)(None)), 300).start()

        self.worker.submit(go, done)

    def fill_settings(self, reading: bool = False):
        t, s = self.t, self.settings
        sysd, bat, tou = s.get("system") or {}, s.get("battery") or {}, s.get("tou") or {}
        u = t["unknown"]

        def amps(x):
            return u if x is None else f"{x} A"

        wm = sysd.get("systemWorkMode") or sysd.get("workMode")
        ep = sysd.get("energyPattern")
        status = t["s_reading"] if reading else (t["s_read_fail"].format(e=self.settings_err)[:90] if self.settings_err
                                                 else t["s_read_at"].format(t=self.clock(self.settings_at)) if self.settings_at else "")
        work = rumps.MenuItem(t["work_mode"].format(v=t["modes"].get(wm, wm or u)))
        for m in WORK_MODES:
            it = rumps.MenuItem(t["modes"][m], callback=lambda _, m=m: self.change_choice(
                t["work_mode"].format(v="").rstrip(": "), wm, m, t["modes"], lambda sn: self.worker.deye.set_work_mode(sn, m)))
            it.state = m == wm
            work.add(it)
        energy = rumps.MenuItem(t["energy"].format(v=t["patterns"].get(ep, ep or u)))
        for p in ENERGY_PATTERNS:
            it = rumps.MenuItem(t["patterns"][p], callback=lambda _, p=p: self.change_choice(
                t["energy"].format(v="").rstrip(": "), ep, p, t["patterns"], lambda sn: self.worker.deye.set_energy_pattern(sn, p)))
            it.state = p == ep
            energy.add(it)
        gc = rumps.MenuItem(t["grid_charge"])
        gc.add(rumps.MenuItem(t["turn_on"], callback=lambda _: self.change_onoff(t["grid_charge"], True,
               lambda sn: self.worker.deye.set_battery_mode(sn, "GRID_CHARGE", True), ramp=True)))
        gc.add(rumps.MenuItem(t["turn_off"], callback=lambda _: self.change_onoff(t["grid_charge"], False,
               lambda sn: self.worker.deye.set_battery_mode(sn, "GRID_CHARGE", False), ramp=True)))
        ss = rumps.MenuItem(t["solar_sell"])
        ss.add(rumps.MenuItem(t["turn_on"], callback=lambda _: self.change_onoff(t["solar_sell"], True,
               lambda sn: self.worker.deye.set_solar_sell(sn, True))))
        ss.add(rumps.MenuItem(t["turn_off"], callback=lambda _: self.change_onoff(t["solar_sell"], False,
               lambda sn: self.worker.deye.set_solar_sell(sn, False))))
        items = [
            rumps.MenuItem(t["s_read"], callback=self.read_settings),
            status or None,
            None,
            work, energy,
            rumps.MenuItem(t["max_charge"].format(v=amps(bat.get("maxChargeCurrent"))) + "…",
                           callback=lambda _: self.change_number(t["max_charge"].format(v="").rstrip(": "), bat.get("maxChargeCurrent"),
                                                                 "A", 0, 240, lambda sn, v: self.worker.deye.set_battery_param(sn, "MAX_CHARGE_CURRENT", v))),
            rumps.MenuItem(t["max_discharge"].format(v=amps(bat.get("maxDischargeCurrent"))) + "…",
                           callback=lambda _: self.change_number(t["max_discharge"].format(v="").rstrip(": "), bat.get("maxDischargeCurrent"),
                                                                 "A", 0, 240, lambda sn, v: self.worker.deye.set_battery_param(sn, "MAX_DISCHARGE_CURRENT", v))),
            gc,
            rumps.MenuItem(t["grid_amps"],
                           callback=lambda _: self.change_number(t["grid_amps"].rstrip("…"), None, "A", 0, 240,
                                                                 lambda sn, v: self.worker.deye.set_battery_param(sn, "GRID_CHARGE_AMPERE", v), ramp=True)),
            rumps.MenuItem(t["batt_low"].format(v=u if bat.get("battLowCapacity") is None else f"{bat['battLowCapacity']}%") + "…",
                           callback=lambda _: self.change_number(t["batt_low"].format(v="").rstrip(": "), bat.get("battLowCapacity"),
                                                                 "%", 5, 60, lambda sn, v: self.worker.deye.set_battery_param(sn, "BATT_LOW", v))),
            ss,
            rumps.MenuItem(t["peak"],
                           callback=lambda _: self.change_number(t["peak"].rstrip("…"), None, t["kw"] + ", 0 = off", 0, 20,
                                                                 lambda sn, v: self.worker.deye.set_peak_shaving(sn, int(v * 1000) or None))),
            t["tou"].format(v=tou.get("touAction") or u),
            None,
            t["s_note"],
        ]
        self.set_submenu(self.settings_menu, items)

    def _sn(self):
        return self.sn or self.live.get("sn")

    @guarded
    def change_number(self, name, current, unit, lo, hi, send, ramp=False):
        t = self.t
        cur = t["unknown"] if current is None else f"{current} {unit.split(',')[0]}"
        w = rumps.Window(message=t["ask_msg"].format(unit=unit, lo=lo, hi=hi, cur=cur), title=name,
                         default_text="" if current is None else str(current), ok=t["ok"], cancel=t["cancel"],
                         dimensions=(160, 24))
        r = w.run()
        if r.clicked != 1:
            return
        try:
            v = float(r.text.strip().replace(",", "."))
            if not lo <= v <= hi:
                raise ValueError
        except ValueError:
            rumps.alert(title=name, message=t["bad_value"].format(lo=lo, hi=hi))
            return
        v = int(v) if unit != t["kw"] + ", 0 = off" else v
        new = f"{v:g} {unit.split(',')[0]}"
        if unit.startswith(t["kw"]) and v == 0:
            new = t["ch_modes"]["off"]
        self.confirm_and_send(name, cur, new, lambda sn: send(sn, v), ramp)

    def change_choice(self, name, current, new, labels, send):
        if new == current:
            return
        self.confirm_and_send(name, labels.get(current, current or self.t["unknown"]), labels[new], send)

    def change_onoff(self, name, on, send, ramp=False):
        t = self.t
        self.confirm_and_send(name, t["unknown"], t["turn_on" if on else "turn_off"].rstrip("…"), send, ramp)

    @guarded
    def confirm_and_send(self, name, old, new, send, ramp=False):
        """The only path that changes the inverter: show old and new, send only after 'Change'."""
        t, sn = self.t, self._sn()
        if not sn:
            rumps.alert(title=name, message=t["nodata"])
            return
        mode = (self.live.get("charge") or {}).get("mode", self.cfg.charge_mode)
        extra = t["confirm_ramp"] if ramp and mode == "on" else ""
        msg = t["confirm_msg"].format(name=name, old=old, new=new, sn=sn, extra=extra)
        if rumps.alert(title=t["confirm_title"], message=msg, ok=t["ok_change"], cancel=t["cancel"]) != 1:
            return

        async def go():
            res = await send(sn)
            order = res.get("orderId")
            if not order:
                return "done", None
            status = None
            for _ in range(20):  # up to ~60 s for the inverter to confirm
                await asyncio.sleep(3)
                try:
                    o = await self.worker.deye.order_status(order)
                except Exception:
                    continue
                status = o.get("status")
                if status == ORDER_DONE:
                    return "done", status
                if status in ORDER_FAILED:
                    raise RuntimeError(o.get("error") or o.get("analysisResult") or f"status {status}")
            return "pending", status

        def done(res, err):
            if err:
                rumps.alert(title=t["fail_title"], message=t["fail"].format(name=name, e=err))
            elif res[0] == "done":
                rumps.alert(title=t["done_title"], message=t["done"].format(name=name, new=new))
            else:
                rumps.alert(title=name, message=t["pending"].format(name=name, s=res[1]))
            self.read_settings(None)

        rumps.notification("Deye", name, t["sending"]) if False else None  # notifications need an app bundle
        self.worker.submit(go, done)

    # ---- misc ----------------------------------------------------------------
    @guarded
    def open_log(self, _):
        subprocess.Popen(["open", "-a", "Console", str(HERE / "bot.log")])

    @guarded
    def toggle_login(self, item):
        if LOGIN_PLIST.exists():
            LOGIN_PLIST.unlink()
            item.state = False
        else:
            write_login_plist()
            item.state = True


def write_login_plist() -> None:
    py = HERE / ".venv/bin/python"
    LOGIN_PLIST.parent.mkdir(parents=True, exist_ok=True)
    LOGIN_PLIST.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{APP_LABEL}</string>
  <key>ProgramArguments</key><array><string>{py}</string><string>{HERE / 'menubar.py'}</string></array>
  <key>WorkingDirectory</key><string>{HERE}</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>20</integer>
  <key>LimitLoadToSessionType</key><string>Aqua</string>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>{HERE / 'menubar.log'}</string>
  <key>StandardErrorPath</key><string>{HERE / 'menubar.log'}</string>
</dict></plist>
""")


def main():
    if "--write-login-plist" in sys.argv:
        write_login_plist()
        print(LOGIN_PLIST)
        return
    import fcntl
    lock = open(Path(tempfile.gettempdir()) / "deye-menubar.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Already running.")
        return  # exit 0: launchd does not restart it
    logf = HERE / "menubar.log"
    try:
        if logf.exists() and logf.stat().st_size > 1_000_000:
            with open(logf, "r+") as f:
                f.truncate(0)
    except OSError:
        pass
    log("menu bar app starting")
    try:  # menu bar only: no Dock icon
        from AppKit import NSBundle
        NSBundle.mainBundle().infoDictionary()["LSUIElement"] = "1"
    except Exception:
        pass
    DeyeMenuBar().run()


if __name__ == "__main__":
    main()
