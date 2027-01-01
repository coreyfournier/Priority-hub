"""Documents Ask wrote, with every version kept (up to a limit) (hub/documents.py)."""
from __future__ import annotations

from typing import Protocol

from ...persistence.sqlite import SqliteDatabase


class DocumentRepository(Protocol):
    def get(self, user: int, doc_id: str) -> dict | None: ...
    def body(self, user: int, doc_id: str, version: int) -> str | None: ...
    def versions(self, user: int, doc_id: str) -> list[dict]: ...  # version, note, ask_id, created; newest first
    def add(self, user: int, doc: dict, body: str, note: str, keep: int) -> None: ...  # doc: id, title, summary, ask_id, created
    def save(self, user: int, doc_id: str, version: int, updated: float, summary: str, keep: int,
             body: str | None = None, note: str = "", ask_id: str = "") -> None: ...  # body None: no new text
    def rename(self, user: int, doc_id: str, title: str, at: float) -> None: ...
    def delete(self, user: int, doc_id: str) -> None: ...
    def search(self, user: int, words: list[str], limit: int, offset: int) -> tuple[list[dict], int]: ...
    def for_snapshot(self, user: int) -> list[dict]: ...  # id, title, summary, created, updated, body (current)
    def put_file(self, user: int, doc_id: str, name: str, mime: str, data: bytes, at: float) -> None: ...  # replaces
    def files(self, user: int, doc_id: str) -> list[dict]: ...  # name, mime, size, created
    def file(self, user: int, doc_id: str, name: str) -> dict | None: ...  # name, mime, size, data
    def keep_file(self, user: int, doc_id: str, name: str, version: int, keep: int) -> None: ...  # copy to history
    def file_history(self, user: int, doc_id: str, name: str) -> list[dict]: ...  # version, size, created; newest first


SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    user_id  INTEGER NOT NULL,
    id       TEXT NOT NULL,
    title    TEXT NOT NULL,
    summary  TEXT NOT NULL DEFAULT '',   -- what it is and why, from the conversation that wrote it (searchable)
    ask_id   TEXT NOT NULL DEFAULT '',   -- the question that wrote it
    version  INTEGER NOT NULL,           -- the current version
    created  REAL NOT NULL,
    updated  REAL NOT NULL,
    PRIMARY KEY (user_id, id)
);
CREATE TABLE IF NOT EXISTS document_versions (
    user_id  INTEGER NOT NULL,
    doc_id   TEXT NOT NULL,
    version  INTEGER NOT NULL,
    body     TEXT NOT NULL,
    note     TEXT NOT NULL DEFAULT '',   -- what changed
    ask_id   TEXT NOT NULL DEFAULT '',
    created  REAL NOT NULL,
    PRIMARY KEY (user_id, doc_id, version)
);
CREATE TABLE IF NOT EXISTS document_files (    -- files a document shows or offers (e.g. what Ask's run_code made)
    user_id  INTEGER NOT NULL,
    doc_id   TEXT NOT NULL,
    name     TEXT NOT NULL,
    mime     TEXT NOT NULL,
    size     INTEGER NOT NULL,
    data     BLOB NOT NULL,
    created  REAL NOT NULL,
    PRIMARY KEY (user_id, doc_id, name)
);
CREATE TABLE IF NOT EXISTS document_file_history (  -- a file as it was before a revision replaced it
    user_id  INTEGER NOT NULL,
    doc_id   TEXT NOT NULL,
    name     TEXT NOT NULL,
    version  INTEGER NOT NULL,           -- the document version it belonged to
    mime     TEXT NOT NULL,
    size     INTEGER NOT NULL,
    data     BLOB NOT NULL,
    created  REAL NOT NULL,
    PRIMARY KEY (user_id, doc_id, name, version)
);
"""


class SqliteDocuments:
    def __init__(self, db: SqliteDatabase):
        self.db = db
        db.script(SCHEMA)

    def get(self, user: int, doc_id: str) -> dict | None:
        return self.db.row("SELECT * FROM documents WHERE user_id = ? AND id = ?", (user, doc_id))

    def body(self, user: int, doc_id: str, version: int) -> str | None:
        return self.db.value("SELECT body FROM document_versions WHERE user_id = ? AND doc_id = ? AND version = ?",
                             (user, doc_id, version))

    def versions(self, user: int, doc_id: str) -> list[dict]:
        return self.db.rows("SELECT version, note, ask_id, created FROM document_versions WHERE user_id = ? AND "
                            "doc_id = ? ORDER BY version DESC", (user, doc_id))

    @staticmethod
    def _version(c, user, doc_id, version, body, note, ask_id, at, keep):
        c.execute("INSERT INTO document_versions (user_id, doc_id, version, body, note, ask_id, created) "
                  "VALUES (?, ?, ?, ?, ?, ?, ?)", (user, doc_id, version, body, note, ask_id, at))
        c.execute("DELETE FROM document_versions WHERE user_id = ? AND doc_id = ? AND version <= ?",
                  (user, doc_id, version - keep))

    def add(self, user: int, doc: dict, body: str, note: str, keep: int) -> None:
        with self.db.tx() as c:
            c.execute("INSERT INTO documents (user_id, id, title, summary, ask_id, version, created, updated) "
                      "VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                      (user, doc["id"], doc["title"], doc["summary"], doc["ask_id"], doc["created"], doc["created"]))
            self._version(c, user, doc["id"], 1, body, note, doc["ask_id"], doc["created"], keep)

    def save(self, user: int, doc_id: str, version: int, updated: float, summary: str, keep: int,
             body: str | None = None, note: str = "", ask_id: str = "") -> None:
        with self.db.tx() as c:
            if body is not None:
                self._version(c, user, doc_id, version, body, note, ask_id, updated, keep)
            c.execute("UPDATE documents SET version = ?, updated = ?, summary = ? WHERE user_id = ? AND id = ?",
                      (version, updated, summary, user, doc_id))

    def rename(self, user: int, doc_id: str, title: str, at: float) -> None:
        self.db.run("UPDATE documents SET title = ?, updated = ? WHERE user_id = ? AND id = ?", (title, at, user, doc_id))

    def delete(self, user: int, doc_id: str) -> None:
        with self.db.tx() as c:
            c.execute("DELETE FROM document_versions WHERE user_id = ? AND doc_id = ?", (user, doc_id))
            c.execute("DELETE FROM document_files WHERE user_id = ? AND doc_id = ?", (user, doc_id))
            c.execute("DELETE FROM document_file_history WHERE user_id = ? AND doc_id = ?", (user, doc_id))
            c.execute("DELETE FROM documents WHERE user_id = ? AND id = ?", (user, doc_id))

    def search(self, user: int, words: list[str], limit: int, offset: int) -> tuple[list[dict], int]:
        where, args = "WHERE d.user_id = ?", [user]
        for word in words:
            like = f"%{word.replace('%', '').replace('_', '')}%"
            where += " AND (d.title LIKE ? OR d.summary LIKE ?)"
            args += [like, like]
        total = self.db.value(f"SELECT count(*) FROM documents d {where}", args, 0)
        rows = self.db.rows(
            f"SELECT d.id, d.title, d.summary, d.ask_id, d.version, d.created, d.updated, length(v.body) AS size "
            f"FROM documents d JOIN document_versions v ON v.user_id = d.user_id AND v.doc_id = d.id "
            f"AND v.version = d.version {where} ORDER BY d.updated DESC, d.created DESC, d.rowid DESC LIMIT ? OFFSET ?",
            [*args, limit, offset])
        return rows, total

    def for_snapshot(self, user: int) -> list[dict]:
        return self.db.rows("SELECT d.id, d.title, d.summary, d.created, d.updated, coalesce(v.body, '') AS body "
                            "FROM documents d LEFT JOIN document_versions v ON v.user_id = d.user_id AND "
                            "v.doc_id = d.id AND v.version = d.version WHERE d.user_id = ?", (user,))

    def put_file(self, user: int, doc_id: str, name: str, mime: str, data: bytes, at: float) -> None:
        self.db.run("INSERT INTO document_files (user_id, doc_id, name, mime, size, data, created) VALUES "
                    "(?, ?, ?, ?, ?, ?, ?) ON CONFLICT (user_id, doc_id, name) DO UPDATE SET mime = excluded.mime, "
                    "size = excluded.size, data = excluded.data, created = excluded.created",
                    (user, doc_id, name, mime, len(data), data, at))

    def files(self, user: int, doc_id: str) -> list[dict]:
        return self.db.rows("SELECT name, mime, size, created FROM document_files WHERE user_id = ? AND doc_id = ? "
                            "ORDER BY name", (user, doc_id))

    def file(self, user: int, doc_id: str, name: str) -> dict | None:
        return self.db.row("SELECT name, mime, size, data FROM document_files WHERE user_id = ? AND doc_id = ? AND "
                           "name = ?", (user, doc_id, name))

    def keep_file(self, user: int, doc_id: str, name: str, version: int, keep: int) -> None:
        with self.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO document_file_history (user_id, doc_id, name, version, mime, size, data, "
                      "created) SELECT user_id, doc_id, name, ?, mime, size, data, created FROM document_files "
                      "WHERE user_id = ? AND doc_id = ? AND name = ?", (version, user, doc_id, name))
            c.execute("DELETE FROM document_file_history WHERE user_id = ? AND doc_id = ? AND name = ? AND version NOT IN "
                      "(SELECT version FROM document_file_history WHERE user_id = ? AND doc_id = ? AND name = ? "
                      "ORDER BY version DESC LIMIT ?)", (user, doc_id, name, user, doc_id, name, keep))

    def file_history(self, user: int, doc_id: str, name: str) -> list[dict]:
        return self.db.rows("SELECT version, size, created FROM document_file_history WHERE user_id = ? AND doc_id = ? "
                            "AND name = ? ORDER BY version DESC", (user, doc_id, name))
