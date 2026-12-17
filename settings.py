"""Owner-editable bot settings for the Mac widget (and anything else that can drop a file).

The bot publishes settings.json (a schema with current values) next to live.json. The widget writes
settings.request = {"changes": {key: value}, "requested_at": ts}. The bot validates each change against
the same schema, saves it to settings_override.json (it wins over .env, also after restarts), applies it
live and writes the result into settings.json "last_result". Secrets and paths are never listed here.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

import safeio

TIME_RE = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")

# group id, title uk, title en, SF Symbol
GROUPS = [
    ("charge", "Зарядка", "Charging", "bolt.batteryblock"),
    ("grid", "Мережа і батарея", "Grid and battery", "powerplug"),
    ("messages", "Повідомлення", "Messages", "bell"),
    ("notify", "Мої сповіщення в Telegram", "My Telegram notifications", "bell.badge"),
    ("schedule", "Графік відключень", "Outage schedule", "calendar"),
]

# key (= .env name), cfg attribute, type, group, title uk, title en, extras
# restart: the bot restarts itself to apply it (the charge level is kept across restarts)
ITEMS = [
    ("AUTO", None, "bool", "charge", "Автоматичне керування зарядкою", "Automatic charge control",
     dict(affects_inverter=True, danger=True,
          help_uk="Вимкнення = ручний режим: бот зупиняється й нічого не записує на інвертор, працюють ваші налаштування.",
          help_en="Off = manual: the bot stops and writes nothing to the inverter; your own settings apply.")),
    ("GRID_LIMIT_KW", "grid_limit_kw", "number", "charge", "Ліміт споживання з мережі", "Grid draw limit",
     dict(min=0, max=12, step=0.1, unit="кВт", affects_inverter=True,
          help_uk="Будинок + зарядка не більше цього. 0 = без ліміту.", help_en="House + charging stay under this. 0 = no limit.")),
    ("GRID_PRESET_KW", "grid_preset_kw", "number", "charge", "Обмеження мережі (швидкий вибір)", "Grid cap preset",
     dict(min=0, max=12, step=0.1, unit="кВт", affects_inverter=True, presets=[2, 3, 4.5, 6.3],
          help_uk="Бот не піднімає ліміт мережі вище цього (і ніколи вище «Ліміту споживання»). 0 = без обмеження.",
          help_en="The bot never raises the grid limit above this (and never above the grid draw limit). 0 = no cap.")),
    ("CHARGE_UP_VOLTS", "charge_up_volts", "number", "charge", "Підіймати струм, коли напруга вище", "Raise current above",
     dict(min=150, max=230, step=1, unit="В", affects_inverter=True)),
    ("CHARGE_FLOOR_VOLTS", "charge_floor_volts", "number", "charge", "Знижувати на крок, коли нижче", "Step down below",
     dict(min=140, max=220, step=1, unit="В", affects_inverter=True,
          help_uk="Між цим і порогом підйому струм тримається.", help_en="Between this and the raise level the current holds.")),
    ("CHARGE_HARD_VOLTS", "charge_hard_volts", "number", "charge", "Одразу на мінімум, коли нижче", "Straight to minimum below",
     dict(min=0, max=210, step=1, unit="В", affects_inverter=True, help_uk="0 = вимкнено.", help_en="0 = off.")),
    ("HOLD_MIN_VOLTS", "hold_min_volts", "number", "charge", "Стабільно = не нижче", "Stable = never below",
     dict(min=140, max=220, step=1, unit="В", affects_inverter=True,
          help_uk="Наступний крок +5 А лише після паузи, у якій жодне вимірювання не було нижче. Нижче — одразу −10 А.",
          help_en="The next +5 A step only after a hold with no reading under this. Under it: −10 A at once.")),
    ("CHARGE_DOWN_AMPS", "charge_down_amps", "number", "charge", "Крок вниз при просіданні", "Step down on a sag",
     dict(min=5, max=30, step=5, unit="А", affects_inverter=True)),
    ("RESERVE_SOC", "reserve_soc", "number", "charge", "Резерв: заряджати, коли нижче", "Reserve: charge below",
     dict(min=0, max=60, step=5, unit="%", affects_inverter=True,
          help_uk="Нижче цього при під'єднаній мережі — автоматичне ⚡ Зарядити зараз (повільними кроками). 0 = вимкнено.",
          help_en="Below this with the grid connected: an automatic ⚡ Charge now (slow steps). 0 = off.")),
    ("STANDBY_ALERT_MIN", "standby_alert_min", "number", "charge", "Попередити про очікування через", "Standby alert after",
     dict(min=1, max=60, step=1, unit="хв")),
    ("PEAK_SAFE", "peak_safe", "enum", "charge", "Безпечний peak shaving", "Safe peak shaving",
     dict(affects_inverter=True, danger=True, options=[("off", "Вимкнено", "Off"), ("on", "Увімкнено", "On")],
          help_uk="Лише після тесту під наглядом; лише після 10 хв стабільної мережі (не нижче порогу) і при батареї >40%; "
                  "вимикається при кожному зникненні мережі або очікуванні.",
          help_en="Only after a watched test; only after 10 stable min (never under the threshold) and battery >40%; "
                  "turned off on every grid loss or standby.")),
    ("PEAK_SAFE_KW", "peak_safe_kw", "number", "charge", "Безпечний peak shaving: ліміт", "Safe peak shaving: limit",
     dict(min=1, max=12, step=0.5, unit="кВт", affects_inverter=True)),
    ("CHARGE_MIN_AMPS", "charge_min_amps", "number", "charge", "Стартовий (мінімальний) струм", "Start (minimum) current",
     dict(min=5, max=50, step=5, unit="А", affects_inverter=True)),
    ("CHARGE_STEP_AMPS", "charge_step_amps", "number", "charge", "Крок", "Step",
     dict(min=5, max=20, step=5, unit="А", affects_inverter=True)),
    ("CHARGE_MAX_AMPS", "charge_max_amps", "number", "charge", "Максимальний струм", "Maximum current",
     dict(min=10, max=200, step=5, unit="А", affects_inverter=True, danger=True,
          help_uk="Не більше, ніж дозволяє ваша батарея.", help_en="Never above what your battery allows.")),
    ("CHARGE_HOLD_MINUTES", "charge_hold_minutes", "number", "charge", "Пауза між кроками (×3)", "Pause per band (÷3 per step)",
     dict(min=1, max=30, step=1, unit="хв", help_uk="Крок 5 А чекає третину цього, мінімум 1 хв. Коли треба поспішати, бот крокує щохвилини.",
          help_en="A 5 A step waits a third of this, at least 1 min. When in a hurry the bot steps every minute.")),
    ("CHARGE_STRATEGY", "charge_strategy", "enum", "charge", "Як керувати зарядкою", "How to steer charging",
     dict(affects_inverter=True, options=[("voltage", "Кроками по 5 А за напругою", "5 A steps by voltage")],
          # grid_dry / grid_limit retired 2026-12-17 (grid peak shaving); old values fall back to voltage
          help_uk="Сталий ліміт: Max A Charge постійний, інвертор сам миттєво віддає побутовим приладам, бот повільно рухає ліміт мережі за напругою.",
          help_en="Steady limit: Max A Charge fixed, the inverter gives way to appliances instantly, the bot moves the grid limit slowly by voltage.")),
    ("GRID_UP_VOLTS", "grid_up_volts", "number", "charge", "Сталий ліміт: піднімати від", "Steady limit: raise from",
     dict(affects_inverter=True, min=160, max=240, step=1, unit="В",
          help_uk="Ліміт мережі +0.5 кВт лише після 15 хв напруги не нижче цієї.",
          help_en="Grid limit +0.5 kW only after 15 min at or above this voltage.")),
    ("GRID_LOW_VOLTS", "grid_low_volts", "number", "charge", "Сталий ліміт: знижувати нижче", "Steady limit: lower below",
     dict(affects_inverter=True, min=140, max=200, step=1, unit="В",
          help_uk="Якщо 5 хв середня напруга нижче, ліміт мережі зменшується.", help_en="5-min average below this lowers the grid limit.")),
    ("GRID_HARD_TO_MIN", "grid_hard_to_min", "bool", "charge", "Нижче жорсткого порогу — одразу 1 кВт", "Below the hard floor: straight to 1 kW",
     dict(affects_inverter=True)),
    ("GRID_DIP_SOFT", "grid_dip_soft", "bool", "charge", "Просідання 150-160 В: м'який старт", "150-160 V dip: soft start",
     dict(affects_inverter=True, help_uk="Ліміт мережі 1 кВт, чекати, потім +0.5 кВт кожні 5 хв до попереднього, далі звичайне правило.",
          help_en="Grid limit 1 kW, wait, then +0.5 kW every 5 min back to where it was, then the normal rule.")),
    ("GRID_SOFT_KW", "grid_soft_kw", "number", "charge", "М'який старт після відключення", "Soft start after an outage",
     dict(affects_inverter=True, min=0, max=6, step=0.5, unit="кВт",
          help_uk="Поки світла немає, ліміт мережі ставиться на це значення (0 = вимкнено).",
          help_en="While the grid is off the limit is preset to this (0 = off).")),
    ("GRID_SOFT_WAIT_MIN", "grid_soft_wait_min", "number", "charge", "М'який старт: чекати", "Soft start: wait",
     dict(affects_inverter=True, min=0, max=60, step=1, unit="хв")),
    ("BMS_NUDGE", "bms_nudge", "enum", "charge", "Коли BMS блокує заряд біля повного", "When the BMS blocks charge near full",
     dict(affects_inverter=True, options=[("auto", "Трохи розрядити самому", "Nudge by itself"),
                                          ("ask", "Питати мене", "Ask me"), ("off", "Нічого не робити", "Do nothing")],
          help_uk="Ліміт мережі на ≤45 хв знижується до 0.3 кВт, будинок живиться від батареї, потім ліміт повертається.",
          help_en="Grid limit goes to 0.3 kW for up to 45 min so the house runs on the battery, then it comes back.")),
    ("CHARGE_STEP_NOTICES", "charge_step_notices", "bool", "charge", "Повідомлення про кожен крок", "Message on every step", {}),
    ("PRECHARGE", "precharge", "enum", "charge", "Порада підзарядитися перед графіком", "Pre-charge before outages",
     dict(options=[("off", "Вимкнено", "Off"), ("suggest", "Питати (коли ручна зарядка)", "Ask (manual charging)"),
                   ("auto", "Автоматично", "Automatic")])),
    ("ON_VOLTAGE", "on_voltage", "number", "grid", "Світло є від", "Grid counts as on from",
     dict(min=80, max=220, step=1, unit="В")),
    ("LOW_VOLTAGE_ALERT", "low_voltage_alert", "number", "grid", "Попередження: низька напруга", "Low voltage warning",
     dict(min=0, max=220, step=1, unit="В", help_uk="0 = вимкнено.", help_en="0 = off.")),
    ("HIGH_VOLTAGE_ALERT", "high_voltage_alert", "number", "grid", "Попередження: висока напруга", "High voltage warning",
     dict(min=0, max=290, step=1, unit="В", help_uk="0 = вимкнено.", help_en="0 = off.")),
    ("LOW_BATTERY_ALERTS", "low_battery_alerts", "text", "grid", "Попередження про заряд, %", "Battery warnings, %",
     dict(help_uk="Через кому, напр. 50,30,15.", help_en="Comma separated, e.g. 50,30,15.")),
    ("BATTERY_EMPTY_PERCENT", "battery_empty", "number", "grid", "Батарея «порожня» при", "Battery counts as empty at",
     dict(min=0, max=60, step=1, unit="%")),
    ("QUIET_HOURS", "quiet_hours", "text", "messages", "Тихі години (без звуку)", "Quiet hours (no sound)",
     dict(help_uk="Напр. 23:00-07:00; порожньо = вимкнено.", help_en="E.g. 23:00-07:00; empty = off.")),
    ("DAILY_SUMMARY_TIME", "daily_summary", "time", "messages", "Підсумок дня", "Daily summary",
     dict(restart=True, help_uk="Порожньо = вимкнено.", help_en="Empty = off.")),
    ("MORNING_BRIEF", "morning_brief", "time", "messages", "Ранковий огляд", "Morning brief",
     dict(restart=True, help_uk="Порожньо = вимкнено.", help_en="Empty = off.")),
    ("REVIEW_TIME", "review_time", "time", "messages", "Нічний огляд зарядки (лише вам)", "Nightly charging review (owner)",
     dict(restart=True, help_uk="Тихо, з порадами; застосовуються тільки після вашого натискання. Порожньо = вимкнено.",
          help_en="Silent, with suggestions applied only on your tap. Empty = off.")),
    ("APPLIANCE_HINTS", "appliance_hints", "bool", "messages", "Підказки: коли вмикати техніку", "Appliance hints", {}),
    ("AIR_ALERT_SILENT", "air_silent", "bool", "messages", "Тривоги без звуку", "Silent air-raid alerts", {}),
    ("DOWNTIME_NOTICES", "downtime_notices", "bool", "messages", "Повідомляти, коли бот був офлайн", "Tell when the bot was offline", {}),
    ("SCHEDULE_QUEUE", "schedule_queue", "text", "schedule", "Черга", "Queue",
     dict(restart=True, help_uk="Напр. 1.1", help_en="E.g. 1.1")),
    ("SCHEDULE_REMINDER_MINUTES", "schedule_reminder", "number", "schedule", "Нагадувати до відключення за", "Remind before an outage",
     dict(min=0, max=180, step=5, unit="хв", help_uk="0 = вимкнено.", help_en="0 = off.")),
]



def _item(key):
    for it in ITEMS:
        if it[0] == key:
            return it
    return None


def _cfg_bool(cfg, attr):
    v = getattr(cfg, attr)
    if isinstance(v, str):
        return v.strip().lower() in ("on", "1", "true", "yes")
    return bool(v)


def _set_bool(cfg, attr, on: bool):
    cur = getattr(cfg, attr)
    setattr(cfg, attr, ("on" if on else "off") if isinstance(cur, str) else bool(on))


def current(bot, key):
    it = _item(key)
    cfg = bot.cfg
    if key == "AUTO":
        return cfg.charge_mode == "on"
    if key.startswith("notify."):
        return None
    attr, typ = it[1], it[2]
    v = getattr(cfg, attr)
    if typ == "bool":
        return _cfg_bool(cfg, attr)
    if key == "LOW_BATTERY_ALERTS":
        return ",".join(str(x) for x in v)
    if typ == "number":
        return float(v) if isinstance(v, float) and not float(v).is_integer() else (int(v) if float(v).is_integer() else v)
    return v or ""


def validate(key, value):
    """Return the cleaned value or raise ValueError with a short reason."""
    it = _item(key)
    if it is None:
        raise ValueError("unknown setting")
    typ, ex = it[2], it[6]
    if typ == "bool":
        if isinstance(value, str):
            value = value.lower() in ("on", "1", "true", "yes")
        return bool(value)
    if typ == "number":
        try:
            x = float(value)
        except (TypeError, ValueError):
            raise ValueError("not a number")
        if not ex.get("min", -1e9) <= x <= ex.get("max", 1e9):
            raise ValueError(f"must be {ex.get('min')}–{ex.get('max')}")
        return int(x) if float(ex.get("step", 1)).is_integer() and x.is_integer() else round(x, 2)
    if typ == "enum":
        opts = [o[0] for o in ex["options"]]
        if value not in opts:
            raise ValueError("must be one of " + ", ".join(opts))
        return value
    if typ == "time":
        value = str(value or "").strip()
        if value and not TIME_RE.match(value):
            raise ValueError("time must be HH:MM")
        return value
    value = str(value or "").strip()[:40]
    if key == "QUIET_HOURS" and value:
        a, _, b = value.partition("-")
        if not (TIME_RE.match(a.strip()) and TIME_RE.match(b.strip())):
            raise ValueError("must be HH:MM-HH:MM")
    if key == "LOW_BATTERY_ALERTS" and value:
        try:
            nums = [int(x) for x in value.split(",") if x.strip()]
        except ValueError:
            raise ValueError("numbers separated by commas")
        if not all(1 <= n <= 99 for n in nums):
            raise ValueError("each 1–99")
    if key == "SCHEDULE_QUEUE" and value and not re.match(r"^\d{1,2}(\.\d)?$", value):
        raise ValueError("queue like 1.1")
    return value


def check_combo(vals: dict) -> None:
    up, floor, hard = vals.get("CHARGE_UP_VOLTS"), vals.get("CHARGE_FLOOR_VOLTS"), vals.get("CHARGE_HARD_VOLTS")
    if up is not None and floor is not None and floor > up:
        raise ValueError("step-down voltage must not be above the raise voltage")
    if hard and floor is not None and hard >= floor:
        raise ValueError("the minimum cut must be below the step-down voltage")
    if (vals.get("CHARGE_MIN_AMPS") or 0) >= (vals.get("CHARGE_MAX_AMPS") or 1e9):
        raise ValueError("minimum current must be below the maximum")


def set_cfg(cfg, key, value) -> None:
    it = _item(key)
    attr, typ = it[1], it[2]
    if attr is None:
        return
    if typ == "bool":
        _set_bool(cfg, attr, value)
    elif key == "LOW_BATTERY_ALERTS":
        cfg.low_battery_alerts = tuple(sorted({int(x) for x in value.split(",") if x.strip()}, reverse=True))
    elif typ == "number":
        setattr(cfg, attr, type(getattr(cfg, attr))(value) if isinstance(getattr(cfg, attr), (int, float)) else value)
    else:
        setattr(cfg, attr, value)


def override_path(cfg) -> Path:
    return Path(cfg.state_file).with_name("settings_override.json")


def load_overrides(cfg) -> dict:
    """Apply saved widget changes over .env at startup (AUTO is kept by the pause file instead)."""
    d = safeio.read_json(override_path(cfg), {}) or {}
    for k, v in list(d.items()):
        if k == "AUTO" or _item(k) is None:
            continue
        try:
            set_cfg(cfg, k, validate(k, v))
        except (ValueError, TypeError):
            d.pop(k, None)
    return d


def schema(bot) -> dict:
    uk = bot.cfg.lang == "uk"
    groups = []
    for gid, tu, te, icon in GROUPS:
        items = []
        if gid == "notify":
            owner = next(iter(sorted(c for c in bot.state.owners if c > 0)), None)
            if owner is None:
                continue
            for key, label, on in bot.notify_kinds_for(owner, owner):
                items.append({"key": f"notify.{key}", "title": label, "type": "bool", "value": on, "default": key != "air"})
        else:
            for key, attr, typ, g, ttu, tte, ex in ITEMS:
                if g != gid:
                    continue
                if key == "AUTO" and not getattr(bot, "_live_mode", False):
                    continue
                if g == "charge" and key not in ("GRID_LIMIT_KW", "GRID_PRESET_KW") and not bot.ramp:
                    continue
                if g == "schedule" and not bot.sched:
                    continue
                it = {"key": key, "title": ttu if uk else tte, "type": typ, "value": current(bot, key)}
                for f in ("min", "max", "step", "affects_inverter", "danger", "restart", "presets"):
                    if f in ex:
                        it[f] = ex[f]
                if "unit" in ex:
                    it["unit"] = ex["unit"] if uk else {"кВт": "kW", "В": "V", "А": "A", "хв": "min"}.get(ex["unit"], ex["unit"])
                h = ex.get("help_uk" if uk else "help_en")
                if h:
                    it["help"] = h
                if key == "GRID_PRESET_KW":           # never offer a preset above GRID_LIMIT_KW
                    top = float(getattr(bot.cfg, "grid_limit_kw", 0) or 0)
                    it["presets"] = [x for x in ex["presets"] if not top or x <= top]
                if "options" in ex:
                    it["options"] = [{"value": v, "title": a if uk else b} for v, a, b in ex["options"]]
                items.append(it)
        if items:
            groups.append({"id": gid, "title": tu if uk else te, "icon": icon, "items": items})
    return {"version": 1, "updated": time.time(), "groups": groups}
