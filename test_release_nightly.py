"""release.py deploy_nightly: the server gets this release's tarball and an active timer; it never fails a release."""
import subprocess
import release


class R:
    def __init__(self, out=b"", rc=0):
        self.stdout, self.stderr, self.returncode = out, b"", rc


def setup(tmp_path, monkeypatch, answers):
    (tmp_path / "cloud").mkdir()
    for f in ("nightly.py", "deye-nightly.timer", "deye-nightly.service"):
        (tmp_path / "cloud" / f).write_text("x\n")
    monkeypatch.setattr(release, "SRC", tmp_path)
    calls, said = [], []
    def ssh(cmd, data=None, timeout=60):
        calls.append((cmd, data))
        return answers.pop(0) if answers else R()
    monkeypatch.setattr(release.mirror, "ssh", ssh)
    monkeypatch.setattr(release.mirror, "rdir", lambda: "deye-grid-bot")
    monkeypatch.setattr(release, "ok", said.append)
    monkeypatch.setattr(release, "say", said.append)
    return calls, said


def test_sends_tarball_and_enables_timer(tmp_path, monkeypatch):
    calls, said = setup(tmp_path, monkeypatch, [R(), R(b"timer=active changed=1\n")])
    release.deploy_nightly()
    assert "src.tgz" in calls[0][0] and calls[0][1][:2] == b"\x1f\x8b"     # a gzip of git archive HEAD
    assert "enable -q --now deye-nightly.timer" in calls[1][0]
    import io, tarfile                                                 # the units travel with the command
    names = tarfile.open(fileobj=io.BytesIO(calls[1][1])).getnames()
    assert sorted(names) == ["deye-nightly.service", "deye-nightly.timer"]
    assert said and said[-1].startswith("nightly: tarball sent") and "units updated" in said[-1]


def test_failure_only_warns(tmp_path, monkeypatch):
    calls, said = setup(tmp_path, monkeypatch, [R(rc=1)])
    release.deploy_nightly()
    assert len(calls) == 1 and said[-1].startswith("⚠ nightly")


def test_no_server_never_raises(tmp_path, monkeypatch):
    calls, said = setup(tmp_path, monkeypatch, [])
    def boom(*a, **k):
        raise SystemExit("No server yet")
    monkeypatch.setattr(release.mirror, "ssh", boom)
    release.deploy_nightly()
    assert said[-1].startswith("⚠ nightly")


def test_skipped_without_nightly_files(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "SRC", tmp_path)
    monkeypatch.setattr(release.mirror, "ssh", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no ssh")))
    release.deploy_nightly()
