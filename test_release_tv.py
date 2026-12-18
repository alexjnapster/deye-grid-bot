"""release.py tv_devices: one TV listed twice by adb (IP:port and mDNS name) is one device."""
import subprocess
import release


def fake_adb(devices: str, serials: dict):
    def adb(*a, serial=None, timeout=60):
        out = devices if a == ("devices",) else serials.get(serial, "") if a == ("get-serialno",) else ""
        return subprocess.CompletedProcess(["adb", *a], 0, out, "")
    return adb


def test_same_tv_twice_listed_once(monkeypatch):
    out = ("List of devices attached\n192.168.86.40:5555\tdevice\n"
           "adb-ABC123-xyz._adb-tls-connect._tcp\tdevice\n")
    monkeypatch.setattr(release, "adb", fake_adb(out, {"192.168.86.40:5555": "ABC123",
                                                        "adb-ABC123-xyz._adb-tls-connect._tcp": "ABC123"}))
    assert release.tv_devices() == ["192.168.86.40:5555"]


def test_two_tvs_and_offline_kept_apart(monkeypatch):
    out = ("List of devices attached\n192.168.86.40:5555\tdevice\n192.168.86.41:5555\tdevice\n"
           "192.168.86.42:5555\toffline\n")
    monkeypatch.setattr(release, "adb", fake_adb(out, {"192.168.86.40:5555": "A", "192.168.86.41:5555": "B"}))
    assert release.tv_devices() == ["192.168.86.40:5555", "192.168.86.41:5555"]


def test_no_serial_answer_keeps_device(monkeypatch):
    out = "List of devices attached\n192.168.86.40:5555\tdevice\n192.168.86.41:5555\tdevice\n"
    monkeypatch.setattr(release, "adb", fake_adb(out, {}))
    assert release.tv_devices() == ["192.168.86.40:5555", "192.168.86.41:5555"]
