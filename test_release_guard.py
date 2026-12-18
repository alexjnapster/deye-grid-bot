"""release.py guards (2026-12-18): --help never ships, unknown options stop early, nothing else lands on main
while a release runs, and a Pi caster that is off on purpose is not reported as broken."""
import os, subprocess
import pytest
import release


def sh(cwd, *a, env=None):
    return subprocess.run(a, cwd=cwd, capture_output=True, text=True, env=env)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    sh(tmp_path, "git", "init", "-q", "-b", "main")
    sh(tmp_path, "git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "one")
    monkeypatch.setattr(release, "BOT", tmp_path)
    monkeypatch.setattr(release, "LOCK", tmp_path / ".git" / "release.lock")
    monkeypatch.delenv("DEYE_RELEASE", raising=False)
    yield tmp_path
    os.environ.pop("DEYE_RELEASE", None)


def commit(repo, msg, env=None):
    e = dict(os.environ if env is None else env)
    e.pop("DEYE_RELEASE", None) if env is None else None
    return sh(repo, "git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", msg, env=e)


def test_help_never_ships(monkeypatch):
    shipped, said = [], []
    monkeypatch.setattr(release, "ship", lambda *a, **k: shipped.append(a))
    monkeypatch.setattr(release, "say", said.append)
    for a in (["--help"], ["-h"], ["help"], ["--hold", "x", "--help"]):
        release.main(a)
    assert shipped == [] and len(said) == 4


def test_unknown_option_stops_before_anything(repo, monkeypatch):
    monkeypatch.setattr(release, "guard_main", lambda: pytest.fail("must stop before taking the lock"))
    with pytest.raises(SystemExit):
        release.ship(["--dryrun"])


def test_hold_value_may_look_like_an_option(repo, monkeypatch):    # a real repo: the release's test copy has no .git
    monkeypatch.setattr(release, "guard_main", lambda: (_ for _ in ()).throw(RuntimeError("got past the check")))
    with pytest.raises(RuntimeError):
        release.ship(["--hold", "-odd-name", "--no-pi"])


def test_other_commits_on_main_wait_for_the_release(repo):
    release.guard_main()
    try:
        r = commit(repo, "someone else")
        assert r.returncode != 0 and "release in progress" in r.stderr
        assert commit(repo, "the release itself", env=dict(os.environ, DEYE_RELEASE="1")).returncode == 0
        sh(repo, "git", "switch", "-q", "-c", "wt/x")
        assert commit(repo, "a worktree branch is fine").returncode == 0
    finally:
        release.unguard_main()
    sh(repo, "git", "switch", "-q", "main")
    assert commit(repo, "after the release").returncode == 0


def test_stale_lock_from_a_dead_release_does_not_block(repo):
    release.guard_main()
    release.LOCK.write_text("999999\n00:00 by release.py\n")       # no such process
    assert commit(repo, "fine").returncode == 0
    release.unguard_main()


def test_own_hooks_are_not_overwritten_when_foreign(repo):
    h = repo / ".git" / "hooks" / "pre-commit"
    h.parent.mkdir(exist_ok=True)
    h.write_text("#!/bin/sh\nexit 0\n# someone else's hook\n")
    release.guard_main()
    release.unguard_main()
    assert "someone else's hook" in h.read_text()


def test_main_moved_names_what_landed(repo, monkeypatch):
    monkeypatch.chdir(repo)                  # release.main() runs from the bot folder
    head0 = sh(repo, "git", "rev-parse", "HEAD").stdout.strip()
    assert release.main_moved(head0) == ""
    commit(repo, "merged meanwhile")
    assert "merged meanwhile" in release.main_moved(head0)


def test_status_pi_caster_off_on_purpose(monkeypatch):
    monkeypatch.setattr(release, "pi_host", lambda: "u@192.0.2.1")
    monkeypatch.setattr(release, "pi_enabled", lambda u: False)
    monkeypatch.setattr(release, "mac_hub_parked", lambda: True)
    monkeypatch.setattr(release, "server_state", lambda: {"version": "1", "bot": "active"})
    monkeypatch.setattr(release, "pi", lambda *a, **k: subprocess.CompletedProcess([], 0, "1\n", ""))
    monkeypatch.setattr(release, "widget_version", lambda: "1")
    monkeypatch.setattr(release, "tv_devices", lambda: [])
    monkeypatch.setattr(release, "pending", lambda: [])
    monkeypatch.setattr(release.urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    s = release.status(quiet=True)
    assert s["Hub (Pi)"].startswith("off (the Mac casts")
