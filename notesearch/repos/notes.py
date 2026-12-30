"""notes.db: what the search index is built from. The indexer keeps a working copy (SqliteNotesIndex, below) and
publishes a consistent copy with each search snapshot, which the search side reads (repos/notes_snapshot.py).

SqliteNotesIndex is a unit of work: its methods don't commit; the indexer calls commit() once per sync, so a sync is
applied whole or not at all."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Protocol

SCHEMA_VERSION = "8"  # 8: every document belongs to a user (user_id); 7: transcripts attached to notes
ATTACHED = "#att:"  # doc_id of a transcript attached to a note: <note id>#att:<attachment id>
_ATTACHED_END = "#att;"  # the next string after every "<id>#att:..."

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- every Note Station item seen, with its change signature, so unchanged items are not reloaded
CREATE TABLE IF NOT EXISTS items (
    item_id   TEXT PRIMARY KEY,
    category  TEXT,
    signature TEXT,
    status    TEXT                      -- indexed, notebook, trashed, empty
);

CREATE TABLE IF NOT EXISTS notebooks (
    notebook_id TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    name        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
    doc_id       TEXT PRIMARY KEY,
    user_id      INTEGER NOT NULL,      -- whose it is: every query filters on it
    source       TEXT NOT NULL DEFAULT 'notestation',
    category     TEXT NOT NULL,         -- note, todo, or a hub kind: email, chat, meeting, transcript, page, ...
    title        TEXT NOT NULL DEFAULT '',
    notebook_id  TEXT,
    notebook     TEXT NOT NULL DEFAULT '',
    tags         TEXT NOT NULL DEFAULT '[]',
    created      INTEGER,
    modified     REAL,
    meeting_date TEXT,                  -- YYYY-MM-DD
    encrypted    INTEGER NOT NULL DEFAULT 0,
    text         TEXT NOT NULL DEFAULT '',
    attachments  TEXT NOT NULL DEFAULT '{}',
    todo         TEXT NOT NULL DEFAULT '{}',
    url          TEXT NOT NULL DEFAULT '',  -- link to the original (email, chat, page) for hub documents
    thread       TEXT NOT NULL DEFAULT ''   -- the conversation a chat day belongs to (search within one chat)
);
CREATE INDEX IF NOT EXISTS documents_modified ON documents (user_id, modified);
CREATE INDEX IF NOT EXISTS documents_date ON documents (user_id, meeting_date);

CREATE TABLE IF NOT EXISTS sections (
    section_id    TEXT PRIMARY KEY,
    doc_id        TEXT NOT NULL REFERENCES documents (doc_id) ON DELETE CASCADE,
    user_id       INTEGER NOT NULL,     -- the document's
    seq           INTEGER NOT NULL,
    heading       TEXT NOT NULL DEFAULT '',
    kind          TEXT NOT NULL,        -- note, one_on_one, todo
    meeting_date  TEXT,
    signal_people TEXT NOT NULL DEFAULT '[]',   -- reliable signals (pass 1)
    people        TEXT NOT NULL DEFAULT '[]',   -- signals plus mentions of known people (pass 2)
    text          TEXT NOT NULL DEFAULT '',
    fingerprint   TEXT NOT NULL,
    enrichment_hash TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS sections_doc ON sections (doc_id);
CREATE INDEX IF NOT EXISTS sections_date ON sections (user_id, meeting_date);

CREATE TABLE IF NOT EXISTS links (
    section_id TEXT NOT NULL REFERENCES sections (section_id) ON DELETE CASCADE,
    url        TEXT NOT NULL,
    label      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (section_id, url)
);

CREATE TABLE IF NOT EXISTS checklist (
    section_id TEXT NOT NULL REFERENCES sections (section_id) ON DELETE CASCADE,
    seq        INTEGER NOT NULL,
    done       INTEGER NOT NULL,
    text       TEXT NOT NULL,
    PRIMARY KEY (section_id, seq)
);

-- the AI models and endpoints that made enrichment results (copied from the enricher, same ids)
CREATE TABLE IF NOT EXISTS ai_models (
    model_id INTEGER PRIMARY KEY,
    name     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_endpoints (
    endpoint_id INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    local       INTEGER NOT NULL   -- 1: on the user's own machines; 0: a cloud service
);

-- results merged in from the enricher's snapshot (only enrichers that are turned on)
CREATE TABLE IF NOT EXISTS section_enrichment (
    section_id TEXT NOT NULL REFERENCES sections (section_id) ON DELETE CASCADE,
    seq        INTEGER NOT NULL,
    enricher   TEXT NOT NULL,       -- summaries, entities, ocr, image_descriptions, links
    label      TEXT NOT NULL,
    text       TEXT NOT NULL,
    model_id   INTEGER REFERENCES ai_models (model_id),  -- the AI model that made it; null: not recorded, or not AI
    endpoint_id INTEGER REFERENCES ai_endpoints (endpoint_id),  -- where that model ran
    PRIMARY KEY (section_id, seq)
);

-- embedding vectors for meaning-based search, keyed by section (may briefly lag behind edited sections)
CREATE TABLE IF NOT EXISTS vectors (
    section_id TEXT PRIMARY KEY,
    model      TEXT NOT NULL,
    vector     BLOB NOT NULL
);

-- next steps extracted from meeting transcripts and summaries (by the enricher's next_steps step)
CREATE TABLE IF NOT EXISTS action_items (
    doc_id     TEXT NOT NULL REFERENCES documents (doc_id) ON DELETE CASCADE,
    seq        INTEGER NOT NULL,
    text       TEXT NOT NULL,
    owner      TEXT,
    due        TEXT,                 -- YYYY-MM-DD when stated
    quote      TEXT NOT NULL DEFAULT '',
    section_id TEXT,                 -- the transcript part the quote is in
    PRIMARY KEY (doc_id, seq)
);

-- which note section a transcript belongs to (the meeting it records)
CREATE TABLE IF NOT EXISTS transcript_links (
    transcript_id TEXT NOT NULL REFERENCES documents (doc_id) ON DELETE CASCADE,
    section_id    TEXT NOT NULL REFERENCES sections (section_id) ON DELETE CASCADE,
    score         REAL NOT NULL,
    method        TEXT NOT NULL,      -- attached (file attached to the note), matched, or user
    status        TEXT NOT NULL,      -- auto, suggested, confirmed
    details       TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (transcript_id, section_id)
);
CREATE INDEX IF NOT EXISTS transcript_links_section ON transcript_links (section_id);

-- documents with sensitive words (notesearch/sensitivity.py): the fingerprint of the passages the model reads
CREATE TABLE IF NOT EXISTS sensitivity_scan (
    doc_id TEXT PRIMARY KEY REFERENCES documents (doc_id) ON DELETE CASCADE,
    fp     TEXT NOT NULL
);

-- what the web UI blurs, or not: the model's verdicts, documents not yet checked, and the user's own marks
CREATE TABLE IF NOT EXISTS sensitive (
    doc_id   TEXT PRIMARY KEY REFERENCES documents (doc_id) ON DELETE CASCADE,
    user_id  INTEGER NOT NULL,
    state    TEXT NOT NULL,      -- sensitive, or clear (only when the user said so)
    category TEXT NOT NULL,      -- hr, layoffs, pay, health, legal, credentials, unsure, unchecked, marked
    reason   TEXT NOT NULL DEFAULT '',
    by       TEXT NOT NULL       -- model, words (not checked yet), you
);
CREATE INDEX IF NOT EXISTS sensitive_user ON sensitive (user_id);

CREATE TABLE IF NOT EXISTS people (
    user_id  INTEGER NOT NULL,
    name     TEXT NOT NULL,
    sections INTEGER NOT NULL,
    PRIMARY KEY (user_id, name)
);
"""


def connect(path: Path) -> sqlite3.Connection:
    """The SQLite connection behind a working copy (also for tests that look inside)."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    from ..persistence import sqlite_migrate
    sqlite_migrate.add_columns(conn, {"section_enrichment": {"model_id": "INTEGER REFERENCES ai_models (model_id)",
                                                             "endpoint_id": "INTEGER REFERENCES ai_endpoints (endpoint_id)"},
                                      "documents": {"thread": "TEXT NOT NULL DEFAULT ''"}})
    conn.execute("CREATE INDEX IF NOT EXISTS documents_thread ON documents (user_id, thread) WHERE thread != ''")
    return conn


def stored_versions(path: Path) -> tuple:
    """(schema version, index version) of a working copy."""
    conn = connect(path)
    try:
        get = lambda k: (conn.execute("SELECT value FROM meta WHERE key = ?", (k,)).fetchone() or [None])[0]
        return get("schema_version"), get("index_version")
    finally:
        conn.close()


def remove(path: Path) -> None:
    """Delete a working copy (and its write-ahead log)."""
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def _marks(ids) -> str:
    return ",".join("?" * len(ids))


class NotesIndexRepository(Protocol):
    def commit(self) -> None: ...
    def copy_to(self, path: Path) -> None: ...  # a consistent, self-contained copy (for a snapshot)
    # bookkeeping
    def get_meta(self, key: str, default=None): ...
    def set_meta(self, key: str, value) -> None: ...
    def item_signatures(self) -> dict[str, str]: ...
    def item_ids(self, category: str) -> set[str]: ...
    def set_item(self, item_id: str, category: str, signature, status: str) -> None: ...
    def delete_item(self, item_id: str) -> None: ...
    # documents
    def put_document(self, doc: dict, sections: list[dict]) -> None: ...
    def delete_document(self, doc_id: str) -> None: ...
    def attached_ids(self, doc_id: str) -> set[str]: ...
    def docs_with_attachment(self, suffix: str) -> set[str]: ...  # notes with an attachment named *<suffix>
    def document(self, doc_id: str) -> dict | None: ...
    def doc_ids(self) -> set[str]: ...
    def doc_owners(self) -> dict[str, int]: ...
    def attachments(self, doc_id: str) -> dict: ...
    def sections(self, doc_id: str) -> list[dict]: ...  # in order
    def first_section(self, doc_id: str) -> str | None: ...
    # notebooks
    def notebook_name(self, notebook_id: str) -> str | None: ...
    def save_notebook(self, notebook_id: str, user: int, name: str) -> None: ...
    def notebook_names(self) -> dict[str, str]: ...
    def docs_in_notebooks(self, notebook_ids) -> list[str]: ...
    # people
    def ocr_texts(self) -> dict[str, str]: ...  # section id -> text read from its images
    def section_users(self) -> list[int]: ...
    def signal_people(self, user: int) -> list[list[str]]: ...
    def people_lists(self, user: int) -> list[list[str]]: ...
    def sections_for_people(self, user: int, doc_ids=None) -> list[dict]: ...
    def set_section_people(self, section_id: str, people: list[str]) -> None: ...
    def replace_people(self, user: int | None, counts: dict[str, int]) -> None: ...  # user None: clear everyone's
    # enrichment
    def save_ai_models(self, models, endpoints) -> None: ...
    def sections_for_enrichment(self, doc_ids=None) -> list[dict]: ...  # None: all
    def replace_vectors(self, vectors) -> None: ...
    def section_links(self) -> list[tuple[str, str]]: ...
    def set_section_enrichment(self, section_id: str, parts: list, digest: str) -> None: ...
    def enrichment_text(self, section_id: str) -> str: ...
    def section_vector(self, section_id: str) -> bytes | None: ...
    # sensitive content
    def docs_for_scan(self, doc_ids=None) -> list[dict]: ...  # None: all (and the old scan is cleared)
    def save_scan(self, found) -> None: ...
    def scanned(self, fp: str, same: bool) -> list[tuple[str, str]]: ...  # (doc id, fp) with fp equal or not
    def replace_sensitive(self, rows) -> None: ...
    # next steps
    def action_items(self, doc_id: str) -> list[tuple]: ...  # (text, owner, due, quote)
    def replace_action_items(self, doc_id: str, rows) -> None: ...
    # transcript links
    def transcript_links(self) -> list[tuple]: ...  # (transcript id, section id, status, score)
    def replace_transcript_links(self, rows) -> None: ...
    def doc_of_section(self, section_id: str) -> str | None: ...
    def doc_users(self) -> list[int]: ...
    def note_texts(self, user: int) -> list[str]: ...
    def transcripts(self, user: int) -> list[tuple]: ...  # (doc id, title, meeting date)
    def transcript_parts(self, doc_id: str) -> list[tuple]: ...  # (section id, text, people)
    def link_candidates(self, user: int, doc_id: str | None = None, between: tuple | None = None) -> list[tuple]: ...
    def section_exists(self, user: int, section_id: str) -> bool: ...


class SqliteNotesIndex:
    def __init__(self, path: Path):
        self.path = path
        self.conn = connect(path)

    def _all(self, sql, args=()):
        return self.conn.execute(sql, args).fetchall()

    def _one(self, sql, args=()):
        return self.conn.execute(sql, args).fetchone()

    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def copy_to(self, path: Path) -> None:
        self.conn.commit()
        dest = sqlite3.connect(path)
        self.conn.backup(dest)
        dest.execute("PRAGMA journal_mode = DELETE")  # a single self-contained file for immutable readers
        dest.close()

    # ---- bookkeeping

    def get_meta(self, key: str, default=None):
        row = self._one("SELECT value FROM meta WHERE key = ?", (key,))
        return row[0] if row else default

    def set_meta(self, key: str, value) -> None:
        self.conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET "
                          "value = excluded.value", (key, value))

    def item_signatures(self) -> dict[str, str]:
        return {r["item_id"]: r["signature"] for r in self._all("SELECT item_id, signature FROM items")}

    def item_ids(self, category: str) -> set[str]:
        return {r[0] for r in self._all("SELECT item_id FROM items WHERE category = ?", (category,))}

    def hub_signatures(self) -> dict[str, str]:
        return {r[0]: r[1] for r in self._all("SELECT item_id, signature FROM items WHERE category = 'hub'")}

    def set_item(self, item_id: str, category: str, signature, status: str) -> None:
        self.conn.execute("INSERT INTO items VALUES (?, ?, ?, ?) ON CONFLICT (item_id) DO UPDATE SET "
                          "category = excluded.category, signature = excluded.signature, status = excluded.status",
                          (item_id, category, signature, status))

    def delete_item(self, item_id: str) -> None:
        self.conn.execute("DELETE FROM items WHERE item_id = ?", (item_id,))
        self.conn.execute("DELETE FROM notebooks WHERE notebook_id = ?", (item_id,))
        self.delete_document(item_id)

    # ---- documents

    def delete_document(self, doc_id: str) -> None:
        self.conn.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))
        # transcripts attached to the note go with it (they are re-created from the note's current attachments)
        self.conn.execute("DELETE FROM documents WHERE doc_id >= ? AND doc_id < ?",
                          (doc_id + ATTACHED, doc_id + _ATTACHED_END))

    def attached_ids(self, doc_id: str) -> set[str]:
        return {r[0] for r in self._all("SELECT doc_id FROM documents WHERE doc_id >= ? AND doc_id < ?",
                                        (doc_id + ATTACHED, doc_id + _ATTACHED_END))}

    def docs_with_attachment(self, suffix: str) -> set[str]:
        like = "%" + suffix.lower().replace("%", "").replace("_", "") + '"%'
        return {r[0] for r in self._all("SELECT doc_id FROM documents WHERE source = 'notestation' AND "
                                        "lower(attachments) LIKE ?", (like,)) if ATTACHED not in r[0]}

    def put_document(self, doc: dict, sections: list[dict]) -> None:
        """Replace a document and all its sections, links and checklist items."""
        conn = self.conn
        self.delete_document(doc["doc_id"])
        conn.execute(
            "INSERT INTO documents (doc_id, user_id, source, category, title, notebook_id, notebook, tags, created, "
            "modified, meeting_date, encrypted, text, attachments, todo, url, thread) VALUES (:doc_id, :user_id, "
            ":source, :category, :title, :notebook_id, :notebook, :tags, :created, :modified, :meeting_date, "
            ":encrypted, :text, :attachments, :todo, :url, :thread)",
            {"url": "", "thread": "", **doc, "tags": json.dumps(doc["tags"]),
             "attachments": json.dumps(doc["attachments"]), "todo": json.dumps(doc["todo"])})
        for s in sections:
            conn.execute(
                "INSERT INTO sections (section_id, doc_id, user_id, seq, heading, kind, meeting_date, signal_people, "
                "people, text, fingerprint) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (s["section_id"], doc["doc_id"], doc["user_id"], s["seq"], s["heading"], s["kind"], s["meeting_date"],
                 json.dumps(sorted(s["signal_people"])), json.dumps(sorted(s["people"])), s["text"], s["fingerprint"]))
            conn.executemany("INSERT OR IGNORE INTO links VALUES (?, ?, ?)",
                             [(s["section_id"], url, label) for url, label in s["links"]])
            conn.executemany("INSERT INTO checklist VALUES (?, ?, ?, ?)",
                             [(s["section_id"], i, int(done), text) for i, (done, text) in enumerate(s["checklist"])])

    def document(self, doc_id: str) -> dict | None:
        r = self._one("SELECT * FROM documents WHERE doc_id = ?", (doc_id,))
        return dict(r) if r else None

    def doc_ids(self) -> set[str]:
        return {r[0] for r in self._all("SELECT doc_id FROM documents")}

    def doc_owners(self) -> dict[str, int]:
        return {r[0]: r[1] for r in self._all("SELECT doc_id, user_id FROM documents")}

    def attachments(self, doc_id: str) -> dict:
        row = self._one("SELECT attachments FROM documents WHERE doc_id = ?", (doc_id,))
        return json.loads(row[0]) if row else {}

    def has_document(self, doc_id: str) -> bool:
        return self._one("SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)) is not None

    def sections(self, doc_id: str) -> list[dict]:
        return [dict(r) for r in self._all("SELECT * FROM sections WHERE doc_id = ? ORDER BY seq", (doc_id,))]

    def first_section(self, doc_id: str) -> str | None:
        row = self._one("SELECT section_id FROM sections WHERE doc_id = ? ORDER BY seq LIMIT 1", (doc_id,))
        return row[0] if row else None

    # ---- notebooks

    def notebook_name(self, notebook_id: str) -> str | None:
        row = self._one("SELECT name FROM notebooks WHERE notebook_id = ?", (notebook_id,))
        return row[0] if row else None

    def save_notebook(self, notebook_id: str, user: int, name: str) -> None:
        self.conn.execute("INSERT INTO notebooks VALUES (?, ?, ?) ON CONFLICT (notebook_id) DO UPDATE SET "
                          "name = excluded.name, user_id = excluded.user_id", (notebook_id, user, name))

    def notebook_names(self) -> dict[str, str]:
        return {r[0]: r[1] for r in self._all("SELECT notebook_id, name FROM notebooks")}

    def docs_in_notebooks(self, notebook_ids) -> list[str]:
        ids = list(notebook_ids)
        return [r[0] for r in self._all(f"SELECT doc_id FROM documents WHERE notebook_id IN ({_marks(ids)})", ids)]

    # ---- people

    def ocr_texts(self) -> dict[str, str]:
        out = {}
        for sid, text in self._all("SELECT section_id, text FROM section_enrichment WHERE enricher = 'ocr'"):
            out[sid] = out.get(sid, "") + "\n" + text
        return out

    def section_users(self) -> list[int]:
        return [r[0] for r in self._all("SELECT DISTINCT user_id FROM sections")]

    def signal_people(self, user: int) -> list[list[str]]:
        return [json.loads(r[0]) for r in self._all("SELECT signal_people FROM sections WHERE user_id = ?", (user,))]

    def people_lists(self, user: int) -> list[list[str]]:
        return [json.loads(r[0] or "[]") for r in self._all("SELECT people FROM sections WHERE user_id = ?", (user,))]

    def sections_for_people(self, user: int, doc_ids=None) -> list[dict]:
        cols = "section_id, doc_id, heading, text, signal_people, people"
        if doc_ids is None:
            return [dict(r) for r in self._all(f"SELECT {cols} FROM sections WHERE user_id = ?", (user,))]
        ids = list(doc_ids)
        if not ids:
            return []
        return [dict(r) for r in self._all(f"SELECT {cols} FROM sections WHERE user_id = ? AND doc_id IN "
                                           f"({_marks(ids)})", [user, *ids])]

    def set_section_people(self, section_id: str, people: list[str]) -> None:
        self.conn.execute("UPDATE sections SET people = ? WHERE section_id = ?", (json.dumps(people), section_id))

    def replace_people(self, user: int | None, counts: dict[str, int]) -> None:
        if user is None:
            self.conn.execute("DELETE FROM people")
            return
        self.conn.executemany("INSERT INTO people VALUES (?, ?, ?)", [(user, n, c) for n, c in counts.items()])

    # ---- enrichment

    def save_ai_models(self, models, endpoints) -> None:
        self.conn.executemany("INSERT OR REPLACE INTO ai_models VALUES (?, ?)", models)
        self.conn.executemany("INSERT OR REPLACE INTO ai_endpoints VALUES (?, ?, ?)", endpoints)

    def sections_for_enrichment(self, doc_ids=None) -> list[dict]:
        cols = "section_id, doc_id, text, enrichment_hash"
        if doc_ids is None:
            return [dict(r) for r in self._all(f"SELECT {cols} FROM sections")]
        ids = list(doc_ids)
        return [dict(r) for r in self._all(f"SELECT {cols} FROM sections WHERE doc_id IN ({_marks(ids)})", ids)]

    def replace_vectors(self, vectors) -> None:
        self.conn.execute("DELETE FROM vectors")
        self.conn.executemany("INSERT INTO vectors VALUES (?, ?, ?)", vectors)

    def section_links(self) -> list[tuple[str, str]]:
        return [(r[0], r[1]) for r in self._all("SELECT section_id, url FROM links")]

    def set_section_enrichment(self, section_id: str, parts: list, digest: str) -> None:
        """parts: (enricher, label, text, model id, endpoint id) in order."""
        self.conn.execute("DELETE FROM section_enrichment WHERE section_id = ?", (section_id,))
        self.conn.executemany("INSERT INTO section_enrichment (section_id, seq, enricher, label, text, model_id, "
                              "endpoint_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                              [(section_id, i, *part) for i, part in enumerate(parts)])
        self.conn.execute("UPDATE sections SET enrichment_hash = ? WHERE section_id = ?", (digest, section_id))

    def enrichment_text(self, section_id: str) -> str:
        return "\n".join(r[0] for r in self._all("SELECT text FROM section_enrichment WHERE section_id = ? ORDER BY seq",
                                                 (section_id,)))

    def section_vector(self, section_id: str) -> bytes | None:
        row = self._one("SELECT vector FROM vectors WHERE section_id = ?", (section_id,))
        return row[0] if row else None

    # ---- sensitive content

    def docs_for_scan(self, doc_ids=None) -> list[dict]:
        cols = "doc_id, title, text, encrypted, category, notebook"
        if doc_ids is None:
            self.conn.execute("DELETE FROM sensitivity_scan")
            return [dict(r) for r in self._all(f"SELECT {cols} FROM documents")]
        ids = list(doc_ids)
        if not ids:
            return []
        self.conn.execute(f"DELETE FROM sensitivity_scan WHERE doc_id IN ({_marks(ids)})", ids)
        return [dict(r) for r in self._all(f"SELECT {cols} FROM documents WHERE doc_id IN ({_marks(ids)})", ids)]

    def save_scan(self, found) -> None:
        self.conn.executemany("INSERT OR REPLACE INTO sensitivity_scan VALUES (?, ?)", found)

    def scanned(self, fp: str, same: bool) -> list[tuple[str, str]]:
        op = "=" if same else "!="
        return [(r[0], r[1]) for r in self._all(f"SELECT doc_id, fp FROM sensitivity_scan WHERE fp {op} ?", (fp,))]

    def replace_sensitive(self, rows) -> None:
        self.conn.execute("DELETE FROM sensitive")
        self.conn.executemany("INSERT INTO sensitive VALUES (?, ?, ?, ?, ?, ?)", rows)

    # ---- next steps

    def action_items(self, doc_id: str) -> list[tuple]:
        return [tuple(r) for r in self._all("SELECT text, owner, due, quote FROM action_items WHERE doc_id = ? "
                                            "ORDER BY seq", (doc_id,))]

    def replace_action_items(self, doc_id: str, rows) -> None:
        """rows: (seq, text, owner, due, quote, section id)."""
        self.conn.execute("DELETE FROM action_items WHERE doc_id = ?", (doc_id,))
        self.conn.executemany("INSERT INTO action_items VALUES (?, ?, ?, ?, ?, ?, ?)", [(doc_id, *r) for r in rows])

    def section_texts(self, doc_id: str) -> list[tuple[str, str]]:
        return [(r[0], r[1]) for r in self._all("SELECT section_id, text FROM sections WHERE doc_id = ? ORDER BY seq",
                                                (doc_id,))]

    # ---- transcript links

    def transcript_links(self) -> list[tuple]:
        return [tuple(r) for r in self._all("SELECT transcript_id, section_id, status, round(score, 3) "
                                            "FROM transcript_links")]

    def replace_transcript_links(self, rows) -> None:
        self.conn.execute("DELETE FROM transcript_links")
        self.conn.executemany("INSERT INTO transcript_links VALUES (?, ?, ?, ?, ?, ?)", rows)

    def doc_of_section(self, section_id: str) -> str | None:
        row = self._one("SELECT doc_id FROM sections WHERE section_id = ?", (section_id,))
        return row[0] if row else None

    def doc_users(self) -> list[int]:
        return [r[0] for r in self._all("SELECT DISTINCT user_id FROM documents")]

    def note_texts(self, user: int) -> list[str]:
        return [r[0] for r in self._all("SELECT s.text FROM sections s JOIN documents d USING (doc_id) WHERE "
                                        "d.user_id = ? AND d.category = 'note'", (user,))]

    def transcripts(self, user: int) -> list[tuple]:
        return [tuple(r) for r in self._all("SELECT doc_id, title, meeting_date FROM documents WHERE user_id = ? AND "
                                            "category = 'transcript'", (user,))]

    def transcript_parts(self, doc_id: str) -> list[tuple]:
        return [tuple(r) for r in self._all("SELECT section_id, text, people FROM sections WHERE doc_id = ? "
                                            "ORDER BY seq", (doc_id,))]

    def link_candidates(self, user: int, doc_id: str | None = None, between: tuple | None = None) -> list[tuple]:
        """Note sections a transcript could belong to: those of one note (doc_id), or of notes dated in between."""
        cols = "s.section_id, s.heading, s.text, s.people, s.meeting_date, s.kind"
        if doc_id is not None:
            return [tuple(r) for r in self._all(f"SELECT {cols} FROM sections s WHERE s.user_id = ? AND s.doc_id = ? "
                                                "ORDER BY s.seq", (user, doc_id))]
        return [tuple(r) for r in self._all(
            f"SELECT {cols} FROM sections s JOIN documents doc USING (doc_id) WHERE doc.user_id = ? AND "
            "doc.category = 'note' AND s.meeting_date BETWEEN ? AND ?", (user, *between))]

    def section_exists(self, user: int, section_id: str) -> bool:
        return self._one("SELECT 1 FROM sections WHERE user_id = ? AND section_id = ?", (user, section_id)) is not None
