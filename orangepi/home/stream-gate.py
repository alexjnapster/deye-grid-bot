#!/usr/bin/env python3
"""Forced command for the Orange Pi's SSH key on the server (authorized_keys: command="... stream-gate.py DIR").

The Pi's key may run exactly these (three read-only, two narrow uploads):
  * the down stream that `cloud/mirror.py stream` asks for:
        cd DIR && exec /usr/bin/python3 cloud/snapshot.py --stream [--full | --since JSON]
  * cloud/failover.py's probe, byte for byte (is the server bot active, how old is its live.json)
  * the standby's daily state copy: cd DIR && /usr/bin/python3 cloud/snapshot.py --state
  * the Pi's upload: cd DIR && /usr/bin/python3 cloud/snapshot.py --up-pi (tar on stdin; snapshot.py keeps only
    church.json and cams/* frames, at most 8 MB)
  * the Pi's nightly backup: cd DIR && /usr/bin/python3 cloud/snapshot.py --pi-backup (an age-encrypted file on stdin,
    at most 64 MB; the server names it; server-drive-backup.sh uploads it to Drive)
Anything else (a shell, --up, push, backup, scp) is refused. The stream's arguments are checked and handed to
execv; the two fixed commands run as constants, so nothing in a request can run a second command.
"""
from __future__ import annotations
import json, os, shlex, sys

PY = "/usr/bin/python3"
# cloud/failover.py Failover.server_bot_alive(), exactly as it sends it (DIR is fixed there too)
PROBE = ("systemctl is-active deye-grid-bot; "
         "python3 -c 'import os,time;print(int(time.time()-os.path.getmtime(\"deye-grid-bot/live.json\")))'")


def allowed(cmd: str, rdir: str) -> list[str] | None:
    """The snapshot.py arguments to run, or None if the request is not the down stream."""
    try:
        t = shlex.split(cmd)
    except ValueError:
        return None
    if t[:7] != ["cd", rdir, "&&", "exec", PY, "cloud/snapshot.py", "--stream"]:
        return None
    rest = t[7:]
    if rest in ([], ["--full"]):
        return rest
    if len(rest) == 2 and rest[0] == "--since":
        try:
            since = json.loads(rest[1])
        except ValueError:
            return None
        if isinstance(since, dict) and all(isinstance(k, str) and type(v) is int for k, v in since.items()):
            return rest
    return None


def main() -> int:
    rdir = sys.argv[1] if len(sys.argv) > 1 else "deye-grid-bot"
    cmd = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    os.chdir(os.path.expanduser("~"))
    if cmd == PROBE:
        os.execv("/bin/sh", ["/bin/sh", "-c", PROBE])
    if cmd == f"cd {rdir} && {PY} cloud/snapshot.py --state":
        os.chdir(rdir)
        os.execv(PY, [PY, "cloud/snapshot.py", "--state"])
    for flag in ("--up-pi", "--pi-backup"):
        if cmd == f"cd {rdir} && {PY} cloud/snapshot.py {flag}":
            os.chdir(rdir)
            os.execv(PY, [PY, "cloud/snapshot.py", flag])
    args = allowed(cmd, rdir)
    if args is None:
        print("orangepi-home key: only the data stream is allowed", file=sys.stderr)
        return 1
    os.chdir(os.path.join(os.path.expanduser("~"), rdir))
    os.execv(PY, [PY, "cloud/snapshot.py", "--stream", *args])


if __name__ == "__main__":
    sys.exit(main())
