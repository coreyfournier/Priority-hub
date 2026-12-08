"""Nightly copies of a service's SQLite databases, safe to back up while the service runs.

A plain file copy of a database that is being written can be unusable, so each database is copied with SQLite's
backup API (a consistent snapshot) into <data>/backups/<name>-nightly.db, replaced in place each night. The name never
changes, so a backup tool (Hyper Backup, Snapshot Replication) keeps the history as versions of one file rather than
collecting a new file every day. Dated copies from earlier versions (<name>-YYYY-MM-DD.db), and copies of databases no
longer backed up (`retire`), are removed.

Schedule: once a day at BACKUP_HOUR (local time, default 3), and at start-up when the copy is over a day old.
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


def copy_name(stem: str) -> str:
    return f"{stem}-nightly.db"


def _dated(dest_dir: Path, stem: str) -> list[Path]:
    return sorted(dest_dir.glob(f"{stem}-????-??-??.db"))


def backup_db(src: Path, dest_dir: Path) -> Path:
    """One consistent copy of src as dest_dir/<stem>-nightly.db (replacing the last one); dated copies go."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / copy_name(src.stem)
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
    for old in _dated(dest_dir, src.stem):
        old.unlink(missing_ok=True)
    return dest


def retire(dest_dir: Path, stems) -> list[str]:
    """Remove the copies of databases that are no longer backed up (e.g. one that is rebuilt anyway)."""
    gone = []
    for stem in stems:
        for old in [*_dated(dest_dir, stem), dest_dir / copy_name(stem)]:
            if old.exists():
                old.unlink()
                gone.append(old.name)
    if gone:
        log.info("removed copies no longer kept: %s", ", ".join(gone))
    return gone


def newest(dest_dir: Path, stem: str) -> float | None:
    copy = dest_dir / copy_name(stem)
    return copy.stat().st_mtime if copy.exists() else None


def run_all(dbs, dest_dir: Path) -> dict:
    """Back up each database. Returns {name: path or error}."""
    out = {}
    for src in dbs:
        if not src.exists():
            continue
        started = time.time()
        try:
            dest = backup_db(src, dest_dir)
            out[src.name] = str(dest)
            log.info("backed up %s to %s in %.1fs", src.name, dest.name, time.time() - started)
        except Exception as e:  # a failed copy must not stop the service; the next night tries again
            out[src.name] = f"failed: {e}"
            log.exception("backing up %s failed", src.name)
    return out


def schedule(dbs, dest_dir: Path, hour: int | None = None, retired=()) -> threading.Thread:
    """Start the daily backup thread (and catch up at start-up when a copy is over a day old). retired: names of
    databases whose old copies are removed."""
    hour = int(os.environ.get("BACKUP_HOUR", "3")) if hour is None else hour
    dbs = list(dbs)

    def loop():
        try:
            retire(dest_dir, retired)
        except Exception:
            log.exception("removing retired copies failed")
        stale = [p for p in dbs if p.exists() and (newest(dest_dir, p.stem) or 0) < time.time() - 86400]
        if stale:
            time.sleep(60)  # let the service finish starting first
            run_all(stale, dest_dir)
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
    copies = sorted([*dest_dir.glob("*-nightly.db"), *dest_dir.glob("*-????-??-??.db")],
                    key=lambda p: p.stat().st_mtime) if dest_dir.exists() else []
    return {"folder": str(dest_dir), "copies": len(copies), "bytes": sum(p.stat().st_size for p in copies),
            "newest": copies[-1].name if copies else None, "newest_at": copies[-1].stat().st_mtime if copies else None}
