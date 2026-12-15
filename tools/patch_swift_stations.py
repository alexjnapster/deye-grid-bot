"""One-off: show stations in the Deye Energy menu bar app. Idempotent.
Run from macapp/Sources/DeyeEnergy: python3 patch_swift_stations.py"""
import sys

def patch(path, edits, marker):
    s = open(path, encoding="utf-8").read()
    if marker in s:
        print("already patched", path)
        return
    for old, new in edits:
        n = s.count(old)
        if n != 1:
            sys.exit(f"{path}: anchor found {n} times: {old[:60]!r}")
        s = s.replace(old, new)
    open(path, "w", encoding="utf-8").write(s)
    print("patched", path)

patch("Model.swift", [
    ("    var charge = ChargeStatus()\n    var pollSeconds = 60.0\n",
     "    var charge = ChargeStatus()\n    var pollSeconds = 60.0\n    var stations: [Station] = []\n"),
    ("        if let c = d[\"charge\"] as? [String: Any] { charge = ChargeStatus(c) }\n",
     "        if let c = d[\"charge\"] as? [String: Any] { charge = ChargeStatus(c) }\n"
     "        stations = Station.list(d[\"stations\"])\n"),
], "var stations: [Station]")

patch("Panel.swift", [
    ("            EnergyFlowView().frame(height: 140).card(padding: Space.m)\n",
     "            EnergyFlowView().frame(height: 140).card(padding: Space.m)\n"
     "            if !store.live.stations.isEmpty { StationsCard() }\n"),
], "StationsCard()")
