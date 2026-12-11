"""Search snapshots: publishing (the indexer) and reading (the search server, the enricher).

A snapshot is the notes search index (repos/notes_search.py) and a copy of notes.db (repos/notes_snapshot.py). Search
indexes may need to write lock files, so they cannot be opened on a read-only mount: the indexer keeps private working
copies and publishes immutable snapshots to the shared volume; readers copy the current snapshot into their own tmpfs
and open it there. See ARCHITECTURE.md.
"""
import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .repos.notes_search import INDEX_VERSION, TantivyNotesIndex, TantivyNotesSearch  # noqa: F401
from .repos.notes_snapshot import SqliteNotesSnapshot

log = logging.getLogger(__name__)

KEEP_SNAPSHOTS = 3
MIN_SNAPSHOT_AGE_TO_DELETE = 600  # seconds; a reader may still be copying an older snapshot


def publish(index, notes, published: Path) -> str:
    """Copy the working search index and a consistent copy of notes.db into a new snapshot, then point CURRENT at it."""
    snaps = published / "snapshots"
    snaps.mkdir(parents=True, exist_ok=True)
    snap_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    tmp = snaps / f".tmp-{snap_id}"
    index.copy_to(tmp / "index")
    notes.copy_to(tmp / "notes.db")  # a consistent, self-contained copy for read-only readers
    for root, dirs, files in os.walk(tmp):
        os.chmod(root, 0o755)
        for f in files:
            os.chmod(os.path.join(root, f), 0o644)
    os.rename(tmp, snaps / snap_id)
    pointer = published / "CURRENT.tmp"
    pointer.write_text(snap_id)
    os.chmod(pointer, 0o644)
    os.replace(pointer, published / "CURRENT")
    _prune(snaps, snap_id)
    return snap_id


def _prune(snaps: Path, current: str) -> None:
    now = time.time()
    names = sorted((p.name for p in snaps.iterdir() if not p.name.startswith(".")), reverse=True)
    for name in names[KEEP_SNAPSHOTS:]:
        path = snaps / name
        if name != current and now - path.stat().st_mtime > MIN_SNAPSHOT_AGE_TO_DELETE:
            shutil.rmtree(path, ignore_errors=True)
    for p in snaps.glob(".tmp-*"):
        if now - p.stat().st_mtime > MIN_SNAPSHOT_AGE_TO_DELETE:
            shutil.rmtree(p, ignore_errors=True)


@dataclass
class Snapshot:
    id: str
    path: Path
    search: TantivyNotesSearch  # the notes search index (repos/notes_search.py)

    def notes(self) -> SqliteNotesSnapshot:
        """The snapshot's notes.db (repos/notes_snapshot.py), to use in a with block."""
        return SqliteNotesSnapshot(self.path / "notes.db")


class SnapshotReader:
    """Follows published/CURRENT and keeps a private copy of the current snapshot open."""

    def __init__(self, published: Path, local_root: Path, check_every: float = 2.0):
        self.published = published
        self.local_root = local_root
        self.check_every = check_every
        self._snapshot: Snapshot | None = None
        self._checked = 0.0
        self._lock = threading.Lock()

    def current(self) -> Snapshot | None:
        with self._lock:
            if time.monotonic() - self._checked >= self.check_every:
                self._checked = time.monotonic()
                try:
                    self._refresh()
                except Exception:
                    log.exception("could not load the published snapshot; keeping the previous one")
            return self._snapshot

    def _refresh(self) -> None:
        try:
            snap_id = (self.published / "CURRENT").read_text().strip()
        except FileNotFoundError:
            return
        if self._snapshot and self._snapshot.id == snap_id:
            return
        local = self.local_root / snap_id
        if local.exists():
            shutil.rmtree(local)
        shutil.copytree(self.published / "snapshots" / snap_id, local)
        old = self._snapshot
        self._snapshot = Snapshot(snap_id, local, TantivyNotesSearch(local / "index"))
        log.info("loaded snapshot %s", snap_id)
        if old:
            # open searchers keep working: on Linux, deleted files stay readable while open
            shutil.rmtree(old.path, ignore_errors=True)
