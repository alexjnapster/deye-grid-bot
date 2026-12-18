"""cloud/nightly.py: which tests run where (the server every night without test_stress, the Mac weekly with it)."""
import importlib.util, subprocess
from pathlib import Path

HERE = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("nightly", HERE / "cloud/nightly.py")
nightly = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(nightly)
ALL = ["test_bot.py", "test_features.py", "test_stress.py", "test_watchdog.py"]


def test_all_by_default(monkeypatch):
    monkeypatch.delenv("NIGHTLY_ONLY", raising=False); monkeypatch.delenv("NIGHTLY_SKIP", raising=False)
    assert nightly.pick_tests(ALL) == ALL


def test_server_skips_the_stress_test(monkeypatch):
    monkeypatch.setenv("NIGHTLY_SKIP", "test_stress.py")
    assert nightly.pick_tests(ALL) == ["test_bot.py", "test_features.py", "test_watchdog.py"]


def test_mac_weekly_runs_only_the_stress_test(monkeypatch):
    monkeypatch.setenv("NIGHTLY_ONLY", "test_stress.py"); monkeypatch.delenv("NIGHTLY_SKIP", raising=False)
    assert nightly.pick_tests(ALL) == ["test_stress.py"]


def test_server_unit_matches_the_measured_budget():
    unit = (HERE / "cloud/deye-nightly.service").read_text()
    assert "NIGHTLY_SKIP=test_stress.py" in unit and "MemoryMax=220M" in unit and "NIGHTLY_SRC=" in unit
    assert "OnCalendar=*-*-* 03:10:00" in (HERE / "cloud/deye-nightly.timer").read_text()


def test_runs_from_a_tarball_without_git(tmp_path, monkeypatch):
    src = tmp_path / "src"; src.mkdir()
    (src / "VERSION").write_text("9.9\n")
    (src / "test_ok.py").write_text("def test_x():\n    assert True\n")
    (src / "test_stress.py").write_text("def test_y():\n    assert False\n")
    tgz = tmp_path / "src.tgz"
    subprocess.run(["tar", "-czf", str(tgz), "-C", str(src), "."], check=True)
    monkeypatch.setenv("NIGHTLY_SRC", str(tgz)); monkeypatch.setenv("NIGHTLY_SKIP", "test_stress.py")
    monkeypatch.delenv("NIGHTLY_ONLY", raising=False)
    res = nightly.run_all()
    assert res["version"] == "9.9" and res["ok"] and list(res["results"]) == ["test_ok.py"]
