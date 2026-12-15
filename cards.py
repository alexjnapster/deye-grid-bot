"""Picture cards for the bot: one dark, Apple-style status card with a voltage
gauge, a battery ring and the 24-hour outage timeline."""
from __future__ import annotations

import functools
import io
import math
import threading
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

# Apple system colours (dark appearance), the same family the Mac widget uses
BG, CARD, INK, MUTED, TRACK = "#000000", "#1c1c1e", "#f5f5f7", "#8e8e93", "#3a3a3c"
GREEN, RED, ORANGE, YELLOW, BLUE, TEAL = "#30d158", "#ff453a", "#ff9f0a", "#ffd60a", "#0a84ff", "#64d2ff"


@dataclass
class CardData:
    grid: str | None                # 'on' | 'off' | None
    voltage: float | None
    since: str | None = None        # "13:40"
    since_for: str | None = None    # "2 год 10 хв"
    soc: float | None = None
    battery_w: float | None = None  # + discharging, - charging
    load_w: float | None = None
    hours_left: str | None = None   # "≈ 5 год 20 хв"
    charge: str | None = None       # "55 А · крок 3 з 6"
    sched: list = field(default_factory=list)   # today's planned off ranges [(start_min, end_min)]
    next_line: str | None = None    # "Наступне відключення о 20:30"
    emergency: str | None = None    # banner text
    updated: str | None = None      # "14:05"
    lang: str = "uk"
    on_v: float = 130
    low_v: float = 160


def _L(lang, uk, en):
    return uk if lang == "uk" else en


def _plain(text: str) -> str:
    """Drop emoji and HTML tags the chart font cannot draw."""
    import re
    text = re.sub(r"<[^>]+>", "", text)
    return "".join(ch for ch in text if ord(ch) < 0x2190 or 0x2190 <= ord(ch) <= 0x21FF).strip()


def volt_color(v: float | None, d: CardData) -> str:
    if v is None or v < d.on_v:
        return RED
    if v < d.low_v:
        return ORANGE
    if v < 200:
        return YELLOW
    return GREEN


RENDER_LOCK = threading.Lock()


def serialized(fn):
    """matplotlib's pyplot is not thread-safe: draw one picture at a time."""
    @functools.wraps(fn)
    def wrap(*a, **kw):
        with RENDER_LOCK:
            return fn(*a, **kw)
    return wrap


@serialized
def status_png(d: CardData, tz: ZoneInfo) -> bytes:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Arc, FancyBboxPatch, Wedge

    L = lambda uk, en: _L(d.lang, uk, en)
    plt.rcParams.update({"font.family": "DejaVu Sans"})
    W, H = 8.0, 5.2
    fig = plt.figure(figsize=(W, H), dpi=200, facecolor=BG)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, 800)
    ax.set_ylim(0, 520)
    ax.axis("off")

    def card(x, y, w, h):
        ax.add_patch(FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0,rounding_size=22",
                                    facecolor=CARD, edgecolor="none"))

    # ---- header: status pill
    on = d.grid == "on"
    col = GREEN if on else RED if d.grid == "off" else MUTED
    title = L("Світло є", "Power on") if on else L("Світла немає", "Power off") if d.grid == "off" else L("Немає даних", "No data")
    ax.add_patch(plt.Circle((40, 478), 9, color=col))
    ax.text(60, 478, title, color=INK, fontsize=19, weight="bold", va="center")
    if d.since:
        ax.text(60, 450, L(f"з {d.since}", f"since {d.since}") + (f" · {d.since_for}" if d.since_for else ""),
                color=MUTED, fontsize=10.5, va="center")
    if d.updated:
        ax.text(770, 478, d.updated, color=MUTED, fontsize=10, va="center", ha="right")

    top = 420
    if d.emergency:
        ax.add_patch(FancyBboxPatch((20, 392), 760, 34, boxstyle="round,pad=0,rounding_size=14",
                                    facecolor="#3a1512", edgecolor="none"))
        ax.text(36, 409, "⚠  " + _plain(d.emergency), color=RED, fontsize=10, va="center", weight="bold")
        top = 384

    # ---- voltage gauge card
    ch = top - 200
    card(20, ch, 370, top - ch - 8)
    cx, cy, r = 205, ch + 70, 105
    vmax = 260.0
    ax.add_patch(Arc((cx, cy), 2 * r, 2 * r, theta1=0, theta2=180, color=TRACK, linewidth=14, capstyle="round"))
    v = d.voltage or 0
    frac = max(0.0, min(1.0, v / vmax))
    vc = volt_color(d.voltage, d)
    if frac > 0.005:
        ax.add_patch(Arc((cx, cy), 2 * r, 2 * r, theta1=180 - 180 * frac, theta2=180, color=vc, linewidth=14,
                         capstyle="round"))
    for mark, lab in ((d.on_v, f"{d.on_v:.0f}"), (230, "230")):
        a = math.radians(180 - 180 * mark / vmax)
        ax.plot([cx + (r - 16) * math.cos(a), cx + (r - 24) * math.cos(a)],
                [cy + (r - 16) * math.sin(a), cy + (r - 24) * math.sin(a)], color=MUTED, linewidth=1.5)
        ax.text(cx + (r - 36) * math.cos(a), cy + (r - 36) * math.sin(a), lab, color=MUTED, fontsize=7,
                ha="center", va="center")
    ax.text(cx, cy + 18, f"{d.voltage:.0f}" if d.voltage is not None else "—", color=INK, fontsize=30,
            weight="bold", ha="center", va="center")
    ax.text(cx, cy - 16, L("вольт", "volts"), color=MUTED, fontsize=10, ha="center", va="center")
    ax.text(40, top - 26, L("Мережа", "Grid"), color=MUTED, fontsize=10.5, weight="bold", va="center")
    if d.charge:
        ax.text(cx, ch + 22, "⚡ " + d.charge, color=TEAL, fontsize=9.5, ha="center", va="center")

    # ---- battery ring card
    card(410, ch, 370, top - ch - 8)
    bx, by, br = 505, ch + 95, 62
    ax.add_patch(Wedge((bx, by), br, 0, 360, width=13, color=TRACK))
    soc = d.soc
    if soc is not None:
        bc = GREEN if soc >= 50 else YELLOW if soc >= 25 else RED
        ax.add_patch(Wedge((bx, by), br, 90 - 3.6 * soc, 90, width=13, color=bc))
        ax.text(bx, by, f"{soc:.0f}%", color=INK, fontsize=20, weight="bold", ha="center", va="center")
    else:
        ax.text(bx, by, "—", color=INK, fontsize=20, weight="bold", ha="center", va="center")
    ax.text(430, top - 26, L("Батарея", "Battery"), color=MUTED, fontsize=10.5, weight="bold", va="center")
    kw = lambda w: f"{abs(w) / 1000:.1f} " + L("кВт", "kW")
    rows = []
    if d.battery_w is not None and abs(d.battery_w) >= 30:
        rows.append((L("заряджається", "charging") if d.battery_w < 0 else L("віддає", "supplying"),
                     kw(d.battery_w), GREEN if d.battery_w < 0 else ORANGE))
    if d.load_w is not None:
        rows.append((L("будинок", "house"), kw(d.load_w), BLUE))
    if d.hours_left:
        rows.append((L("вистачить", "lasts"), d.hours_left, INK))
    y = by + 52
    for lab, val, c in rows[:3]:
        ax.text(600, y, lab, color=MUTED, fontsize=9, va="center")
        ax.text(600, y - 19, val, color=c, fontsize=13, weight="bold", va="center")
        y -= 50

    # ---- 24-hour timeline
    card(20, 20, 760, ch - 32)
    ax.text(40, ch - 40, L("Сьогодні за графіком", "Today's schedule"), color=MUTED, fontsize=10.5,
            weight="bold", va="center")
    x0, x1, ty = 40, 760, 70
    span = x1 - x0
    X = lambda m: x0 + span * m / 1440
    ax.add_patch(FancyBboxPatch((x0, ty), span, 22, boxstyle="round,pad=0,rounding_size=11",
                                facecolor=GREEN, edgecolor="none", alpha=0.9))
    for a, b in d.sched:
        ax.add_patch(FancyBboxPatch((X(a), ty), max(3, X(b) - X(a)), 22, boxstyle="round,pad=0,rounding_size=11",
                                    facecolor=TRACK, edgecolor=CARD, linewidth=2))
        if b - a >= 150:
            ax.text((X(a) + X(b)) / 2, ty + 11, f"{a // 60:02d}:{a % 60:02d}–{b // 60:02d}:{b % 60:02d}",
                    color=INK, fontsize=8, ha="center", va="center")
    for hh in range(0, 25, 3):
        ax.text(X(hh * 60), ty - 14, f"{hh:02d}", color=MUTED, fontsize=7.5, ha="center", va="center")
    now = datetime.now(tz)
    m = now.hour * 60 + now.minute
    ax.plot([X(m), X(m)], [ty - 4, ty + 26], color=INK, linewidth=2.2, solid_capstyle="round")
    if d.next_line:
        ax.text(40, ty + 50, _plain(d.next_line), color=INK, fontsize=10.5, va="center")
    elif not d.sched:
        ax.text(40, ty + 50, L("Відключень за графіком немає", "No planned outages"), color=INK, fontsize=10.5,
                va="center")

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    return shrink_png(buf.getvalue())


def shrink_png(png: bytes, colors: int = 128) -> bytes:
    """Palette PNG: same look, about a third of the bytes (saves upload traffic on small servers)."""
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(png)).convert("RGB")
        out = io.BytesIO()
        img.quantize(colors=colors, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE).save(
            out, format="PNG", optimize=True)
        small = out.getvalue()
        return small if len(small) < len(png) else png
    except Exception:
        return png


@serialized
def week_png(days: list[dict], lang: str = "uk") -> bytes | None:
    """Weekly report picture: hours without power per day (bars) and house energy per day (line)."""
    if not days or not any(d.get("covered") for d in days):
        return None
    import io as _io
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from datetime import date as _date
    uk = lang == "uk"
    names = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"] if uk else ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    INK, MUTED, GRIDC, RED, BLUE = "#1d1d1f", "#86868b", "#e8e8ed", "#ff453a", "#0a84ff"
    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10})
    labels = [f"{names[_date.fromisoformat(d['day']).weekday()]}\n{d['day'][8:10]}.{d['day'][5:7]}" for d in days]
    off = [round(d.get("off_hours") or 0, 1) if d.get("covered") else 0 for d in days]
    house = [d.get("house_kwh") if d.get("covered") and d.get("house_kwh") is not None else float("nan") for d in days]
    fig, ax = plt.subplots(figsize=(8, 4.2), dpi=200, facecolor="white")
    fig.subplots_adjust(left=0.08, right=0.91, top=0.8, bottom=0.17)
    x = list(range(len(days)))
    bars = ax.bar(x, off, color=RED, alpha=0.8, width=0.56, zorder=2)
    for b_, v in zip(bars, off):
        if v:
            ax.text(b_.get_x() + b_.get_width() / 2, v + 0.25, f"{v:g}", ha="center", va="bottom", fontsize=9, color=INK)
    ax.set_xticks(x, labels)
    ax.set_ylim(0, max(off + [4]) * 1.25)
    ax.set_ylabel("год без світла" if uk else "hours off", color=MUTED)
    ax.grid(axis="y", color=GRIDC, zorder=0)
    for s in ("top", "right", "left"):
        ax.spines[s].set_visible(False)
    ax.spines["bottom"].set_color(GRIDC)
    ax.tick_params(colors=MUTED, length=0)
    if any(h == h for h in house):
        ax2 = ax.twinx()
        ax2.plot(x, house, color=BLUE, lw=2.4, marker="o", ms=5, zorder=3)
        ax2.set_ylim(0, max([h for h in house if h == h] + [5]) * 1.3)
        ax2.set_ylabel("кВт·год будинок" if uk else "house kWh", color=BLUE)
        ax2.tick_params(colors=BLUE, length=0)
        for s in ("top", "left", "bottom", "right"):
            ax2.spines[s].set_visible(False)
    total_off = sum(off)
    fig.text(0.08, 0.9, ("Тиждень" if uk else "The week") + f" · {total_off:.1f} " + ("год без світла" if uk else "h without power"),
             fontsize=15, fontweight="bold", color=INK)
    buf = _io.BytesIO()
    fig.savefig(buf, format="png", facecolor="white")
    plt.close(fig)
    return buf.getvalue()
