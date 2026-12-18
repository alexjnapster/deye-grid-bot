#!/usr/bin/env python3
"""Nightly stress test on a copy (Mac, launchd com.deye-nightly at 03:10). Never touches the real inverter, the
server or the bot: it exports the last release (git HEAD) to a scratch folder without .env or state, and runs
every test there, the slow stress/soak tests and the failure drills included (Deye answering garbage or hanging,
network chaos, a long soak for memory leaks, damaged files, the server going quiet, everything down at once).

    python3 cloud/nightly.py            run now
    python3 cloud/nightly.py install    every night at 03:10
    python3 cloud/nightly.py uninstall

Result in nightly.json (the status page shows it). Telegram only when a test fails that passed the night before.

On the server (2026-12-18, freeing the Mac): deye-nightly.timer (cloud/deye-nightly.service, MemoryMax 220M, low
CPU priority) runs it at 03:10 from the release's own copy, NIGHTLY_SRC=~/deye-nightly/src.tgz (the server has no
git and no tests; `python3 cloud/nightly.py bundle FILE` makes that tarball on the Mac, release.sh copies it), with
NIGHTLY_SKIP=test_stress.py: measured there, every other file peaks at <=185 MB, while test_stress took 11+ min of
a whole core on the free server and was stopped. test_stress runs on the Mac once a week instead:
    python3 cloud/nightly.py install-weekly-stress     Sundays 03:10, NIGHTLY_ONLY=test_stress.py -> nightly-stress.json
"""
from __future__ import annotations
import json, os, plistlib, re, shlex, shutil, subprocess, sys, tempfile, time, urllib.parse, urllib.request
from pathlib import Path

BOT = Path(__file__).resolve().parent.parent
OUT = Path(os.environ["NIGHTLY_OUT"]) if os.environ.get("NIGHTLY_OUT") else BOT / "nightly.json"
LABEL = "com.deye-nightly"
PLIST = Path.home() / f"Library/LaunchAgents/{LABEL}.plist"
PY = str(BOT / ".venv/bin/python")


def telegram(text: str) -> None:
    try:
        e = dict(l.split("=", 1) for l in (BOT / ".env").read_text().splitlines() if "=" in l and not l.startswith("#"))
        tok = e.get("TELEGRAM_BOT_TOKEN", "").strip().strip("'\"")
        chat = e.get("ALLOWED_CHAT_IDS", "").strip().strip("'\"").split(",")[0].strip()
        if tok and chat:
            data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_notification": "true"}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data, timeout=15).read()
    except Exception:
        pass


def pick_tests(names: list[str]) -> list[str]:
    """NIGHTLY_ONLY (comma list) runs just those; NIGHTLY_SKIP leaves those out."""
    only = {n.strip() for n in os.environ.get("NIGHTLY_ONLY", "").split(",") if n.strip()}
    skip = {n.strip() for n in os.environ.get("NIGHTLY_SKIP", "").split(",") if n.strip()}
    return [n for n in names if (not only or n in only) and n not in skip]


def bundle(out: str) -> None:
    """The release's code + tests as one tarball for the server's nightly run (no .env: git has none)."""
    subprocess.run(f"git -C {BOT} archive HEAD | gzip -9 > {shlex.quote(out)}", shell=True, check=True)


def run_all() -> dict:
    t0 = time.time()
    tmp = Path(tempfile.mkdtemp(prefix="deye-nightly-"))
    try:
        src = os.environ.get("NIGHTLY_SRC")     # the server: the release's tarball (no git there)
        if src:
            subprocess.run(["tar", "-xzf", os.path.expanduser(src), "-C", str(tmp)], check=True)
        else:
            subprocess.run(f"git -C {BOT} archive HEAD | tar -x -C {tmp}", shell=True, check=True)
        version = (tmp / "VERSION").read_text().strip() if (tmp / "VERSION").exists() else "?"
        # no secrets in the copy: settings that would reach real services are blanked
        env = {k: v for k, v in os.environ.items() if not k.startswith(("DEYE_", "TELEGRAM_", "ECOFLOW_", "ANKER_"))}
        env.update(MPLBACKEND="Agg", HOME=str(tmp / "home"))
        (tmp / "home").mkdir()
        results, failed = {}, []
        for t in pick_tests(sorted(p.name for p in tmp.glob("test_*.py"))):
            r = subprocess.run([PY, "-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider", t], cwd=tmp, env=env,
                               capture_output=True, text=True, timeout=3600)
            out = r.stdout + r.stderr
            summ = ([l for l in out.splitlines() if re.search(r"\d+ (passed|failed|error)", l)] or ["?"])[-1].strip("= ")
            results[t] = summ
            failed += re.findall(r"^(?:FAILED|ERROR) (\S+)", out, re.M)
            if r.returncode not in (0, 1) and not failed:
                failed.append(f"{t} (could not run: rc {r.returncode})")
        return {"at": t0, "took_s": round(time.time() - t0), "version": version, "ok": not failed,
                "results": results, "failed": sorted(set(failed))}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv: list[str]) -> None:
    if argv[:1] == ["install"]:
        PLIST.write_bytes(plistlib.dumps({
            "Label": LABEL, "ProgramArguments": ["/usr/bin/python3", "-I", str(Path(__file__).resolve())],
            "WorkingDirectory": str(BOT), "StartCalendarInterval": {"Hour": 3, "Minute": 10}, "LowPriorityIO": True,
            "Nice": 10, "StandardOutPath": str(BOT / "nightly.log"), "StandardErrorPath": str(BOT / "nightly.log")}))
        uid = os.getuid()
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], capture_output=True)
        subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(PLIST)], check=True)
        print("nightly stress test: every night at 03:10")
        return
    if argv[:1] == ["bundle"] and len(argv) == 2:
        bundle(argv[1])
        return
    if argv[:1] == ["install-weekly-stress"]:     # the Mac, once the server runs the nightly
        PLIST.write_bytes(plistlib.dumps({
            "Label": LABEL, "ProgramArguments": ["/usr/bin/python3", "-I", str(Path(__file__).resolve())],
            "EnvironmentVariables": {"NIGHTLY_ONLY": "test_stress.py", "NIGHTLY_OUT": str(BOT / "nightly-stress.json")},
            "WorkingDirectory": str(BOT), "StartCalendarInterval": {"Weekday": 0, "Hour": 3, "Minute": 10},
            "LowPriorityIO": True, "Nice": 10,
            "StandardOutPath": str(BOT / "nightly.log"), "StandardErrorPath": str(BOT / "nightly.log")}))
        uid = os.getuid()
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], capture_output=True)
        subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(PLIST)], check=True)
        print("stress test on this Mac: Sundays at 03:10 (the server runs the rest every night)")
        return
    if argv[:1] == ["uninstall"]:
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
        PLIST.unlink(missing_ok=True)
        print("nightly stress test removed")
        return
    before = {}
    try:
        before = json.loads(OUT.read_text())
    except (OSError, ValueError):
        pass
    res = run_all()
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1))
    print(json.dumps(res, ensure_ascii=False, indent=1))
    new = sorted(set(res["failed"]) - set(before.get("failed") or []))
    if new:
        telegram(f"🧪 Нічний стрес-тест ({res['version']}) знайшов нову слабку ланку:\n" + "\n".join(new[:8])
                 + "\nРеліз із цією помилкою не пройде, поки її не виправлять.")


if __name__ == "__main__":
    main(sys.argv[1:])
