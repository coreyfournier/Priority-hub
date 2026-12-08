"""Tantivy search index: schema, incremental updates, snapshot publishing and snapshot reading.

Tantivy readers create lock files, so they cannot open an index on a read-only mount. The indexer therefore keeps a
private working index and publishes immutable snapshots (index + notes.db) to the shared volume; readers copy the
current snapshot into their own tmpfs and open it there. See ARCHITECTURE.md.
"""
import logging
import os
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

import tantivy

from . import store

log = logging.getLogger(__name__)

INDEX_VERSION = "3"  # 3: user_id on every section
TEXT_FIELDS = ["title", "heading", "body", "people", "notebook", "tags", "enrichment"]
FIELD_BOOSTS = {"title": 2.0, "heading": 2.0, "people": 2.0, "tags": 1.5, "notebook": 0.5, "enrichment": 0.7}
KEEP_SNAPSHOTS = 3
MIN_SNAPSHOT_AGE_TO_DELETE = 600  # seconds; a reader may still be copying an older snapshot


def build_schema() -> tantivy.Schema:
    sb = tantivy.SchemaBuilder()
    sb.add_text_field("section_id", stored=True, tokenizer_name="raw")
    sb.add_unsigned_field("user_id", stored=True, indexed=True, fast=True)  # whose: every search filters on it
    sb.add_text_field("doc_id", stored=True, tokenizer_name="raw")
    sb.add_text_field("kind", stored=True, tokenizer_name="raw")
    sb.add_text_field("title", stored=True, tokenizer_name="en_stem")
    sb.add_text_field("heading", stored=True, tokenizer_name="en_stem")
    sb.add_text_field("body", stored=True, tokenizer_name="en_stem")
    sb.add_text_field("people", stored=True)
    sb.add_text_field("notebook", stored=True)
    sb.add_text_field("tags", stored=True)
    sb.add_text_field("enrichment", stored=True, tokenizer_name="en_stem")
    sb.add_date_field("date", stored=True, indexed=True, fast=True)
    sb.add_date_field("modified", stored=True, indexed=True, fast=True)
    return sb.build()


SCHEMA = build_schema()


def day(d: str | date) -> datetime:
    """A YYYY-MM-DD date as midnight UTC, which is how dates are stored in the index."""
    if isinstance(d, str):
        d = date.fromisoformat(d)
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def section_document(doc: sqlite3.Row, section: sqlite3.Row, people: list[str], enrichment: str = "") -> tantivy.Document:
    import json
    d = tantivy.Document(
        section_id=section["section_id"], doc_id=doc["doc_id"], kind=section["kind"],
        title=doc["title"] or "", heading=section["heading"] or "", body=section["text"] or "",
        people=" | ".join(people), notebook=doc["notebook"] or "", tags=" | ".join(json.loads(doc["tags"])),
        enrichment=enrichment, date=day(section["meeting_date"]),
        modified=datetime.fromtimestamp(doc["modified"] or 0, timezone.utc))
    d.add_unsigned("user_id", int(doc["user_id"]))
    return d


class IndexBuilder:
    """The indexer's private working index."""

    def __init__(self, path: Path):
        self.path = path
        path.mkdir(parents=True, exist_ok=True)
        self.index = tantivy.Index(SCHEMA, path=str(path), reuse=True)

    def update(self, conn: sqlite3.Connection, doc_ids: set[str], removed: set[str]) -> None:
        """Re-index every section of the given documents and drop removed ones."""
        import json
        writer = self.index.writer(heap_size=50_000_000, num_threads=1)
        for doc_id in doc_ids | removed:
            writer.delete_documents_by_term("doc_id", doc_id)
        for doc_id in doc_ids:
            doc = conn.execute("SELECT * FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if doc is None:
                continue
            for s in conn.execute("SELECT * FROM sections WHERE doc_id = ? ORDER BY seq", (doc_id,)).fetchall():
                enrichment = "\n".join(r[0] for r in conn.execute(
                    "SELECT text FROM section_enrichment WHERE section_id = ? ORDER BY seq", (s["section_id"],)))
                writer.add_document(section_document(doc, s, json.loads(s["people"]), enrichment))
        writer.commit()
        writer.wait_merging_threads()

    def rebuild(self, conn: sqlite3.Connection) -> None:
        writer = self.index.writer(heap_size=50_000_000, num_threads=1)
        writer.delete_all_documents()
        writer.commit()
        writer.wait_merging_threads()
        ids = {r[0] for r in conn.execute("SELECT doc_id FROM documents")}
        self.update(conn, ids, set())

    def collect_garbage(self) -> None:
        writer = self.index.writer(heap_size=15_000_000, num_threads=1)
        writer.garbage_collect_files()
        writer.wait_merging_threads()


def publish(index_dir: Path, conn: sqlite3.Connection, published: Path) -> str:
    """Copy the working index and a consistent copy of notes.db into a new snapshot, then point CURRENT at it."""
    snaps = published / "snapshots"
    snaps.mkdir(parents=True, exist_ok=True)
    snap_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    tmp = snaps / f".tmp-{snap_id}"
    shutil.copytree(index_dir, tmp / "index", ignore=shutil.ignore_patterns(".tantivy-*.lock"))
    dest = sqlite3.connect(tmp / "notes.db")
    conn.commit()
    conn.backup(dest)
    dest.execute("PRAGMA journal_mode = DELETE")  # a single self-contained file for immutable readers
    dest.close()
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
    index: tantivy.Index

    def db(self) -> sqlite3.Connection:
        return store.open_readonly(self.path / "notes.db")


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
        index = tantivy.Index.open(str(local / "index"))
        index.reload()
        old = self._snapshot
        self._snapshot = Snapshot(snap_id, local, index)
        log.info("loaded snapshot %s", snap_id)
        if old:
            # open searchers keep working: on Linux, deleted files stay readable while open
            shutil.rmtree(old.path, ignore_errors=True)
