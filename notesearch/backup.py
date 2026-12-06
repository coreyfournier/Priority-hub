"""Nightly copies of a service's SQLite databases, safe to back up while the service runs.

A plain file copy of a database that is being written can be unusable, so each database is copied with SQLite's
backup API (a consistent snapshot) into <data>/backups/<name>-<YYYY-MM-DD>.db, then renamed into place. The newest
`keep` copies of each database are kept. Backup tools (Hyper Backup, Snapshot Replication) then pick up the backups
folder like any other files.

Schedule: once a day at BACKUP_HOUR (local time, default 3), and at start-up when the newest copy is over a day old.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

log = logging.getLogger("notesearch.backup")


def backup_db(src: Path, dest_dir: Path, keep: int, when: datetime | None = None) -> Path:
    """One consistent copy of src in dest_dir, named by date; older copies beyond `keep` are removed."""
    when = when or datetime.now()
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{src.stem}-{when:%Y-%m-%d}.db"
    tmp = dest.with_suffix(".db.partial")
    tmp.unlink(missing_ok=True)
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    try:
        target = sqlite3.connect(tmp)
        try:
            source.backup(target)  # one pass: in WAL mode the copy reads a snapshot and writers carry on
        finally:
            target.close()
    finally:
        source.close()
    os.replace(tmp, dest)
    for old in sorted(dest_dir.glob(f"{src.stem}-????-??-??.db"))[:-keep]:
        old.unlink(missing_ok=True)
    return dest


def newest(dest_dir: Path, stem: str) -> float | None:
    copies = sorted(dest_dir.glob(f"{stem}-????-??-??.db"))
    return copies[-1].stat().st_mtime if copies else None


def run_all(dbs: dict[Path, int], dest_dir: Path) -> dict:
    """Back up each database (path -> copies to keep). Returns {name: path or error}."""
    out = {}
    for src, keep in dbs.items():
        if not src.exists():
            continue
        started = time.time()
        try:
            dest = backup_db(src, dest_dir, keep)
            out[src.name] = str(dest)
            log.info("backed up %s to %s in %.1fs", src.name, dest.name, time.time() - started)
        except Exception as e:  # a failed copy must not stop the service; the next night tries again
            out[src.name] = f"failed: {e}"
            log.exception("backing up %s failed", src.name)
    return out


def schedule(dbs: dict[Path, int], dest_dir: Path, hour: int | None = None) -> threading.Thread:
    """Start the daily backup thread (and catch up at start-up when the newest copy is over a day old)."""
    hour = int(os.environ.get("BACKUP_HOUR", "3")) if hour is None else hour

    def loop():
        stale = [p for p in dbs if p.exists() and (newest(dest_dir, p.stem) or 0) < time.time() - 86400]
        if stale:
            time.sleep(60)  # let the service finish starting first
            run_all({p: dbs[p] for p in stale}, dest_dir)
        while True:
            now = datetime.now()
            nxt = now.replace(hour=hour, minute=0, second=0, microsecond=0)
            if nxt <= now:
                nxt += timedelta(days=1)
            time.sleep((nxt - now).total_seconds())
            run_all(dbs, dest_dir)

    t = threading.Thread(target=loop, name="backup", daemon=True)
    t.start()
    return t


def status(dest_dir: Path) -> dict:
    """The backups folder at a glance: number of copies, total size, newest copy and when."""
    copies = sorted(dest_dir.glob("*-????-??-??.db"), key=lambda p: p.stat().st_mtime) if dest_dir.exists() else []
    return {"folder": str(dest_dir), "copies": len(copies), "bytes": sum(p.stat().st_size for p in copies),
            "newest": copies[-1].name if copies else None, "newest_at": copies[-1].stat().st_mtime if copies else None}
