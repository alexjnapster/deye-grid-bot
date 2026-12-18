"""⚡ Quick charging presets for Telegram (owner 2026-12-18: "tons of quick presets").

A preset never writes to the inverter and never touches peak shaving. It only sets what the existing controller aims
for, all inside the owner's charging rule (charge_safety.StepPolicy + control_log.OrderLog):

  * a ⚡ Charge-now request (charge_now.py) for a while: 30 min / 1 h / 2 h / until the next scheduled outage;
  * a target SOC that ends that request once reached (30 / 50 / 80 / 100 %);
  * a temporary LOWER cap: amps (night slow 15 A, kettle 5 A, washing 10 A, iron 5 A, minimum 5 A) or grid kW
    (1.5 / 2 / 3 / 4.5 / 6.3 kW, never above GRID_LIMIT_KW). A cap only ever lowers the current: lowering is
    immediate, and when it ends the controller climbs back +5 A per stable hold (>= 158 V) as always.

Every protection still applies: −10 A per reading under 158 V, 5 A after the grid comes back, F56 / standby holds,
the BMS limit, the pause. State: charge_presets.json {"cap": {...}|null, "target": {...}|null, "pins": [], "recent": []}.

Climb target (owner 2026-12-18 "ultra fast climb to that"): charge_presets.json "climb" = null or
    {"climb_target_a": N,            # int, a multiple of 5, 5..95: the level the bot climbs to
     "climb_mode": "auto"|"manual",  # auto: on reaching N the target clears and normal auto takes over;
                                     # manual: the bot aims for N (no taper) until climb_expires or cap_clear
     "climb_expires": ts,            # epoch seconds; manual 12 h, auto 2 h (a forgotten target can't stay)
     "preset_up": "climb",           # "climb" (default): +15 A steps at >= 190 V, +5 A below, normal holds.
                                     # "jump" is stored but NOT acted on yet (waits for the owner's choice)
     "set_at": ts, "source": "owner"}
Setter: Presets.set_climb(n, mode="auto", up="climb", source="owner"); Presets.clear_climb(); the controller reads
Presets.climb_target(). Lowering N applies at once (the bot steps down at once, as for any lower value). Every
protection still applies: holds, the 158 V and < 150 V rules, the 5 A start after grid loss, F56, caps and BMS.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

MIN_A = 5
RECENT = 3
MAX_PINS = 6
CAP_MAX_S = 12 * 3600          # a cap set "until cleared" still ends after 12 h, so a forgotten one can't stay


@dataclass(frozen=True)
class Preset:
    key: str
    icon: str
    uk: str
    en: str
    kind: str                    # now | target | outage | cap_a | cap_kw | until | min | clear | status
    value: float = 0             # minutes, SOC %, amps or kW
    minutes: int = 0             # how long a cap lasts (0 = until 07:00 for "until", 12 h for others)
    note_uk: str = ""
    note_en: str = ""

    def label(self, uk: bool) -> str:
        return f"{self.icon} {self.uk if uk else self.en}"


PRESETS: tuple[Preset, ...] = (
    Preset("n30", "⚡", "30 хв", "30 min", "now", 30),
    Preset("n60", "⚡", "1 год", "1 h", "now", 60),
    Preset("n120", "⚡", "2 год", "2 h", "now", 120),
    Preset("out", "⏱", "До відкл.", "Until the outage", "outage",
           note_uk="до початку наступного відключення за графіком (≤ 2 год)",
           note_en="until the next scheduled outage starts (≤ 2 h)"),
    Preset("s30", "🎯", "До 30%", "To 30%", "target", 30),
    Preset("s50", "🎯", "До 50%", "To 50%", "target", 50),
    Preset("s80", "🎯", "До 80%", "To 80%", "target", 80),
    Preset("s100", "🎯", "До 100%", "To 100%", "target", 100),
    Preset("night", "🌙", "Ніч 15 А", "Night 15 A", "until", 15,
           note_uk="не більше 15 А до 07:00", note_en="at most 15 A until 07:00"),
    Preset("quiet", "🤫", "Тихо 1,5 кВт", "Quiet 1.5 kW", "until", 1.5,
           note_uk="з мережі не більше 1,5 кВт до 07:00", note_en="at most 1.5 kW from the grid until 07:00"),
    Preset("kettle", "☕", "Чайник", "Kettle", "cap_a", 5, 10,
           note_uk="5 А на 10 хв, щоб чайник не вибив мережу", note_en="5 A for 10 min so the kettle fits"),
    Preset("iron", "👔", "Праска", "Iron", "cap_a", 5, 30,
           note_uk="5 А на 30 хв", note_en="5 A for 30 min"),
    Preset("wash", "🧺", "Прання", "Washing", "cap_a", 10, 90,
           note_uk="10 А на 90 хв", note_en="10 A for 90 min"),
    Preset("kw15", "🔌", "1,5 кВт", "1.5 kW", "cap_kw", 1.5),
    Preset("kw2", "🔌", "2 кВт", "2 kW", "cap_kw", 2),
    Preset("kw3", "🔌", "3 кВт", "3 kW", "cap_kw", 3),
    Preset("kw45", "🔌", "4,5 кВт", "4.5 kW", "cap_kw", 4.5),
    Preset("kw63", "🔌", "6,3 кВт", "6.3 kW", "cap_kw", 6.3),
    Preset("min", "⏹", "Мінімум 5 А", "Minimum 5 A", "min", 5,
           note_uk="скасовує «Зарядити зараз» і тримає 5 А (менше бот не ставить)",
           note_en="cancels Charge now and holds 5 A (the bot never sets less)"),
    Preset("clear", "♻️", "Зняти все", "Clear all", "clear"),
    # 🎚 Max A Charge by hand (owner 2026-12-18 10:50: "quick preset ... for manually changing max a charge", widget +
    # Telegram). A CAP, not a jump: lower = at once, higher = the usual +5 A climb with holds, up to it. 12 h at most.
    *(Preset(f"a{n}", "🎚", f"{n} А", f"{n} A", "cap_a", n,
             note_uk=f"не більше {n} А, вгору кроками +5 А", note_en=f"at most {n} A, up in +5 A steps")
      for n in range(5, 100, 5)),
    Preset("amax", "🎚", "Авто", "Auto", "cap_clear",
           note_uk="знімає ручний ліміт: бот сам підніматиме до 95 А", note_en="removes the manual limit: up to 95 A"),
    Preset("status", "❓", "Як зараз?", "How is it now?", "status"),
)
BY_KEY = {p.key: p for p in PRESETS}
AMP_MAX = 95                                    # the bot's own top (CHARGE_MAX_AMPS); «Авто» = no manual cap
AMP_CHOICES = (5, 10, 15, 20, 30, 40, 60, 80)   # the buttons; any multiple of 5 up to 95 is a valid key (widget)
AMP_KEYS = tuple(f"a{n}" for n in range(5, AMP_MAX + 1, 5))


def manual_key(key: str | None) -> bool:
    """A 🎚 manual Max A cap (a5 … a95)."""
    return bool(key) and key in AMP_KEYS


UP_KEYS = tuple(f"u{n}" for n in range(5, AMP_MAX + 1, 5))   # 🚀 start N: climb to N, then normal auto


def is_amp_key(key: str | None) -> bool:
    """a{N} (manual, fixed N), u{N} (start N, auto climb) or amax (back to auto)."""
    return bool(key) and (key in AMP_KEYS or key in UP_KEYS or key == "amax")


def mode(key: str) -> str:
    """"manual" for a{N}; "auto" for u{N} and amax."""
    return "manual" if key in AMP_KEYS else "auto"


def amps(key: str) -> int:
    """N of a{N} / u{N}; AMP_MAX for amax."""
    if key == "amax":
        return AMP_MAX
    if is_amp_key(key):
        return int(key[1:])
    raise ValueError(f"not an amp key: {key!r}")


def request_key(body: dict) -> str:
    """preset.request body -> a preset key. {"key": "a40"} as every preset, or the widget's
    {"preset": "cap_a", "amps": 40} / {"preset": "cap_clear"} (release thread 2026-12-18)."""
    if not isinstance(body, dict):
        return ""
    kind = str(body.get("preset") or "")
    if kind == "cap_clear":
        return "amax"
    if kind == "cap_a":
        try:
            n = int(float(body.get("amps")))
        except (TypeError, ValueError):
            return ""
        return f"a{n}" if f"a{n}" in AMP_KEYS else ""
    return str(body.get("key", ""))
# The 2-level menu (design audit 2026-12-18 §3.6): six main buttons, the rest one tap away. GROUPS stays the full list.
MAIN = (("n30", "n60", "n120"), ("s80", "s100", "min"))
MORE = (("targets", "🎯 Цілі", "🎯 Targets", ("s30", "s50", "s80", "s100", "out")),
        ("kw", "🔌 Ліміт кВт", "🔌 kW limit", ("kw15", "kw2", "kw3", "kw45", "kw63")),
        ("home", "🌙 Ніч і побут", "🌙 Night & home", ("night", "quiet", "kettle", "iron", "wash")),
        ("amps", "🎚 Макс. струм", "🎚 Max current", tuple(f"a{n}" for n in AMP_CHOICES) + ("amax",)))
TAIL = ("clear", "status")
GROUPS = (("n30", "n60", "n120", "out"), ("s30", "s50", "s80", "s100"), ("night", "quiet"),
          ("kettle", "iron", "wash"), ("kw15", "kw2", "kw3", "kw45", "kw63"), ("min", "clear", "status"),
          AMP_KEYS + ("amax",))


def until_morning(now: float, tz, hour: int = 7) -> float:
    d = datetime.fromtimestamp(now, tz)
    m = d.replace(hour=hour, minute=0, second=0, microsecond=0)
    if m <= d:
        m += timedelta(days=1)
    return m.timestamp()


def amps_for_kw(kw: float, house_w: float, batt_v: float) -> int:
    """Most charge current that keeps grid draw under kw with the house taking house_w (never under 5 A)."""
    v = batt_v if 40 <= (batt_v or 0) <= 60 else 52.0
    spare = kw * 1000 - max(0.0, house_w or 0.0)
    return max(MIN_A, int(spare / v // 5 * 5))


class Presets:
    """Owns charge_presets.json only. The bot asks cap_amps() and target_reached(); nothing here writes anywhere else."""

    def __init__(self, path, tz=None, clock=time.time):
        self.path, self.tz, self.clock = Path(path), tz, clock

    # ---- the file ------------------------------------------------------------------------------------------
    def load(self) -> dict:
        try:
            d = json.loads(self.path.read_text())
            if isinstance(d, dict):
                out = {"cap": d.get("cap"), "target": d.get("target"), "pins": list(d.get("pins") or []),
                       "recent": list(d.get("recent") or []), "low_soc_hold": bool(d.get("low_soc_hold", True))}
                if isinstance(d.get("climb"), dict):
                    out["climb"] = d["climb"]           # only when set: the file's other fields stay as before
                return out
        except (OSError, ValueError):
            pass
        return {"cap": None, "target": None, "pins": [], "recent": [], "low_soc_hold": True}

    def _save(self, d: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False))
        tmp.replace(self.path)

    # ---- owner actions ---------------------------------------------------------------------------------------
    def remember(self, key: str) -> None:
        if key not in BY_KEY or BY_KEY[key].kind == "status":
            return
        d = self.load()
        d["recent"] = ([key] + [k for k in d["recent"] if k != key])[:RECENT]
        self._save(d)

    def toggle_pin(self, key: str) -> bool:
        """True when pinned now."""
        if key not in BY_KEY:
            return False
        d = self.load()
        if key in d["pins"]:
            d["pins"].remove(key)
            on = False
        else:
            d["pins"] = (d["pins"] + [key])[-MAX_PINS:]
            on = True
        self._save(d)
        return on

    def set_cap(self, p: Preset, limit_kw: float | None = None) -> dict:
        now = self.clock()
        if p.kind == "until":
            ends = until_morning(now, self.tz)
        else:
            ends = now + (p.minutes * 60 if p.minutes else CAP_MAX_S)
        unit = "kw" if p.kind == "cap_kw" or (p.kind == "until" and p.key == "quiet") else "a"
        value = float(p.value)
        if unit == "kw" and limit_kw:
            value = min(value, float(limit_kw))          # never above the owner's grid draw limit
        if unit == "a":
            value = max(MIN_A, int(value))
        cap = {"key": p.key, "unit": unit, "value": value, "set": now, "ends": ends}
        d = self.load()
        d["cap"] = cap
        self._save(d)
        return cap

    def set_target(self, soc: float, request_id: str | None) -> dict:
        t = {"soc": float(soc), "set": self.clock(), "request_id": request_id}
        d = self.load()
        d["target"] = t
        self._save(d)
        return t

    def set_low_soc_hold(self, on: bool) -> None:
        """Owner-only option, ON by default (owner 2026-12-18 11:21): hold 5 A while SOC is at or under the inverter's
        shutdown %. Turning it off is saved and stays off."""
        d = self.load()
        d["low_soc_hold"] = bool(on)
        self._save(d)

    def clear(self, what: str = "all") -> None:
        d = self.load()
        if what in ("all", "cap"):
            d["cap"] = None
        if what in ("all", "target"):
            d["target"] = None
        if what in ("all", "climb", "cap"):
            d.pop("climb", None)                     # cap_clear ends a climb target too
        self._save(d)

    def set_climb(self, n: int, mode: str = "auto", up: str = "climb", source: str = "owner",
                  hours: float | None = None) -> dict:
        n = int(n)
        if n % 5 or not 5 <= n <= 95:
            raise ValueError("climb_target_a: a multiple of 5, 5..95")
        if mode not in ("auto", "manual") or up not in ("climb", "jump"):
            raise ValueError("climb_mode auto|manual, preset_up climb|jump")
        now = self.clock()
        c = {"climb_target_a": n, "climb_mode": mode, "preset_up": up, "set_at": now, "source": source,
             "climb_expires": now + 3600 * (hours if hours else (12 if mode == "manual" else 2))}
        d = self.load()
        d["climb"] = c
        self._save(d)
        return c

    def clear_climb(self) -> None:
        d = self.load()
        if d.pop("climb", None):
            self._save(d)

    def climb_target(self) -> dict | None:
        """The active climb target, or None (expired ones are cleared here)."""
        d = self.load()
        c = d.get("climb")
        if not c:
            return None
        try:
            if self.clock() >= float(c.get("climb_expires") or 0) or int(c["climb_target_a"]) < MIN_A:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            d.pop("climb", None)
            self._save(d)
            return None
        return c

    AMPS_CHOICES = tuple(AMP_CHOICES)               # the buttons; "max" (95) is its own field
    AMPS_SOURCES = ("widget", "miniapp", "telegram", "hub", "owner")

    def toggle_state(self) -> str:
        """"auto" | "manual" for the 🎚 submenu (a manual cap or a fixed-N climb is manual)."""
        return self.live().get("amps", {}).get("mode", "auto")

    def apply_amp_key(self, key: str, source: str = "owner") -> dict | None:
        """a{N}: manual N for 12 h (the 🎚 cap plus a manual climb target, so the bot climbs to N and holds it);
        u{N}: climb to N, then normal auto; amax: back to auto (cap and climb cleared). The bot's steps and every
        protection still apply. Returns the climb target set, or None."""
        if not is_amp_key(key):
            raise ValueError(f"not an amp key: {key!r}")
        if key == "amax":
            self.clear("cap")
            return None
        n = amps(key)
        if key in AMP_KEYS:
            self.set_cap(BY_KEY[key])
            return self.set_climb(n, "manual", source=source)
        self.clear("cap")
        return self.set_climb(n, "auto", source=source)

    def apply_request(self, body: dict, source: str) -> tuple[str, str | None]:
        """preset.request bodies for the charge current: {"preset": "a40"|"u60"|"amax"} (any amp key), or the
        widget's {"preset": "start_a"|"fixed_a"|"cap_a", "amps": N} / {"preset": "cap_clear"}."""
        if not isinstance(body, dict):
            return "failed", "bad body"
        k = str(body.get("preset") or "")
        if is_amp_key(k):
            if source not in self.AMPS_SOURCES:
                return "failed", f"source {source!r} may not set the charge current"
            self.apply_amp_key(k, source)
            return "applied", None
        return self.amps_request(body, source)

    def amps_request(self, body: dict, source: str) -> tuple[str, str | None]:
        """preset.request {"preset": "start_a"|"fixed_a"|"cap_clear", "amps": N} from an owner surface.
        start_a: climb to N, then normal auto. fixed_a: manual, aim for N for 12 h. cap_clear: back to auto
        (ends the climb target and any cap). Returns ("applied", None) or ("failed", why)."""
        if source not in self.AMPS_SOURCES:
            return "failed", f"source {source!r} may not set the charge current"
        kind = body.get("preset")
        if kind == "cap_clear":
            self.apply_amp_key("amax", source)
            return "applied", None
        if kind not in ("start_a", "fixed_a", "cap_a"):
            return "failed", f"unknown preset {kind!r}"
        try:
            n = int(body.get("amps"))
            if n % 5 or not MIN_A <= n <= AMP_MAX:
                raise ValueError("a multiple of 5, 5..95")
        except (TypeError, ValueError) as e:
            return "failed", f"amps: {e}"
        self.apply_amp_key(f"u{n}" if kind == "start_a" else f"a{n}", source)
        return "applied", None

    def amps_live(self) -> dict:
        c = self.climb_target()
        manual = bool(c and c.get("climb_mode") == "manual")
        return {"mode": "manual" if manual else "auto",
                "target": int(c["climb_target_a"]) if c and not manual else None,
                "manual": int(c["climb_target_a"]) if manual else None,
                "ends": c.get("climb_expires") if c else None,
                "choices": list(self.AMPS_CHOICES), "max": AMP_MAX}

    # ---- controller side ---------------------------------------------------------------------------------------
    def active_cap(self) -> dict | None:
        d = self.load()
        c = d.get("cap")
        if c and self.clock() >= float(c.get("ends") or 0):
            d["cap"] = None
            self._save(d)
            return None
        return c

    def cap_amps(self, house_w: float | None = None, batt_v: float | None = None, soc: float | None = None,
                 shutdown: float | None = None) -> int | None:
        """The preset's ceiling in amps (None = no preset cap). Only ever used as min(want, cap)."""
        caps = []
        if soc is not None and shutdown is not None and soc <= shutdown and self.load().get("low_soc_hold"):
            caps.append(MIN_A)
        c = self.active_cap()
        if c:
            caps.append(amps_for_kw(float(c["value"]), house_w or 0.0, batt_v or 52.0) if c["unit"] == "kw"
                        else max(MIN_A, int(c["value"])))
        return min(caps) if caps else None

    def target_reached(self, soc: float | None) -> dict | None:
        """The target, when SOC has reached it (the caller ends the charge-now request and clears the target)."""
        t = self.load().get("target")
        if t and soc is not None and soc >= float(t["soc"]):
            return t
        return None

    def live(self, uk: bool = True) -> dict:
        d = self.load()
        c = self.active_cap()
        out = {"cap": None, "target": d.get("target"), "pins": d["pins"], "recent": d["recent"],
               "low_soc_hold": d["low_soc_hold"], "climb": self.climb_target(), "amps": self.amps_live()}
        if c:
            p = BY_KEY.get(c["key"])
            out["cap"] = dict(c, label=p.label(uk) if p else c["key"], manual=manual_key(c.get("key")),
                              left_s=max(0, int(float(c["ends"]) - self.clock())))
        # 🎚 the widget's Max A row reads this (one list for the widget and Telegram)
        amps = self.amps_live()                       # the climb target (start N / fixed N), then a 🎚 manual cap
        if c and manual_key(c.get("key")):
            amps.update(mode="manual", manual=int(c["value"]), target=None, ends=float(c["ends"]))
        out["amps"] = amps
        return out


def fmt_cap(c: dict | None, uk: bool, clock) -> str:
    if not c:
        return ""
    val = (f"{c['value']:g} кВт".replace(".", ",") if uk else f"{c['value']:g} kW") if c["unit"] == "kw" else f"{int(c['value'])} А" \
        if uk else f"{int(c['value'])} A"
    if manual_key(c.get("key")):
        return (f"Вручну · {val} до {clock(c['ends'])}" if uk else f"Manual · {val} until {clock(c['ends'])}")
    return (f"обмеження {val} до {clock(c['ends'])}" if uk else f"cap {val} until {clock(c['ends'])}")


# Quick words in a private chat (owner only): a word or a short phrase does the preset (or opens the menu).
WORDS: tuple[tuple[str, str], ...] = (
    ("стоп зарядку", "min"), ("стоп заряд", "min"), ("stop charging", "min"),
    ("як заряджається", "status"), ("як зараз", "status"), ("how is it charging", "status"),
    ("до відключення", "out"), ("until the outage", "out"),
    ("нічний", "night"), ("night slow", "night"), ("тихо", "quiet"), ("quiet", "quiet"),
    ("чайник", "kettle"), ("kettle", "kettle"), ("праска", "iron"), ("iron", "iron"),
    ("прання", "wash"), ("пральна", "wash"), ("washing", "wash"),
    ("зняти обмеження", "clear"), ("clear limits", "clear"),
    ("пресет", "menu"), ("preset", "menu"),
)


def match_words(text: str) -> str | None:
    """A preset key, "menu", or None. Only short messages (≤ 40 chars), so a question isn't taken for a command.
    "заряд до 80" / "до 80%" -> the 80 % target; "зарядити 1 год" / "30 хв" -> Charge now."""
    import re
    t = " ".join((text or "").lower().replace("’", "'").split())
    if not t or len(t) > 40:
        return None
    m = re.search(r"\bдо\s*(30|50|80|100)\s*%?|\bto\s*(30|50|80|100)\s*%", t)
    if m:
        return f"s{m.group(1) or m.group(2)}"
    m = re.search(r"\b(30)\s*(хв|min)\b|\b(1|2)\s*(год|h|hour)", t)
    if m:
        return "n30" if m.group(1) else ("n60" if m.group(3) == "1" else "n120")
    m = re.search(r"^(?:макс\.?|max|ліміт|limit)\s*(\d{1,2})\s*(?:а|a)?$", t)    # «макс 40», «ліміт 40 а»
    if m and f"a{int(m.group(1))}" in AMP_KEYS:
        return f"a{int(m.group(1))}"
    if t in ("макс авто", "max auto", "ліміт авто"):
        return "amax"
    for word, key in WORDS:
        if word in t:
            return key
    return None
