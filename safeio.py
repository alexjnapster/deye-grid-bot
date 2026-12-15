"""Crash-safe file writes: write a temp file next to the target, then rename it over.
A reader (menu bar, Mini App, Nest Hub) sees either the old file or the new one, never half."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def write_text(path, text: str, durable: bool = False) -> None:
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            if durable:          # survives a power cut, not only a crash
                f.flush()
                os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_json(path, obj, durable: bool = False, **kw) -> None:
    kw.setdefault("ensure_ascii", False)
    write_text(path, json.dumps(obj, **kw), durable)


def read_json(path, default=None):
    """The file's JSON, or default if it is missing or damaged."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
