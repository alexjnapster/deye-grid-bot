"""release.py deploy_pi: the Orange Pi part of a release, with REAL rsync and the real install script.

Only ssh is faked: "host:/path" becomes a local folder, and the commands meant for the Pi run in bash here. So the
path layout is the one rsync really produces (2026.12.18.4: macOS's openrsync ignored the "/./" anchor, the files
landed under .incoming/var/folders/..., and nothing reached its place).
"""
import json, subprocess
from pathlib import Path
import pytest
import release

HOST = "oleksandr@192.168.86.216"


@pytest.fixture
def pi(tmp_path, monkeypatch):
    src, box = tmp_path / "src", tmp_path / "pi"
    for f, body in {"hubcast.py": "# hub v2\n", "hub.html": "<p>v2</p>\n", "anker_wanted.py": "\n", "VERSION": "2.0\n",
                    "screens/luma-tv/tv-agent.py": "# tv v2\n", "screens/luma-tv/tv-connect.sh": "#!/bin/sh\n",
                    "cloud/mirror.py": "# mirror v2\n", "cloud/failover.py": "# failover v2\n",
                    "orangepi/home/standby.py": "# standby v2\n", "bot.py": "# bot v2\n", "radio/logos/a.png": "png",
                    "radio/stations.json": "{}"}.items():
        (src / f).parent.mkdir(parents=True, exist_ok=True)
        (src / f).write_text(body)
    (box / "bot/.cloud-mirror").mkdir(parents=True)
    (box / "bot/.env").write_text("SECRET=stays\n")
    (box / "bot/.cloud-mirror/pi-standby.json").write_text(json.dumps({"leading": False}))
    (box / "VERSION").write_text("1.0\n")
    monkeypatch.setattr(release, "SRC", src)
    monkeypatch.setattr(release, "PI_DIR", str(box))
    monkeypatch.setattr(release.mirror, "code_files", lambda tests=False: [src / "bot.py", src / "cloud/failover.py",
                                                                            src / "cloud/mirror.py", src / "VERSION"])
    conf = tmp_path / "orangepi.txt"; conf.write_text(HOST + "\n")
    monkeypatch.setattr(release, "PI_CONF", conf)
    state = {"enabled": {"deye-home-mirror", "deye-home-standby"}, "restarted": [], "said": []}

    def fake_run(cmd, check=True, cwd=release.BOT, timeout=900, env=None, quiet=False):
        if cmd[0] == "rsync":                                   # the real rsync, the Pi folder made local
            local = [a.replace(HOST + ":", "") for a in cmd]
            return subprocess.run(local, cwd=cwd, capture_output=True, text=True)
        assert cmd[0] == "ssh" and cmd[-2] == HOST
        remote = cmd[-1]
        if remote.startswith("systemctl is-enabled "):
            return subprocess.CompletedProcess(cmd, 0, "enabled" if remote.split()[-1] in state["enabled"] else "disabled", "")
        if remote.startswith("sudo -n systemctl restart "):
            state["restarted"] += remote.split()[4:]
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.run(["bash", "-c", remote], capture_output=True, text=True)

    monkeypatch.setattr(release, "run", fake_run)
    monkeypatch.setattr(release, "say", lambda m: state["said"].append(m))
    monkeypatch.setattr(release, "ok", lambda m: state["said"].append(m))
    return src, box, state


def test_files_reach_their_place(pi):
    src, box, st = pi
    release.deploy_pi({"hubcast.py", "hub.html", "cloud/mirror.py"})
    for there, body in {"hubcast.py": "# hub v2\n", ".release/hub.html": "<p>v2</p>\n", ".release/VERSION": "2.0\n",
                        "VERSION": "2.0\n", "luma-tv/tv-agent.py": "# tv v2\n", "cloud/mirror.py": "# mirror v2\n",
                        "standby.py": "# standby v2\n", "radio/logos/a.png": "png"}.items():
        assert (box / there).read_text() == body, there
    assert not any(p.name.endswith(".tmp") for p in box.rglob("*"))
    assert not (box / ".incoming/var").exists() and not (box / ".incoming/private").exists()
    assert (box / ".incoming/hubcast.py").exists()


def test_standby_bot_code_goes_to_bot_and_keeps_env(pi):
    src, box, st = pi
    release.deploy_pi({"bot.py"})
    assert (box / "bot/bot.py").read_text() == "# bot v2\n" and (box / "bot/cloud/failover.py").exists()
    assert (box / "bot/.env").read_text() == "SECRET=stays\n"


def test_only_enabled_and_changed_units_restart(pi):
    src, box, st = pi
    release.deploy_pi({"hubcast.py", "cloud/mirror.py", "screens/luma-tv/tv-agent.py"})
    assert st["restarted"] == ["deye-home-mirror"]               # hubcast + tv are disabled
    st["restarted"].clear()
    release.deploy_pi({"cloud/failover.py", "orangepi/home/standby.py"})
    assert st["restarted"] == ["deye-home-standby"]               # once, though two of its files changed
    st["restarted"].clear()
    release.deploy_pi({"hub.html"})
    assert st["restarted"] == []


def test_standby_is_not_restarted_while_it_leads(pi):
    src, box, st = pi
    (box / "bot/.cloud-mirror/pi-standby.json").write_text(json.dumps({"leading": True}))
    release.deploy_pi({"cloud/failover.py"})
    assert st["restarted"] == [] and any("leading right now" in m for m in st["said"])
    assert (box / "bot/cloud/failover.py").read_text() == "# failover v2\n"   # code is there for its next start


def test_staged_only_warns_but_casting_pi_stops_the_release(pi, monkeypatch):
    src, box, st = pi
    (src / "hub.html").unlink()                                   # install script fails: no hub.html for .release/
    real = release.run
    def broken(cmd, **k):
        if cmd[0] == "ssh" and "mv -f" in cmd[-1]:
            return subprocess.CompletedProcess(cmd, 1, "", "cp: cannot stat")
        return real(cmd, **k)
    monkeypatch.setattr(release, "run", broken)
    release.deploy_pi({"hubcast.py"})
    assert any("release goes on" in m for m in st["said"])
    st["enabled"].add("deye-home-hubcast")
    with pytest.raises(SystemExit):
        release.deploy_pi({"hubcast.py"})


def test_no_pi_conf_does_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "PI_CONF", tmp_path / "none.txt")
    monkeypatch.setattr(release, "run", lambda *a, **k: pytest.fail("must not run"))
    release.deploy_pi({"hubcast.py"})


def test_version_goes_in_before_the_page(pi, monkeypatch):
    src, box, st = pi
    scripts, real = [], release.run
    monkeypatch.setattr(release, "run", lambda cmd, **k: (scripts.append(cmd[-1]) if cmd[0] == "ssh" and "mv -f" in cmd[-1]
                                                          else None) or real(cmd, **k))
    release.deploy_pi({"hub.html"})
    s = scripts[0]
    assert s.index(".release/VERSION") < s.index(".release/hub.html")    # hubcast reloads the Hub once, on the new time


def test_hung_pi_is_a_failure_not_a_crash(monkeypatch):
    """2026.12.18.5: ssh to the Pi connected but never answered; the TimeoutExpired went past the rollback."""
    def hang(*a, **k): raise subprocess.TimeoutExpired(a[0], k.get("timeout"))
    monkeypatch.setattr(release.subprocess, "run", hang)
    r = release.run(["ssh", "pi", "cat VERSION"], check=False, timeout=15, quiet=True)
    assert r.returncode == 124 and "timed out" in r.stderr
    with pytest.raises(SystemExit):
        release.run(["ssh", "pi", "true"], timeout=15)


def test_no_pi_flag_leaves_the_pi_alone(pi, monkeypatch):
    src, box, st = pi
    monkeypatch.setattr(release, "run", lambda *a, **k: pytest.fail("--no-pi must not run anything"))
    monkeypatch.setattr(release, "NO_PI", True)
    release.deploy_pi({"hubcast.py", "cloud/mirror.py"})
    assert release.pi_host() == "" and (box / "VERSION").read_text() == "1.0\n" and not st["restarted"]
    assert release.PI_CONF.exists()          # the file itself is untouched (it also decides the Mac's failover order)
