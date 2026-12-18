"""Every inverter order and every control action, logged with who asked for it (review 2026-12-17, B2).

The bot's Deye client is wrapped in OrderLog: each set_* call (Max A Charge, grid charge, peak shaving, ...) goes to a
sink with the source that asked for it (bot/auto, widget, miniapp, telegram, hub, watchdog, readback), the new value
and Deye's order id/status. The source travels in a context variable, so a task started by a request keeps it:

    with order_source("widget"):
        await bot.restore_settings(...)

Nothing here sends anything by itself: it only watches the calls the bot already makes.
"""
from __future__ import annotations

import contextlib
import contextvars

import deye_client
import logging

log = logging.getLogger("deye-grid-bot")

SOURCE: contextvars.ContextVar[str] = contextvars.ContextVar("order_source", default="bot")
# set only around the owner's explicit restore: it may write while the F56 hold is on (owner's rule 2026-12-17)
ALLOW_DURING_HOLD: contextvars.ContextVar[bool] = contextvars.ContextVar("allow_during_hold", default=False)
SOURCES = ("bot", "auto", "widget", "miniapp", "telegram", "hub", "watchdog", "readback", "owner", "pause ended")

ORDER_METHODS = ("set_battery_param", "set_grid_charge", "set_peak_shaving", "set_battery_mode", "set_work_mode",
                 "set_energy_pattern", "set_solar_sell", "set_tou_switch")


@contextlib.contextmanager
def order_source(src: str):
    tok = SOURCE.set(src or "bot")
    try:
        yield
    finally:
        SOURCE.reset(tok)


def order_id(res) -> tuple[str | None, str | None]:
    """(order id, status) out of a Deye command answer, whatever shape it has."""
    if not isinstance(res, dict):
        return None, None
    data = res.get("data") if isinstance(res.get("data"), dict) else {}
    oid = res.get("orderId") or data.get("orderId")
    st = res.get("status") or data.get("status")
    if st is None and "success" in res:
        st = "sent" if res.get("success") else "refused"
    if st is None and res.get("code") is not None:
        st = "sent" if str(res.get("code")) in ("0", "1000000") else f"code {res.get('code')}"
    return (str(oid) if oid is not None else None), (str(st) if st is not None else None)


def describe(method: str, args: tuple, kwargs: dict) -> tuple[str, object]:
    """(setting key, new value) for one order call (args after the device serial)."""
    a = list(args[1:])
    if method == "set_battery_param":
        return (str(a[0]) if a else "battery_param"), (a[1] if len(a) > 1 else kwargs.get("value"))
    if method == "set_grid_charge":
        amps = a[0] if a else kwargs.get("amps")
        return "GRID_CHARGE_AMPS", ("off" if amps == 0 and kwargs.get("allow_off") else amps)
    if method == "set_peak_shaving":
        w = a[0] if a else kwargs.get("watts")
        return "PEAK_SHAVING_W", ("off" if w is None else w)
    return method.replace("set_", "").upper(), (a[0] if a else None)


def with_value(method: str, args: tuple, kwargs: dict, value) -> tuple[tuple, dict]:
    """The same order call with another amps value (the step policy lowered it)."""
    a, kw = list(args), dict(kwargs)
    if method == "set_battery_param":
        if len(a) > 2:
            a[2] = value
        else:
            kw["value"] = value
    elif method == "set_grid_charge":
        if len(a) > 1:
            a[1] = value
        else:
            kw["amps"] = value
    return tuple(a), kw


class OrderHeld(Exception):
    """An order the bot did not send because charging commands are on hold (inverter alarm F56)."""


@contextlib.contextmanager
def allow_during_hold():
    tok = ALLOW_DURING_HOLD.set(True)
    try:
        yield
    finally:
        ALLOW_DURING_HOLD.reset(tok)


class OrderLog:
    """A transparent proxy for DeyeClient: attribute reads and writes go to the real client (tests swap methods on
    it), and the order methods are reported to sink(method, key, value, source, order_id, status, error)."""

    def __init__(self, inner, sink, gate=None, policy=None):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_sink", sink)
        object.__setattr__(self, "_gate", gate)     # gate() -> reason to hold every order now, or None
        # policy: charge_safety.StepPolicy (2026-12-17): +5 A steps after a stable hold, never peak shaving on
        object.__setattr__(self, "_policy", policy)

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if name not in ORDER_METHODS or not callable(attr):
            return attr
        sink, gate, policy = self._sink, self._gate, self._policy

        async def call(*args, **kwargs):
            key, val = describe(name, args, kwargs)
            src = SOURCE.get()
            held = gate() if gate is not None and not ALLOW_DURING_HOLD.get() else None
            if held:
                _safe(sink, name, key, val, src, None, "held", held)
                raise OrderHeld(held)
            if policy is not None:
                verdict, new, why = policy.decide(key, val)
                if verdict == "hold":
                    _safe(sink, name, key, val, src, None, "held", why)
                    raise OrderHeld(why)
                if verdict == "clamp":
                    log.info("Order %s %s -> %s: %s", key, val, new, why)
                    args, kwargs = with_value(name, args, kwargs, new)
                    val = new
            try:
                if policy is not None:            # the guarded wrapper: only with the step policy (deye_client.guarded)
                    with deye_client.guarded():
                        res = await attr(*args, **kwargs)
                else:
                    res = await attr(*args, **kwargs)
            except Exception as e:
                _safe(sink, name, key, val, src, None, "failed", str(e))
                raise
            oid, st = order_id(res)
            if policy is not None:
                policy.sent(key, val)
            _safe(sink, name, key, val, src, oid, st or "sent", None)
            if isinstance(res, dict):
                res = dict(res, sent_value=val)
            return res
        return call

    def __setattr__(self, name, value):
        setattr(self._inner, name, value)

    def __delattr__(self, name):
        delattr(self._inner, name)


def _safe(sink, *a):
    try:
        sink(*a)
    except Exception as e:                      # logging must never break an order
        log.debug("order log sink: %s", e)
