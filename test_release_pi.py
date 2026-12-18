"""release.py + orangepi-hubcast-release.patch: the Pi part, with ssh/rsync faked."""
import subprocess, pytest
import release


class R:
    def __init__(self, rc=0, out=""): self.returncode, self.stdout, self.stderr = rc, out, ""


@pytest.fixture
def pi(tmp_path, monkeypatch):
    conf = tmp_path / "orangepi.txt"; conf.write_text("oleksandr@192.168.86.216\n")
    monkeypatch.setattr(release, "PI_CONF", conf)
    calls, enabled = [], {"deye-home-hubcast"}
    def fake_run(cmd, check=True, **k):
        calls.append(cmd)
        if cmd[0] == "ssh" and "is-enabled" in cmd[-1]:
            return R(0, "enabled" if cmd[-1].split()[-1] in enabled else "disabled")
        return R()
    monkeypatch.setattr(release, "run", fake_run)
    monkeypatch.setattr(release, "say", lambda m: calls.append(["say", m]))
    monkeypatch.setattr(release, "ok", lambda m: calls.append(["ok", m]))
    return calls, enabled


def test_no_pi_conf_means_nothing_happens(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "PI_CONF", tmp_path / "none.txt")
    monkeypatch.setattr(release, "run", lambda *a, **k: pytest.fail("must not run anything"))
    release.deploy_pi({"hubcast.py"})
    assert release.hub_keys() in ([], ["Hub (Mac)"])


def test_files_go_in_with_renames_version_before_page(pi):
    calls, _ = pi
    release.deploy_pi({"hubcast.py", "hub.html"})
    rs = [c for c in calls if c[0] == "rsync"]
    assert rs[0][-1] == "oleksandr@192.168.86.216:/opt/deye-home/.incoming/" and "-R" in rs[0]
    script = next(c[-1] for c in calls if c[0] == "ssh" and "mv -f" in c[-1])
    assert script.index(".release/VERSION") < script.index(".release/hub.html")
    assert "luma-tv/tv-agent.py.tmp" in script and "cloud/mirror.py.tmp" in script
    assert any(c[0] == "ssh" and c[-1] == "sudo -n systemctl restart deye-home-hubcast" for c in calls)


def test_only_changed_and_enabled_units_restart(pi):
    calls, enabled = pi
    release.deploy_pi({"hub.html", "screens/luma-tv/tv-agent.py"})      # TV unit not enabled, hubcast.py unchanged
    assert not any(c[0] == "ssh" and "systemctl restart" in c[-1] for c in calls)


def test_failure_rolls_back_only_while_the_pi_casts(pi, monkeypatch):
    calls, enabled = pi
    monkeypatch.setattr(release, "run", lambda cmd, check=True, **k: R(23) if cmd[0] == "rsync" else
                        R(0, "enabled" if cmd[-1].split()[-1] in enabled else "disabled"))
    with pytest.raises(SystemExit):
        release.deploy_pi({"hubcast.py"})
    enabled.clear()
    release.deploy_pi({"hubcast.py"})                                   # staged only: warn, go on
    assert any(c[0] == "say" and "release goes on" in c[1] for c in calls)


def test_parked_mac_hub_is_not_restarted_or_required(pi, tmp_path, monkeypatch):
    calls, _ = pi
    monkeypatch.setattr(release, "HUB_PLIST", tmp_path / "gone.plist")
    monkeypatch.setattr(release, "REL_DIR", tmp_path / ".release")
    monkeypatch.setattr(release, "deploy_pi", lambda ch: None)
    release.deploy_hub({"hubcast.py"})
    assert not any("com.deye-hubcast" in " ".join(map(str, c)) for c in calls)
    assert release.hub_keys() == ["Hub (Pi)"]
