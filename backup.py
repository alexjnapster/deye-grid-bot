"""Nightly backup of the bot's settings, state and history, with a few days kept.

    python3 backup.py                 make a backup now (the bot also runs this every night)
    python3 backup.py --list          show the backups
    bash restore.sh [YYYY-MM-DD]      put one back (stops the services, restores, starts them)

Backups go to backups/<date>/ in this folder: history.db (a consistent SQLite copy made while the
bot runs), every *.json state file, the Hub and TV setup files, and the launchd plists.
.env and token files hold secrets: they are copied only into this local folder (mode 600) and
never into the optional off-Mac copy (BACKUP_MIRROR, e.g. a folder in iCloud Drive)."""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
KEEP = int(os.getenv("BACKUP_KEEP_DAYS", "7") or 7)
SECRET_NAMES = {".env", "hub_token.txt"}
SKIP_JSON = {"live.json", "dashboard.json", "stations.json"}       # rebuilt within a minute: not worth keeping
SETUP_GLOBS = ["*.json", "*.txt", "*.sh", "*.toml", "*.html", "*.py", "*.md"]
PLISTS = Path.home() / "Library" / "LaunchAgents"


def _is_secret(p: Path) -> bool:
    return p.name in SECRET_NAMES or p.name.startswith(".env") or "token" in p.name.lower() or "secret" in p.name.lower()


def backup(root: Path = HERE, dest_root: Path | None = None, mirror: str | None = None, keep: int = KEEP) -> Path:
    dest_root = dest_root or root / "backups"
    day = datetime.now().strftime("%Y-%m-%d")
    dest = dest_root / day
    tmp = dest_root / f".{day}.partial"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    os.chmod(dest_root, 0o700)
    # history: SQLite's online backup gives a consistent copy even while the bot writes (WAL)
    db = root / "history.db"
    if db.exists():
        src = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        out = sqlite3.connect(tmp / "history.db")
        with out:
            src.backup(out)
        src.close()
        out.close()
    files = set()
    for g in SETUP_GLOBS:
        files.update(p for p in root.glob(g) if p.is_file())
    files.update(p for p in root.glob(".env*") if p.is_file() and p.name != ".env.example")
    for p in sorted(files):
        if p.name in SKIP_JSON or p.name.endswith(".tmp"):
            continue
        shutil.copy2(p, tmp / p.name)
        if _is_secret(p):
            os.chmod(tmp / p.name, 0o600)
    hub = root / "hub"
    if hub.is_dir():
        shutil.copytree(hub, tmp / "hub", ignore=shutil.ignore_patterns("*.log", "__pycache__", "*.jpg", "*.png"))
    if PLISTS.is_dir():
        (tmp / "LaunchAgents").mkdir(exist_ok=True)
        for p in PLISTS.glob("com.deye*.plist"):
            shutil.copy2(p, tmp / "LaunchAgents" / p.name)
    (tmp / "BACKUP.txt").write_text(f"made {datetime.now().isoformat(timespec='seconds')} from {root}\n")
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)
    # rotation: keep the newest `keep` days
    days = sorted(p for p in dest_root.iterdir() if p.is_dir() and p.name.startswith("20"))
    for old in days[:-keep]:
        shutil.rmtree(old, ignore_errors=True)
    if mirror:
        m = Path(os.path.expanduser(mirror)) / day
        shutil.rmtree(m, ignore_errors=True)
        shutil.copytree(dest, m, ignore=lambda d, names: [n for n in names if _is_secret(Path(n))])
        mdays = sorted(p for p in m.parent.iterdir() if p.is_dir() and p.name.startswith("20"))
        for old in mdays[:-keep]:
            shutil.rmtree(old, ignore_errors=True)
    return dest


if __name__ == "__main__":
    if "--list" in sys.argv:
        for p in sorted((HERE / "backups").glob("20*")):
            size = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
            print(f"{p.name}  {size / 1e6:.1f} MB")
        sys.exit(0)
    t = time.time()
    d = backup(mirror=os.getenv("BACKUP_MIRROR") or None)
    print(f"Backup done in {time.time() - t:.1f}s: {d}")
