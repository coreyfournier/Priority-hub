"""The hub's sources snapshot (sources.db): the documents the indexer should search, with the people's transcript-link
decisions and sensitivity marks. The hub writes one per change (hub/app.py Publisher); the indexer reads the current
one (notesearch/sources.py). A snapshot is a SQLite file by design: written once, then only read, by a service that
may have no network."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Protocol

SCHEMA = """
CREATE TABLE docs (
    doc_id    TEXT PRIMARY KEY,  -- unique across people (users.scoped_id)
    user_id   INTEGER NOT NULL,
    source    TEXT NOT NULL,    -- connector name, or "notes" for the hub's own notes
    source_type TEXT NOT NULL,  -- connector type, or "notes"
    kind      TEXT NOT NULL,
    title     TEXT NOT NULL,
    body      TEXT NOT NULL,
    format    TEXT NOT NULL,
    url       TEXT NOT NULL,
    container TEXT NOT NULL,
    people    TEXT NOT NULL,
    occurred  REAL NOT NULL,
    modified  REAL NOT NULL,
    signature TEXT NOT NULL,
    thread    TEXT NOT NULL DEFAULT '',  -- the conversation it is a day of (a Teams chat or channel), for search
    tags      TEXT NOT NULL DEFAULT '',  -- a note's tags (JSON list)
    attachments TEXT NOT NULL DEFAULT ''  -- a note's files (JSON: id -> name, type, ext, md5, size); see files/<md5>
);
CREATE TABLE link_overrides (user_id INTEGER, transcript_id TEXT, section_id TEXT, action TEXT);
CREATE TABLE sensitivity_marks (user_id INTEGER, doc_id TEXT, mark TEXT);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);  -- what the indexer should do (e.g. note_station)
"""
DOC_COLUMNS = ("doc_id", "user_id", "source", "source_type", "kind", "title", "body", "format", "url", "container",
               "people", "occurred", "modified", "signature", "thread", "tags", "attachments")


class SnapshotWriter(Protocol):
    def add_doc(self, values) -> None: ...  # in DOC_COLUMNS order (the last ones, from thread on, may be left off)
    def add_link_overrides(self, rows) -> None: ...  # (user_id, transcript_id, section_id, action)
    def add_marks(self, rows) -> None: ...  # (user_id, doc_id, mark)
    def add_settings(self, values: dict) -> None: ...  # key -> text
    def close(self) -> None: ...


class SqliteSnapshotWriter:
    def __init__(self, path: Path):
        self.conn = sqlite3.connect(path)
        self.conn.executescript(SCHEMA)

    def add_doc(self, values) -> None:
        values = tuple(values) + ("",) * (len(DOC_COLUMNS) - len(values))
        self.conn.execute(f"INSERT INTO docs ({', '.join(DOC_COLUMNS)}) VALUES ({', '.join('?' * len(DOC_COLUMNS))})",
                          values)

    def add_link_overrides(self, rows) -> None:
        self.conn.executemany("INSERT INTO link_overrides VALUES (?, ?, ?, ?)", rows)

    def add_marks(self, rows) -> None:
        self.conn.executemany("INSERT INTO sensitivity_marks VALUES (?, ?, ?)", rows)

    def add_settings(self, values: dict) -> None:
        self.conn.executemany("INSERT INTO settings VALUES (?, ?)", [(k, str(v)) for k, v in values.items()])

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()


def _open(path: Path):
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def docs(path: Path) -> dict[str, dict]:
    """doc id -> its row."""
    conn = _open(path)
    try:
        return {r["doc_id"]: dict(r) for r in conn.execute("SELECT * FROM docs")}
    finally:
        conn.close()


def link_overrides(path: Path) -> list[dict]:
    """The transcript-link decisions (confirm / reject)."""
    conn = _open(path)
    try:
        try:
            rows = conn.execute("SELECT user_id, transcript_id, section_id, action FROM link_overrides").fetchall()
        except sqlite3.OperationalError:  # a snapshot from before users: they're the owner's
            rows = conn.execute("SELECT 1, transcript_id, section_id, action FROM link_overrides").fetchall()
        return [{"user_id": r[0], "transcript_id": r[1], "section_id": r[2], "action": r[3]} for r in rows]
    except sqlite3.Error:
        return []  # a snapshot from before link decisions existed
    finally:
        conn.close()


def marks(path: Path) -> dict[tuple[int, str], str]:
    """Sensitivity marks: (user_id, doc_id) -> sensitive or clear."""
    try:
        conn = _open(path)
    except sqlite3.Error:
        return {}
    try:
        return {(r[0], r[1]): r[2] for r in conn.execute("SELECT user_id, doc_id, mark FROM sensitivity_marks")}
    except sqlite3.Error:
        return {}  # a snapshot from before marks existed
    finally:
        conn.close()


def settings(path: Path) -> dict[str, str]:
    """What the hub asks of the indexer (key -> text); {} for a snapshot from before settings existed."""
    try:
        conn = _open(path)
    except sqlite3.Error:
        return {}
    try:
        return {r[0]: r[1] for r in conn.execute("SELECT key, value FROM settings")}
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
