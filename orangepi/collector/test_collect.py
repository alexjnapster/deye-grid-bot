#!/usr/bin/env python3
"""No-mutation / correctness tests for the read-only collector.
Run standalone (no pytest needed):  python3 test_collect.py
Exit 0 = all pass, 1 = a failure.
"""
import hashlib
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import collect  # noqa: E402

FIX = os.path.join(HERE, "fixtures", "live.sample.json")
FAILS = []


def check(name, cond):
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        FAILS.append(name)


def digest(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


# 1) no-mutation: reading the source leaves its bytes identical
before = digest(FIX)
raw, meta = collect.read_source("file:" + FIX)
after = digest(FIX)
check("source bytes unchanged after read", before == after)
check("read returned a dict", isinstance(raw, dict))
check("meta condition ok", meta["condition"] == "ok")

# 2) field extraction + fresh (data_time == now)
now = raw["collected_at"]
s = collect.summarize(raw, meta, now=now, stale_seconds=180)
check("grid extracted", s["fields"].get("grid") == "off")
check("soc extracted", s["fields"].get("soc_pct") == 21.0)
check("battery power extracted", s["fields"].get("battery_power_w") == 78.0)
check("zero load kept (not dropped)", s["fields"].get("load_w") == 0.0)
check("fresh when data_time == now", s["fresh"] is True and s["stale"] is False)
check("amperage only-if-present surfaced", s["fields"].get("battery_current_a") == 1.56)

# 3) stale WITHOUT alert replay: old timestamp -> stale, but collector emits no alert field
old = dict(raw, collected_at=raw["collected_at"], written=raw["written"])
s_old = collect.summarize(old, meta, now=raw["collected_at"] + 10_000, stale_seconds=180)
check("old data marked stale", s_old["stale"] is True)
check("stale condition set", s_old["condition"] == "stale_upstream")
check("no alert/notify/command field anywhere", not any(
    k in json.dumps(s_old).lower() for k in ("telegram", "sendmessage", "alert_sent", "command", "order")))

# 4) unknown for missing fields
s_missing = collect.summarize({"written": time.time()}, meta)
check("missing grid -> unknown", "grid" in s_missing["unknown"])
check("missing soc -> unknown", "soc_pct" in s_missing["unknown"])

# 5) bad timestamp -> cannot prove fresh -> stale + unknown data_time
s_bad = collect.summarize({"grid": "on", "collected_at": "oops"}, meta, now=time.time())
check("bad timestamp -> stale", s_bad["stale"] is True)
check("bad timestamp -> unknown data_time", "data_time" in s_bad["unknown"])

# 6) distinguish conditions: unreachable source vs device error vs bad payload
_, m_unreach = collect.read_source("file:/no/such/path.json")
check("missing file -> source_unreachable", m_unreach["condition"] == "source_unreachable")
_, m_dev = collect.read_source("modbus:203.0.113.1")  # no deye_local present here
check("modbus w/o helper -> device_error", m_dev["condition"] == "device_error")

# 7) non-dict payload is handled, not crashed
s_nondict = collect.summarize([1, 2, 3], meta)
check("non-dict payload handled", s_nondict["stale"] is True and s_nondict["fields"] == {})

# 8) collector module imports NO control/send modules (check real import statements,
#    not words in comments; deye_local read-only helper is allowed by design).
src = open(os.path.join(HERE, "collect.py")).read()
import_lines = [l for l in src.splitlines() if l.strip().startswith(("import ", "from "))]
for mod in ("telegram", "deye_client", "charge", "httpx", "bot", "cards", "deye_ctl"):
    hit = any(re.match(rf"\s*(?:import|from)\s+{re.escape(mod)}(?:\.|\s|$)", l) for l in import_lines)
    check(f"collector does not import {mod!r}", not hit)
# and no send/control call symbols anywhere in the source
for sym in ("sendMessage", "play_media", ".set_volume(", "requests.post", "urlopen(.*POST"):
    check(f"collector has no symbol {sym!r}", sym not in src)

print()
if FAILS:
    print(f"{len(FAILS)} FAILED: " + ", ".join(FAILS))
    sys.exit(1)
print("all collector tests passed")
