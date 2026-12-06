"""Storage use, measured on demand: each service reports the folders it owns.

For every SQLite database in a folder: the file and its working files (-wal, -shm), and per table the row count and the
space it uses (from SQLite's dbstat, when available). Databases are opened read-only, in the background, one
measurement at a time, and a result is reused for 10 minutes or until the file changes, so measuring never blocks or
slows the services. Old snapshots are counted in their folder's size but not opened.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path

CACHE_SECONDS = 600
_lock = threading.Lock()
_cache: dict[str, tuple[tuple, float, dict]] = {}  # db path -> (file signature, measured at, result)
_last: dict[tuple, dict] = {}                       # folders -> the last measurement of them


def _size(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return 0


def folder_size(root: Path) -> tuple[int, int]:
    """(bytes, files) under a folder, without following links."""
    total = files = 0
    for dirpath, _, names in os.walk(root, followlinks=False):
        for n in names:
            total += _size(Path(dirpath) / n)
            files += 1
    return total, files


def _current_snapshot(db: Path) -> bool:
    """True unless the database is in an older snapshot (snapshots/<id>/… next to a CURRENT file naming another id)."""
    parts = db.parts
    if "snapshots" not in parts:
        return True
    i = len(parts) - 1 - parts[::-1].index("snapshots")
    if i + 1 >= len(parts):
        return True
    current = Path(*parts[:i]) / "CURRENT"
    try:
        return current.read_text().strip() == parts[i + 1]
    except OSError:
        return True


def db_stats(path: Path) -> dict:
    """One database: sizes and, per table, rows and bytes. Read-only; cached until the file changes."""
    sig = (_size(path), _size(Path(f"{path}-wal")), int(path.stat().st_mtime) if path.exists() else 0)
    hit = _cache.get(str(path))
    if hit and hit[0] == sig and time.time() - hit[1] < CACHE_SECONDS:
        return hit[2]
    out = {"file": _size(path), "wal": _size(Path(f"{path}-wal")) + _size(Path(f"{path}-shm")), "tables": [],
           "measured": time.time()}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error as e:
        out["error"] = str(e)
        return out
    try:
        conn.execute("PRAGMA query_only = 1")
        tables = conn.execute("SELECT name, type, sql FROM sqlite_master WHERE type = 'table' AND name NOT LIKE "
                              "'sqlite_%' ORDER BY name").fetchall()
        sizes = {}
        try:  # space per table, including its indexes
            index_of = dict(conn.execute("SELECT name, tbl_name FROM sqlite_master WHERE type = 'index'").fetchall())
            for name, pgsize in conn.execute("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name"):
                owner = index_of.get(name, name)
                sizes[owner] = sizes.get(owner, 0) + int(pgsize or 0)
        except sqlite3.Error:
            pass  # dbstat isn't compiled in: rows only
        for name, _type, sql in tables:
            virtual = (sql or "").upper().startswith("CREATE VIRTUAL")
            rows = None
            if not virtual:  # a full-text index is counted through its own storage tables
                try:
                    rows = conn.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
                except sqlite3.Error:
                    rows = None
            out["tables"].append({"name": name, "rows": rows, "bytes": sizes.get(name), "virtual": virtual})
        out["tables"].sort(key=lambda t: (-(t["bytes"] or 0), t["name"]))
    except sqlite3.Error as e:
        out["error"] = str(e)
    finally:
        conn.close()
    _cache[str(path)] = (sig, time.time(), out)
    return out


def measure(roots: dict[str, Path]) -> dict:
    """{"measured", "folders": {label: {path, bytes, files, snapshots, databases: [{name, ...db_stats}]}}}.
    One measurement at a time."""
    with _lock:
        out = {}
        for label, root in roots.items():
            root = Path(root)
            if not root.exists():
                continue
            total, files = folder_size(root)
            dbs = []
            for db in sorted(root.rglob("*.db")):
                if db.is_file() and _current_snapshot(db) and "backups" not in db.relative_to(root).parts:
                    dbs.append({"name": str(db.relative_to(root)), **db_stats(db)})
            snaps = [d for d in root.rglob("snapshots") if d.is_dir()]
            out[label] = {"path": str(root), "bytes": total, "files": files, "databases": dbs,
                          "snapshots": sum(len([x for x in d.iterdir() if x.is_dir()]) for d in snaps)}
            if (root / "backups").is_dir():
                from . import backup
                out[label]["backups"] = backup.status(root / "backups")
        result = {"measured": time.time(), "folders": out}
        _last[tuple(sorted((k, str(v)) for k, v in roots.items()))] = result
        return result


def last(roots: dict[str, Path]) -> dict | None:
    """The last measurement of these folders, without measuring (None if never measured since the service started)."""
    return _last.get(tuple(sorted((k, str(v)) for k, v in roots.items())))
