"""A scan workspace: the only place a repository's code exists on a TIA server, and only while one scan runs
(docs/plans/CARDS-AND-PR-TESTING-PLAN.md 2.1). It is deleted when the scan ends - completed, failed or cancelled - and the deletion is
checked; a worker that died mid-scan leaves a directory the next sweep removes.
"""
from __future__ import annotations

import os
import shutil
import stat
import time
import uuid
from pathlib import Path
from typing import Optional

PREFIX = "scan-"


def _rmtree(path: Path):
    def _retry(func, p, _exc):                       # git's pack files are read-only (Windows refuses to delete them otherwise)
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass
    if path.exists():
        shutil.rmtree(path, onerror=_retry)


class Workspace:
    """with Workspace(base) as ws: ... ws.path is an empty directory; on exit it is removed and ws.deleted / ws.deleted_at say so."""

    def __init__(self, base, label: str = ""):
        self.base = Path(base)
        self.path = self.base / f"{PREFIX}{uuid.uuid4().hex}"
        self.label = label
        self.deleted: Optional[bool] = None
        self.deleted_at: Optional[float] = None

    def __enter__(self) -> "Workspace":
        self.base.mkdir(parents=True, exist_ok=True)
        self.path.mkdir()
        return self

    def remove(self) -> bool:
        if self.deleted:
            return True
        for _ in range(3):
            _rmtree(self.path)
            if not self.path.exists():
                break
            time.sleep(0.2)                           # a virus scanner or indexer may hold a file for a moment (Windows)
        self.deleted = not self.path.exists()
        self.deleted_at = time.time()
        return self.deleted

    def __exit__(self, *exc):
        self.remove()
        return False


def sweep(base, older_than_s: float = 3600) -> list:
    """Remove scan workspaces left by a worker that died (older than older_than_s). Returns the names removed."""
    base = Path(base)
    if not base.is_dir():
        return []
    gone, now = [], time.time()
    for p in base.iterdir():
        if p.is_dir() and p.name.startswith(PREFIX):
            try:
                if now - p.stat().st_mtime < older_than_s:
                    continue
            except OSError:
                continue
            _rmtree(p)
            if not p.exists():
                gone.append(p.name)
    return gone


def leftovers(base) -> list:
    base = Path(base)
    return sorted(p.name for p in base.iterdir() if p.is_dir() and p.name.startswith(PREFIX)) if base.is_dir() else []
