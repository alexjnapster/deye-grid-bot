"""Native AppKit pieces for the menu bar app: the status bar title and the
live-data card at the top of the menu. Everything here is optional: if AppKit
refuses something, menubar.py falls back to plain menu lines."""
from __future__ import annotations

import objc
from AppKit import (NSAttributedString, NSColor, NSFont, NSFontAttributeName,
                    NSImage, NSImageView, NSLevelIndicator, NSMakeRect, NSTextField, NSView)

W = 312          # card width (points)
PAD = 16
NSImageLeading = 7   # image to the left of the title (NSCellImagePosition)
NSLevelIndicatorStyleContinuousCapacity = 1
NSTextAlignmentRight = 2
NSLineBreakByTruncatingTail = 4
NSLineBreakByWordWrapping = 0
LINE = 14        # extra height when the schedule line wraps


def symbol(name: str, size: float = 13, weight: float = 0.0):
    """SF Symbol as a template image (adapts to light / dark menu bar), or None."""
    try:
        img = NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, None)
        if img is None:
            return None
        from AppKit import NSImageSymbolConfiguration
        cfg = NSImageSymbolConfiguration.configurationWithPointSize_weight_(size, weight)
        img = img.imageWithSymbolConfiguration_(cfg) or img
        img.setTemplate_(True)
        return img
    except Exception:
        return None


def set_status(button, icon_name: str, text: str) -> None:
    """Status bar: SF Symbol + text with steady-width digits (no jumping as numbers change)."""
    img = symbol(icon_name, 14)
    button.setImage_(img)
    button.setImagePosition_(NSImageLeading if img else 0)
    font = NSFont.monospacedDigitSystemFontOfSize_weight_(13, 0.0)
    title = NSAttributedString.alloc().initWithString_attributes_((" " + text) if img else text, {NSFontAttributeName: font})
    button.setAttributedTitle_(title)
    button.setToolTip_("Deye")


class FlippedView(NSView):
    def isFlipped(self):
        return True


def _label(parent, x, y, w, h, size, weight=0.0, color=None, mono=False, right=False):
    tf = NSTextField.labelWithString_("")
    tf.setFrame_(NSMakeRect(x, y, w, h))
    font = (NSFont.monospacedDigitSystemFontOfSize_weight_(size, weight) if mono
            else NSFont.systemFontOfSize_weight_(size, weight))
    tf.setFont_(font)
    tf.setTextColor_(color or NSColor.labelColor())
    tf.setLineBreakMode_(NSLineBreakByTruncatingTail)
    if right:
        tf.setAlignment_(NSTextAlignmentRight)
    parent.addSubview_(tf)
    return tf


def _icon(parent, x, y, name, size=12, color=None):
    iv = NSImageView.alloc().initWithFrame_(NSMakeRect(x, y, size + 4, size + 4))
    img = symbol(name, size)
    if img is not None:
        iv.setImage_(img)
    if color is not None:
        iv.setContentTintColor_(color)
    parent.addSubview_(iv)
    return iv


class Card:
    """
    ● Світло є                         з 13:05 · 2 год
    187 В                                   50.01 Гц
    Батарея                                      77%
    [██████████████████████░░░░░░]
    Будинок        Батарея          Сонце / Мережа
    1.3 кВт        +0.9 кВт         2.1 кВт
    Наступне відключення 18:00–01:00 · через 4 год
    Дані о 13:30 · 1 хв тому
    ⚠️ warning (only when needed)
    """

    H = 236

    def __init__(self):
        sec = NSColor.secondaryLabelColor()
        v = FlippedView.alloc().initWithFrame_(NSMakeRect(0, 0, W, self.H))
        self.view = v
        x, iw = PAD, W - 2 * PAD
        self.dot = _icon(v, x - 2, 10, "circle.fill", 9)
        self.status = _label(v, x + 14, 8, 130, 18, 13, 0.4)
        self.since = _label(v, x + 130, 9, iw - 130, 16, 11, 0.0, sec, mono=True, right=True)
        self.volt = _label(v, x - 2, 26, 170, 40, 32, 0.25, mono=True)
        self.freq = _label(v, x + 150, 34, iw - 150, 16, 11, 0.0, sec, mono=True, right=True)
        self.phases = _label(v, x + 150, 50, iw - 150, 14, 10, 0.0, sec, mono=True, right=True)
        self.batt_title = _label(v, x, 74, 150, 16, 12, 0.3)
        self.batt_pct = _label(v, x + 150, 72, iw - 150, 18, 14, 0.3, mono=True, right=True)
        lvl = NSLevelIndicator.alloc().initWithFrame_(NSMakeRect(x, 94, iw, 12))
        lvl.setLevelIndicatorStyle_(NSLevelIndicatorStyleContinuousCapacity)
        lvl.setMinValue_(0)
        lvl.setMaxValue_(100)
        lvl.setWarningValue_(30)
        lvl.setCriticalValue_(15)
        lvl.setEditable_(False)
        v.addSubview_(lvl)
        self.level = lvl
        self.batt_left = _label(v, x, 108, iw, 14, 10, 0.0, sec)
        col = iw / 3
        self.col_titles, self.col_values = [], []
        for i in range(3):
            self.col_titles.append(_label(v, x + i * col, 128, col - 4, 14, 10, 0.0, sec))
            self.col_values.append(_label(v, x + i * col, 142, col - 4, 20, 15, 0.3, mono=True))
        self.sched = _label(v, x, 170, iw, 16, 11, 0.0)
        self.sched.setLineBreakMode_(NSLineBreakByWordWrapping)
        self.sched.setMaximumNumberOfLines_(2)
        self._iw = iw
        self.footer = _label(v, x, 190, iw, 14, 10, 0.0, sec)
        self.warn = _label(v, x, 208, iw, 16, 11, 0.3, NSColor.systemOrangeColor())

    def update(self, m: dict) -> None:
        grid = m.get("grid")
        color = (NSColor.systemGreenColor() if grid == "on" else NSColor.systemRedColor() if grid == "off"
                 else NSColor.systemGrayColor())
        self.dot.setContentTintColor_(color)
        self.status.setStringValue_(m.get("status", ""))
        self.status.setTextColor_(color if grid in ("on", "off") else NSColor.labelColor())
        self.since.setStringValue_(m.get("since", ""))
        self.volt.setStringValue_(m.get("voltage", "—"))
        self.freq.setStringValue_(m.get("freq", ""))
        self.phases.setStringValue_(m.get("phases", ""))
        self.batt_title.setStringValue_(m.get("batt_title", ""))
        soc = m.get("soc")
        self.batt_pct.setStringValue_("—" if soc is None else f"{soc:.0f}%")
        self.level.setDoubleValue_(0 if soc is None else float(soc))
        self.batt_left.setStringValue_(m.get("batt_left", ""))
        cols = (m.get("cols") or [])[:3]
        for i in range(3):
            t, val = cols[i] if i < len(cols) else ("", "")
            self.col_titles[i].setStringValue_(t)
            self.col_values[i].setStringValue_(val)
        self.sched.setStringValue_(m.get("sched", ""))
        # long schedule text: wrap to a second line instead of cutting it off
        try:
            two = self.sched.attributedStringValue().size().width > self._iw - 4
        except Exception:
            two = False
        extra = LINE if two else 0
        txt = m.get("sched", "")
        if two and " · " in txt:  # break at the separator, not mid-phrase
            a, b = txt.rsplit(" · ", 1)
            self.sched.setStringValue_(a + "\n" + b)
        x = PAD
        self.sched.setFrame_(NSMakeRect(x, 170, self._iw, 16 + extra))
        self.footer.setFrame_(NSMakeRect(x, 190 + extra, self._iw, 14))
        self.warn.setFrame_(NSMakeRect(x, 208 + extra, self._iw, 16))
        self.footer.setStringValue_(m.get("footer", ""))
        warn = m.get("warn", "")
        self.warn.setStringValue_(warn)
        h = (self.H if warn else self.H - 20) + extra
        if abs(self.view.frame().size.height - h) > 0.5:
            self.view.setFrameSize_((W, h))


objc  # keep the import (PyObjC must be loaded before subclassing NSView)
