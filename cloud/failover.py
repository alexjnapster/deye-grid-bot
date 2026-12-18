#!/usr/bin/env python3
"""Mac standby for the server bot (stdlib only; mirror.py calls tick() every few seconds).

One bot at a time (user 2026-12-14: «automatic failover»). Telegram allows ONE poller per token,
so the rules are built around never having two:

  take over   only when ALL hold for TAKEOVER_S (3 min): no frame from the server stream, the
              server's HTTPS page does not answer, an SSH probe fails, AND the Mac itself reaches
              api.telegram.org (so a home-internet drop never starts a second copy).
  run         .venv/bin/python bot.py with DEYE_FAILOVER=1: alerts only, no inverter writes,
              no Mini App, no widget requests (they wait for the server).
  step aside  at once when an SSH probe shows the server bot active with a fresh live.json, or
              when the standby bot sees Telegram's 409 Conflict twice (the server is polling
              again: the bot stops itself). Then a 10-minute pause before it may take over again.

Several standbys (orangepi/home): `peer` says another standby is healthy and goes first (the Orange Pi, which
stays up on the inverter's backup power); this one then never takes over. `announce(True/False)` tells that peer
while this one leads, so the peer waits instead of starting a second copy.

State: .cloud-mirror/failover.json  {"leading": bool, "since", "pid", "last_yield", "events": [...]}
Turn off: create .no-failover in the bot folder.
"""
from __future__ import annotations
import json, os, signal, socket, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
BOT = HERE.parent
STATE = BOT / ".cloud-mirror"
FILE = STATE / "failover.json"
OFF = BOT / ".no-failover"
TAKEOVER_S = 180          # server silent this long (and every check fails) before the Mac takes over
PROBE_EVERY = 30          # while leading: how often to ask the server whether its bot is back
PAUSE_AFTER_YIELD = 600   # after stepping aside, don't take over again for 10 min
FRESH_S = 240             # server live.json younger than this = its bot is alive


def _log(*a) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), "failover:", *a, flush=True)


def tcp_ok(host: str, port: int = 443, timeout: float = 5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class Failover:
    def __init__(self, ssh_run=None, web_host: str | None = None, python: str | None = None,
                 now=time.time, tcp=tcp_ok, peer=None, announce=None):
        self.ssh_run = ssh_run                    # callable(remote_cmd, timeout) -> CompletedProcess
        self.web_host = web_host
        self.python = python or str(BOT / ".venv" / "bin" / "python")
        self.now = now
        self.tcp = tcp
        self.peer = peer                          # callable() -> bool: a standby that goes first is healthy
        self.announce = announce                  # callable(leading: bool): tell that standby we lead / stopped
        self.proc: subprocess.Popen | None = None
        self.silent_since: float | None = None
        self.last_probe = 0.0
        self.st = self._load()

    # -- state ---------------------------------------------------------------------------------
    def _load(self) -> dict:
        try:
            return json.loads(FILE.read_text())
        except (OSError, ValueError):
            return {"leading": False, "events": []}

    def _save(self) -> None:
        STATE.mkdir(exist_ok=True)
        tmp = FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.st))
        os.replace(tmp, FILE)

    def _event(self, what: str, why: str) -> None:
        self.st.setdefault("events", []).append({"at": self.now(), "what": what, "why": why})
        self.st["events"] = self.st["events"][-50:]
        _log(what, "-", why)

    # -- checks ----------------------------------------------------------------------------------
    def server_bot_alive(self) -> bool | None:
        """True: the server bot runs and writes live.json. False: the server answers but its bot is
        down. None: the server can't be reached."""
        if not self.ssh_run:
            return None
        try:
            r = self.ssh_run("systemctl is-active deye-grid-bot; "
                             "python3 -c 'import os,time;print(int(time.time()-os.path.getmtime(\"deye-grid-bot/live.json\")))'",
                             20)
        except Exception:
            return None
        if r.returncode not in (0, 3):       # 3 = systemctl "inactive"
            out = (r.stdout or b"").decode(errors="replace")
            if "active" not in out:
                return None
        lines = (r.stdout or b"").decode(errors="replace").split()
        active = bool(lines) and lines[0] == "active"
        try:
            age = int(lines[1])
        except (IndexError, ValueError):
            age = 10 ** 9
        return active and age < FRESH_S

    def mac_online(self) -> bool:
        return self.tcp("api.telegram.org", 443)

    def server_web_up(self) -> bool:
        return bool(self.web_host) and self.tcp(self.web_host, 443)

    def peer_first(self) -> bool:
        try:
            return bool(self.peer and self.peer())
        except Exception:
            return False

    def _announce(self, leading: bool) -> None:
        if self.announce:
            try:
                self.announce(leading)
            except Exception as e:
                _log("announce:", e)

    # -- the bot process -----------------------------------------------------------------------------
    def _running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start_bot(self, why: str) -> None:
        env = dict(os.environ, DEYE_FAILOVER="1")
        (BOT / "failover_yield.json").unlink(missing_ok=True)
        log = open(BOT / "failover-bot.log", "ab")
        self.proc = subprocess.Popen([self.python, str(BOT / "bot.py")], cwd=str(BOT), env=env,
                                     stdout=log, stderr=log, start_new_session=True)
        self.st.update(leading=True, since=self.now(), pid=self.proc.pid)
        self._event("took over", why)
        self._save()
        self._announce(True)

    def stop_bot(self, why: str) -> None:
        if self._running():
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(timeout=20)
            except Exception:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except Exception:
                    pass
        self.proc = None
        self.st.update(leading=False, pid=None, last_yield=self.now())
        self.silent_since = None
        self._event("stepped aside", why)
        self._save()
        self._announce(False)

    # -- the one call mirror.py makes ----------------------------------------------------------------
    def tick(self, stream_online: bool) -> str:
        now = self.now()
        if OFF.exists():
            if self.st.get("leading") or self._running():
                self.stop_bot(".no-failover is set")
            return "off"
        if self.st.get("leading") or self._running():
            if not self._running():
                yielded = (BOT / "failover_yield.json").exists()
                self.stop_bot("Telegram says the server bot is polling (409)" if yielded else "standby bot exited")
                return "standby"
            if now - self.last_probe >= PROBE_EVERY:
                self.last_probe = now
                if self.server_bot_alive():
                    self.stop_bot("the server bot is back")
                    return "standby"
                self._announce(True)               # keep the peer's "someone leads" mark fresh
            return "leading"
        # standby: count how long the server has been silent
        if stream_online:
            self.silent_since = None
            return "standby"
        self.silent_since = self.silent_since or now
        if now - self.silent_since < TAKEOVER_S:
            return "watching"
        if now - (self.st.get("last_yield") or 0) < PAUSE_AFTER_YIELD:
            return "paused"
        if now - self.last_probe < PROBE_EVERY:
            return "watching"
        self.last_probe = now
        if not self.mac_online():
            return "home offline"                 # our own internet is down: a second copy can't help
        if self.server_web_up():
            return "watching"                     # the server answers on the web: only the link is down
        alive = self.server_bot_alive()
        if alive:
            return "watching"
        if alive is False:
            # the server answers but its bot is down: its own health timer restarts it; wait for that
            # unless it stays down for another TAKEOVER_S
            if now - self.silent_since < 2 * TAKEOVER_S:
                return "watching"
        if self.peer_first():
            return "peer standby"                 # the Pi covers it: never a second copy
        self.start_bot(f"server silent for {int(now - self.silent_since)} s"
                       + (" (unreachable)" if alive is None else " (bot down)"))
        return "leading"


if __name__ == "__main__":
    st = Failover()._load()
    print(json.dumps(st, indent=1))
    sys.exit(0)
