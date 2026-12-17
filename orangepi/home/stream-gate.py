#!/usr/bin/env python3
"""Forced command for the Orange Pi's SSH key on the server (authorized_keys: command="... stream-gate.py DIR").

The Pi's key may run exactly one thing: the read-only down stream that `cloud/mirror.py stream` asks for,
    cd DIR && exec /usr/bin/python3 cloud/snapshot.py --stream [--full | --since JSON]
Anything else (a shell, --up, push, backup, scp) is refused. No shell is involved: the arguments are checked
and handed to execv, so nothing in the request can run a second command.
"""
from __future__ import annotations
import json, os, shlex, sys

PY = "/usr/bin/python3"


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
    args = allowed(os.environ.get("SSH_ORIGINAL_COMMAND", ""), rdir)
    if args is None:
        print("orangepi-home key: only the data stream is allowed", file=sys.stderr)
        return 1
    os.chdir(os.path.join(os.path.expanduser("~"), rdir))
    os.execv(PY, [PY, "cloud/snapshot.py", "--stream", *args])


if __name__ == "__main__":
    sys.exit(main())
