"""SQLite store (notes.db): the source of truth the search index is built from."""
import json
import sqlite3
from pathlib import Path

SCHEMA_VERSION = "8"  # 8: every document belongs to a user (user_id); 7: transcripts attached to notes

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
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    from . import migrate
    migrate.add_columns(conn, {"section_enrichment": {"model_id": "INTEGER REFERENCES ai_models (model_id)",
                                                      "endpoint_id": "INTEGER REFERENCES ai_endpoints (endpoint_id)"},
                               "documents": {"thread": "TEXT NOT NULL DEFAULT ''"}})
    conn.execute("CREATE INDEX IF NOT EXISTS documents_thread ON documents (user_id, thread) WHERE thread != ''")
    return conn


def open_readonly(path: Path) -> sqlite3.Connection:
    """For readers of a published snapshot, which never changes."""
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro&immutable=1", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def get_meta(conn, key, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(conn, key, value):
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                 (key, value))


def item_signatures(conn) -> dict[str, str]:
    return {r["item_id"]: r["signature"] for r in conn.execute("SELECT item_id, signature FROM items")}


def set_item(conn, item_id, category, signature, status):
    conn.execute("INSERT INTO items VALUES (?, ?, ?, ?) ON CONFLICT (item_id) DO UPDATE SET "
                 "category = excluded.category, signature = excluded.signature, status = excluded.status",
                 (item_id, category, signature, status))


def delete_item(conn, item_id):
    conn.execute("DELETE FROM items WHERE item_id = ?", (item_id,))
    conn.execute("DELETE FROM notebooks WHERE notebook_id = ?", (item_id,))
    delete_document(conn, item_id)


ATTACHED = "#att:"  # doc_id of a transcript attached to a note: <note id>#att:<attachment id>


def delete_document(conn, doc_id):
    conn.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))
    # transcripts attached to the note go with it (they are re-created from the note's current attachments)
    conn.execute("DELETE FROM documents WHERE doc_id >= ? AND doc_id < ?", (doc_id + ATTACHED, doc_id + "#att;"))


def attached_ids(conn, doc_id) -> set[str]:
    return {r[0] for r in conn.execute("SELECT doc_id FROM documents WHERE doc_id >= ? AND doc_id < ?",
                                       (doc_id + ATTACHED, doc_id + "#att;"))}


def put_document(conn, doc: dict, sections: list[dict]):
    """Replace a document and all its sections, links and checklist items."""
    delete_document(conn, doc["doc_id"])
    conn.execute(
        "INSERT INTO documents (doc_id, user_id, source, category, title, notebook_id, notebook, tags, created, "
        "modified, meeting_date, encrypted, text, attachments, todo, url, thread) VALUES (:doc_id, :user_id, :source, "
        ":category, :title, :notebook_id, :notebook, :tags, :created, :modified, :meeting_date, :encrypted, :text, "
        ":attachments, :todo, :url, :thread)",
        {"url": "", "thread": "", **doc, "tags": json.dumps(doc["tags"]), "attachments": json.dumps(doc["attachments"]),
         "todo": json.dumps(doc["todo"])})
    for s in sections:
        conn.execute(
            "INSERT INTO sections (section_id, doc_id, user_id, seq, heading, kind, meeting_date, signal_people, people, "
            "text, fingerprint) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (s["section_id"], doc["doc_id"], doc["user_id"], s["seq"], s["heading"], s["kind"], s["meeting_date"],
             json.dumps(sorted(s["signal_people"])), json.dumps(sorted(s["people"])), s["text"], s["fingerprint"]))
        conn.executemany("INSERT OR IGNORE INTO links VALUES (?, ?, ?)",
                         [(s["section_id"], url, label) for url, label in s["links"]])
        conn.executemany("INSERT INTO checklist VALUES (?, ?, ?, ?)",
                         [(s["section_id"], i, int(done), text) for i, (done, text) in enumerate(s["checklist"])])
