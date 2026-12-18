"""pi_door.py: dedupe, filters, drop/retry, auth. Run: python3 -m pytest orangepi/doorbell/test_pi_door.py -q"""
import base64
import json
import subprocess
import sys
import tempfile
import time
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pi_door as pd  # noqa: E402

CHIME, PERSON, MOTION, CLIP = pd.ra.CHIME, pd.ra.PERSON, pd.ra.MOTION, pd.CLIP


def ev(kinds, sid="S1", ts=None, url="https://example.invalid/clip?token=SECRET"):
    ts = time.time() if ts is None else ts
    events = {}
    for k in kinds:
        e = {"eventSessionId": sid, "eventId": "E-" + k[-6:]}
        if k == CLIP:
            e["previewUrl"] = url
        events[k] = e
    return {"eventId": "top", "timestamp": ts,
            "resourceUpdate": {"name": "enterprises/x/devices/y", "events": events}}


def kinds(acts):
    return [a[0] for a in acts]


def test_one_press_one_ring_and_redelivery_dropped():
    b, now = pd.Brain(), time.time()
    assert kinds(b.feed(ev([CHIME]), now)) == ["ring"]
    assert kinds(b.feed(ev([CHIME]), now + 1)) == []                # Pub/Sub redelivery
    assert kinds(b.feed(ev([PERSON]), now + 2)) == []               # same press: belongs to the ring
    assert kinds(b.feed(ev([MOTION]), now + 2)) == []


def test_person_before_chime_never_swallows_the_ring():
    b, now = pd.Brain(), time.time()
    assert kinds(b.feed(ev([PERSON], sid="S9"), now)) == ["person"]
    assert kinds(b.feed(ev([CHIME], sid="S9"), now + 1)) == ["ring"]


def test_clip_follows_its_ring_once_and_url_never_in_card():
    b, now = pd.Brain(), time.time()
    b.feed(ev([CHIME]), now)
    a = b.feed(ev([CLIP]), now + 4)
    assert kinds(a) == ["clip"] and a[0][2].startswith("https://")
    assert "SECRET" not in json.dumps(a[0][1])
    assert kinds(b.feed(ev([CLIP]), now + 5)) == []                 # redelivered clip


def test_clip_of_unknown_session_ignored():
    assert kinds(pd.Brain().feed(ev([CLIP], sid="nobody"), time.time())) == []


def test_old_event_logged_not_sent():
    b, now = pd.Brain(), time.time()
    assert kinds(b.feed(ev([CHIME], ts=now - 600), now)) == ["log"]


def test_motion_rate_limited_and_held_under_a_ring():
    b, now = pd.Brain(), time.time()
    assert kinds(b.feed(ev([MOTION], sid="m1"), now)) == ["motion"]
    assert kinds(b.feed(ev([MOTION], sid="m2", ts=now + 60), now + 60)) == ["log"]   # 10-min gap per kind
    t = now + pd.QUIET_GAP + 1
    assert kinds(b.feed(ev([MOTION], sid="m3", ts=t), t)) == ["motion"]
    b.feed(ev([CHIME], sid="r", ts=now + 1000), now + 1000)
    assert kinds(b.feed(ev([PERSON], sid="p", ts=now + 1010), now + 1010)) == ["log"]   # a ring card is up


def test_dedupe_survives_a_restart(tmp_path):
    f, now = tmp_path / "brain.json", time.time()
    pd.Brain(f).feed(ev([CHIME], sid="R"), now)
    assert kinds(pd.Brain(f).feed(ev([CHIME], sid="R"), now + 3)) == []


def test_bad_and_trait_messages_ignored():
    b = pd.Brain()
    assert b.feed({"resourceUpdate": {"traits": {"x": 1}}}, time.time()) == []
    assert b.feed({"nope": 1}, time.time()) == []


# ---- uploads: drop, retry, newest wins, images before json ----
def test_uploader_retries_and_keeps_newest():
    calls, fail = [], [True]

    def send(up):
        calls.append(list(up))
        if fail[0]:
            raise RuntimeError("ssh: network down")
    u = pd.Uploader(send=send)
    u.put({"cams/door.json": b'{"id":"a"}', "cams/door.jpg": b"\xff\xd8a"})
    assert u.step() is False and u.fails == 1
    u.put({"cams/door.json": b'{"id":"b"}'})                        # a newer card while offline
    fail[0] = False
    assert u.step() is True and u.fails == 0
    assert calls[-1] == ["cams/door.jpg", "cams/door.json"]           # json last: never names a missing image
    assert u.pending == {}


def test_backoff_capped_with_jitter():
    assert pd.backoff(1) <= 1.2 and pd.backoff(30, 60) <= 72 and pd.backoff(30, 60) >= 48


# ---- auth + Pub/Sub over REST ----
@pytest.fixture
def sa(tmp_path):
    key = tmp_path / "k.pem"
    subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"], check=True, capture_output=True)
    f = tmp_path / "sa.json"
    f.write_text(json.dumps({"client_email": "x@y.iam.gserviceaccount.com", "token_uri": "https://oauth2.invalid/token",
                             "private_key": key.read_text()}))
    return f, key


class Resp:
    def __init__(self, body):
        self.body = json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, *a):
        return self.body


def test_jwt_signed_by_openssl_verifies(sa, tmp_path):
    f, key = sa
    t = pd.Token(f, tmp_path)
    jwt, uri = t.jwt(time.time())
    head, claims, sig = jwt.split(".")
    pub = tmp_path / "pub.pem"
    subprocess.run(["openssl", "rsa", "-in", str(key), "-pubout", "-out", str(pub)], check=True, capture_output=True)
    sigf = tmp_path / "sig"
    sigf.write_bytes(base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4)))
    r = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(pub), "-signature", str(sigf)],
                       input=f"{head}.{claims}".encode(), capture_output=True)
    assert r.returncode == 0 and uri.endswith("/token")
    assert oct((tmp_path / ".door-sa.pem").stat().st_mode & 0o777) == "0o600"


def test_token_cached_then_refreshed(sa, tmp_path):
    n = []

    def opener(req, timeout):
        n.append(1)
        return Resp({"access_token": f"T{len(n)}", "expires_in": 3600})
    t = pd.Token(sa[0], tmp_path, opener)
    now = time.time()
    assert t.get(now) == "T1" and t.get(now + 60) == "T1" and t.get(now + 3400) == "T2"


def test_401_drops_token_and_pull_timeout_is_empty(sa, tmp_path):
    t = pd.Token(sa[0], tmp_path, lambda r, timeout: Resp({"access_token": "T", "expires_in": 3600}))

    def opener(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "no", {}, None)
    ps = pd.PubSub(t, "projects/p/subscriptions/s", opener)
    with pytest.raises(RuntimeError):
        ps.pull()
    assert t.value == ""

    def slow(req, timeout):
        raise TimeoutError()
    assert pd.PubSub(t, "projects/p/subscriptions/s", slow).pull() == []


# ---- the service loop ----
class FakePS:
    sub = "projects/p/subscriptions/s"

    def __init__(self, batches):
        self.batches, self.acked = list(batches), []

    def pull(self):
        b = self.batches.pop(0)
        if isinstance(b, Exception):
            raise b
        return b

    def ack(self, ids):
        self.acked += ids


class FakeUp:
    def __init__(self):
        self.puts = []

    def put(self, files):
        self.puts.append(files)


class FakeMq:
    def __init__(self):
        self.sent = []

    def send(self, m):
        self.sent.append(m)


class Lan:
    def __init__(self, up=True):
        self.up = up

    def present(self):
        return self.up


def msg(e, ack):
    return {"ackId": ack, "message": {"data": base64.b64encode(json.dumps(e).encode()).decode()}}


def door(tmp_path, batches, lan=None, clip=None):
    d = pd.Door(FakePS(batches), FakeUp(), FakeMq(), lan or Lan(), run=tmp_path, logdir=tmp_path / "log",
                clip_fetch=clip or (lambda url: (b"\xff\xd8jpg", b"\0\0\0\x18ftypmp4")))
    return d


def test_ring_end_to_end_one_card_then_photo(tmp_path, monkeypatch):
    monkeypatch.setattr(pd, "UPLOAD", True)
    d = door(tmp_path, [[msg(ev([CHIME]), "a1"), msg(ev([CHIME]), "a2")], [msg(ev([CLIP]), "a3")]])
    d.loop_once()
    cards = [p for p in d.up.puts if "cams/door.json" in p]
    assert len(cards) == 1 and json.loads(cards[0]["cams/door.json"])["kind"] == "ring"
    assert d.ps.acked == ["a1", "a2"]                                   # ack after writing, redelivery too
    assert {"home/door/ring"} <= set(k for m in d.mq.sent for k in m)
    d.loop_once()
    last = d.up.puts[-1]
    assert list(last)[-1] == "cams/door.json" and "cams/door.jpg" in last and "cams/door.mp4" in last
    assert json.loads(last["cams/door.json"])["snap"] > 0
    assert (tmp_path / "door.jpg").read_bytes().startswith(b"\xff\xd8")
    assert len((tmp_path / "log").glob("*.jsonl").__next__().read_text().splitlines()) == 1


def test_pull_failure_backs_off_and_marks_sdm(tmp_path, monkeypatch):
    slept = []
    monkeypatch.setattr(pd.time, "sleep", lambda s: slept.append(s))
    d = door(tmp_path, [RuntimeError("pubsub pull HTTP 503"), []])
    d.loop_once()
    assert slept and d.fails == 1 and d.health.sdm_lost
    d.loop_once()
    assert d.fails == 0 and d.health.sdm_lost is None


def test_bad_message_still_acked(tmp_path):
    d = door(tmp_path, [[{"ackId": "z", "message": {"data": "!!notbase64"}}]])
    d.loop_once()
    assert d.ps.acked == ["z"]


def test_wifi_offline_only_after_ten_minutes_once(tmp_path, monkeypatch):
    monkeypatch.setattr(pd, "UPLOAD", True)
    lan = Lan(False)
    d = door(tmp_path, [])
    d.lanw = lan
    t0 = time.time()
    d.tick_health(t0)
    st = json.loads((tmp_path / "door_state.json").read_text())
    assert st["lan"] is False and st["lan_off_since"] is None and st["battery"] is None
    d._lan_next = 0
    d.tick_health(t0 + pd.OFFLINE_AFTER + 5)
    st = json.loads((tmp_path / "door_state.json").read_text())
    assert st["lan_off_since"] and st["lan_off_since"] <= t0 + 1
    n = len(d.up.puts)
    d.tick_health(t0 + pd.OFFLINE_AFTER + 30)                           # no change: no upload
    assert len(d.up.puts) == n


def test_lanwatch_falls_back_to_the_mac_in_arp():
    def runner(cmd, **kw):
        class R:
            returncode = 1
            stdout = b""
        if cmd[0] == "ip":
            R.stdout = b"192.168.86.55 dev end0 lladdr 38:86:f7:8e:2a:bb STALE\n"
            R.returncode = 0
        return R
    w = pd.LanWatch("door.lan", "38:86:f7:8e:2a:bb", runner)
    assert w.present() is True and w.ip == "192.168.86.55"
    assert pd.LanWatch("door.lan", "aa:bb:cc:dd:ee:ff", runner).present() is False
