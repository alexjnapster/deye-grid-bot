"""Durable inbox for request files dropped next to state.json (by the Mac widget via the mirror, or by hand).

Each request gets an id: the JSON "id" field when the file has one (the widget sends a UUID), otherwise a hash
of name + content + modification time. A file is first renamed to <name>.processing, so a crash mid-way is
picked up again on the next start; an id that was already applied, ignored or failed is dropped, so a click
is never applied twice. The last results go into live.json "inbox" for the widget to show.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import safeio

KEEP = 300


class Inbox:
    def __init__(self, folder: Path):
        self.dir = Path(folder)
        self.file = self.dir / "inbox.json"
        d = safeio.read_json(self.file, {}) or {}
        self.items: list[dict] = [x for x in d.get("items", []) if isinstance(x, dict)][-KEEP:]
        self.duplicates = int(d.get("duplicates", 0) or 0)

    def _save(self) -> None:
        self.items = self.items[-KEEP:]
        safeio.write_json(self.file, {"items": self.items, "duplicates": self.duplicates})

    def _find(self, rid: str) -> dict | None:
        for x in reversed(self.items):
            if x.get("id") == rid:
                return x
        return None

    def take(self, name: str) -> tuple[str, str] | None:
        """Claim one request file: (id, text), or None when there is none or it is a duplicate."""
        src, proc = self.dir / name, self.dir / (name + ".processing")
        if not proc.exists():
            if not src.exists():
                return None
            try:
                os.replace(src, proc)
            except OSError:
                return None
        try:
            text = proc.read_text(errors="replace")
            mtime = proc.stat().st_mtime_ns
        except OSError:
            return None
        rid = None
        try:
            body = json.loads(text) if text.strip().startswith("{") else None
            if isinstance(body, dict) and isinstance(body.get("id"), str) and body["id"].strip():
                rid = body["id"].strip()[:64]
        except ValueError:
            pass
        rid = rid or hashlib.sha256(f"{name}\0{text}\0{mtime}".encode()).hexdigest()[:16]
        seen = self._find(rid)
        if seen and seen.get("status") != "pending":
            self.duplicates += 1
            proc.unlink(missing_ok=True)
            self._save()
            return None
        if not seen:
            self.items.append({"id": rid, "name": name, "status": "pending", "at": time.time()})
            self._save()
        return rid, text

    def done(self, rid: str, name: str, status: str, error: str | None = None) -> None:
        x = self._find(rid) or {"id": rid, "name": name}
        if x not in self.items:
            self.items.append(x)
        x.update(status=status, error=(error or None) and str(error)[:200], done_at=time.time())
        (self.dir / (name + ".processing")).unlink(missing_ok=True)
        self._save()

    def recent(self, n: int = 20) -> dict:
        return {"items": self.items[-n:], "duplicates": self.duplicates}
