#!/usr/bin/env python3
"""Server side: install code the Mac pushed into cloud/incoming/ (stdlib only).

Every pushed .py is compiled by the server's own Python first; if one fails, nothing is installed
and the error is printed (the Mac logs it). Changed files are swapped in atomically; the bot
notices the newer *.py, stops cleanly and systemd starts the new version (Restart=always).
A changed requirements.txt is pip-installed before the code goes in.
"""
from __future__ import annotations
import hashlib, os, shutil, subprocess, sys
from pathlib import Path

BOT = Path(__file__).resolve().parent.parent
INC = BOT / "cloud" / "incoming"


def h(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else ""


def main() -> int:
    if not INC.is_dir():
        print("nothing pushed"); return 0
    files = [p for p in INC.rglob("*") if p.is_file()]
    changed = [p for p in files if h(p) != h(BOT / p.relative_to(INC))]
    if not changed:
        print("up to date"); return 0
    for p in changed:
        if p.suffix == ".py":
            try:
                compile(p.read_bytes(), str(p.relative_to(INC)), "exec")
            except (SyntaxError, ValueError) as e:
                print(f"REFUSED: {p.relative_to(INC)} does not compile: {e}"); return 2
    req = INC / "requirements.txt"
    if req in changed:
        r = subprocess.run([str(BOT / ".venv/bin/pip"), "install", "-q", "-r", str(req)],
                           capture_output=True, text=True)
        if r.returncode:
            print("REFUSED: pip install failed:\n" + r.stdout[-2000:] + r.stderr[-2000:]); return 3
    # non-code first, .py last: the bot restarts on the .py change and must find the rest in place
    for p in sorted(changed, key=lambda x: x.suffix == ".py"):
        dst = BOT / p.relative_to(INC)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + ".deploy-tmp")
        shutil.copyfile(p, tmp)
        os.replace(tmp, dst)
    print("deployed: " + ", ".join(str(p.relative_to(INC)) for p in changed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
