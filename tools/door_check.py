"""Doorbell ring logic against a mock Starling hub (11 checks, ~45 s). Run: .venv/bin/python tools/door_check.py ."""
import json, sys, threading, time, tempfile, http.server
from pathlib import Path
sys.path.insert(0, sys.argv[1]); import hubcast
KEY = "abcdefABCDEF"; ST = {"pushed": False, "snaps": 0, "reads": 0}
JPG = b"\xff\xd8\xff\xe0" + b"0" * 100
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        p, _, q = self.path.partition("?")
        if f"key={KEY}" not in q: return self._j(401, {"status": "Error", "code": "INVALID_API_KEY"})
        if p.endswith("/status"): return self._j(200, {"apiReady": True, "connectedToNest": True, "permissions": {"read": True, "write": False, "camera": True}})
        if p.endswith("/devices"): return self._j(200, {"status": "OK", "devices": [{"type": "thermostat", "id": "t1"}, {"type": "cam", "id": "c1", "name": "Кухня cam"}, {"type": "cam", "id": "d1", "name": "Front Door", "where": "Front"}]})
        if p.endswith("/devices/c1"): return self._j(200, {"status": "OK", "properties": {"motionDetected": False}})
        if p.endswith("/devices/d1"): return self._j(200, {"status": "OK", "properties": {"doorbellPushed": False}})
        if p.endswith("/devices/d1/doorbellPushed"): ST["reads"] += 1; return self._j(200, {"status": "OK", "properties": {"doorbellPushed": ST["pushed"]}})
        if p.endswith("/devices/d1/snapshot"):
            ST["snaps"] += 1; self.send_response(200); self.send_header("Content-Type", "image/jpeg"); self.end_headers(); self.wfile.write(JPG); return
        self._j(404, {})
    def _j(self, c, o):
        b = json.dumps(o).encode(); self.send_response(c); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 3080), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
class C: pass
cfg = C(); cfg.starling_key = KEY; cfg.starling_host = "127.0.0.1"; cfg.data = Path(tempfile.mkdtemp())
ok = lambda n, c: print(("PASS " if c else "FAIL ") + n) or c
res = []
# no key: run returns at once
c0 = C(); c0.starling_key = ""; c0.starling_host = "x"; c0.data = cfg.data
t = time.time(); hubcast.Doorbell(c0).run(); res.append(ok("no key: inactive", time.time() - t < 0.1))
d = hubcast.Doorbell(cfg); rings = []; d.on_ring = lambda: rings.append(time.time())
threading.Thread(target=d.run, daemon=True).start(); time.sleep(2.5)
res.append(ok("finds the doorbell (not the other cam)", d.id == "d1" and d.name == "Front Door"))
res.append(ok("no card before a ring", d.info() is None and ST["snaps"] == 0))
res.append(ok("polls ~1/s", 1 <= ST["reads"] <= 4))
ST["pushed"] = True; time.sleep(2.2)
i = d.info()
res.append(ok("ring → card with snapshot", i and i["name"] == "Front Door" and i["snap"] and ST["snaps"] == 1 and rings))
res.append(ok("files written", json.loads((cfg.data / "door.json").read_text())["at"] == d.at and (cfg.data / "door.jpg").read_bytes() == JPG))
time.sleep(3); ST["pushed"] = False
res.append(ok("one press = one ring", len(set(round(r) for r in rings)) <= 1 and ST["snaps"] == 1))
d.wanted_until = time.time() + 60; time.sleep(9)
res.append(ok("screen watching: refresh ≤ every 10 s", 2 <= ST["snaps"] <= 2))
ST["pushed"] = True; time.sleep(2); ST["pushed"] = False
res.append(ok("second press within 20 s ignored", abs(d.at - i["at"]) < 0.01))
d.at -= 200; time.sleep(1.2)
res.append(ok("card gone after 90 s", d.info() is None))
n = ST["snaps"]; d.wanted_until = time.time() + 60; time.sleep(11)
res.append(ok("no snapshots outside a ring (no streaming)", ST["snaps"] == n))
print("ALL OK" if all(res) else "SOME FAILED")
