"""Tests for stations.py (EcoFlow + Anker power stations). Run: python -m pytest test_stations.py"""
import asyncio
import json
import time

import httpx

from stations import EcoFlowClient, Stations, anker_unit, ecoflow_unit, fmt_minutes, TEXTS


def run(c):
    return asyncio.run(c)


def test_ecoflow_sign_matches_reference():
    # sorted params, then accessKey/nonce/timestamp, HMAC-SHA256 hex with the secret key
    c = EcoFlowClient("AK", "SK")
    import hashlib, hmac
    want = hmac.new(b"SK", b"sn=R123&accessKey=AK&nonce=1&timestamp=2", hashlib.sha256).hexdigest()
    assert c.sign({"sn": "R123"}, "1", "2") == want
    want2 = hmac.new(b"SK", b"accessKey=AK&nonce=1&timestamp=2", hashlib.sha256).hexdigest()
    assert c.sign({}, "1", "2") == want2


def test_ecoflow_delta2_keys():
    d = {"sn": "R331", "deviceName": "Delta Kitchen", "productName": "DELTA 2", "online": 1}
    q = {"pd.soc": 64, "pd.wattsInSum": 0, "pd.wattsOutSum": 310, "bms_emsStatus.dsgRemainTime": 245,
         "bms_emsStatus.chgRemainTime": 5999, "bms_emsStatus.lcdShowSoc": 63}
    u = ecoflow_unit(d, q, 100.0)
    assert u["soc"] == 63 and u["out_w"] == 310 and u["state"] == "discharging"
    assert u["minutes_left"] == 245 and u["online"] and u["name"] == "Delta Kitchen"


def test_ecoflow_delta3_camel_keys_and_charging():
    q = {"cmsBattSoc": 40.5, "powInSumW": 800, "powOutSumW": 20, "cmsChgRemTime": 55, "cmsDsgRemTime": 900}
    u = ecoflow_unit({"sn": "D3", "productName": "DELTA 3", "online": 1}, q, 1.0)
    assert u["soc"] == 40.5 and u["state"] == "charging" and u["minutes_left"] == 55


def test_ecoflow_old_remain_time_sign():
    q = {"pd.soc": 80, "pd.wattsInSum": 0, "pd.wattsOutSum": 100, "pd.remainTime": -300}
    assert ecoflow_unit({"sn": "x", "online": 1}, q, 1)["minutes_left"] == 300


def test_ecoflow_offline_device():
    u = ecoflow_unit({"sn": "x", "deviceName": "River", "online": 0}, {}, 1)
    assert not u["online"] and u["soc"] is None


def test_anker_f3800_fields():
    d = {"sn": "AZV", "model": "A1790", "name": "F3800 Main", "online": True, "updated": 1000.0,
         "status": {"battery_soc": 77, "ac_input_power": 0, "photovoltaic_power": 450, "output_power_total": 1200,
                    "remaining_time_hours": 6.5}}
    u = anker_unit(d, 1100.0, max_age=600)
    assert u["soc"] == 77 and u["in_w"] == 450 and u["out_w"] == 1200
    assert u["state"] == "discharging" and u["minutes_left"] == 390 and u["online"]
    assert not anker_unit(d, 5000.0, max_age=600)["online"]   # stale data counts as offline


def fake_ecoflow(devices, quotas):
    def handler(req: httpx.Request):
        assert req.headers["accessKey"] == "AK" and len(req.headers["sign"]) == 64
        if req.url.path.endswith("/device/list"):
            return httpx.Response(200, json={"code": "0", "data": devices})
        sn = req.url.params["sn"]
        return httpx.Response(200, json={"code": "0", "data": quotas[sn]})
    return EcoFlowClient("AK", "SK", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_monitor_alerts_and_files(tmp_path):
    quotas = {"A": {"pd.soc": 55, "pd.wattsOutSum": 200, "pd.wattsInSum": 0},
              "B": {"pd.soc": 90, "pd.wattsOutSum": 0, "pd.wattsInSum": 0}}
    devices = [{"sn": "A", "deviceName": "Delta Hall", "online": 1}, {"sn": "B", "deviceName": "River", "online": 1}]
    (tmp_path / "anker.json").write_text(json.dumps({"devices": [
        {"sn": "F1", "name": "F3800 Server", "model": "A1790", "updated": time.time(),
         "status": {"battery_soc": 45, "output_power_total": 900, "ac_input_power": 0}}]}))
    env = {"STATIONS_IMPORTANT": "server", "STATIONS_LOW_ALERTS": "30,15", "STATIONS_IMPORTANT_ALERTS": "50,30"}
    st = Stations(tmp_path, "uk", env=env, ecoflow=fake_ecoflow(devices, quotas))
    assert st.enabled
    units = run(st.refresh())
    assert [u["name"] for u in units][0] == "F3800 Server" and units[0]["important"]
    alerts = st.check_alerts()
    assert len(alerts) == 1 and "F3800 Server" in alerts[0][0] and "45%" in alerts[0][0]
    assert st.check_alerts() == []          # once only
    quotas["A"]["pd.soc"] = 28
    run(st.refresh())
    a = st.check_alerts()
    assert len(a) == 1 and "Delta Hall: 28%" in a[0][0]
    saved = json.loads((tmp_path / "stations.json").read_text())
    assert len(saved["units"]) == 3
    assert "Delta Hall" in st.text() and "неофіційне" in st.text()
    # charging again re-arms after +10 %
    quotas["A"]["pd.soc"] = 45
    run(st.refresh()); st.check_alerts()
    assert st.mem["ecoflow:A"]["alerted"] == []


def test_offline_alert_for_important(tmp_path):
    (tmp_path / "anker.json").write_text(json.dumps({"devices": [
        {"sn": "F1", "name": "F3800 Server", "updated": 0, "status": {"battery_soc": 80}}]}))
    st = Stations(tmp_path, "en", env={"STATIONS_IMPORTANT": "F1", "STATIONS_OFFLINE_MINUTES": "15"})
    run(st.refresh(now=10_000))
    assert st.check_alerts(now=10_000) == []
    run(st.refresh(now=11_000))
    a = st.check_alerts(now=11_000)
    assert len(a) == 1 and "offline" in a[0][0] and a[0][1]


def test_disabled_without_config(tmp_path):
    st = Stations(tmp_path, "uk", env={})
    assert not st.enabled
    assert TEXTS["uk"]["none"] in st.text()


def test_fmt_minutes():
    t = TEXTS["uk"]
    assert fmt_minutes(125, t) == "2 год 5 хв" and fmt_minutes(60, t) == "1 год" and fmt_minutes(0.2, t) == "1 хв"


def test_idle_station_with_unchanged_values_stays_online(monkeypatch):
    """A full, idle F3800 sends the same values every time; each new message must still count as fresh."""
    import importlib.util, sys, types
    from pathlib import Path
    stubs = {"aiohttp": {"ClientSession": object}, "dotenv": {"load_dotenv": lambda *a, **k: None},
             "anker_solix_api": {}, "anker_solix_api.api": {"AnkerSolixApi": object},
             "anker_solix_api.mqtt_factory": {"SolixMqttDeviceFactory": object}}
    for name, attrs in stubs.items():   # fresh stand-ins, put back after the test; real modules stay untouched
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, m)
    spec = importlib.util.spec_from_file_location("_anker_reader_t", Path(__file__).with_name("anker_reader.py"))
    ar = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ar)
    api = types.SimpleNamespace(devices={"F1": {"alias": "F3800", "mqtt_data": {"battery_soc": 100, "last_update": "1"}}})
    seen = {}
    clock = [1000.0]
    monkeypatch.setattr(ar.time, "time", lambda: clock[0])
    assert ar.describe(api, ["F1"], seen)[0]["updated"] == 1000.0
    clock[0] = 1500.0
    api.devices["F1"]["mqtt_data"]["last_update"] = "2"        # new message, same values
    assert ar.describe(api, ["F1"], seen)[0]["updated"] == 1500.0
    clock[0] = 1600.0                                          # no new message
    assert ar.describe(api, ["F1"], seen)[0]["updated"] == 1500.0
