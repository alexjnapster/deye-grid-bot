#!/usr/bin/env python3
"""Phase-1 READ-ONLY telemetry collector + redacted local dashboard.  STDLIB ONLY.

Guarantees (enforced by design, checked by test_collect.py):
  * READ ONLY - never writes to any data source, never sends anything anywhere.
  * No bot control code - imports none of bot.py / deye_client / charge / telegram.
  * The only device option is Modbus function 0x03 (read holding registers) via a
    read-only helper; file: and http(s): sources are plain reads.
  * No secrets in output; the dashboard is redacted (values only, no tokens/urls).
  * Bounded log, explicit source + freshness + `unknown`, stale marked WITHOUT
    replaying alerts (it emits no alerts at all).

Config (env):
  COLLECT_SOURCE   file:/path/to/live.json  (default)
                   http://host:port/api/live   (read-only GET; e.g. the cloud bot)
                   modbus:192.168.x.x          (needs a reviewed read-only deye_local.py; off by default)
  COLLECT_PORT=8899           LAN dashboard port
  COLLECT_BIND=0.0.0.0        bind address
  COLLECT_STALE_SECONDS=180   older data_time than this => stale
  COLLECT_HTTP_TIMEOUT=8
  COLLECT_LOG=/opt/deye-collector/collect.log   bounded to ~1 MB
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SOURCE = os.environ.get("COLLECT_SOURCE", "file:/opt/deye-collector/live.sample.json")
PORT = int(os.environ.get("COLLECT_PORT", "8899"))
BIND = os.environ.get("COLLECT_BIND", "0.0.0.0")
STALE_SECONDS = int(os.environ.get("COLLECT_STALE_SECONDS", "180"))
HTTP_TIMEOUT = int(os.environ.get("COLLECT_HTTP_TIMEOUT", "8"))
LOG = os.environ.get("COLLECT_LOG", "")

# Core field keys we may read from the source (read-only). Amperage/Hz are included
# ONLY when the source actually supplies them (see summarize()).
_NUM = (int, float)


def _log(msg: str) -> None:
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    print(line, flush=True)
    if LOG:
        try:
            if os.path.exists(LOG) and os.path.getsize(LOG) > 1_000_000:
                os.replace(LOG, LOG + ".1")
            with open(LOG, "a") as f:
                f.write(line + "\n")
        except OSError:
            pass


def read_source(source: str):
    """Return (raw_dict_or_None, meta). READ ONLY. meta.condition is one of
    ok / source_unreachable / device_error / bad_payload."""
    meta = {"source_kind": source.split(":", 1)[0], "fetched_at": time.time(),
            "condition": "ok", "error": None}
    try:
        if source.startswith("file:"):
            path = source[len("file:"):]
            with open(path) as f:                      # read-only open
                return json.load(f), meta
        if source.startswith("http://") or source.startswith("https://"):
            req = urllib.request.Request(source, headers={"User-Agent": "deye-collector-ro/1"})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:  # GET only
                return json.loads(r.read().decode("utf-8", "replace")), meta
        if source.startswith("modbus:"):
            # Reviewed, read-only (function 0x03). Requires a vetted deye_local.py present.
            host = source[len("modbus:"):]
            try:
                import deye_local  # lazy; read-only register reads only
            except ImportError:
                meta["condition"] = "device_error"
                meta["error"] = "modbus source needs a reviewed read-only deye_local.py"
                return None, meta
            return deye_local.read(host), meta  # type: ignore[attr-defined]
        meta["condition"] = "bad_payload"
        meta["error"] = "unknown source scheme"
        return None, meta
    except (OSError, urllib.error.URLError) as e:
        meta["condition"] = "source_unreachable"
        meta["error"] = str(e)[:200]
        return None, meta
    except ValueError as e:
        meta["condition"] = "bad_payload"
        meta["error"] = str(e)[:200]
        return None, meta


def summarize(raw, meta, now=None, stale_seconds=STALE_SECONDS) -> dict:
    """PURE: given a raw reading and its meta, return a redacted summary. No I/O."""
    now = time.time() if now is None else now
    out = {
        "source_kind": meta.get("source_kind"),
        "fetched_at": meta.get("fetched_at"),
        "condition": meta.get("condition", "ok"),
        "error": meta.get("error"),
        "data_time": None,
        "age_seconds": None,
        "fresh": False,
        "stale": True,
        "fields": {},
        "unknown": [],
    }
    if not isinstance(raw, dict):
        out["condition"] = out["condition"] if out["condition"] != "ok" else "bad_payload"
        out["unknown"] = ["grid", "soc_pct", "battery_power_w", "load_w", "data_time"]
        return out

    # data timestamp: prefer the device read time, else when the bot wrote it
    ts = raw.get("collected_at")
    if not isinstance(ts, _NUM):
        ts = raw.get("written")
    if isinstance(ts, _NUM) and ts > 0:
        out["data_time"] = float(ts)
        out["age_seconds"] = max(0.0, now - float(ts))
        out["fresh"] = out["age_seconds"] <= stale_seconds
        out["stale"] = not out["fresh"]
        if out["stale"] and out["condition"] == "ok":
            out["condition"] = "stale_upstream"
    else:
        out["unknown"].append("data_time")  # can't prove freshness -> treat as stale

    def put(key, value, missing_label):
        if value is None:
            out["unknown"].append(missing_label)
        else:
            out["fields"][key] = value

    grid = raw.get("grid")
    put("grid", grid if grid in ("on", "off") else None, "grid")
    put("soc_pct", raw.get("soc") if isinstance(raw.get("soc"), _NUM) else None, "soc_pct")
    bp = raw.get("battery_power")
    put("battery_power_w", bp if isinstance(bp, _NUM) else None, "battery_power_w")
    load = raw.get("load")
    put("load_w", load if isinstance(load, _NUM) else None, "load_w")

    # amperage / Hz / voltage: included ONLY if the source actually supplies them
    volts = raw.get("voltages") or {}
    gv = volts.get("GridVoltageL1L2") if isinstance(volts, dict) else None
    if isinstance(gv, _NUM):
        out["fields"]["grid_voltage_v"] = gv
    freq = raw.get("frequency")
    if isinstance(freq, _NUM):
        out["fields"]["frequency_hz"] = freq
    bc = raw.get("values", {}).get("BatteryCurrent") if isinstance(raw.get("values"), dict) else None
    # values are [string, unit] pairs in this project; only surface if clearly numeric
    try:
        if isinstance(bc, (list, tuple)) and bc and float(bc[0]) == float(bc[0]):
            out["fields"]["battery_current_a"] = float(bc[0])
    except (TypeError, ValueError):
        pass
    return out


def collect_once() -> dict:
    raw, meta = read_source(SOURCE)
    return summarize(raw, meta)


# ---- redacted dashboard (no secrets) -------------------------------------
def render_html(s: dict) -> str:
    def row(label, val):
        return f"<tr><td>{label}</td><td>{'—' if val is None else val}</td></tr>"

    def unit(key, suffix):
        v = f.get(key)
        return None if v is None else f"{v}{suffix}"

    f = s["fields"]
    badge = {"ok": "#1a7f37", "stale_upstream": "#9a6700", "source_unreachable": "#b35900",
             "device_error": "#b35900", "bad_payload": "#cf222e"}.get(s["condition"], "#57606a")
    age = "—" if s["age_seconds"] is None else f"{int(s['age_seconds'])}s"
    rows = "".join([
        row("Grid", f.get("grid")),
        row("Battery SoC", unit("soc_pct", "%")),
        row("Battery power", unit("battery_power_w", " W")),
        row("Load", unit("load_w", " W")),
        row("Grid voltage", unit("grid_voltage_v", " V")),
        row("Frequency", unit("frequency_hz", " Hz")),
        row("Battery current", unit("battery_current_a", " A")),
    ])
    unknown = ", ".join(s["unknown"]) or "none"
    return f"""<!doctype html><meta charset=utf-8><title>Deye collector (read-only)</title>
<style>body{{font:16px system-ui;margin:24px;max-width:460px}}
table{{border-collapse:collapse;width:100%}}td{{padding:6px 8px;border-bottom:1px solid #eee}}
.b{{display:inline-block;padding:3px 10px;border-radius:12px;color:#fff;background:{badge}}}
.s{{color:#cf222e;font-weight:600}}</style>
<h2>Deye telemetry — read only</h2>
<p><span class=b>{s['condition']}</span> {'<span class=s>STALE</span>' if s['stale'] else ''}</p>
<table>{rows}</table>
<p>source: {s['source_kind']} · data age: {age} · unknown: {unknown}</p>
<p style=color:#888>Read-only monitor. No control, no alerts, no secrets.</p>"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        s = collect_once()
        if self.path.startswith("/api/collect"):
            self._send(200, json.dumps(s, ensure_ascii=False).encode(), "application/json")
        elif self.path in ("/", "/index.html"):
            self._send(200, render_html(s).encode(), "text/html; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")

    def log_message(self, *a):  # quiet
        pass


def main():
    _log(f"collector starting: source={SOURCE.split(':',1)[0]} port={PORT} bind={BIND} (READ ONLY)")
    ThreadingHTTPServer((BIND, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
